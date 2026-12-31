"""The result document of --format=json and --format=yaml (#320).

The real commands run against the simulated Compute Engine. Each test parses
the whole standard output, so one stray line fails it.
"""

import json
import re

import pytest
import yaml

from .simulated_gce import PROJECT, VM, ZONE, SimulatedGCE
from .test_simulated_vm import (  # noqa: F401
    BOOT, BOOTED, FIX_FAILED, FSTAB_TIMEOUT, OUT_OF_MEMORY, RESCUE_CALLS,
    fix_script,
)

PARSERS = {'json': json.loads, 'yaml': yaml.safe_load}


@pytest.fixture(autouse=True)
def log_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def gce():
    simulated = SimulatedGCE()
    with simulated.active():
        yield simulated


@pytest.fixture(params=sorted(PARSERS))
def run(request, gce):
    """Run a command in one of the formats: (exit code, document)."""
    def run_command(command, *flags, **answers):
        code = gce.run(command, f'--format={request.param}', *flags, **answers)
        document = PARSERS[request.param](gce.stdout)
        assert document['operation'] == command
        return code, document
    return run_command


def common(document):
    """The fields that every document has except that of `diagnose`."""
    return {key: document[key] for key in
            ('instanceName', 'zone', 'project', 'status', 'success')}


def outcome(status, success):
    return {'instanceName': VM, 'zone': ZONE, 'project': PROJECT,
            'status': status, 'success': success}


def broken(gce, fault):
    gce.console_fault = fault
    gce.reboot()


# --- success ----------------------------------------------------------------

def test_rescue_and_restore(run, gce):
    code, document = run('rescue', '--quiet')
    assert (code, common(document)) == (0, outcome('RESCUE_MODE', True))
    assert document['mountStatus'] == 'mounted'
    assert 'error' not in document
    # The user still sees the progress and the next steps.
    assert 'Rescuing instance [vm-1]' in gce.output
    assert 'Next Steps:' in gce.output

    code, document = run('restore', '--quiet')
    assert (code, common(document)) == (0, outcome('RUNNING', True))


def test_rescue_with_prompt_and_debug_log(run, gce):
    code, document = run('rescue', '--verbosity=debug')
    assert (code, document['success']) == (0, True)
    assert 'Do you want to continue' not in gce.stdout
    assert 'DEBUG:' in gce.output


def test_diagnose(run, gce):
    broken(gce, FSTAB_TIMEOUT)
    code, document = run('diagnose')
    assert (code, document['success']) == (0, True)
    assert document['status'] == 'RUNNING'
    assert document['diagnosis_status'] == 'boot_errors_detected'
    assert document['boot_errors'][0]['category'] == 'fstab'


def test_repair(run, gce):
    broken(gce, FSTAB_TIMEOUT)
    code, document = run('repair', '--quiet')
    assert (code, common(document)) == (0, outcome('RUNNING', True))
    assert document['repairStatus'] == 'success'
    assert document['fixedCount'] == len(document['fixes']) == 1
    assert document['bootVerified'] is True
    assert document['snapshotName'] in gce.snapshots


# --- failure ----------------------------------------------------------------

def test_failed_step(run, gce):
    gce.fail('start')
    code, document = run('rescue', '--quiet')
    assert (code, common(document)) == (1, outcome('FAILED', False))
    assert document['failedStep'] == 'Start VM'
    assert 'ZONE_RESOURCE_POOL_EXHAUSTED' in document['error']


def test_failed_restore(run, gce):
    gce.run('rescue', '--quiet')
    gce.fail('stop')
    code, document = run('restore', '--quiet')
    assert (code, common(document)) == (1, outcome('FAILED', False))
    assert document['failedStep'] == 'Stop VM'


def test_failed_step_of_repair(run, gce):
    """The step inside the rescue phase is named, not only the phase."""
    broken(gce, FSTAB_TIMEOUT)
    gce.fail('start')
    code, document = run('repair', '--quiet')
    assert (code, common(document)) == (1, outcome('FAILED', False))
    assert document['repairStatus'] == 'rescue_failed'
    assert document['failedStep'] == 'Start VM'


@pytest.mark.parametrize('command', ['rescue', 'repair'])
def test_step_that_finishes_after_the_time_limit(run, gce, command):
    broken(gce, FSTAB_TIMEOUT)
    gce.delay('detach boot-disk', 400)
    code, document = run(command, '--quiet')
    assert code == 1
    assert document['error'] == 'Timeout waiting for disk detach operation'
    assert document['failedStep'] == 'Detach Boot Disk'


def test_failed_step_is_not_hidden_by_a_failed_snapshot(run, gce):
    """A rescue goes on without a snapshot: that is not why it fails."""
    gce.snapshot_status = 'FAILED'
    gce.fail('start')
    code, document = run('rescue', '--quiet')
    assert (code, document['failedStep']) == (1, 'Start VM')


def test_repair_that_does_not_help(run, gce):
    # The machine type changed but the model still reports the fault.
    broken(gce, OUT_OF_MEMORY)
    code, document = run('repair', '--quiet', '--machine-type=e2-medium')
    assert (code, common(document)) == (1, outcome('FAILED', False))
    assert document['newMachineType'] == 'e2-medium'
    assert document['bootVerified'] is False
    assert document['failedStep'] == 'Boot Verification'


def test_repair_skipped_in_quiet_mode(run, gce):
    broken(gce, OUT_OF_MEMORY)
    code, document = run('repair', '--quiet')
    assert (code, document['repairStatus']) == (1, 'no_fix')
    assert '--machine-type' in document['error']


def test_missing_permission(run, gce):
    gce.denied.add('compute.disks.use')
    code, document = run('rescue', '--quiet')
    assert (code, document['failedStep']) == (1, 'Pre-flight')
    assert 'compute.disks.use' in document['error']


def test_diagnose_without_console_output(run):
    code, document = run('diagnose')
    assert (code, common(document)) == (1, outcome('FAILED', False))
    assert document['error']


@pytest.mark.parametrize('command', ['diagnose', 'rescue', 'repair', 'restore'])
def test_vm_in_wrong_state(run, gce, command):
    if command != 'restore':
        gce.run('rescue', '--quiet')
    code, document = run(command, '--quiet')
    assert (code, common(document)) == (1, outcome('FAILED', False))
    assert 'rescue mode' in document['error']


def test_mount_not_confirmed(run, gce):
    gce.startup_output = ''
    code, document = run('rescue', '--quiet')
    assert (code, common(document)) == (0, outcome('RESCUE_MODE', True))
    assert document['mountStatus'] == 'unconfirmed'


def test_failed_mount(run, gce):
    gce.startup_output = 'ERROR: All mount attempts failed\n'
    code, document = run('rescue', '--quiet')
    # The VM is in rescue mode, so it still has to be restored.
    assert (code, common(document)) == (1, outcome('RESCUE_MODE', False))
    assert document['mountStatus'] == 'failed'
    assert 'All mount attempts failed' in document['error']
    assert document['failedStep'] == 'Verify Startup'


def test_failed_mount_of_repair(run, gce, fix_script):
    gce.startup_output = 'ERROR: All mount attempts failed\n'
    code, document = run('repair', '--quiet', fix_script())
    assert (code, common(document)) == (1, outcome('FAILED', False))
    assert 'All mount attempts failed' in document['error']
    assert document['failedStep'] == 'Verify Startup'


def test_failed_fix_script(run, gce, fix_script):
    gce.startup_output = FIX_FAILED
    code, document = run('rescue', '--quiet', fix_script())
    assert (code, common(document)) == (1, outcome('RESCUE_MODE', False))
    assert document['mountStatus'] == 'mounted'
    assert 'exit code 3' in document['error']
    assert document['failedStep'] == 'Custom Fix Script'


@pytest.mark.parametrize('command', ['rescue', 'repair'])
def test_fix_script_for_the_other_os(run, fix_script, command):
    code, document = run(command, '--quiet', fix_script('fix.ps1'))
    assert (code, document['failedStep']) == (1, 'Pre-flight')
    assert 'OS mismatch' in document['error']


def test_repair_of_an_unfinished_boot(run, gce):
    gce.serial = BOOT + BOOTED + BOOT
    code, document = run('repair', '--quiet')
    assert (code, common(document)) == (1, outcome('FAILED', False))
    assert 'neither finished nor showed an error' in document['error']
    assert document['failedStep'] == 'Diagnose VM'


@pytest.mark.parametrize('command', ['rescue', 'repair'])
def test_image_with_other_firmware(run, gce, command):
    gce.set_firmware(False)
    broken(gce, FSTAB_TIMEOUT)
    code, document = run(command, '--quiet')
    assert (code, common(document)) == (1, outcome('FAILED', False))
    assert 'does not match the firmware' in document['error']
    assert document['failedStep'] == 'Pre-flight'


def test_repair_after_an_interrupted_restore(run, gce):
    broken(gce, FSTAB_TIMEOUT)
    gce.interrupt(len(RESCUE_CALLS) + 2)
    assert gce.run('repair', '--quiet') == 130
    code, document = run('repair', '--quiet')
    assert (code, common(document)) == (1, outcome('FAILED', False))
    assert 'was interrupted' in document['error']
    assert document['failedStep'] == 'Pre-flight'


# --- other ways to end ------------------------------------------------------

def test_interrupted_then_rolled_back(run, gce):
    gce.interrupt('start')
    code, document = run('rescue', '--quiet')
    assert (code, common(document)) == (130, outcome('INTERRUPTED', False))

    code, document = run('rescue', choice='3')
    assert (code, common(document)) == (0, outcome('ABORTED', False))

    code, document = run('rescue', choice='2')
    assert (code, common(document)) == (0, outcome('ROLLED_BACK', False))
    assert 'error' not in document


def test_interrupted_repair(run, gce):
    broken(gce, FSTAB_TIMEOUT)
    gce.interrupt('stop')
    code, document = run('repair', '--quiet')
    assert (code, common(document)) == (130, outcome('INTERRUPTED', False))


def test_unexpected_error(run, gce, monkeypatch):
    def fail(args):
        raise RuntimeError('something broke')

    monkeypatch.setattr('gce_rescue_v2.cli.handle_rescue', fail)
    code, document = run('rescue', '--quiet')
    assert (code, document['status']) == (1, 'FAILED')
    assert 'something broke' in document['error']


@pytest.mark.parametrize('format_flags', [['--format=json'],
                                          ['--format', 'json']])
def test_wrong_arguments(capsys, monkeypatch, format_flags):
    from gce_rescue_v2.cli import main

    monkeypatch.setattr('sys.argv',
                        ['gce-rescue', 'rescue', VM, *format_flags])
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 2
    output = capsys.readouterr()
    document = json.loads(output.out)
    assert document['success'] is False
    assert '--zone' in document['error']
    assert '--zone' in output.err


# --- other formats ----------------------------------------------------------

def test_text_output_stays_on_stdout(gce):
    assert gce.run('rescue', '--quiet') == 0
    assert 'Rescue mode enabled for instance [vm-1].' in gce.stdout
    assert 'instanceName' not in gce.output


def test_table_follows_the_text_output(gce):
    assert gce.run('rescue', '--quiet', '--format=table') == 0
    assert 'Rescue mode enabled for instance [vm-1].' in gce.stdout
    rows = re.findall(r'^\| (\w+) +\| (\S+)', gce.stdout, re.MULTILINE)
    assert rows == [('instanceName', VM), ('zone', ZONE), ('project', PROJECT),
                    ('status', 'RESCUE_MODE'), ('operation', 'rescue'),
                    ('success', 'True')]
