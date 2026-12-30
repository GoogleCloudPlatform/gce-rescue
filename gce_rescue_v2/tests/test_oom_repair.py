"""Unit tests for the oom machine type repair (issue #204)."""

import logging
from unittest.mock import Mock, patch

import httplib2
import pytest
from googleapiclient.errors import HttpError

from gce_rescue_v2.core.diagnosis import (
    has_oom_kill, latest_boot_output, oom_kills_only_memcg,
)
from gce_rescue_v2.operations.base import OperationResult
from gce_rescue_v2.orchestration.repair import RepairOrchestrator

KERNEL = '6.1.0-28-cloud-amd64'
GLOBAL_KILL = (
    '[  12.345678] java invoked oom-killer: gfp_mask=0x140cca(GFP_HIGHUSER_MOVABLE)\n'
    '[  12.345900] oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null),cpuset=/,'
    'mems_allowed=0,global_oom,task_memcg=/system.slice/app.service,task=java,pid=812\n'
    '[  12.346000] Out of memory: Killed process 812 (java) total-vm:2097152kB\n'
)
MEMCG_KILL = (
    '[  40.100000] python3 invoked oom-killer: gfp_mask=0xcc0(GFP_KERNEL)\n'
    '[  40.100200] oom-kill:constraint=CONSTRAINT_MEMCG,nodemask=(null),cpuset=/,'
    'mems_allowed=0,oom_memcg=/kubepods/pod1,task_memcg=/kubepods/pod1,task=python3,pid=901\n'
    '[  40.100300] Memory cgroup out of memory: Killed process 901 (python3)\n'
)


class TestLatestBootOutput:

    def test_keeps_only_the_last_boot(self):
        serial = (f'Linux version {KERNEL} (x) #1\n{GLOBAL_KILL}'
                  f'Linux version {KERNEL} (x) #1\nStartup finished in 5s\n')

        latest = latest_boot_output(serial)

        assert latest.startswith('Linux version')
        assert 'Out of memory' not in latest
        assert 'Startup finished' in latest

    def test_firmware_boundary_isolates_linux_boot_before_kernel(self):
        serial = (
            f'Linux version {KERNEL} (x) #1\n{GLOBAL_KILL}'
            'SeaBIOS (version 1.8.2-google)\n'
            'Booting from Hard Disk 0...\n'
            'GRUB loading.\n'
        )

        latest = latest_boot_output(serial)

        assert latest.startswith('SeaBIOS (version')
        assert 'Out of memory' not in latest
        assert 'GRUB loading.' in latest

    def test_uefi_boundary_isolates_linux_boot_before_kernel(self):
        serial = (
            f'Linux version {KERNEL} (x) #1\n{GLOBAL_KILL}'
            'BdsDxe: starting Boot0001 "debian"\n'
            'UEFI: Attempting to start image.\n'
            'error: premature end of file.\n'
        )

        latest = latest_boot_output(serial)

        assert latest.startswith('BdsDxe: starting Boot0001')
        assert 'Out of memory' not in latest
        assert 'error: premature end of file.' in latest

    def test_no_banner_returns_everything(self):
        assert latest_boot_output(GLOBAL_KILL) == GLOBAL_KILL

    def test_empty(self):
        assert latest_boot_output('') == ''
        assert latest_boot_output(None) == ''


class TestOomKillsOnlyMemcg:

    def test_global_kill(self):
        assert oom_kills_only_memcg(GLOBAL_KILL) is False

    def test_memcg_kill(self):
        assert oom_kills_only_memcg(MEMCG_KILL) is True

    def test_mixed_kills(self):
        assert oom_kills_only_memcg(MEMCG_KILL + GLOBAL_KILL) is False

    def test_old_kernel_wording(self):
        memcg = 'Memory cgroup out of memory: Kill process 901 (python3) score 900\n'
        global_kill = 'Out of memory: Kill process 812 (java) score 900 or sacrifice child\n'
        assert oom_kills_only_memcg(memcg) is True
        assert oom_kills_only_memcg(memcg + global_kill) is False

    def test_memcg_summary_line_only(self):
        serial = 'oom-kill:constraint=CONSTRAINT_MEMCG,nodemask=(null),cpuset=/\n'
        assert oom_kills_only_memcg(serial) is True

    def test_no_kill(self):
        assert oom_kills_only_memcg('Startup finished in 5s\n') is False
        assert oom_kills_only_memcg('') is False


class TestHasOomKill:

    def test_kill_line(self):
        assert has_oom_kill('Out of memory: Killed process 812 (java)\n') is True

    def test_summary_line(self):
        assert has_oom_kill('oom-kill:constraint=CONSTRAINT_NONE,nodemask=(null)\n') is True

    def test_invoked_header(self):
        assert has_oom_kill('java invoked oom-killer: gfp_mask=0x140cca\n') is True

    def test_no_kill(self):
        assert has_oom_kill('Startup finished in 5s\n') is False
        assert has_oom_kill('') is False
        assert has_oom_kill(None) is False


OOM_DIAGNOSIS = {'boot_errors': [{'category': 'oom', 'name': 'oom_killed_process'}]}
MIG_URL = 'projects/123/zones/zone-a/instanceGroupManagers/web'


def _orchestrator(vm_info=None, serial=''):
    logger = logging.getLogger('test_oom_repair')
    logger.console_level = logging.WARNING
    orch = RepairOrchestrator(Mock(), 'proj', 'zone-a', 'vm-1', logger=logger)
    orch._vm_info = vm_info if vm_info is not None else {
        'machineType': 'https://www.googleapis.com/compute/v1/projects/proj/'
                       'zones/zone-a/machineTypes/e2-small',
    }
    orch._os_type = 'linux'
    compute = Mock()
    compute.instances.return_value.getSerialPortOutput.return_value \
        .execute.return_value = {'contents': serial}
    orch._create_tracked_client = lambda label: compute
    orch.tracked_compute = compute
    return orch


class TestOomResizeBlocker:

    def test_applies_to_vm_wide_kill(self):
        assert _orchestrator(serial=GLOBAL_KILL).oom_resize_blocker(OOM_DIAGNOSIS) is None

    def test_no_oom_finding(self):
        diagnosis = {'boot_errors': [{'category': 'fstab'}]}
        reason = _orchestrator(serial=GLOBAL_KILL).oom_resize_blocker(diagnosis)
        assert 'no out-of-memory' in reason

    def test_memcg_kills_only(self):
        reason = _orchestrator(serial=MEMCG_KILL).oom_resize_blocker(OOM_DIAGNOSIS)
        assert 'memory cgroup' in reason

    def test_mig_member(self):
        vm = {'machineType': 'e2-small',
              'metadata': {'items': [{'key': 'created-by', 'value': MIG_URL}]}}
        reason = _orchestrator(vm, GLOBAL_KILL).oom_resize_blocker(OOM_DIAGNOSIS)
        assert 'instance template' in reason

    @pytest.mark.parametrize('machine_type,disks,expected', [
        ('n2-standard-4', [{'boot': True}, {'type': 'SCRATCH'}], 'Local SSD'),
        ('c3-standard-192-metal', [], 'bare metal'),
        ('a2-highgpu-1g', [], 'accelerator-optimized'),
        ('g2-standard-4', [], 'accelerator-optimized'),
    ])
    def test_vm_without_in_place_change(self, machine_type, disks, expected):
        vm = {'machineType': f'zones/zone-a/machineTypes/{machine_type}',
              'disks': disks}
        reason = _orchestrator(vm, GLOBAL_KILL).oom_resize_blocker(OOM_DIAGNOSIS)
        assert expected in reason
        assert 'new, larger VM' in reason


class TestOomResizeBlockerLatestBoot:
    """Only kills in the latest boot decide the proposal (#266)."""

    @staticmethod
    def _boot(body=''):
        return (f'[0.0] Linux version {KERNEL} (x) #1 SMP\n{body}'
                '[12.0] systemd[1]: Startup finished in 12.0s (kernel) + 9s.\n')

    def test_kill_in_earlier_boot_only(self):
        serial = self._boot(GLOBAL_KILL) + self._boot()
        reason = _orchestrator(serial=serial).oom_resize_blocker(OOM_DIAGNOSIS)
        assert reason is not None
        assert 'earlier boot' in reason

    def test_kill_in_latest_boot(self):
        serial = self._boot() + self._boot(GLOBAL_KILL)
        assert _orchestrator(serial=serial).oom_resize_blocker(OOM_DIAGNOSIS) is None

    def test_memcg_kill_in_latest_boot_after_earlier_global_kill(self):
        serial = self._boot(GLOBAL_KILL) + self._boot(MEMCG_KILL)
        reason = _orchestrator(serial=serial).oom_resize_blocker(OOM_DIAGNOSIS)
        assert 'memory cgroup' in reason

    def test_global_kill_in_latest_boot_after_earlier_memcg_kill(self):
        serial = self._boot(MEMCG_KILL) + self._boot(GLOBAL_KILL)
        assert _orchestrator(serial=serial).oom_resize_blocker(OOM_DIAGNOSIS) is None


class TestMissingMachineTypePermission:

    def _permissions(self, orch, granted):
        test_iam = orch.tracked_compute.instances.return_value.testIamPermissions
        test_iam.return_value.execute.return_value = {'permissions': granted}
        return test_iam

    permissions = [
        'compute.instances.get', 'compute.instances.stop',
        'compute.instances.start', 'compute.instances.setMachineType',
    ]

    def test_resize_without_rescue_permissions(self, mock_vm_response):
        orch = _orchestrator()
        compute = orch.tracked_compute
        compute.instances.return_value.get.return_value.execute.return_value = (
            mock_vm_response)
        test_iam = self._permissions(orch, self.permissions)
        with patch('google.auth.default', return_value=(Mock(), 'proj')), \
                patch('gce_rescue_v2.validators.BaseValidator._create_tracked_client',
                      return_value=compute):
            assert orch.validate(defer_rescue_permissions=True)
            assert orch.missing_machine_type_permission() is None
        test_iam.assert_called_once_with(
            project='proj', zone='zone-a', resource='vm-1',
            body={'permissions': self.permissions})
        compute.disks.assert_not_called()

    @pytest.mark.parametrize('missing', permissions)
    def test_missing(self, missing):
        orch = _orchestrator()
        self._permissions(orch, [p for p in self.permissions if p != missing])

        assert orch.missing_machine_type_permission() == missing


class TestProposeMachineType:

    def test_lists_every_page(self):
        orch = _orchestrator()
        machine_types = orch.tracked_compute.machineTypes.return_value
        page1, page2 = Mock(), Mock()
        page1.execute.return_value = {'items': [{'name': 'e2-small', 'memoryMb': 2048}]}
        page2.execute.return_value = {'items': [{'name': 'e2-medium', 'memoryMb': 4096}]}
        machine_types.list.return_value = page1
        machine_types.list_next.side_effect = [page2, None]

        proposal = orch.propose_machine_type()

        assert proposal['current'] == 'e2-small'
        assert proposal['proposed']['name'] == 'e2-medium'
        assert set(proposal['machine_types']) == {'e2-small', 'e2-medium'}

    def test_no_larger_type(self):
        orch = _orchestrator()
        machine_types = orch.tracked_compute.machineTypes.return_value
        machine_types.list.return_value.execute.return_value = {
            'items': [{'name': 'e2-small', 'memoryMb': 2048}]}
        machine_types.list_next.return_value = None

        assert orch.propose_machine_type()['proposed'] is None


def _ok(name, rollback_data=None):
    return OperationResult(operation_name=name, success=True, message='ok',
                           rollback_data=rollback_data)


def _failed(name, error):
    return OperationResult(operation_name=name, success=False, message=error,
                           error=error)


class TestExecuteMachineTypeChange:

    @pytest.fixture(autouse=True)
    def _ops(self):
        with patch('gce_rescue_v2.orchestration.repair.StopVMOperation') as stop, \
                patch('gce_rescue_v2.orchestration.repair.SetMachineTypeOperation') as set_type, \
                patch('gce_rescue_v2.orchestration.repair.StartVMOperation') as start:
            self.stop = stop.return_value
            self.set_type = set_type.return_value
            self.start = start.return_value
            self.stop.execute.return_value = _ok(
                'Stop VM', {'vm_name': 'vm-1', 'original_status': 'RUNNING'})
            self.set_type.execute.return_value = _ok('Set Machine Type', {
                'vm_name': 'vm-1', 'previous_machine_type': 'e2-small',
                'new_machine_type': 'e2-medium'})
            self.start.execute.return_value = _ok('Start VM')
            self.set_type.rollback.return_value = True
            self.orch = _orchestrator()
            self.orch._verify_boot_after_repair = Mock(
                return_value={'verified': True, 'errors': []})
            self.orch.save_machine_type_change = Mock(return_value=True)
            self.orch.compute.instances.return_value.get.return_value \
                .execute.return_value = {
                    'status': 'STOPPING',
                    'machineType': 'zones/zone-a/machineTypes/e2-small'}
            yield

    def test_stop_change_start_verify(self):
        result = self.orch.execute_machine_type_change('e2-medium')

        assert result['status'] == 'success'
        assert result['previous_machine_type'] == 'e2-small'
        assert result['new_machine_type'] == 'e2-medium'
        assert result['boot_verified'] is True
        assert result['fix_lines'] == ['Machine type changed e2-small -> e2-medium']
        self.set_type.execute.assert_called_once()
        assert self.set_type.execute.call_args.kwargs['machine_type'] == 'e2-medium'
        self.orch._verify_boot_after_repair.assert_called_once_with(latest_boot_only=True)

    @pytest.mark.parametrize('force', [True, False])
    def test_local_ssd_discard_follows_force(self, force):
        self.orch.config.force = force

        self.orch.execute_machine_type_change('e2-medium')

        assert self.stop.execute.call_args.kwargs['discard_local_ssd'] is force

    def test_stop_failure_changes_nothing(self):
        self.stop.execute.return_value = _failed('Stop VM', 'stop timeout')

        result = self.orch.execute_machine_type_change('e2-medium')

        assert result['status'] == 'failed'
        assert result['error'] == 'stop timeout'
        assert result['vm_status'] == 'STOPPING'
        assert result['vm_machine_type'] == 'e2-small'
        self.set_type.execute.assert_not_called()

    def test_type_change_failure_restarts_vm(self):
        self.set_type.execute.return_value = _failed('Set Machine Type', 'CPU quota')

        result = self.orch.execute_machine_type_change('e2-medium')

        assert result['status'] == 'failed'
        assert result['error'] == 'CPU quota'
        self.start.execute.assert_called_once()

    def test_type_change_failure_leaves_a_stopped_vm_stopped(self):
        self.stop.execute.return_value = _ok(
            'Stop VM', {'vm_name': 'vm-1', 'original_status': 'TERMINATED'})
        self.set_type.execute.return_value = _failed('Set Machine Type', 'CPU quota')

        self.orch.execute_machine_type_change('e2-medium')

        self.start.execute.assert_not_called()

    def test_start_failure_restores_original_type(self):
        self.start.execute.side_effect = [
            _failed('Start VM', 'ZONE_RESOURCE_POOL_EXHAUSTED'), _ok('Start VM')]

        result = self.orch.execute_machine_type_change('e2-medium')

        assert result['status'] == 'failed'
        assert 'ZONE_RESOURCE_POOL_EXHAUSTED' in result['error']
        self.set_type.rollback.assert_called_once()
        assert self.start.execute.call_count == 2
        self.orch._verify_boot_after_repair.assert_not_called()

    def test_start_failure_without_restore_skips_restart(self):
        self.start.execute.return_value = _failed('Start VM', 'no capacity')
        self.set_type.rollback.return_value = False

        result = self.orch.execute_machine_type_change('e2-medium')

        assert result['status'] == 'failed'
        assert self.start.execute.call_count == 1


class TestVerifyLatestBootOnly:
    """A kill from a boot before the repair must not fail the verification."""

    OLD_BOOT = f'[0.0] Linux version {KERNEL} (x) #1 SMP\n' + GLOBAL_KILL
    NEW_BOOT = (f'[0.0] Linux version {KERNEL} (x) #1 SMP\n'
                '[12.0] systemd[1]: Startup finished in 12.0s (kernel) + 9s.\n')

    def _verify(self, serial, latest_boot_only):
        orch = _orchestrator(serial=serial)
        with patch('gce_rescue_v2.orchestration.repair.time.sleep'), \
                patch('gce_rescue_v2.orchestration.repair.sys.stdout'):
            return orch._verify_boot_after_repair(latest_boot_only=latest_boot_only)

    def test_kill_in_earlier_boot_is_ignored(self):
        result = self._verify(self.OLD_BOOT + self.NEW_BOOT, latest_boot_only=True)
        assert result['verified'] is True

    def test_earlier_kill_does_not_fail_post_repair_check(self):
        result = self._verify(self.OLD_BOOT + self.NEW_BOOT, latest_boot_only=False)
        assert result['verified'] is True

    def test_kill_in_latest_boot_is_reported(self):
        result = self._verify(self.NEW_BOOT + GLOBAL_KILL, latest_boot_only=True)
        assert result['verified'] is False
        assert any(e.startswith('oom:') for e in result['errors'])


MICRO, SMALL, MEDIUM, STANDARD_2 = (
    {'name': 'e2-micro', 'memoryMb': 1024},
    {'name': 'e2-small', 'memoryMb': 2048},
    {'name': 'e2-medium', 'memoryMb': 4096},
    {'name': 'e2-standard-2', 'memoryMb': 8192},
)
GPU_TYPE = {'name': 'g2-standard-4', 'memoryMb': 16384}
OOM_ERROR = {
    'category': 'oom', 'severity': 'warning', 'name': 'oom_killed_process',
    'description': 'The kernel out-of-memory killer terminated a process',
    'detected_pattern': 'Out of memory: Killed process 812', 'suggested_fixes': [],
}
GRUB_ERROR = {
    'category': 'grub', 'severity': 'critical', 'name': 'grub_rescue',
    'description': 'GRUB rescue prompt', 'detected_pattern': 'grub rescue>',
    'suggested_fixes': [],
}
SUCCESS = {'status': 'success', 'fixed_count': 1, 'fix_lines': [], 'error': None,
           'snapshot_name': None, 'duration_seconds': 60, 'boot_verified': True,
           'boot_errors_after': []}


def _cli_args(quiet=False, machine_type=None):
    import argparse
    return argparse.Namespace(
        instance_name='vm-1', zone='us-central1-a', project='proj',
        verbosity='info', format='disable', quiet=quiet, force=False,
        snapshot=True, rescue_image=None, fix_script=None,
        resize_disk_gb=None, verification_timeout=None,
        machine_type=machine_type,
    )


class TestRepairCliOom:
    """handle_repair with oom findings (issue #204)."""

    def _run(self, args, boot_errors=(OOM_ERROR,), fixable=(), inputs=(),
             blocker=None, proposed=MEDIUM, repair_result=SUCCESS,
             missing_permission=None, external_ip=None, rescue_allowed=True,
             api_error=None, policy_err=None):
        from gce_rescue_v2.cli.repair import handle_repair
        from gce_rescue_v2.core.config import RescueConfig

        vm_info = {
            'status': 'RUNNING',
            'machineType': 'zones/us-central1-a/machineTypes/e2-small',
            'disks': [{'boot': True, 'deviceName': 'boot-disk',
                       'source': 'projects/proj/zones/us-central1-a/disks/boot-disk'}],
            'metadata': {'items': [], 'fingerprint': 'abc'},
            'networkInterfaces': [{'accessConfigs': (
                [{'natIP': external_ip}] if external_ip else [])}],
        }
        compute = Mock()
        compute.instances.return_value.get.return_value.execute.return_value = vm_info

        orch = Mock()
        orch.config = RescueConfig()
        orch.validate.return_value = True
        orch.validate_rescue_permissions.return_value = rescue_allowed
        orch.diagnose.return_value = {
            'vm_name': 'vm-1', 'zone': 'us-central1-a', 'status': 'RUNNING',
            'diagnosis_status': 'boot_errors_detected',
            'boot_errors': list(boot_errors),
        }
        orch.get_fixable_categories.return_value = list(fixable)
        orch.get_unfixable_categories.return_value = [
            e['category'] for e in boot_errors if e['category'] not in fixable]
        orch._extract_fstab_targets.return_value = []
        orch.oom_resize_blocker.return_value = blocker
        orch.missing_machine_type_permission.return_value = missing_permission
        orch.propose_machine_type.return_value = {
            'current': 'e2-small', 'proposed': proposed,
            'machine_types': {
                mt['name']: mt for mt in (
                    MICRO, SMALL, MEDIUM, STANDARD_2, GPU_TYPE)},
        }
        orch.find_machine_type.return_value = None
        if api_error:
            getattr(orch, api_error[0]).side_effect = api_error[1]
        orch.execute.return_value = repair_result
        orch.execute_machine_type_change.return_value = dict(
            SUCCESS, fix_lines=['Machine type changed e2-small -> e2-medium'],
            new_machine_type='e2-medium', previous_machine_type='e2-small')

        auth = Mock()
        auth.get_client.return_value = (compute, 'proj')
        self.input = Mock(side_effect=list(inputs))
        with patch('gce_rescue_v2.core.auth.AuthManager', return_value=auth), \
                patch('gce_rescue_v2.cli.repair._create_tracked_client',
                      return_value=compute), \
                patch('gce_rescue_v2.cli.preflight.check_image_org_policy',
                      return_value=policy_err) as self.policy_check, \
                patch('gce_rescue_v2.orchestration.repair.RepairOrchestrator',
                      return_value=orch), \
                patch('gce_rescue_v2.cli.repair._Spinner'), \
                patch('builtins.input', self.input):
            rc = handle_repair(args)
        return rc, orch

    def test_org_policy_not_checked_for_oom_only_repair(self):
        # An out-of-memory repair needs no rescue image, so a blocking policy
        # must not stop it.
        rc, orch = self._run(_cli_args(), inputs=['y', 'y'],
                             policy_err='BLOCKED BY POLICY')

        assert rc == 0
        self.policy_check.assert_not_called()
        orch.execute_machine_type_change.assert_called_once_with('e2-medium')

    def test_org_policy_blocks_fixable_repair_before_prompt(self, capsys):
        fstab = {'category': 'fstab', 'severity': 'critical',
                 'name': 'fstab_mount_failed', 'description': 'fstab',
                 'detected_pattern': 'x', 'suggested_fixes': []}
        rc, orch = self._run(_cli_args(), boot_errors=(fstab,),
                             fixable=('fstab',), policy_err='BLOCKED BY POLICY')

        assert rc == 1
        assert 'BLOCKED BY POLICY' in capsys.readouterr().err
        self.input.assert_not_called()
        orch.execute.assert_not_called()
        orch.execute_machine_type_change.assert_not_called()
        assert self.policy_check.call_args.kwargs['zone'] == 'us-central1-a'

    def test_org_policy_blocks_oom_with_other_fixable_finding(self, capsys):
        fstab = {'category': 'fstab', 'severity': 'critical',
                 'name': 'fstab_mount_failed', 'description': 'fstab',
                 'detected_pattern': 'x', 'suggested_fixes': []}
        rc, orch = self._run(_cli_args(), boot_errors=(OOM_ERROR, fstab),
                             fixable=('fstab',), policy_err='BLOCKED BY POLICY')

        assert rc == 1
        self.input.assert_not_called()
        orch.execute.assert_not_called()
        orch.execute_machine_type_change.assert_not_called()

    def test_org_policy_blocks_fix_script_before_prompt(self, tmp_path, capsys):
        script = tmp_path / 'fix.sh'
        script.write_text('echo hi\n')
        args = _cli_args()
        args.fix_script = str(script)
        rc, orch = self._run(args, policy_err='BLOCKED BY POLICY')

        assert rc == 1
        assert 'BLOCKED BY POLICY' in capsys.readouterr().err
        self.input.assert_not_called()
        orch.execute.assert_not_called()
        orch.diagnose.assert_not_called()

    def test_flag_parsed_into_config(self):
        from gce_rescue_v2.cli import args_to_rescue_config, create_parser

        args = create_parser().parse_args([
            'repair', 'vm-1', '--zone=us-central1-a', '--machine-type=e2-medium'])

        assert args.machine_type == 'e2-medium'
        assert args_to_rescue_config(args).machine_type == 'e2-medium'

    def test_interactive_accepts_proposal(self):
        rc, orch = self._run(_cli_args(), inputs=['y', 'y'])

        assert rc == 0
        orch.execute_machine_type_change.assert_called_once_with('e2-medium')
        orch.execute.assert_not_called()
        orch.validate.assert_called_once_with(defer_rescue_permissions=True)
        orch.validate_rescue_permissions.assert_not_called()

    def test_plan_warns_about_stop_and_ephemeral_ip(self, capsys):
        rc, orch = self._run(_cli_args(), inputs=['y', 'y'],
                             external_ip='203.0.113.10')

        out = capsys.readouterr().out
        assert rc == 0
        assert 'Capacity to restart it is not guaranteed' in out
        assert 'If the external IP 203.0.113.10 is ephemeral' in out

    def test_plan_without_external_ip(self, capsys):
        self._run(_cli_args(), inputs=['y', 'y'])

        out = capsys.readouterr().out
        assert 'The VM will be stopped' in out
        assert 'external IP' not in out

    def test_other_findings_listed_before_prompt(self, capsys):
        rc, orch = self._run(_cli_args(), boot_errors=[OOM_ERROR, GRUB_ERROR],
                             inputs=['n'])

        out = capsys.readouterr().out
        assert rc == 0
        assert '[GRUB] GRUB rescue prompt' in out
        assert (out.index('Also found')
                < out.index('Skipped machine type change'))
        orch.execute_machine_type_change.assert_not_called()

    def test_other_findings_listed_in_quiet_mode(self, capsys):
        rc, orch = self._run(_cli_args(quiet=True, machine_type='e2-medium'),
                             boot_errors=[OOM_ERROR, GRUB_ERROR])

        out = capsys.readouterr().out
        assert rc == 0
        assert (out.index('[GRUB] GRUB rescue prompt')
                < out.index('Repairing instance'))
        orch.execute_machine_type_change.assert_called_once_with('e2-medium')

    def test_missing_permission_stops_before_any_change(self, capsys):
        rc, orch = self._run(
            _cli_args(quiet=True, machine_type='e2-medium'),
            missing_permission='compute.instances.setMachineType')

        assert rc == 1
        assert ('missing permission compute.instances.setMachineType'
                in capsys.readouterr().err)
        orch.propose_machine_type.assert_not_called()
        orch.execute_machine_type_change.assert_not_called()
        self.input.assert_not_called()

    def test_missing_permission_with_other_repair(self, capsys):
        rc, orch = self._run(
            _cli_args(quiet=True, machine_type='e2-medium'),
            boot_errors=[GRUB_ERROR, OOM_ERROR], fixable=['grub'],
            missing_permission='compute.instances.setMachineType')

        assert rc == 1
        assert 'missing permission' in capsys.readouterr().out
        orch.execute.assert_called_once()
        orch.execute_machine_type_change.assert_not_called()

    API_ERRORS = [
        HttpError(httplib2.Response({'status': 403}),
                  b'{"error": {"message": "Required compute.machineTypes.list '
                  b'permission"}}'),
        TimeoutError('timed out'),
    ]

    @pytest.mark.parametrize('error', API_ERRORS)
    @pytest.mark.parametrize('call', [
        'oom_resize_blocker', 'missing_machine_type_permission',
        'propose_machine_type',
    ])
    def test_api_error_does_not_stop_other_repair(self, capsys, call, error):
        rc, orch = self._run(_cli_args(quiet=True, machine_type='e2-medium'),
                             boot_errors=[GRUB_ERROR, OOM_ERROR],
                             fixable=['grub'], api_error=(call, error))

        out = capsys.readouterr().out
        assert rc == 1
        assert 'machine type not changed' in out
        assert getattr(error, 'reason', 'timed out') in out
        orch.execute.assert_called_once()
        orch.execute_machine_type_change.assert_not_called()

    def test_api_error_without_other_repair(self, capsys):
        rc, orch = self._run(
            _cli_args(), api_error=('propose_machine_type', self.API_ERRORS[0]))

        assert rc == 1
        assert ('Required compute.machineTypes.list permission'
                in capsys.readouterr().err)
        orch.execute_machine_type_change.assert_not_called()
        self.input.assert_not_called()

    def test_flag_type_without_in_place_change_is_refused(self, capsys):
        rc, orch = self._run(_cli_args(quiet=True, machine_type='g2-standard-4'))

        assert rc == 1
        assert 'accelerator-optimized' in capsys.readouterr().err
        orch.execute_machine_type_change.assert_not_called()

    def test_typed_type_without_in_place_change_asks_again(self, capsys):
        rc, orch = self._run(_cli_args(), inputs=['g2-standard-4', 'y', 'y'])

        assert rc == 0
        assert 'accelerator-optimized' in capsys.readouterr().out
        orch.execute_machine_type_change.assert_called_once_with('e2-medium')

    def test_interactive_typed_type(self):
        rc, orch = self._run(_cli_args(), inputs=['e2-standard-2', 'y'])

        assert rc == 0
        orch.execute_machine_type_change.assert_called_once_with('e2-standard-2')

    def test_interactive_unknown_type_asks_again(self, capsys):
        rc, orch = self._run(_cli_args(), inputs=['e2-huge', '', 'y'])

        assert rc == 0
        assert 'not available in zone' in capsys.readouterr().out
        orch.execute_machine_type_change.assert_called_once_with('e2-medium')

    def test_interactive_failed_lookup_asks_again(self, capsys):
        rc, orch = self._run(
            _cli_args(), inputs=['e2-custom-2-8192', 'y', 'y'],
            api_error=('find_machine_type', self.API_ERRORS[1]))

        assert rc == 0
        assert 'e2-custom-2-8192 not checked' in capsys.readouterr().out
        orch.execute_machine_type_change.assert_called_once_with('e2-medium')

    def test_interactive_no_proposal_requires_a_type(self, capsys):
        rc, orch = self._run(_cli_args(), proposed=None,
                             inputs=['', 'e2-medium', 'y'])

        assert rc == 0
        assert 'No larger machine type' in capsys.readouterr().out
        orch.execute_machine_type_change.assert_called_once_with('e2-medium')

    def test_interactive_skip(self):
        rc, orch = self._run(_cli_args(), inputs=['n'])

        assert rc == 0
        orch.execute_machine_type_change.assert_not_called()

    @pytest.mark.parametrize('inputs', [[EOFError], ['y', EOFError]])
    def test_closed_stdin_does_not_change_machine_type(self, inputs):
        rc, orch = self._run(_cli_args(), inputs=inputs)
        assert rc == 1
        orch.execute_machine_type_change.assert_not_called()

    def test_prompt_suggests_a_restart_first(self, capsys):
        self._run(_cli_args(), inputs=['n'])

        out = capsys.readouterr().out
        assert ('gcloud compute instances reset vm-1 --zone=us-central1-a '
                '--project=proj') in out
        assert 'It costs more to run' in out

    def test_prompt_with_other_repair_has_no_reset_command(self, capsys):
        rc, orch = self._run(_cli_args(), boot_errors=[GRUB_ERROR, OOM_ERROR],
                             fixable=['grub'], inputs=['n', 'y'])

        out = capsys.readouterr().out
        assert rc == 0
        assert 'this repair restarts the VM anyway' in out
        assert 'instances reset' not in out
        orch.execute.assert_called_once()
        orch.execute_machine_type_change.assert_not_called()

    def test_interactive_declined_plan(self):
        rc, orch = self._run(_cli_args(), inputs=['y', 'n'])

        assert rc == 0
        orch.execute_machine_type_change.assert_not_called()

    def test_quiet_without_flag_exits_non_zero(self, capsys):
        rc, orch = self._run(_cli_args(quiet=True))

        assert rc == 1
        out = capsys.readouterr().out
        assert 'requires explicit --machine-type' in out
        assert '--quiet --machine-type=e2-medium' in out
        orch.execute_machine_type_change.assert_not_called()
        self.input.assert_not_called()

    def test_quiet_with_flag(self):
        rc, orch = self._run(_cli_args(quiet=True, machine_type='e2-medium'))

        assert rc == 0
        orch.execute_machine_type_change.assert_called_once_with('e2-medium')
        self.input.assert_not_called()

    def test_unknown_flag_type_stops_before_any_change(self, capsys):
        rc, orch = self._run(_cli_args(quiet=True, machine_type='e2-huge'))

        assert rc == 1
        assert 'not available in zone' in capsys.readouterr().err
        orch.execute_machine_type_change.assert_not_called()

    def test_same_type_is_refused(self, capsys):
        rc, orch = self._run(_cli_args(quiet=True, machine_type='e2-small'))

        assert rc == 1
        assert 'already uses' in capsys.readouterr().err
        orch.execute_machine_type_change.assert_not_called()

    def test_smaller_type_warns_but_proceeds(self, capsys):
        rc, orch = self._run(_cli_args(quiet=True, machine_type='e2-micro'))

        assert rc == 0
        assert 'has no more memory' in capsys.readouterr().out
        orch.execute_machine_type_change.assert_called_once_with('e2-micro')

    def test_blocker_reason_shown(self, capsys):
        rc, orch = self._run(_cli_args(quiet=True, machine_type='e2-medium'),
                             blocker='the VM belongs to a managed instance group')

        assert 'managed instance group' in capsys.readouterr().out
        orch.propose_machine_type.assert_not_called()
        orch.execute_machine_type_change.assert_not_called()

    def test_blocked_oom_alone_does_not_suggest_rescue_mode(self, capsys):
        rc, orch = self._run(_cli_args(quiet=True),
                             blocker='every kill hit a memory cgroup limit')

        out = capsys.readouterr().out
        assert rc == 1
        assert 'memory cgroup limit' in out
        assert 'not yet available' not in out
        assert 'gce-rescue rescue' not in out
        orch.execute.assert_not_called()

    def test_earlier_oom_is_not_an_unrepaired_fault(self):
        rc, _ = self._run(_cli_args(quiet=True),
                          boot_errors=[dict(OOM_ERROR, earlier_boot=True)],
                          blocker='the kill is from an earlier boot')
        assert rc == 0

    def test_blocked_oom_with_other_repair_is_not_listed_as_manual(self, capsys):
        rc, orch = self._run(_cli_args(quiet=True),
                             boot_errors=[GRUB_ERROR, OOM_ERROR], fixable=['grub'],
                             blocker='every kill hit a memory cgroup limit')

        out = capsys.readouterr().out
        assert rc == 0
        assert '[OOM] requires manual repair' not in out
        orch.execute.assert_called_once()
        orch.execute_machine_type_change.assert_not_called()

    def test_blocked_oom_keeps_other_manual_findings(self, capsys):
        rc, orch = self._run(_cli_args(quiet=True),
                             boot_errors=[OOM_ERROR, GRUB_ERROR],
                             blocker='every kill hit a memory cgroup limit')

        out = capsys.readouterr().out
        assert rc == 1
        assert 'Detected [GRUB] issue but automated fix is not yet available' in out
        assert 'Detected [OOM]' not in out
        assert 'gce-rescue rescue' in out

    def test_flag_without_oom_is_ignored(self, capsys):
        rc, orch = self._run(_cli_args(quiet=True, machine_type='e2-medium'),
                             boot_errors=[GRUB_ERROR], fixable=['grub'])

        assert rc == 0
        assert '--machine-type ignored' in capsys.readouterr().out
        orch.execute.assert_called_once()
        orch.execute_machine_type_change.assert_not_called()

    def test_mixed_repair_needs_rescue_permissions(self):
        rc, orch = self._run(_cli_args(quiet=True, machine_type='e2-medium'),
                             boot_errors=[GRUB_ERROR, OOM_ERROR],
                             fixable=['grub'], rescue_allowed=False)

        assert rc == 1
        orch.execute.assert_not_called()
        orch.execute_machine_type_change.assert_not_called()

    def test_machine_type_change_does_not_clear_skipped_disk_repair(self):
        args = _cli_args(quiet=True, machine_type='e2-medium')
        args.resize_disk_gb = 0
        disk = {'category': 'disk_full', 'description': 'Disk full'}
        rc, orch = self._run(args, boot_errors=[OOM_ERROR, disk])
        orch.execute_machine_type_change.assert_called_once_with('e2-medium')
        assert rc == 1

    def test_with_other_repair_runs_it_first(self):
        rc, orch = self._run(_cli_args(quiet=True, machine_type='e2-medium'),
                             boot_errors=[GRUB_ERROR, OOM_ERROR], fixable=['grub'],
                             repair_result=dict(SUCCESS, boot_verified=False,
                                                boot_errors_after=['oom: killed']))

        assert rc == 0
        calls = [c[0] for c in orch.mock_calls
                 if c[0] in ('execute', 'execute_machine_type_change')]
        assert calls == ['execute', 'execute_machine_type_change']

    def test_with_other_repair_interactive_plan(self, capsys):
        rc, orch = self._run(_cli_args(), boot_errors=[GRUB_ERROR, OOM_ERROR],
                             fixable=['grub'], inputs=['y', 'y'])

        assert rc == 0
        assert 'change machine type e2-small -> e2-medium' in capsys.readouterr().out
        orch.execute.assert_called_once()
        orch.execute_machine_type_change.assert_called_once_with('e2-medium')

    def test_failed_other_repair_skips_type_change(self, capsys):
        rc, orch = self._run(_cli_args(quiet=True, machine_type='e2-medium'),
                             boot_errors=[GRUB_ERROR, OOM_ERROR], fixable=['grub'],
                             repair_result=dict(SUCCESS, status='rescue_failed',
                                                error='Rescue phase failed'))

        assert rc == 1
        assert 'not attempted' in capsys.readouterr().err
        orch.execute_machine_type_change.assert_not_called()

    def test_quiet_skip_with_other_repair_exits_non_zero(self):
        rc, orch = self._run(_cli_args(quiet=True),
                             boot_errors=[GRUB_ERROR, OOM_ERROR], fixable=['grub'])

        assert rc == 1
        orch.execute.assert_called_once()
        orch.execute_machine_type_change.assert_not_called()


class TestShowMachineTypeResults:

    def _show(self, **result):
        from gce_rescue_v2.cli.repair import _show_machine_type_results
        base = {'new_machine_type': 'e2-medium', 'fix_lines': [],
                'error': 'no capacity'}
        return _show_machine_type_results(dict(base, **result), 'vm-1',
                                          zone='zone-a', project='proj')

    def test_success(self, capsys):
        assert self._show(status='success', boot_verified=True,
                          fix_lines=['Machine type changed e2-small -> e2-medium']) == 0
        assert 'Machine type changed e2-small -> e2-medium' in capsys.readouterr().out

    def test_oom_still_present(self, capsys):
        assert self._show(status='success', boot_verified=False,
                          boot_errors_after=['oom: killed']) == 1
        assert 'Run repair again' in capsys.readouterr().out

    @pytest.mark.parametrize('status,machine_type,expected', [
        ('RUNNING', 'e2-small',
         'is running with its original machine type e2-small'),
        ('RUNNING', 'e2-medium',
         'is running with the new machine type e2-medium'),
        ('TERMINATED', 'e2-small', 'gcloud compute instances start vm-1'),
        ('STOPPING', 'e2-medium', 'is STOPPING with the new machine type'),
        ('STOPPING', 'e2-medium', 'gcloud compute instances describe vm-1'),
        (None, None, 'gcloud compute instances describe vm-1'),
    ])
    def test_failure_shows_the_real_state(self, capsys, status, machine_type,
                                          expected):
        assert self._show(status='failed', vm_status=status,
                          vm_machine_type=machine_type) == 1
        err = capsys.readouterr().err
        assert 'no capacity' in err
        assert expected in err
