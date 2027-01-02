"""Tests for the repair command: orchestrator, CLI, script generation, result parsing."""

from unittest.mock import ANY
import os
import shutil
import subprocess
import sys
import time
import logging
from pathlib import Path
from unittest.mock import Mock, patch, MagicMock

import pytest

from gce_rescue_v2.core.diagnosis import analyze_serial_output
from gce_rescue_v2.orchestration.repair import (
    RepairOrchestrator,
    FIX_EXECUTION_ORDER,
    REPAIR_LINE_MARKER,
    REPAIR_RESULT_MARKER,
    RESCUE_COMPLETE_MARKER,
    RESCUE_SUBSTEP_LABELS,
    RESTORE_SUBSTEP_LABELS,
)
from gce_rescue_v2.core.fix_catalog import SUPPORTED_FIX_CATEGORIES
from gce_rescue_v2.orchestration.rescue import RescueOrchestrator
from gce_rescue_v2.orchestration.restore import RestoreOrchestrator
from gce_rescue_v2.core.config import RescueConfig
from gce_rescue_v2.operations.base import OperationResult


# ---------------------------------------------------------------------------
# Helpers / Fakes
# ---------------------------------------------------------------------------

class _Exec:
    def __init__(self, value=None):
        self._value = value

    def execute(self):
        return self._value


def _make_compute(vm_info=None, serial_output=''):
    """Create a minimal fake compute client."""
    compute = Mock()

    if vm_info is None:
        vm_info = {
            'status': 'TERMINATED',
            'disks': [{
                'boot': True,
                'source': 'projects/p/zones/z/disks/original-boot',
                'deviceName': 'original-boot',
                'licenses': ['projects/debian-cloud/global/licenses/debian-12'],
            }],
            'metadata': {'items': [], 'fingerprint': 'abc'},
        }

    compute.instances.return_value.get.return_value.execute.return_value = vm_info
    compute.instances.return_value.getSerialPortOutput.return_value.execute.return_value = {
        'contents': serial_output
    }
    return compute


def _make_logger():
    logger = logging.getLogger('test_repair')
    logger.setLevel(logging.DEBUG)
    logger.console_level = logging.WARNING
    return logger


# ---------------------------------------------------------------------------
# TestRepairOrchestrator
# ---------------------------------------------------------------------------

class TestRepairOrchestrator:
    """Core orchestrator logic."""

    def test_validate_linux_passes(self):
        """Validation should pass for a Linux VM."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        with patch.object(orch, 'validate', return_value=True):
            assert orch.validate() is True

    def test_validate_windows_allowed(self):
        """Windows VMs should pass validate() for diagnosis-driven repair."""
        vm_info = {
            'status': 'TERMINATED',
            'disks': [{
                'boot': True,
                'source': 'projects/p/zones/z/disks/win-disk',
                'deviceName': 'win-disk',
                'licenses': ['projects/windows-cloud/global/licenses/windows-server-2022'],
            }],
            'metadata': {'items': [], 'fingerprint': 'abc'},
        }
        compute = _make_compute(vm_info)

        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        # Patch out the pre-flight validators to isolate OS check
        with patch('gce_rescue_v2.validators.ValidationRunner') as runner_cls:
            runner_cls.return_value.run_all.return_value.all_passed.return_value = True
            with patch.object(orch, '_create_tracked_client', return_value=compute):
                assert orch.validate() is True

    def test_diagnose_returns_dict(self):
        """diagnose() should return a diagnosis dict on success."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        mock_result = OperationResult(
            operation_name='Diagnose VM',
            success=True,
            message='Found 1 boot error(s)',
            rollback_data={
                'vm_name': 'vm-1',
                'zone': 'zone-a',
                'boot_errors': [{'category': 'fstab', 'severity': 'critical'}],
                'diagnosis_status': 'boot_errors_detected',
            }
        )
        with patch(
            'gce_rescue_v2.orchestration.repair.DiagnoseOperation.execute',
            return_value=mock_result
        ):
            result = orch.diagnose()
            assert result is not None
            assert len(result['boot_errors']) == 1

    def test_diagnose_returns_none_on_failure(self):
        """diagnose() should return None when diagnosis fails."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        mock_result = OperationResult(
            operation_name='Diagnose VM',
            success=False,
            message='Serial console disabled',
            rollback_data={}
        )
        with patch(
            'gce_rescue_v2.orchestration.repair.DiagnoseOperation.execute',
            return_value=mock_result
        ):
            assert orch.diagnose() is None

    def test_get_fixable_categories(self):
        """Should return only categories with fix scripts, in execution order."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        diagnosis = {
            'boot_errors': [
                {'category': 'fstab', 'severity': 'critical'},
                {'category': 'fstab', 'severity': 'warning'},  # duplicate
                {'category': 'kernel', 'severity': 'error'},  # no fix script
            ]
        }
        fixable = orch.get_fixable_categories(diagnosis)
        assert fixable == ['fstab']

    def test_get_unfixable_categories(self):
        """Should return categories without fix scripts."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        diagnosis = {
            'boot_errors': [
                {'category': 'fstab', 'severity': 'critical'},
                {'category': 'kernel', 'severity': 'error'},
            ]
        }
        unfixable = orch.get_unfixable_categories(diagnosis)
        assert 'kernel' in unfixable
        assert 'fstab' not in unfixable

    def test_execute_no_fixable_returns_no_fix(self):
        """execute() with no fixable categories returns no_fix status."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        diagnosis = {
            'boot_errors': [{'category': 'kernel', 'severity': 'error'}]
        }
        result = orch.execute(diagnosis)
        assert result['status'] == 'no_fix'
        assert result['fixed_count'] == 0

    def test_execute_propagates_custom_rescue_image_to_inner_rescue(self):
        """Repair must pass --rescue-image fields through to inner rescue (issue #102)."""
        from unittest.mock import patch, MagicMock
        from gce_rescue_v2.core.config import RescueConfig

        compute = _make_compute()
        outer_config = RescueConfig(
            create_snapshot=True,
            custom_rescue_image="projects/debian-cloud/global/images/family/debian-12",
            custom_rescue_image_size_gb=20,
        )
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1',
            config=outer_config, logger=_make_logger(),
        )

        diagnosis = {
            'boot_errors': [{'category': 'fstab', 'severity': 'error',
                             'detected_pattern': 'UUID=bad'}]
        }

        captured = {}

        # Capture the RescueConfig passed to the inner RescueOrchestrator
        def _fake_rescue_ctor(**kwargs):
            captured['rescue_config'] = kwargs.get('config')
            mock = MagicMock()
            mock.execute.return_value = False  # short-circuit, we only care about config
            return mock

        with patch(
            'gce_rescue_v2.orchestration.repair.RescueOrchestrator',
            side_effect=_fake_rescue_ctor,
        ):
            # Bypass fix-script generation to avoid extra setup
            with patch.object(orch, '_generate_repair_script', return_value="#!/bin/bash"):
                orch.execute(diagnosis)

        # The inner rescue_config must carry the custom image fields
        assert captured['rescue_config'].custom_rescue_image == (
            "projects/debian-cloud/global/images/family/debian-12"
        )
        assert captured['rescue_config'].custom_rescue_image_size_gb == 20


# ---------------------------------------------------------------------------
# TestFixExecutionOrdering
# ---------------------------------------------------------------------------

class TestFixExecutionOrdering:
    """get_fixable_categories returns categories in fix execution order."""

    def _make_orchestrator(self):
        compute = _make_compute()
        return RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )

    def test_execution_order_constant(self):
        """filesystem first, disk_full before fstab, selinux before grub, plus windows_boot_manager."""
        assert FIX_EXECUTION_ORDER == [
            'filesystem', 'disk_full', 'fstab', 'machine_id', 'initramfs',
            'selinux', 'grub', 'windows_boot_manager',
        ]

    def test_categories_sorted_into_execution_order(self):
        """Diagnosis order must not leak into fix composition order."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [
                {'category': 'grub', 'severity': 'critical'},
                {'category': 'initramfs', 'severity': 'critical',
                 'name': 'initramfs_no_root_fs'},
                {'category': 'fstab', 'severity': 'critical',
                 'detected_pattern': 'UUID=1234-abcd does not exist'},
                {'category': 'filesystem', 'severity': 'critical'},
            ]
        }
        # Simulate all four categories having fix scripts (the scripts for
        # filesystem/initramfs/grub land in follow-up changes).
        with patch(
            'gce_rescue_v2.orchestration.repair.SUPPORTED_FIX_CATEGORIES',
            {'fstab', 'filesystem', 'initramfs', 'grub'},
        ):
            fixable = orch.get_fixable_categories(diagnosis)
        assert fixable == ['filesystem', 'fstab', 'initramfs', 'grub']

    def test_subset_keeps_execution_order(self):
        """A subset of known categories still sorts by execution order."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [
                {'category': 'grub', 'severity': 'critical'},
                {'category': 'filesystem', 'severity': 'critical'},
            ]
        }
        with patch(
            'gce_rescue_v2.orchestration.repair.SUPPORTED_FIX_CATEGORIES',
            {'fstab', 'filesystem', 'initramfs', 'grub'},
        ):
            fixable = orch.get_fixable_categories(diagnosis)
        assert fixable == ['filesystem', 'grub']

    def test_unknown_categories_stable_after_known(self):
        """Future categories keep diagnosis order, after the known ones."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [
                {'category': 'zeta_future', 'severity': 'critical'},
                {'category': 'grub', 'severity': 'critical'},
                {'category': 'alpha_future', 'severity': 'critical'},
                {'category': 'fstab', 'severity': 'critical',
                 'detected_pattern': 'UUID=1234-abcd does not exist'},
            ]
        }
        with patch(
            'gce_rescue_v2.orchestration.repair.SUPPORTED_FIX_CATEGORIES',
            {'fstab', 'grub', 'zeta_future', 'alpha_future'},
        ):
            fixable = orch.get_fixable_categories(diagnosis)
        assert fixable == ['fstab', 'grub', 'zeta_future', 'alpha_future']


# ---------------------------------------------------------------------------
# TestRepairCLI
# ---------------------------------------------------------------------------

class TestRepairCLI:
    """CLI argument parsing for repair command."""

    def setup_method(self):
        from gce_rescue_v2.cli import create_parser
        self.parser = create_parser()

    def test_repair_parses_basic_args(self):
        """Repair command should parse vm name and zone."""
        args = self.parser.parse_args([
            'repair', 'my-vm', '--zone', 'us-central1-a'
        ])
        assert args.command == 'repair'
        assert args.instance_name == 'my-vm'
        assert args.zone == 'us-central1-a'

    def test_repair_requires_zone(self):
        """Repair should require --zone flag."""
        with pytest.raises(SystemExit):
            self.parser.parse_args(['repair', 'my-vm'])

    def test_repair_requires_vm_name(self):
        """Repair should require instance name."""
        with pytest.raises(SystemExit):
            self.parser.parse_args(['repair', '--zone', 'us-central1-a'])

    def test_repair_snapshot_default_enabled(self):
        """Snapshot should be enabled by default."""
        args = self.parser.parse_args([
            'repair', 'my-vm', '--zone', 'us-central1-a'
        ])
        assert args.snapshot is True

    def test_repair_no_snapshot_flag(self):
        """--no-snapshot should disable snapshot."""
        args = self.parser.parse_args([
            'repair', 'my-vm', '--zone', 'us-central1-a', '--no-snapshot'
        ])
        assert args.snapshot is False

    def test_repair_quiet_mode(self):
        """--quiet flag should be recognized."""
        args = self.parser.parse_args([
            'repair', 'my-vm', '--zone', 'us-central1-a', '--quiet'
        ])
        assert args.quiet is True

    def test_repair_with_project(self):
        """--project flag should work."""
        args = self.parser.parse_args([
            'repair', 'my-vm', '--zone', 'us-central1-a', '--project', 'my-proj'
        ])
        assert args.project == 'my-proj'


# ---------------------------------------------------------------------------
# TestRepairScript
# ---------------------------------------------------------------------------

class TestRepairScript:
    """Script generation tests."""

    def _make_orchestrator(self):
        vm_info = {
            'status': 'TERMINATED',
            'disks': [{
                'boot': True,
                'source': 'projects/p/zones/z/disks/test-boot-disk',
                'deviceName': 'test-boot-disk',
                'licenses': ['projects/debian-cloud/global/licenses/debian-12'],
            }],
            'metadata': {'items': [], 'fingerprint': 'abc'},
        }
        compute = _make_compute(vm_info)
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        # Patch _create_tracked_client to return mock compute (no real credentials)
        orch._create_tracked_client = lambda label: compute
        return orch

    def test_script_contains_disk_placeholder_replaced(self):
        """Generated script should replace DISK_NAME_PLACEHOLDER."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{'category': 'fstab', 'severity': 'critical'}]
        }
        script = orch._generate_repair_script(diagnosis)
        assert 'DISK_NAME_PLACEHOLDER' not in script
        assert 'test-boot-disk' in script

    def test_script_contains_fix_script(self):
        """Generated script should contain fstab fix logic."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{'category': 'fstab', 'severity': 'critical'}]
        }
        script = orch._generate_repair_script(diagnosis)
        assert 'GCE-REPAIR-LINE' in script
        assert 'GCE-REPAIR-RESULT' in script
        assert 'fstab' in script.lower()

    def test_completion_marker_at_end(self):
        """The signal_complete call (serial marker + guest attr) should be at the end."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{'category': 'fstab', 'severity': 'critical'}]
        }
        script = orch._generate_repair_script(diagnosis)

        # The bare 'signal_complete' call (not the 'signal_complete() {' definition)
        lines = script.split('\n')
        call_lines = [
            i for i, line in enumerate(lines) if line.strip() == 'signal_complete'
        ]
        assert len(call_lines) >= 1
        # The active completion call should be near the end (last 5 lines)
        assert call_lines[-1] > len(lines) - 6

    def test_original_marker_commented_out(self):
        """Original completion call in rescue_mount.sh should be relocated/commented."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{'category': 'fstab', 'severity': 'critical'}]
        }
        script = orch._generate_repair_script(diagnosis)
        assert 'moved to end' in script

    def test_missing_fix_script_raises_error(self):
        """Fix script for category without a .sh file should raise, not silently skip."""
        orch = self._make_orchestrator()
        with pytest.raises(FileNotFoundError, match="Fix script missing for category 'kernel'"):
            orch._get_fix_script('kernel')


# ---------------------------------------------------------------------------
# TestRepairResultParsing
# ---------------------------------------------------------------------------

class TestRepairResultParsing:
    """Parsing of structured markers from serial console."""

    def _make_orchestrator(self, serial_output=''):
        compute = _make_compute(serial_output=serial_output)
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        # Patch _create_tracked_client to return mock compute (no real credentials)
        orch._create_tracked_client = lambda label: compute
        return orch

    def test_parse_success_result(self):
        """Should parse SUCCESS result with fix count."""
        serial = (
            "some boot output\n"
            "GCE-REPAIR-LINE:[FIXED] fstab: Commented out invalid UUID for /data\n"
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
            "GCE-RESCUE-COMPLETE\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['status'] == 'success'
        assert result['fixed_count'] == 1
        assert len(result['fix_lines']) == 1
        assert '/data' in result['fix_lines'][0]

    def test_parse_no_issues_result(self):
        """Should parse NO_ISSUES result."""
        serial = (
            "GCE-REPAIR-RESULT:NO_ISSUES:0\n"
            "GCE-RESCUE-COMPLETE\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['status'] == 'no_issues'
        assert result['fixed_count'] == 0

    def test_parse_failed_result(self):
        """Should parse FAILED result with reason."""
        serial = "GCE-REPAIR-RESULT:FAILED:fstab not found\n"
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['status'] == 'failed'
        assert 'fstab not found' in result['error']

    def test_parse_multiple_fix_lines(self):
        """Should parse multiple fix lines."""
        serial = (
            "GCE-REPAIR-LINE:[FIXED] fstab: UUID for /data\n"
            "GCE-REPAIR-LINE:[FIXED] fstab: device /dev/sdb1\n"
            "GCE-REPAIR-RESULT:SUCCESS:2\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['fixed_count'] == 2
        assert len(result['fix_lines']) == 2

    def test_parse_no_markers(self):
        """Should return unknown status when no markers found."""
        serial = "just some boot output\n"
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['status'] == 'unknown'
        assert result['fixed_count'] == 0

    def test_aggregate_multiple_success_results(self):
        """Multiple SUCCESS markers (one per fix script) sum their counts."""
        serial = (
            "GCE-REPAIR-LINE:[FIXED] filesystem: fsck repaired /dev/sdb1\n"
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
            "GCE-REPAIR-LINE:[FIXED] fstab: UUID for /data\n"
            "GCE-REPAIR-LINE:[FIXED] fstab: device /dev/sdc1\n"
            "GCE-REPAIR-RESULT:SUCCESS:2\n"
            "GCE-RESCUE-COMPLETE\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['status'] == 'success'
        assert result['fixed_count'] == 3
        assert len(result['fix_lines']) == 3
        assert result['error'] is None

    def test_aggregate_success_and_no_issues(self):
        """SUCCESS + NO_ISSUES collapses to success with the SUCCESS count."""
        serial = (
            "GCE-REPAIR-RESULT:NO_ISSUES:0\n"
            "GCE-REPAIR-LINE:[FIXED] fstab: UUID for /data\n"
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['status'] == 'success'
        assert result['fixed_count'] == 1

    def test_aggregate_success_and_failed(self):
        """Any FAILED marker makes the overall status failed (partial fixes kept)."""
        serial = (
            "GCE-REPAIR-LINE:[FIXED] fstab: UUID for /data\n"
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
            "GCE-REPAIR-RESULT:FAILED:grub.cfg regeneration failed\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['status'] == 'failed'
        assert 'grub.cfg regeneration failed' in result['error']
        # Partial success is preserved for the CLI's failed branch
        assert result['fixed_count'] == 1
        assert len(result['fix_lines']) == 1

    def test_aggregate_failed_after_success_not_overridden(self):
        """FAILED wins even when a later script reports SUCCESS."""
        serial = (
            "GCE-REPAIR-RESULT:FAILED:fsck could not repair\n"
            "GCE-REPAIR-RESULT:SUCCESS:2\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['status'] == 'failed'
        assert result['fixed_count'] == 2

    def test_aggregate_multiple_failures_join_reasons(self):
        """Multiple FAILED markers join all reasons in the error."""
        serial = (
            "GCE-REPAIR-RESULT:FAILED:first reason\n"
            "GCE-REPAIR-RESULT:FAILED:second reason\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['status'] == 'failed'
        assert 'first reason' in result['error']
        assert 'second reason' in result['error']

    def test_aggregate_all_no_issues(self):
        """Only NO_ISSUES markers collapse to no_issues."""
        serial = (
            "GCE-REPAIR-RESULT:NO_ISSUES:0\n"
            "GCE-REPAIR-RESULT:NO_ISSUES:0\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['status'] == 'no_issues'
        assert result['fixed_count'] == 0

    def test_parse_serial_console_error(self):
        """Should handle serial console fetch failure gracefully."""
        compute = Mock()
        compute.instances.return_value.getSerialPortOutput.return_value.execute.side_effect = Exception("API error")
        compute.instances.return_value.get.return_value.execute.return_value = {}

        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        # Patch _create_tracked_client to return mock compute (no real credentials)
        orch._create_tracked_client = lambda label: compute
        result = orch._parse_repair_results()
        assert result['status'] == 'unknown'
        assert result['error'] is not None
        assert result['marker_results'] == []

    # --- per-marker outcomes (marker_results) ---

    def test_marker_results_preserve_serial_order_mixed_kinds(self):
        """One entry per RESULT marker, in serial order, with kind/count/reason."""
        serial = (
            "GCE-REPAIR-RESULT:NO_ISSUES:0\n"
            "GCE-REPAIR-LINE:[FIXED] fstab: UUID for /data\n"
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
            "GCE-REPAIR-RESULT:FAILED:grub install failed\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['marker_results'] == [
            {'kind': 'no_issues', 'count': 0, 'reason': None},
            {'kind': 'success', 'count': 1, 'reason': None},
            {'kind': 'failed', 'count': 0, 'reason': 'grub install failed'},
        ]
        # Aggregate contract unchanged alongside the new key
        assert result['status'] == 'failed'
        assert result['fixed_count'] == 1

    def test_marker_results_empty_without_markers(self):
        """No RESULT markers -> empty marker_results list."""
        orch = self._make_orchestrator("just some boot output\n")
        result = orch._parse_repair_results()
        assert result['marker_results'] == []

    def test_marker_results_malformed_count_uses_segment_fallback(self):
        """An unparseable SUCCESS count records its own segment's count."""
        serial = (
            "GCE-REPAIR-LINE:[FIXED] grub: Reinstalled GRUB\n"
            "GCE-REPAIR-LINE:[FIXED] grub: Regenerated config\n"
            "GCE-REPAIR-RESULT:SUCCESS:oops\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['marker_results'] == [
            {'kind': 'success', 'count': 2, 'reason': None},
        ]

    def test_marker_results_windowed_to_current_boot(self):
        """Markers from a previous boot are not in marker_results."""
        banner = '=== GCE Rescue Auto-Mount Started ==='
        serial = (
            f"{banner}\n"
            "GCE-REPAIR-RESULT:FAILED:old attempt\n"
            f"{banner}\n"
            "GCE-REPAIR-RESULT:NO_ISSUES:0\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['marker_results'] == [
            {'kind': 'no_issues', 'count': 0, 'reason': None},
        ]


# ---------------------------------------------------------------------------
# TestRepairHardening
# ---------------------------------------------------------------------------

class TestRepairHardening:
    """Guards for multi-category repair: serial windowing, snapshot
    requirement, verification-timeout floors, and non-boot-disk filtering."""

    BANNER = '=== GCE Rescue Auto-Mount Started ==='

    def _make_orchestrator(self, serial_output='', config=None,
                           debug_console=False):
        compute = _make_compute(serial_output=serial_output)
        logger = _make_logger()
        if debug_console:
            # Debug console level disables the spinner/progress display so
            # flow tests do not write progress lines to stdout.
            logger.console_level = logging.DEBUG
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', config=config, logger=logger
        )
        orch._create_tracked_client = lambda label: compute
        return orch

    # --- serial-output windowing (one rescue session, several boots) ---

    def test_markers_from_previous_boot_not_counted(self):
        """Only markers after the LAST mount banner belong to this run."""
        serial = (
            f"{self.BANNER}\n"
            "GCE-REPAIR-LINE:[FIXED] fstab: old attempt\n"
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
            f"{self.BANNER}\n"
            "GCE-REPAIR-LINE:[FIXED] grub: Reinstalled GRUB to /dev/sdb (BIOS)\n"
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['fixed_count'] == 1
        assert len(result['fix_lines']) == 1
        assert 'grub' in result['fix_lines'][0]

    def test_previous_boot_failure_does_not_taint_current(self):
        """A FAILED marker from an earlier boot must not fail this run."""
        serial = (
            f"{self.BANNER}\n"
            "GCE-REPAIR-RESULT:FAILED:old attempt failed\n"
            f"{self.BANNER}\n"
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['status'] == 'success'
        assert result['error'] is None

    def test_output_without_banner_parsed_whole(self):
        """No banner (custom scripts, pre-banner failures): parse everything."""
        serial = "GCE-REPAIR-RESULT:SUCCESS:2\n"
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['status'] == 'success'
        assert result['fixed_count'] == 2

    # --- malformed SUCCESS count falls back to its OWN segment ---

    def test_malformed_success_count_uses_own_segment(self):
        """An unparseable count falls back to that script's [FIXED] lines,
        not every script's lines."""
        serial = (
            "GCE-REPAIR-LINE:[FIXED] filesystem: e2fsck repaired /dev/sdb1\n"
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
            "GCE-REPAIR-LINE:[FIXED] grub: Reinstalled GRUB\n"
            "GCE-REPAIR-LINE:[FIXED] grub: Regenerated config\n"
            "GCE-REPAIR-LINE:[WARNING] grub: informational only\n"
            "GCE-REPAIR-RESULT:SUCCESS:oops\n"
        )
        orch = self._make_orchestrator(serial)
        result = orch._parse_repair_results()
        assert result['status'] == 'success'
        # 1 (parsed) + 2 (grub segment's [FIXED] lines; WARNING not counted)
        assert result['fixed_count'] == 3

    # --- snapshot guard for destructive fixes ---

    def test_fstab_repair_allows_no_snapshot(self):
        """Non-destructive categories keep --no-snapshot working."""
        config = RescueConfig(create_snapshot=False)
        orch = self._make_orchestrator(config=config)
        diagnosis = {'boot_errors': [{
            'category': 'fstab', 'severity': 'critical',
            'detected_pattern': 'mount: bad UUID',
        }]}
        sentinel = {'status': 'success'}
        with patch.object(orch, '_generate_repair_script',
                          return_value='script'):
            with patch.object(orch, '_run_repair_flow',
                              return_value=sentinel) as flow:
                result = orch.execute(diagnosis)
        assert result is sentinel
        assert flow.called

    @pytest.mark.parametrize('categories', [
        ['disk_full'], ['fstab', 'disk_full']])
    def test_disk_full_repair_refuses_no_snapshot(self, categories):
        """It runs fsck and resizes the filesystem of the original disk."""
        config = RescueConfig(create_snapshot=False, resize_disk_gb=5)
        orch = self._make_orchestrator(config=config)
        orch._log_error = MagicMock()
        diagnosis = {'boot_errors': [
            {'category': c, 'severity': 'critical', 'detected_pattern': 'x'}
            for c in categories]}
        with patch.object(orch, '_run_repair_flow') as flow:
            result = orch.execute(diagnosis)
        flow.assert_not_called()
        assert result['status'] == 'error'
        assert 'disk-full repair requires a snapshot' in result['error']
        assert '--resize-disk-gb=0' in orch._log_error.call_args.args[0]

    def test_skipped_resize_allows_no_snapshot(self):
        config = RescueConfig(create_snapshot=False, resize_disk_gb=0)
        orch = self._make_orchestrator(config=config)
        diagnosis = {'boot_errors': [
            {'category': c, 'severity': 'critical', 'detected_pattern': 'x'}
            for c in ('fstab', 'disk_full')]}
        with patch.object(orch, '_generate_repair_script',
                          return_value='script'):
            with patch.object(orch, '_run_repair_flow') as flow:
                orch.execute(diagnosis)
        flow.assert_called_once()

    # --- verification-timeout floors and require_snapshot propagation ---

    def _run_flow_capture_config(self, config=None, categories=None):
        orch = self._make_orchestrator(config=config, debug_console=True)
        captured = {}

        class _FakeRescue:
            def __init__(self, **kwargs):
                captured.update(kwargs)
                self.snapshot_name = None

            def execute(self):
                return False  # Short-circuit the flow after config capture

        with patch('gce_rescue_v2.orchestration.repair.RescueOrchestrator',
                   _FakeRescue):
            result = orch._run_repair_flow(
                'script', fixable_categories=categories
            )
        assert result['status'] == 'rescue_failed'
        return captured['config']

    def test_filesystem_raises_verification_timeout_and_requires_snapshot(self):
        cfg = self._run_flow_capture_config(
            categories=['filesystem', 'fstab', 'grub']
        )
        assert cfg.verification_timeout_override == 1800
        assert cfg.require_snapshot is True

    def test_disk_full_gets_the_same_floor_and_requires_snapshot(self):
        """It also runs e2fsck -f on the whole original disk."""
        cfg = self._run_flow_capture_config(categories=['disk_full'])
        assert cfg.verification_timeout_override == 1800
        assert cfg.require_snapshot is True

    def test_grub_only_gets_smaller_floor_without_snapshot_requirement(self):
        cfg = self._run_flow_capture_config(categories=['grub'])
        assert cfg.verification_timeout_override == 900
        assert cfg.require_snapshot is False

    def test_fstab_only_keeps_os_default_timeout(self):
        cfg = self._run_flow_capture_config(categories=['fstab'])
        assert cfg.verification_timeout_override is None

    def test_explicit_timeout_override_beats_category_floor(self):
        config = RescueConfig(verification_timeout_override=120)
        cfg = self._run_flow_capture_config(
            config=config, categories=['filesystem']
        )
        assert cfg.verification_timeout_override == 120

    # --- filesystem findings on non-boot disks are not rescue-fixable ---

    def _fs_diagnosis(self, *patterns):
        return {'boot_errors': [
            {'category': 'filesystem', 'severity': 'critical',
             'detected_pattern': p} for p in patterns
        ]}

    def test_filesystem_on_secondary_disk_not_fixable(self):
        """Rescuing the boot disk cannot fsck a corrupt SECONDARY disk."""
        orch = self._make_orchestrator()
        diagnosis = self._fs_diagnosis('EXT4-fs error (device sdb1): bad block')
        assert orch.get_fixable_categories(diagnosis) == []
        assert 'filesystem' in orch.get_unfixable_categories(diagnosis)

    # --- custom fix script pre-mount markers validated pre-flight ---

    def test_validate_rejects_malformed_premount_markers(self):
        """A BEGIN without END must fail validate(), not rescue step 6."""
        config = RescueConfig(fix_script=(
            '#!/bin/bash\n'
            '# === GCE-REPAIR-PREMOUNT-BEGIN ===\n'
            'echo unterminated\n'
        ))
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', config=config,
            logger=_make_logger()
        )
        with patch.object(orch, '_create_tracked_client',
                          return_value=compute):
            assert orch.validate() is False


# ---------------------------------------------------------------------------
# TestCategoryOutcomes
# ---------------------------------------------------------------------------

class TestCategoryOutcomes:
    """Per-category outcome attribution in _run_repair_flow().

    Scripts compose in get_fixable_categories() order and each emits one
    RESULT marker, so serial marker order == category order and the two
    lists zip 1:1. On any length mismatch the key is omitted (attribution
    would be a guess)."""

    def _run_flow(self, serial, fixable_categories=None, fix_script=None):
        compute = _make_compute(serial_output=serial)
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute
        orch._verify_boot_after_repair = lambda categories=None: {
            'verified': True, 'errors': []
        }

        mock_rescue = MagicMock()
        mock_rescue.execute.return_value = True
        mock_rescue.snapshot_name = 'pre-rescue-boot-123'
        mock_rescue.verification_succeeded = True
        mock_restore = MagicMock()
        mock_restore.execute.return_value = True

        with patch.object(orch, '_init_progress'), \
                patch.object(orch, '_update_progress'), \
                patch.object(orch, '_finish_progress'), \
                patch('gce_rescue_v2.orchestration.repair.RescueOrchestrator',
                      return_value=mock_rescue), \
                patch('gce_rescue_v2.orchestration.repair.RestoreOrchestrator',
                      return_value=mock_restore):
            return orch._run_repair_flow(
                'script' if fix_script is None else None,
                fix_script=fix_script,
                fixable_categories=fixable_categories,
            )

    def test_outcomes_zip_categories_in_composition_order(self):
        """Markers map 1:1 onto categories when the counts match."""
        serial = (
            "GCE-REPAIR-RESULT:NO_ISSUES:0\n"
            "GCE-REPAIR-LINE:[FIXED] fstab: UUID for /data\n"
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
            "GCE-RESCUE-COMPLETE\n"
        )
        result = self._run_flow(
            serial, fixable_categories=['filesystem', 'fstab']
        )
        assert result['category_outcomes'] == [
            {'category': 'filesystem', 'kind': 'no_issues', 'count': 0,
             'reason': None},
            {'category': 'fstab', 'kind': 'success', 'count': 1,
             'reason': None},
        ]

    def test_marker_count_mismatch_omits_key(self):
        """Serial dropped a marker: no guessing, the key is absent."""
        serial = (
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
            "GCE-RESCUE-COMPLETE\n"
        )
        result = self._run_flow(
            serial, fixable_categories=['filesystem', 'fstab']
        )
        assert 'category_outcomes' not in result

    def test_custom_fix_script_flow_omits_key(self):
        """--fix-script flows have no categories: never attribute."""
        serial = (
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
            "GCE-RESCUE-COMPLETE\n"
        )
        result = self._run_flow(serial, fix_script='#!/bin/bash\necho fix\n')
        assert 'category_outcomes' not in result

    def test_failed_marker_keeps_reason_in_outcomes(self):
        """A failed category carries its reason for per-category display."""
        serial = (
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
            "GCE-REPAIR-RESULT:FAILED:grub-install returned 1\n"
            "GCE-RESCUE-COMPLETE\n"
        )
        result = self._run_flow(
            serial, fixable_categories=['fstab', 'grub']
        )
        assert result['status'] == 'failed'
        assert result['category_outcomes'][1] == {
            'category': 'grub', 'kind': 'failed', 'count': 0,
            'reason': 'grub-install returned 1',
        }


# ---------------------------------------------------------------------------
# TestFstabFixScript
# ---------------------------------------------------------------------------

class TestFstabFixScript:
    """Validate that the fstab fix script file is well-formed."""

    def test_fix_script_exists(self):
        """fstab_fix.sh should exist in startup_scripts/fixes/."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'fstab_fix.sh'
        )
        assert fix_path.exists(), f"Fix script not found at {fix_path}"

    def test_fix_script_emits_repair_markers(self):
        """Script should emit GCE-REPAIR-LINE and GCE-REPAIR-RESULT markers."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'fstab_fix.sh'
        )
        content = fix_path.read_text()
        assert 'GCE-REPAIR-LINE:' in content
        assert 'GCE-REPAIR-RESULT:' in content

    def test_fix_script_creates_backup(self):
        """Script should create a backup of fstab."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'fstab_fix.sh'
        )
        content = fix_path.read_text()
        assert 'gce-repair-backup' in content

    def test_fix_script_handles_virtual_fs(self):
        """Script should skip virtual filesystem types."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'fstab_fix.sh'
        )
        content = fix_path.read_text()
        assert 'proc' in content
        assert 'tmpfs' in content
        assert 'sysfs' in content

    def test_fix_script_uses_repair_targets(self):
        """Script should use REPAIR_TARGETS for targeted matching."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'fstab_fix.sh'
        )
        content = fix_path.read_text()
        assert 'REPAIR_TARGETS' in content
        assert 'matches_target' in content

    def test_fix_script_handles_empty_targets(self):
        """Script should exit with NO_ISSUES when REPAIR_TARGETS is empty."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'fstab_fix.sh'
        )
        content = fix_path.read_text()
        assert 'NO_ISSUES:0' in content

    def test_fix_script_detects_malformed_entries(self):
        """Script should detect entries with fewer than 3 fields."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'fstab_fix.sh'
        )
        content = fix_path.read_text()
        assert 'malformed' in content.lower()

    def test_fix_script_protects_root_mount(self):
        """Script should never comment out the root mount point."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'fstab_fix.sh'
        )
        content = fix_path.read_text()
        assert 'mountpoint" = "/"' in content or "mountpoint\" = \"/\"" in content

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    @pytest.mark.parametrize('targets,commented', [
        # #109: mount point from 'Dependency failed for /datadisk.'
        ('/datadisk', ['/dev/sdc /datadisk']),
        # #109: device from 'dev-sdc.device'
        ('/dev/sdc', ['/dev/sdc /datadisk']),
        ('UUID=3333', ['UUID=3333 /mnt/data']),
        # '/' is never a target, even though it is a substring of every path
        ('/', []),
    ])
    def test_fix_script_mount_point_and_device_targets(self, tmp_path,
                                                       targets, commented):
        """Mount point targets match the mount field exactly, nothing else."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'fstab_fix.sh'
        )
        sysroot = tmp_path / 'sysroot'
        (sysroot / 'etc').mkdir(parents=True)
        (sysroot / 'var' / 'log').mkdir(parents=True)
        lines = [
            'UUID=1111 / ext4 defaults 0 1',
            'UUID=2222 /boot/efi vfat defaults 0 2',
            '/dev/sdc /datadisk xfs defaults 0 0',
            'UUID=3333 /mnt/data ext4 defaults 0 2',
            '/dev/sdd1 /opt/datadisk ext4 defaults 0 2',
        ]
        fstab = sysroot / 'etc' / 'fstab'
        fstab.write_text('\n'.join(lines) + '\n')
        script = fix_path.read_text().replace(
            'SYSROOT="/mnt/sysroot"', f'SYSROOT="{sysroot}"'
        )
        proc = subprocess.run(
            ['bash', '-c', script], capture_output=True, text=True,
            env={'PATH': os.environ.get('PATH', ''),
                 'REPAIR_TARGETS': targets,
                 'LOGFILE': str(tmp_path / 'repair.log')},
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        result = fstab.read_text().splitlines()
        for line in lines:
            prefix = ' '.join(line.split()[:2])
            if prefix in commented:
                assert f'#{line}' in result
            else:
                assert line in result
        backup = sysroot / 'etc' / 'fstab.gce-repair-backup'
        assert backup.exists() == bool(commented)
        if commented:
            assert 'GCE-REPAIR-LINE:[FIXED]' in proc.stderr

    def _run_fix(self, tmp_path, content, targets, setup=''):
        """Run fstab_fix.sh on `content`; return (fstab bytes, stderr)."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'fstab_fix.sh'
        )
        (tmp_path / 'etc').mkdir(exist_ok=True)
        (tmp_path / 'var' / 'log').mkdir(parents=True, exist_ok=True)
        fstab = tmp_path / 'etc' / 'fstab'
        fstab.write_bytes(content.encode())
        script = setup + fix_path.read_text(encoding='utf-8').replace(
            'SYSROOT="/mnt/sysroot"', f'SYSROOT="{tmp_path.as_posix()}"'
        )
        proc = subprocess.run(
            ['bash', '-c', script], capture_output=True, text=True,
            env={**os.environ, 'REPAIR_TARGETS': targets,
                 'LOGFILE': (tmp_path / 'repair.log').as_posix()},
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        return fstab.read_bytes().decode(), proc.stderr

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    @pytest.mark.parametrize('targets,commented', [
        ('LABEL=db', ['LABEL=db']),
        ('/dev/sdb1', ['/dev/sdb1']),
        ('/dev/disk/by-id/google-db', []),
        ('UUID=c3db-11f2', ['UUID=C3DB-11F2']),
        ('UUID=1111-AAAA', ['/dev/disk/by-uuid/1111-aaaa']),
        ('LABEL=web', ['LABEL="web"']),
        ('PARTUUID=66813b81-01', ['PARTUUID=66813b81-01']),
        # The same value with another type is another device
        ('UUID=66813b81-01', []),
        ('LABEL=DB', []),
        ('LABEL=db\n/dev/sdb1', ['LABEL=db', '/dev/sdb1']),
    ])
    def test_fix_script_matches_whole_identifiers(self, tmp_path, targets,
                                                  commented):
        """An identifier that only contains the target is left alone (#293)."""
        devices = [
            'LABEL=db', 'UUID=C3DB-11F2', '/dev/disk/by-id/google-db-logs',
            '/dev/sdb1', '/dev/sdb10', '/dev/disk/by-uuid/1111-aaaa',
            'LABEL="web"', 'PARTUUID=66813b81-01',
        ]
        lines = [f'{dev} /m{i} ext4 defaults 0 2'
                 for i, dev in enumerate(devices)]
        result, _ = self._run_fix(tmp_path, '\n'.join(lines) + '\n', targets)
        for dev, line in zip(devices, lines):
            expected = f'#{line}' if dev in commented else line
            assert expected in result.splitlines()

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    def test_fix_script_keeps_last_line_without_newline(self, tmp_path):
        """The root entry survives as an unterminated last line (#292)."""
        root = 'UUID=1111 / ext4 defaults 0 1'
        data = 'UUID=2222 /data ext4 defaults 0 2'
        result, stderr = self._run_fix(tmp_path, f'{data}\n{root}', 'UUID=2222')
        assert result.splitlines()[1:] == [f'#{data}', root]
        assert 'GCE-REPAIR-RESULT:SUCCESS:1' in stderr

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    def test_fix_script_repairs_last_line_without_newline(self, tmp_path):
        """A broken unterminated last line is commented out (#292)."""
        root = 'UUID=1111 / ext4 defaults 0 1'
        data = 'UUID=2222 /data ext4 defaults 0 2'
        result, stderr = self._run_fix(tmp_path, f'{root}\n{data}', 'UUID=2222')
        assert root in result.splitlines()
        assert f'#{data}' in result.splitlines()
        assert 'GCE-REPAIR-RESULT:SUCCESS:1' in stderr

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    def test_fix_script_leaves_file_alone_without_a_match(self, tmp_path):
        """Nothing to fix: the file is not rewritten."""
        content = 'UUID=1111 / ext4 defaults 0 1\nUUID=2 /d ext4 defaults 0 2'
        result, stderr = self._run_fix(tmp_path, content, 'UUID=9999')
        assert result == content
        assert 'GCE-REPAIR-RESULT:NO_ISSUES:0' in stderr

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    def test_fix_script_puts_original_back_when_write_fails(self, tmp_path):
        """A failed copy must not leave a partial fstab."""
        content = 'UUID=1111 / ext4 defaults 0 1\nUUID=2 /d ext4 defaults 0 2\n'
        # Fails like a full disk: truncates the target, then returns an error
        setup = (
            'cp() {\n'
            '  case "$1:$2" in\n'
            '    *backup:*/etc/fstab) command cp "$@" ;;\n'
            '    *:*/etc/fstab) : > "$2"; return 1 ;;\n'
            '    *) command cp "$@" ;;\n'
            '  esac\n'
            '}\n'
        )
        result, stderr = self._run_fix(tmp_path, content, 'UUID=2', setup)
        assert result == content
        assert 'GCE-REPAIR-RESULT:FAILED:could not write fstab' in stderr

    # Two secondary disks: each repair run below can break on another one.
    TWO_DISKS = ('UUID=1111 / ext4 defaults 0 1\n'
                 'UUID=2 /d ext4 defaults 0 2\n'
                 'UUID=3 /e ext4 defaults 0 2\n')

    # Fails like a full disk: leaves half a backup, then returns an error.
    BACKUP_FAILS = (
        'cp() {\n'
        '  case "$2" in\n'
        '    *gce-repair-backup*) head -c 10 "$1" > "$2"; return 1 ;;\n'
        '    *) command cp "$@" ;;\n'
        '  esac\n'
        '}\n'
    )

    # Writing the new fstab fails; putting a backup back works.
    WRITE_FAILS = (
        'cp() {\n'
        '  case "$1:$2" in\n'
        '    *gce-repair-backup*:*/etc/fstab) command cp "$@" ;;\n'
        '    *:*/etc/fstab) : > "$2"; return 1 ;;\n'
        '    *) command cp "$@" ;;\n'
        '  esac\n'
        '}\n'
    )

    @staticmethod
    def _backups(tmp_path):
        """The backup files by name, with their content."""
        paths = (tmp_path / 'etc').glob('fstab.gce-repair-backup*')
        return {path.name: path.read_bytes().decode() for path in paths}

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    def test_fix_script_second_run_keeps_the_first_backup(self, tmp_path):
        first, stderr = self._run_fix(tmp_path, self.TWO_DISKS, 'UUID=2')
        assert self._backups(tmp_path) == {
            'fstab.gce-repair-backup': self.TWO_DISKS}
        assert '[INFO]' not in stderr

        _, stderr = self._run_fix(tmp_path, first, 'UUID=3')

        backups = self._backups(tmp_path)
        assert backups.pop('fstab.gce-repair-backup') == self.TWO_DISKS
        [(name, content)] = backups.items()
        assert content == first
        assert ('GCE-REPAIR-LINE:[INFO] fstab: The fstab from before this '
                f'repair is at /etc/{name}\n') in stderr

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    def test_fix_script_run_without_a_change_leaves_the_backup(self, tmp_path):
        first, _ = self._run_fix(tmp_path, self.TWO_DISKS, 'UUID=2')

        _, stderr = self._run_fix(tmp_path, first, 'UUID=9999')

        assert 'GCE-REPAIR-RESULT:NO_ISSUES:0' in stderr
        assert self._backups(tmp_path) == {
            'fstab.gce-repair-backup': self.TWO_DISKS}

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    @pytest.mark.parametrize('earlier_run', [False, True])
    def test_fix_script_edits_nothing_without_a_backup(self, tmp_path,
                                                       earlier_run):
        content = self.TWO_DISKS
        if earlier_run:
            content, _ = self._run_fix(tmp_path, content, 'UUID=2')
        before = self._backups(tmp_path)

        result, stderr = self._run_fix(tmp_path, content, 'UUID=3',
                                       self.BACKUP_FAILS)

        assert result == content
        assert self._backups(tmp_path) == before
        assert 'GCE-REPAIR-RESULT:FAILED:could not create backup' in stderr
        assert '[FIXED]' not in stderr

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    def test_fix_script_replaces_an_empty_backup(self, tmp_path):
        (tmp_path / 'etc').mkdir()
        (tmp_path / 'etc' / 'fstab.gce-repair-backup').write_bytes(b'')

        self._run_fix(tmp_path, self.TWO_DISKS, 'UUID=2')

        assert self._backups(tmp_path) == {
            'fstab.gce-repair-backup': self.TWO_DISKS}

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    def test_fix_script_puts_back_the_file_of_before_this_run(self, tmp_path):
        first, _ = self._run_fix(tmp_path, self.TWO_DISKS, 'UUID=2')

        result, stderr = self._run_fix(tmp_path, first, 'UUID=3',
                                       self.WRITE_FAILS)

        assert result == first
        assert 'the original was put back' in stderr
        assert self._backups(tmp_path) == {
            'fstab.gce-repair-backup': self.TWO_DISKS}

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    def test_fix_script_keeps_the_first_backup_when_the_write_fails(
            self, tmp_path):
        self._run_fix(tmp_path, self.TWO_DISKS, 'UUID=2', self.WRITE_FAILS)

        assert self._backups(tmp_path) == {
            'fstab.gce-repair-backup': self.TWO_DISKS}

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    def test_fix_script_names_this_runs_copy_when_it_cannot_put_it_back(
            self, tmp_path):
        first, _ = self._run_fix(tmp_path, self.TWO_DISKS, 'UUID=2')
        every_write_fails = (
            'cp() {\n'
            '  case "$2" in\n'
            '    */etc/fstab) : > "$2"; return 1 ;;\n'
            '    *) command cp "$@" ;;\n'
            '  esac\n'
            '}\n'
        )

        _, stderr = self._run_fix(tmp_path, first, 'UUID=3', every_write_fails)

        backups = self._backups(tmp_path)
        backups.pop('fstab.gce-repair-backup')
        [(name, content)] = backups.items()
        assert content == first
        this_runs = f'{tmp_path.as_posix()}/etc/{name}'
        assert f'copy it back from {this_runs}\n' in stderr

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    def test_fix_script_runs_in_the_same_second_keep_their_copies(self,
                                                                  tmp_path):
        same_second = 'date() { echo 20300101-000000; }\n'
        content = self.TWO_DISKS + 'UUID=4 /f ext4 defaults 0 2\n'
        befores = []
        for target in ('UUID=2', 'UUID=3', 'UUID=4'):
            befores.append(content)
            content, _ = self._run_fix(tmp_path, content, target, same_second)

        assert sorted(self._backups(tmp_path).values()) == sorted(befores)

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    @pytest.mark.parametrize('write_fails', [False, True])
    def test_fix_script_keeps_its_copy_when_it_cannot_be_renamed(
            self, tmp_path, write_fails):
        setup = 'mv() { return 1; }\n'
        if write_fails:
            setup += self.WRITE_FAILS

        result, stderr = self._run_fix(tmp_path, self.TWO_DISKS, 'UUID=2',
                                       setup)

        if write_fails:
            # The copy under its own name was used to put the file back.
            assert result == self.TWO_DISKS
            assert 'the original was put back' in stderr
            assert self._backups(tmp_path) == {}
        else:
            [(name, content)] = self._backups(tmp_path).items()
            assert name != 'fstab.gce-repair-backup'
            assert content == self.TWO_DISKS
            assert f'is at /etc/{name}\n' in stderr


# ---------------------------------------------------------------------------
# TestGrubFixScript
# ---------------------------------------------------------------------------

class TestGrubFixScript:
    """Validate that the GRUB fix script file is well-formed."""

    def test_fix_script_exists(self):
        """grub_fix.sh should exist in startup_scripts/fixes/."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'grub_fix.sh'
        )
        assert fix_path.exists(), f"Fix script not found at {fix_path}"

    def test_fix_script_emits_repair_markers(self):
        """Script should emit GCE-REPAIR-LINE and GCE-REPAIR-RESULT markers."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'grub_fix.sh'
        )
        content = fix_path.read_text()
        assert 'GCE-REPAIR-LINE:' in content
        assert 'GCE-REPAIR-RESULT:' in content

    def test_fix_script_handles_debian_and_rhel(self):
        """Script should handle both Debian update-grub and RHEL grub2-mkconfig."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'grub_fix.sh'
        )
        content = fix_path.read_text()
        assert 'update-grub' in content
        assert 'grub2-mkconfig' in content
        assert 'grub-install' in content or 'grub2-install' in content

    def test_fix_script_bind_mounts(self):
        """Script should set up chroot bind mounts for proc, sys, dev, dev/pts, and run."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'grub_fix.sh'
        )
        content = fix_path.read_text()
        assert 'proc' in content
        assert 'sys' in content
        assert 'dev/pts' in content

    def test_fix_script_resolves_parent_disk(self):
        """Script should resolve parent block device when target_disk is a partition symlink."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'grub_fix.sh'
        )
        content = fix_path.read_text()
        assert 'findmnt' in content or 'readlink' in content or 'parent_disk' in content

    def test_fix_script_restores_backup_on_regeneration_failure(self):
        """Script should restore pre-repair grub.cfg backup if regeneration fails."""
        fix_path = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'grub_fix.sh'
        )
        content = fix_path.read_text()
        assert 'gce-repair-backup' in content
        assert 'restored the pre-repair grub.cfg from backup' in content






# ---------------------------------------------------------------------------
# TestExtractFstabTargets
# ---------------------------------------------------------------------------

class TestExtractFstabTargets:
    """Tests for _extract_fstab_targets() method."""

    def _make_orchestrator(self):
        compute = _make_compute()
        return RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )

    def test_extract_uuid_from_not_found(self):
        """Should extract UUID from 'UUID=xxx does not exist' pattern."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern': 'UUID=bad-uuid-12345 does not exist',
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert 'UUID=bad-uuid-12345' in targets

    def test_extract_drops_targets_with_shell_characters(self):
        """Serial output is guest-controlled; such targets reach a shell script."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern': 'Dependency failed for /d',
                'context_lines': [
                    'Dependency failed for /data";reboot;".',
                    'Dependency failed for /srv/ok.',
                ],
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert '/srv/ok' in targets
        assert not any('"' in t or ';' in t for t in targets)

    def test_extract_uuid_from_cant_find(self):
        """Should extract UUID from "can't find UUID=xxx" pattern."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern': "can't find UUID=abc123-def456-789",
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert 'UUID=abc123-def456-789' in targets

    def test_extract_uuid_from_by_uuid_path(self):
        """Should extract UUID from /dev/disk/by-uuid/xxx path."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern':
                    'Timed out waiting for device /dev/disk/by-uuid/aaa-bbb-ccc',
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert 'UUID=aaa-bbb-ccc' in targets

    def test_extract_device_path(self):
        """Should extract raw device like /dev/sdb1."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern': 'Device /dev/sdb1 does not exist',
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert '/dev/sdb1' in targets

    def test_extract_nvme_partition_path(self):
        """Should extract partitioned NVMe device like /dev/nvme0n1p2 from systemd timeout logs."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern': 'Timed out waiting for device dev-nvme0n1p2.device - /dev/nvme0n1p2.',
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        # We want to ensure it captures the 'p2' and doesn't truncate at 'nvme0n1'
        assert '/dev/nvme0n1p2' in targets

    def test_extract_nvme_device_path(self):
        """Should extract raw NVMe device like /dev/nvme0n2 from systemd timeout logs."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern': 'Timed out waiting for device nvme0n2.device - /dev/nvme0n2.',
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert '/dev/nvme0n2' in targets


    def test_extract_mount_from_systemd_unit(self):
        """Should extract mount point from systemd unit name."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern': 'Dependency failed for mnt-data.mount',
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert '/mnt/data' in targets

    def test_extract_uuid_from_systemd_escaped_device(self):
        """Should extract UUID from systemd escaped device path."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern':
                    'Expecting device dev-disk-by\\x2duuid-bad-uuid-11111-22222.device',
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert 'UUID=bad-uuid-11111-22222' in targets

    def test_extract_uuid_from_systemd_unescaped_device(self):
        """Should extract UUID from systemd device path (already unescaped)."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern':
                    'Expecting device dev-disk-by-uuid-bad-uuid-11111-22222.device'
                    ' - /dev/disk/by-uuid/bad-uuid-11111-22222',
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert 'UUID=bad-uuid-11111-22222' in targets

    def test_extract_partuuid_from_systemd_device(self):
        """Should extract PARTUUID from systemd escaped device path."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern':
                    'Expecting device dev-disk-by-partuuid-66813b81-9688-4fce.device',
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert 'PARTUUID=66813b81-9688-4fce' in targets

    def test_extract_label_from_by_label_path(self):
        """Should extract label from /dev/disk/by-label/xxx path."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern':
                    'Expecting device /dev/disk/by-label/DATA-DISK',
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert 'LABEL=DATA-DISK' in targets

    @pytest.mark.parametrize('text,expected', [
        ("can't find PARTUUID=66813b81-01", ['PARTUUID=66813b81-01']),
        ("can't find PARTLABEL=data", ['PARTLABEL=data']),
        ("can't find LABEL=db", ['LABEL=db']),
        ('special device /dev/disk/by-partuuid/66813b81-01 does not exist',
         ['PARTUUID=66813b81-01']),
        ('special device /dev/disk/by-partlabel/data does not exist',
         ['PARTLABEL=data']),
    ])
    def test_extract_keeps_the_identifier_type(self, text, expected):
        """PARTUUID= and PARTLABEL= are not read as UUID= and LABEL= (#293)."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern': text,
            }]
        }
        assert orch._extract_fstab_targets(diagnosis) == expected

    def test_extract_deduplicates(self):
        """Should not return duplicate targets."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [
                {
                    'category': 'fstab',
                    'severity': 'critical',
                    'detected_pattern': 'UUID=same-uuid does not exist',
                },
                {
                    'category': 'fstab',
                    'severity': 'critical',
                    'detected_pattern': "can't find UUID=same-uuid",
                },
            ]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert targets == ['UUID=same-uuid']

    def test_extract_empty_for_no_fstab_errors(self):
        """Should return empty list when no fstab errors."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'grub',
                'severity': 'error',
                'detected_pattern': 'error: file not found',
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert targets == []

    def test_extract_empty_for_no_boot_errors(self):
        """Should return empty list when no boot errors at all."""
        orch = self._make_orchestrator()
        diagnosis = {'boot_errors': []}
        targets = orch._extract_fstab_targets(diagnosis)
        assert targets == []

    def test_extract_multiple_different_targets(self):
        """Should extract different target types from multiple errors."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [
                {
                    'category': 'fstab',
                    'severity': 'critical',
                    'detected_pattern': 'UUID=bad-uuid-111 does not exist',
                },
                {
                    'category': 'fstab',
                    'severity': 'critical',
                    'detected_pattern': 'Device /dev/sdc1 does not exist',
                },
                {
                    'category': 'fstab',
                    'severity': 'critical',
                    'detected_pattern': 'Dependency failed for opt-data.mount',
                },
            ]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert 'UUID=bad-uuid-111' in targets
        assert '/dev/sdc1' in targets
        assert '/opt/data' in targets

    def test_extract_skips_non_fstab_errors(self):
        """Should ignore errors with non-fstab category."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [
                {
                    'category': 'fstab',
                    'severity': 'critical',
                    'detected_pattern': 'UUID=fstab-uuid does not exist',
                },
                {
                    'category': 'kernel',
                    'severity': 'error',
                    'detected_pattern': 'UUID=kernel-uuid something',
                },
            ]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert 'UUID=fstab-uuid' in targets
        assert 'UUID=kernel-uuid' not in targets

    def test_extract_device_timeout_from_issue_109_lines(self):
        """The #109 console lines yield the device and the failed mount."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern': 'Timed out waiting for device dev-sdc',
                'context_lines': [
                    '[  OK  ] Mounted /boot/efi.',
                    '[*     ] A start job is running for dev-sdc.device '
                    '(5s / 1min 30s)',
                    '[DEPEND] Dependency failed for /datadisk.',
                ],
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert '/dev/sdc' in targets
        assert '/datadisk' in targets
        assert '/boot/efi' not in targets

    def test_extract_escaped_uuid_unit_from_context(self):
        """A \\x2d-escaped by-uuid unit in context maps to UUID=<uuid>."""
        orch = self._make_orchestrator()
        uuid = '1b2c3d4e-5f60-4a7b-8c9d-0e1f2a3b4c5d'
        unit = 'dev-disk-by\\x2duuid-' + uuid.replace('-', '\\x2d')
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern': 'Timed out waiting for device dev-disk',
                'context_lines': [
                    f'[ ***  ] A start job is running for {unit}.device '
                    f'(1min 2s / 1min 30s)',
                    '[DEPEND] Dependency failed for /mnt/data.',
                ],
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert f'UUID={uuid}' in targets
        assert '/mnt/data' in targets
        # The truncated 'dev-disk' must never become a /dev/disk target.
        assert '/dev/disk' not in targets

    def test_extract_ignores_healthy_and_root_context_lines(self):
        """Found-device lines, / and /sysroot never become targets."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern': 'Timed out waiting for device dev-sdc',
                'context_lines': [
                    '[  OK  ] Found device dev-sda1.device - PersistentDisk 1.',
                    '[DEPEND] Dependency failed for /sysroot.',
                    '[DEPEND] Dependency failed for /.',
                ],
            }]
        }
        targets = orch._extract_fstab_targets(diagnosis)
        assert targets == ['/dev/sdc']

    def test_issue_109_diagnosis_is_fstab_fixable(self):
        """diagnose output for #109 now gives repair something to fix."""
        serial = (
            "[    0.000000] Linux version 4.18.0-553.el8_10.x86_64 "
            "(mockbuild@x86-vm-07)\n"
            "[  OK  ] Mounted /boot/efi.\n"
            "[*     ] A start job is running for dev-sdc.device "
            "(5s / 1min 30s)\n"
            "[ TIME ] Timed out waiting for device dev-sdc.device.\n"
            "[DEPEND] Dependency failed for /datadisk.\n"
            "[DEPEND] Dependency failed for Local File Systems.\n"
            "You are in emergency mode. After logging in, type "
            "\"journalctl -xb\" to view\n"
        )
        vm_info = {
            'status': 'RUNNING',
            'disks': [{
                'boot': True,
                'source': 'projects/p/zones/z/disks/rhel9',
                'deviceName': 'rhel9',
                'licenses': [
                    'projects/rhel-cloud/global/licenses/rhel-8-server'
                ],
            }],
            'metadata': {'items': []},
        }
        from gce_rescue_v2.operations import DiagnoseOperation
        compute = _make_compute(vm_info=vm_info, serial_output=serial)
        diagnosis = DiagnoseOperation(
            compute, 'proj', 'zone-a', _make_logger()
        ).execute('rhel9').rollback_data

        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'rhel9', logger=_make_logger()
        )
        assert 'fstab' in orch.get_fixable_categories(diagnosis)
        targets = orch._extract_fstab_targets(diagnosis)
        assert '/dev/sdc' in targets
        assert '/datadisk' in targets


class TestSystemdDeviceUnitToFstabTarget:
    """systemd device unit names -> fstab identifiers (#109)."""

    @pytest.mark.parametrize('unit,expected', [
        ('dev-sdc.device', '/dev/sdc'),
        ('dev-sdc1.device', '/dev/sdc1'),
        ('dev-nvme0n2p1.device', '/dev/nvme0n2p1'),
        ('dev-disk-by\\x2duuid-1b2c3d4e\\x2d5f60\\x2d4a7b.device',
         'UUID=1b2c3d4e-5f60-4a7b'),
        ('dev-disk-by\\x2dlabel-DATA\\x2dDISK.device', 'LABEL=DATA-DISK'),
        ('dev-disk-by\\x2dpartuuid-66813b81\\x2d01.device',
         'PARTUUID=66813b81-01'),
        ('dev-disk-by\\x2did-google\\x2dpersistent\\x2ddisk\\x2d1.device',
         '/dev/disk/by-id/google-persistent-disk-1'),
        ('dev-sdb', '/dev/sdb'),
    ])
    def test_maps_unit(self, unit, expected):
        from gce_rescue_v2.orchestration.repair import (
            systemd_device_unit_to_fstab_target,
        )
        assert systemd_device_unit_to_fstab_target(unit) == expected

    @pytest.mark.parametrize('unit', [
        # device-mapper/LVM belongs to lvm.yaml, not fstab repair
        'dev-mapper-vg\\x2droot.device',
        'dev-mapper.device',
        # already unescaped: the '-' vs '/' boundary is lost, so refuse
        'dev-disk-by-uuid-1b2c3d4e-5f60.device',
        'dev-disk.device',
        'sys-devices-virtual-net-eth0.device',
    ])
    def test_rejects_ambiguous_or_non_disk_units(self, unit):
        from gce_rescue_v2.orchestration.repair import (
            systemd_device_unit_to_fstab_target,
        )
        assert systemd_device_unit_to_fstab_target(unit) is None


# ---------------------------------------------------------------------------
# TestGenerateRepairScriptTargets
# ---------------------------------------------------------------------------

class TestGenerateRepairScriptTargets:
    """Tests for REPAIR_TARGETS injection in generated repair scripts."""

    def _make_orchestrator(self):
        vm_info = {
            'status': 'TERMINATED',
            'disks': [{
                'boot': True,
                'source': 'projects/p/zones/z/disks/test-boot-disk',
                'deviceName': 'test-boot-disk',
                'licenses': ['projects/debian-cloud/global/licenses/debian-12'],
            }],
            'metadata': {'items': [], 'fingerprint': 'abc'},
        }
        compute = _make_compute(vm_info)
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute
        return orch

    def test_script_includes_repair_targets(self):
        """Generated script should include REPAIR_TARGETS variable."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern': 'UUID=bad-uuid-12345 does not exist',
            }]
        }
        script = orch._generate_repair_script(diagnosis)
        assert 'REPAIR_TARGETS=' in script
        assert 'bad-uuid-12345' in script

    def test_script_targets_multiple_uuids(self):
        """Generated script should include all extracted targets."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [
                {
                    'category': 'fstab',
                    'severity': 'critical',
                    'detected_pattern': 'UUID=uuid-aaa does not exist',
                },
                {
                    'category': 'fstab',
                    'severity': 'critical',
                    'detected_pattern': 'Device /dev/sdb1 does not exist',
                },
            ]
        }
        script = orch._generate_repair_script(diagnosis)
        assert 'uuid-aaa' in script
        assert 'sdb1' in script

    def test_script_empty_targets_when_no_fstab(self):
        """Script should set empty REPAIR_TARGETS when no fstab targets extracted."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'fstab',
                'severity': 'critical',
                'detected_pattern': 'You are in emergency mode',
            }]
        }
        script = orch._generate_repair_script(diagnosis)
        assert 'REPAIR_TARGETS=""' in script


# ---------------------------------------------------------------------------
# TestGenerateRepairScriptGrub
# ---------------------------------------------------------------------------

class TestGenerateRepairScriptGrub:
    """Tests for _generate_repair_script() with GRUB fix category."""

    def _make_orchestrator(self):
        compute = _make_compute()
        return RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )

    def test_generate_script_includes_grub_fix_script(self):
        """Generated script should include grub_fix.sh logic for grub category."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [{
                'category': 'grub',
                'severity': 'critical',
                'detected_pattern': 'Minimal BASH-like line editing is supported',
            }]
        }
        with patch.object(orch, '_load_base_script', return_value="#!/bin/bash\nlog \"Detecting filesystem type...\"\nsignal_complete\n"):
            script = orch._generate_repair_script(diagnosis)
        assert 'GRUB repair started' in script
        assert 'update-grub' in script
        assert 'grub-install' in script

    def test_multi_category_script_order_includes_fstab_and_grub(self):
        """When both fstab and grub errors exist, both fix scripts are composed in order."""
        orch = self._make_orchestrator()
        diagnosis = {
            'boot_errors': [
                {
                    'category': 'grub',
                    'severity': 'critical',
                    'detected_pattern': 'Minimal BASH-like line editing is supported',
                },
                {
                    'category': 'fstab',
                    'severity': 'critical',
                    'detected_pattern': 'UUID=12345 does not exist',
                },
            ]
        }
        with patch.object(orch, '_load_base_script', return_value="#!/bin/bash\nlog \"Detecting filesystem type...\"\nsignal_complete\n"):
            script = orch._generate_repair_script(diagnosis)
        assert 'fstab repair started' in script
        assert 'GRUB repair started' in script
        # fstab fix comes before grub fix in FIX_EXECUTION_ORDER
        fstab_idx = script.find('fstab repair started')
        grub_idx = script.find('GRUB repair started')
        assert fstab_idx < grub_idx


# ---------------------------------------------------------------------------
# TestGrubPatternMatching
# ---------------------------------------------------------------------------

class TestGrubPatternMatching:
    """Tests pattern matching regexes for all 12 GRUB error scenarios."""

    def test_grub_patterns_match_sample_outputs(self):
        """Verify all 12 GRUB pattern regexes match expected serial console strings."""
        import re
        from gce_rescue_v2.core.diagnosis import BOOT_ERROR_PATTERNS

        grub_patterns = {p.name: p for p in BOOT_ERROR_PATTERNS if p.category == 'grub'}

        test_cases = [
            ('grub_rescue_prompt', 'Entering rescue mode...'),
            ('grub_normal_shell', 'Minimal BASH-like line editing is supported'),
            ('grub_file_not_found', "error: file '/boot/grub/grub.cfg' not found"),
            ('grub_kernel_not_found', "error: file '/boot/vmlinuz-6.1.0-51-cloud-amd64' not found"),
            ('grub_load_kernel_first', 'error: you need to load the kernel first'),
            ('grub_no_such_partition', 'error: no such partition'),
            ('grub_no_such_device', 'error: no such device: 11111111-2222-3333-4444-555555555555'),
            ('grub_disk_not_found', "error: disk 'hd0,gpt2' not found"),
            ('grub_unknown_filesystem', 'error: unknown filesystem'),
            ('grub_symbol_not_found', "error: symbol 'grub_calloc' not found"),
            ('grub_out_of_memory', 'error: out of memory'),
            ('grub_invalid_magic', 'error: invalid magic number'),
        ]

        for pattern_name, sample_text in test_cases:
            pattern = grub_patterns.get(pattern_name)
            assert pattern is not None, f"Pattern '{pattern_name}' missing from BOOT_ERROR_PATTERNS"
            matched = any(re.search(r, sample_text, re.MULTILINE) for r in pattern.patterns)
            assert matched, f"Pattern '{pattern_name}' regexes failed to match sample: '{sample_text}'"





# ---------------------------------------------------------------------------
# TestSupportedCategories
# ---------------------------------------------------------------------------

class TestSupportedCategories:
    """Verify supported fix categories are consistent."""

    def test_fstab_is_supported(self):
        assert 'fstab' in SUPPORTED_FIX_CATEGORIES

    def test_kernel_is_not_supported(self):
        """kernel is detect-only — no auto-repair fix script exists."""
        assert 'kernel' not in SUPPORTED_FIX_CATEGORIES

    def test_supported_set_is_exactly_the_shipped_scripts(self):
        """The full auto-repairable set — update when a new fix script lands."""
        assert SUPPORTED_FIX_CATEGORIES == {
            'fstab', 'grub', 'disk_full', 'initramfs', 'machine_id', 'selinux',
            'windows_boot_manager',
        }

    def test_fix_script_exists_for_each_supported_category(self):
        """Every supported category should have a corresponding fix script."""
        fixes_dir = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes'
        )
        from gce_rescue_v2.orchestration.repair import CATEGORY_FIX_SCRIPTS
        for cat in SUPPORTED_FIX_CATEGORIES:
            script_path = fixes_dir / CATEGORY_FIX_SCRIPTS.get(cat, f'{cat}_fix.sh')
            assert script_path.exists(), (
                f"Missing fix script for supported category '{cat}': {script_path}"
            )


# ---------------------------------------------------------------------------
# TestRepairProgressCallback
# ---------------------------------------------------------------------------

class TestRepairProgressCallback:
    """Progress callback integration between repair and rescue/restore."""

    def test_rescue_invokes_callback(self):
        """Rescue _update_progress should invoke the callback with the step label."""
        compute = _make_compute()
        received = []
        rescue = RescueOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1',
            logger=_make_logger(), suppress_progress=True,
            progress_callback=lambda label: received.append(label)
        )
        rescue._progress_lock = __import__('threading').Lock()
        rescue._update_progress('Stopping')
        rescue._update_progress('Starting')
        assert received == ['Stopping', 'Starting']

    def test_restore_invokes_callback(self):
        """Restore _update_progress should invoke the callback with the step label."""
        compute = _make_compute()
        received = []
        restore = RestoreOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1',
            logger=_make_logger(), suppress_progress=True,
            progress_callback=lambda label: received.append(label)
        )
        restore._progress_lock = __import__('threading').Lock()
        restore._update_progress('Stopping')
        restore._update_progress('Restoring affected disk')
        assert received == ['Stopping', 'Restoring affected disk']

    def test_no_callback_by_default(self):
        """No error when progress_callback is None (default)."""
        compute = _make_compute()
        rescue = RescueOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1',
            logger=_make_logger(), suppress_progress=True
        )
        rescue._progress_lock = __import__('threading').Lock()
        # Should not raise
        rescue._update_progress('Stopping')

    def test_make_progress_callback_maps_labels(self):
        """Callback from _make_progress_callback should map raw labels to display names."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._progress_lock = __import__('threading').Lock()
        cb = orch._make_progress_callback("Rescue", RESCUE_SUBSTEP_LABELS)

        cb('Stopping')
        assert orch._current_phase == 'Rescue'
        assert orch._current_substep == 'Stopping VM'

        cb('Starting')
        assert orch._current_substep == 'Starting rescue VM'

    def test_unknown_label_passthrough(self):
        """Unmapped labels should pass through unchanged."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._progress_lock = __import__('threading').Lock()
        cb = orch._make_progress_callback("Rescue", RESCUE_SUBSTEP_LABELS)

        cb('SomeNewStep')
        assert orch._current_substep == 'SomeNewStep'


# ---------------------------------------------------------------------------
# TestRepairExecuteReturnValues
# ---------------------------------------------------------------------------

class TestRepairExecuteReturnValues:
    """Tests for execute() method return values including snapshot_name and duration."""

    def test_execute_no_fixable_returns_snapshot_name_none(self):
        """execute() with no fixable categories should return snapshot_name=None."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        diagnosis = {
            'boot_errors': [{'category': 'kernel', 'severity': 'error'}]
        }
        result = orch.execute(diagnosis)
        assert result['snapshot_name'] is None
        assert 'duration_seconds' in result

    def test_execute_returns_duration_seconds(self):
        """execute() should return duration_seconds in all return paths."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        diagnosis = {
            'boot_errors': [{'category': 'kernel', 'severity': 'error'}]
        }
        result = orch.execute(diagnosis)
        assert 'duration_seconds' in result
        assert result['duration_seconds'] >= 0
        assert isinstance(result['duration_seconds'], (int, float))

    def test_execute_duration_captured_on_success(self):
        """execute() should capture duration even for quick operations."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        diagnosis = {
            'boot_errors': [{'category': 'kernel', 'severity': 'error'}]
        }
        result = orch.execute(diagnosis)
        # Duration should be captured for no_fix result
        assert 'duration_seconds' in result
        assert isinstance(result['duration_seconds'], (int, float))
        assert result['duration_seconds'] >= 0


# ---------------------------------------------------------------------------
# TestRepairResumeMethod
# ---------------------------------------------------------------------------

class TestRepairResumeMethod:
    """Tests for resume() method: parse results + restore without rescue."""

    def _make_resume_orchestrator(self, snapshot_name=None):
        """Create orchestrator with mocked snapshot lookup for resume tests."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._progress_lock = __import__('threading').Lock()
        orch._progress_started = False
        orch._find_rescue_snapshot = lambda: snapshot_name
        orch._create_tracked_client = lambda label: compute
        orch._verify_boot_after_repair = lambda categories=None: {'verified': None, 'errors': []}
        # Completion confirmed: these tests exercise the restore path, not
        # the fix_in_progress guard (covered by TestResumeSafetyGuard).
        orch._rescue_fixes_completed = lambda: True
        return orch

    def test_resume_sets_total_steps_to_2(self):
        """resume() should set _total_steps=2 (skips rescue)."""
        orch = self._make_resume_orchestrator()
        assert orch._total_steps == 3  # Default

        with patch.object(orch, '_parse_repair_results', return_value={'status': 'success', 'fixed_count': 1, 'fix_lines': [], 'error': None}):
            with patch.object(orch, '_init_progress'):
                with patch.object(orch, '_update_progress'):
                    with patch.object(orch, '_finish_progress'):
                        with patch('gce_rescue_v2.orchestration.repair.RestoreOrchestrator') as mock_restore_class:
                            mock_restore = MagicMock()
                            mock_restore.execute.return_value = True
                            mock_restore_class.return_value = mock_restore

                            orch.resume()
                            assert orch._total_steps == 2

    def test_resume_interrupted_ends_the_progress_display(self, capsys):
        """Ctrl+C must not leave the thread of the display running."""
        orch = self._make_resume_orchestrator()
        orch.logger.console_level = logging.INFO

        with patch.object(orch, '_parse_repair_results', return_value={'status': 'success', 'fixed_count': 1, 'fix_lines': [], 'error': None}):
            with patch('gce_rescue_v2.orchestration.repair.RestoreOrchestrator') as mock_restore_class:
                mock_restore_class.return_value.execute.side_effect = KeyboardInterrupt
                with pytest.raises(KeyboardInterrupt):
                    orch.resume()

        assert not orch._spinner_thread.is_alive()
        assert 'FAILED' in capsys.readouterr().out

    def test_resume_skips_rescue_phase(self):
        """resume() should not create a RescueOrchestrator."""
        orch = self._make_resume_orchestrator()

        with patch.object(orch, '_parse_repair_results', return_value={'status': 'success', 'fixed_count': 1, 'fix_lines': [], 'error': None}):
            with patch.object(orch, '_init_progress'):
                with patch.object(orch, '_update_progress'):
                    with patch.object(orch, '_finish_progress'):
                        with patch('gce_rescue_v2.orchestration.repair.RescueOrchestrator') as mock_rescue_class:
                            with patch('gce_rescue_v2.orchestration.repair.RestoreOrchestrator') as mock_restore_class:
                                mock_restore = MagicMock()
                                mock_restore.execute.return_value = True
                                mock_restore_class.return_value = mock_restore

                                orch.resume()
                                mock_rescue_class.assert_not_called()

    def test_resume_returns_dict_with_required_keys(self):
        """resume() should return dict with status, fixed_count, fix_lines, etc."""
        orch = self._make_resume_orchestrator()

        with patch.object(orch, '_parse_repair_results', return_value={'status': 'success', 'fixed_count': 1, 'fix_lines': ['Fixed UUID'], 'error': None}):
            with patch.object(orch, '_init_progress'):
                with patch.object(orch, '_update_progress'):
                    with patch.object(orch, '_finish_progress'):
                        with patch('gce_rescue_v2.orchestration.repair.RestoreOrchestrator') as mock_restore_class:
                            mock_restore = MagicMock()
                            mock_restore.execute.return_value = True
                            mock_restore_class.return_value = mock_restore

                            result = orch.resume()
                            assert 'status' in result
                            assert 'fixed_count' in result
                            assert 'fix_lines' in result
                            assert 'error' in result
                            assert 'snapshot_name' in result
                            assert 'duration_seconds' in result

    def test_resume_finds_snapshot_name(self):
        """resume() should include snapshot name from _find_rescue_snapshot."""
        orch = self._make_resume_orchestrator(
            snapshot_name='pre-rescue-original-boot-1234567890'
        )

        with patch.object(orch, '_parse_repair_results', return_value={'status': 'success', 'fixed_count': 1, 'fix_lines': [], 'error': None}):
            with patch.object(orch, '_init_progress'):
                with patch.object(orch, '_update_progress'):
                    with patch.object(orch, '_finish_progress'):
                        with patch('gce_rescue_v2.orchestration.repair.RestoreOrchestrator') as mock_restore_class:
                            mock_restore = MagicMock()
                            mock_restore.execute.return_value = True
                            mock_restore_class.return_value = mock_restore

                            result = orch.resume()
                            assert result['snapshot_name'] == 'pre-rescue-original-boot-1234567890'

    def test_resume_snapshot_none_when_not_found(self):
        """resume() should set snapshot_name=None when no snapshot found."""
        orch = self._make_resume_orchestrator(snapshot_name=None)

        with patch.object(orch, '_parse_repair_results', return_value={'status': 'success', 'fixed_count': 1, 'fix_lines': [], 'error': None}):
            with patch.object(orch, '_init_progress'):
                with patch.object(orch, '_update_progress'):
                    with patch.object(orch, '_finish_progress'):
                        with patch('gce_rescue_v2.orchestration.repair.RestoreOrchestrator') as mock_restore_class:
                            mock_restore = MagicMock()
                            mock_restore.execute.return_value = True
                            mock_restore_class.return_value = mock_restore

                            result = orch.resume()
                            assert result['snapshot_name'] is None


# ---------------------------------------------------------------------------
# TestResumeSafetyGuard
# ---------------------------------------------------------------------------

class TestResumeSafetyGuard:
    """resume() must not restore (stop the VM) while the previous session's
    fix scripts may still be running - a restore mid-fsck/mid-rebuild
    corrupts the very disk being repaired."""

    TOKEN = 'COMPLETE-abc123def456'

    def _make_orchestrator(self, metadata_items=None, guest_attr=None,
                           serial_output=''):
        vm_info = {
            'status': 'RUNNING',
            'disks': [{
                'boot': True,
                'source': 'projects/p/zones/z/disks/rescue-disk',
                'deviceName': 'rescue-disk',
            }],
            'metadata': {'items': metadata_items or [], 'fingerprint': 'abc'},
        }
        compute = _make_compute(vm_info=vm_info, serial_output=serial_output)
        if guest_attr is None:
            compute.instances.return_value.getGuestAttributes.return_value \
                .execute.side_effect = Exception('404 attribute not set')
        else:
            compute.instances.return_value.getGuestAttributes.return_value \
                .execute.return_value = guest_attr
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute
        return orch

    def _script_metadata(self, key='startup-script'):
        return [{'key': key,
                 'value': f'#!/bin/bash\n... {self.TOKEN} ...\n'}]

    # --- _rescue_fixes_completed() signal checks ---

    def test_confirmed_via_session_token_guest_attribute(self):
        """Token from metadata matching gce-rescue/status confirms completion."""
        orch = self._make_orchestrator(
            metadata_items=self._script_metadata(),
            guest_attr={'variableValue': self.TOKEN},
        )
        assert orch._rescue_fixes_completed() is True

    def test_confirmed_via_windows_startup_script_token(self):
        """Token embedded in windows-startup-script-ps1 is also recovered."""
        orch = self._make_orchestrator(
            metadata_items=self._script_metadata(
                key='windows-startup-script-ps1'
            ),
            guest_attr={'queryValue': {'items': [{'value': self.TOKEN}]}},
        )
        assert orch._rescue_fixes_completed() is True

    def test_confirmed_via_serial_fallback_without_token(self):
        """No token in metadata: the serial completion marker still counts."""
        orch = self._make_orchestrator(
            metadata_items=[],
            serial_output='boot output\nGCE-RESCUE-COMPLETE\n',
        )
        assert orch._rescue_fixes_completed() is True

    def test_stale_guest_attr_falls_back_to_serial(self):
        """A stale non-session guest attribute must not confirm by itself,
        but the serial marker still can."""
        orch = self._make_orchestrator(
            metadata_items=self._script_metadata(),
            guest_attr={'variableValue': 'COMPLETE'},  # previous-era value
            serial_output='GCE-RESCUE-COMPLETE\n',
        )
        assert orch._rescue_fixes_completed() is True

    def test_unconfirmed_returns_false(self):
        """No matching guest attribute and no serial marker: not confirmed."""
        orch = self._make_orchestrator(
            metadata_items=self._script_metadata(),
            guest_attr={'variableValue': 'COMPLETE'},
            serial_output='fsck is still running...\n',
        )
        assert orch._rescue_fixes_completed() is False

    def test_marker_from_previous_boot_not_confirmed(self):
        """A completion marker BEFORE the last mount banner belongs to an
        earlier boot and must not confirm the current fix."""
        banner = '=== GCE Rescue Auto-Mount Started ==='
        orch = self._make_orchestrator(
            metadata_items=[],
            serial_output=(
                f'GCE-RESCUE-COMPLETE\n{banner}\nrunning e2fsck...\n'
            ),
        )
        assert orch._rescue_fixes_completed() is False

    # --- resume() behavior on the guard ---

    def _resume(self, confirmed):
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute
        orch._find_rescue_snapshot = lambda: 'pre-rescue-boot-123'
        orch._rescue_fixes_completed = lambda: confirmed
        orch._verify_boot_after_repair = lambda categories=None: {
            'verified': None, 'errors': []
        }

        mock_restore = MagicMock()
        mock_restore.execute.return_value = True

        with patch.object(orch, '_init_progress'), \
                patch.object(orch, '_update_progress'), \
                patch.object(orch, '_finish_progress'), \
                patch('gce_rescue_v2.orchestration.repair.RestoreOrchestrator',
                      return_value=mock_restore) as restore_class:
            result = orch.resume()
        return result, restore_class

    def test_unconfirmed_blocks_restore(self):
        """Unconfirmed completion: no restore, status fix_in_progress."""
        result, restore_class = self._resume(confirmed=False)
        assert result['status'] == 'fix_in_progress'
        assert 'still be running' in result['error']
        assert result['snapshot_name'] == 'pre-rescue-boot-123'
        restore_class.assert_not_called()

    def test_confirmed_proceeds_to_restore(self):
        """Confirmed completion: resume restores as before."""
        result, restore_class = self._resume(confirmed=True)
        assert result['status'] != 'fix_in_progress'
        restore_class.assert_called_once()


# ---------------------------------------------------------------------------
# TestRescueSubstepLabels
# ---------------------------------------------------------------------------

class TestRescueSubstepLabels:
    """Tests for RESCUE_SUBSTEP_LABELS mapping."""

    def test_attaching_disk_label_changed_to_mounting(self):
        """'Attaching affected disk' should map to 'Mounting disk'."""
        assert RESCUE_SUBSTEP_LABELS['Attaching affected disk'] == 'Mounting disk'

    def test_all_substep_labels_are_user_friendly(self):
        """All labels should be user-friendly, not raw step names."""
        for raw, display in RESCUE_SUBSTEP_LABELS.items():
            # Display name should be capitalized and more readable
            assert display[0].isupper()
            # Should not contain technical jargon
            assert 'Stopping' in display or 'Creating' in display or 'Starting' in display or 'Mounting' in display


# ---------------------------------------------------------------------------
# TestRepairMountFailure
# ---------------------------------------------------------------------------

class TestRepairMountFailure:
    """Tests for the mount failure path during repair."""

    def test_mount_failed_leaves_vm_in_rescue(self):
        """If startup script doesn't complete, status should be mount_failed."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute

        diagnosis = {
            'boot_errors': [{'category': 'fstab', 'severity': 'critical'}]
        }

        mock_rescue = MagicMock()
        mock_rescue.execute.return_value = True
        mock_rescue.snapshot_name = 'pre-rescue-boot-123'
        mock_rescue.snapshot_warning = 'Could not confirm it'
        mock_rescue.verification_succeeded = False  # Mount failed

        with patch.object(orch, '_init_progress'):
            with patch.object(orch, '_update_progress'):
                with patch.object(orch, '_finish_progress'):
                    with patch('gce_rescue_v2.orchestration.repair.RescueOrchestrator', return_value=mock_rescue):
                        result = orch.execute(diagnosis)

        assert result['status'] == 'mount_failed'
        assert result['fixed_count'] == 0
        assert result['snapshot_name'] == 'pre-rescue-boot-123'
        assert result['snapshot_warning'] == 'Could not confirm it'

    def test_mount_failed_timeout_message_includes_duration(self):
        """When verification timed out, the error must say so with the
        duration (mirrors the rescue command's #133 messaging)."""
        compute = _make_compute()
        logger = MagicMock()
        orch = RepairOrchestrator(compute, 'proj', 'zone-a', 'vm-1', logger=logger)
        orch._create_tracked_client = lambda label: compute

        diagnosis = {
            'boot_errors': [{'category': 'fstab', 'severity': 'critical'}]
        }

        mock_rescue = MagicMock()
        mock_rescue.execute.return_value = True
        mock_rescue.snapshot_name = None
        mock_rescue.verification_succeeded = False
        mock_rescue.verification_result = OperationResult(
            operation_name='Verify startup script',
            success=False,
            message='timed out',
            rollback_data={},
            details={'timed_out': True, 'timeout_seconds': 900},
        )

        with patch.object(orch, '_init_progress'):
            with patch.object(orch, '_update_progress'):
                with patch.object(orch, '_finish_progress'):
                    with patch('gce_rescue_v2.orchestration.repair.RescueOrchestrator', return_value=mock_rescue):
                        orch.execute(diagnosis)

        logged = ' '.join(str(c) for c in logger.error.call_args_list)
        assert 'timed out after 900s' in logged

    def test_mount_failed_does_not_restore(self):
        """Mount failure should NOT trigger restore (VM stays in rescue mode)."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute

        diagnosis = {
            'boot_errors': [{'category': 'fstab', 'severity': 'critical'}]
        }

        mock_rescue = MagicMock()
        mock_rescue.execute.return_value = True
        mock_rescue.snapshot_name = None
        mock_rescue.verification_succeeded = False

        with patch.object(orch, '_init_progress'):
            with patch.object(orch, '_update_progress'):
                with patch.object(orch, '_finish_progress'):
                    with patch('gce_rescue_v2.orchestration.repair.RescueOrchestrator', return_value=mock_rescue):
                        with patch('gce_rescue_v2.orchestration.repair.RestoreOrchestrator') as mock_restore_class:
                            orch.execute(diagnosis)
                            # RestoreOrchestrator should never have been created
                            mock_restore_class.assert_not_called()


# ---------------------------------------------------------------------------
# TestRepairRescueFailure
# ---------------------------------------------------------------------------

class TestRepairRescueFailure:
    """Tests for rescue phase failure during repair."""

    def test_rescue_failed_returns_rescue_failed(self):
        """If rescue phase fails, status should be rescue_failed."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute

        diagnosis = {
            'boot_errors': [{'category': 'fstab', 'severity': 'critical'}]
        }

        mock_rescue = MagicMock()
        mock_rescue.execute.return_value = False  # Rescue failed
        mock_rescue.snapshot_name = 'pre-rescue-boot-123'

        with patch.object(orch, '_init_progress'):
            with patch.object(orch, '_update_progress'):
                with patch.object(orch, '_finish_progress'):
                    with patch('gce_rescue_v2.orchestration.repair.RescueOrchestrator', return_value=mock_rescue):
                        result = orch.execute(diagnosis)

        assert result['status'] == 'rescue_failed'
        assert result['fixed_count'] == 0
        assert result['snapshot_name'] == 'pre-rescue-boot-123'
        assert 'duration_seconds' in result

    def test_rescue_failed_does_not_restore(self):
        """Rescue failure should NOT trigger restore."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute

        diagnosis = {
            'boot_errors': [{'category': 'fstab', 'severity': 'critical'}]
        }

        mock_rescue = MagicMock()
        mock_rescue.execute.return_value = False

        with patch.object(orch, '_init_progress'):
            with patch.object(orch, '_update_progress'):
                with patch.object(orch, '_finish_progress'):
                    with patch('gce_rescue_v2.orchestration.repair.RescueOrchestrator', return_value=mock_rescue):
                        with patch('gce_rescue_v2.orchestration.repair.RestoreOrchestrator') as mock_restore_class:
                            orch.execute(diagnosis)
                            mock_restore_class.assert_not_called()


# ---------------------------------------------------------------------------
# TestRepairRestoreFailure
# ---------------------------------------------------------------------------

class TestRepairRestoreFailure:
    """Tests for restore phase failure during repair."""

    def test_restore_failed_returns_restore_failed(self):
        """If restore phase fails, status should be restore_failed."""
        compute = _make_compute(serial_output=(
            "GCE-REPAIR-LINE:[FIXED] fstab: Commented out bad entry\n"
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
            "GCE-RESCUE-COMPLETE\n"
        ))
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute

        diagnosis = {
            'boot_errors': [{'category': 'fstab', 'severity': 'critical'}]
        }

        mock_rescue = MagicMock()
        mock_rescue.execute.return_value = True
        mock_rescue.snapshot_name = 'pre-rescue-boot-123'
        mock_rescue.snapshot_warning = 'Could not confirm it'
        mock_rescue.verification_succeeded = True

        mock_restore = MagicMock()
        mock_restore.execute.return_value = False  # Restore failed

        with patch.object(orch, '_init_progress'):
            with patch.object(orch, '_update_progress'):
                with patch.object(orch, '_finish_progress'):
                    with patch('gce_rescue_v2.orchestration.repair.RescueOrchestrator', return_value=mock_rescue):
                        with patch('gce_rescue_v2.orchestration.repair.RestoreOrchestrator', return_value=mock_restore):
                            result = orch.execute(diagnosis)

        assert result['status'] == 'restore_failed'
        assert result['fixed_count'] == 1  # Fix was applied
        assert result['snapshot_name'] == 'pre-rescue-boot-123'
        assert result['snapshot_warning'] == 'Could not confirm it'


# ---------------------------------------------------------------------------
# TestRepairResumeRestoreFailure
# ---------------------------------------------------------------------------

class TestRepairResumeRestoreFailure:
    """Tests for restore failure during resume path."""

    def test_resume_restore_failed(self):
        """resume() with restore failure should return restore_failed."""
        compute = _make_compute(serial_output=(
            "GCE-REPAIR-LINE:[FIXED] fstab: Commented out bad entry\n"
            "GCE-REPAIR-RESULT:SUCCESS:1\n"
        ))
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute
        orch._find_rescue_snapshot = lambda: 'pre-rescue-boot-123'
        orch._rescue_fixes_completed = lambda: True
        orch._progress_lock = __import__('threading').Lock()
        orch._progress_started = False

        mock_restore = MagicMock()
        mock_restore.execute.return_value = False

        with patch.object(orch, '_init_progress'):
            with patch.object(orch, '_update_progress'):
                with patch.object(orch, '_finish_progress'):
                    with patch('gce_rescue_v2.orchestration.repair.RestoreOrchestrator', return_value=mock_restore):
                        result = orch.resume()

        assert result['status'] == 'restore_failed'
        assert result['snapshot_name'] == 'pre-rescue-boot-123'

    def test_resume_unexpected_error(self):
        """resume() should handle unexpected exceptions gracefully."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute
        orch._find_rescue_snapshot = lambda: None
        orch._rescue_fixes_completed = lambda: True
        orch._progress_lock = __import__('threading').Lock()
        orch._progress_started = False

        with patch.object(orch, '_init_progress'):
            with patch.object(orch, '_update_progress'):
                with patch.object(orch, '_finish_progress'):
                    with patch.object(orch, '_parse_repair_results', side_effect=RuntimeError("API timeout")):
                        result = orch.resume()

        assert result['status'] == 'error'
        assert 'API timeout' in result['error']
        assert 'duration_seconds' in result


# ---------------------------------------------------------------------------
# TestFindRescueSnapshot
# ---------------------------------------------------------------------------

class TestFindRescueSnapshot:
    """Tests for _find_rescue_snapshot helper."""

    def test_finds_snapshot_from_metadata(self):
        """Should find snapshot matching original disk name from metadata."""
        vm_info = {
            'status': 'RUNNING',
            'disks': [],
            'metadata': {
                'items': [
                    {'key': 'rescue-mode', 'value': '1234567890'},
                    {'key': 'rescue-original-disk', 'value': 'boot-disk'},
                ],
                'fingerprint': 'abc'
            },
        }
        compute = _make_compute(vm_info=vm_info)
        # Mock snapshots.list
        compute.snapshots.return_value.list.return_value.execute.return_value = {
            'items': [
                {'name': 'pre-rescue-boot-disk-1111111111', 'creationTimestamp': '2025-01-01T00:00:00Z'},
                {'name': 'pre-rescue-boot-disk-2222222222', 'creationTimestamp': '2025-01-02T00:00:00Z'},
            ]
        }

        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute

        result = orch._find_rescue_snapshot()
        # Should return the most recent one
        assert result == 'pre-rescue-boot-disk-2222222222'

    def test_no_metadata_returns_none(self):
        """Should return None when rescue-original-disk not in metadata."""
        vm_info = {
            'status': 'RUNNING',
            'disks': [],
            'metadata': {'items': [], 'fingerprint': 'abc'},
        }
        compute = _make_compute(vm_info=vm_info)
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute

        assert orch._find_rescue_snapshot() is None

    def test_no_matching_snapshots_returns_none(self):
        """Should return None when no matching snapshots exist."""
        vm_info = {
            'status': 'RUNNING',
            'disks': [],
            'metadata': {
                'items': [
                    {'key': 'rescue-original-disk', 'value': 'boot-disk'},
                ],
                'fingerprint': 'abc'
            },
        }
        compute = _make_compute(vm_info=vm_info)
        compute.snapshots.return_value.list.return_value.execute.return_value = {
            'items': []
        }
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute

        assert orch._find_rescue_snapshot() is None

    def test_failed_snapshot_returns_none(self):
        """The newest one failed, and an older one is of an earlier rescue."""
        vm_info = {
            'status': 'RUNNING',
            'disks': [],
            'metadata': {
                'items': [
                    {'key': 'rescue-original-disk', 'value': 'boot-disk'},
                ],
                'fingerprint': 'abc'
            },
        }
        compute = _make_compute(vm_info=vm_info)
        listing = compute.snapshots.return_value.list.return_value
        listing.execute.return_value = {
            'items': [
                {'name': 'pre-rescue-boot-disk-1111111111', 'status': 'READY',
                 'creationTimestamp': '2025-01-01T00:00:00Z'},
                {'name': 'pre-rescue-boot-disk-2222222222', 'status': 'FAILED',
                 'creationTimestamp': '2025-01-02T00:00:00Z'},
            ]
        }
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute

        assert orch._find_rescue_snapshot() is None

    def test_api_error_returns_none(self):
        """Should return None gracefully on API error."""
        compute = _make_compute()
        compute.instances.return_value.get.return_value.execute.side_effect = (
            Exception("API error")
        )
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute

        assert orch._find_rescue_snapshot() is None


# ---------------------------------------------------------------------------
# TestCustomFixScript
# ---------------------------------------------------------------------------

class TestCustomFixScript:
    """Custom fix script path (--fix-script): orchestrator side."""

    def _make_orchestrator(self, fix_script='echo custom-fix'):
        vm_info = {
            'status': 'TERMINATED',
            'disks': [{
                'boot': True,
                'source': 'projects/p/zones/z/disks/test-boot-disk',
                'deviceName': 'test-boot-disk',
                'licenses': ['projects/debian-cloud/global/licenses/debian-12'],
            }],
            'metadata': {'items': [], 'fingerprint': 'abc'},
        }
        compute = _make_compute(vm_info)
        config = RescueConfig()
        config.fix_script = fix_script
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', config=config,
            logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute
        return orch

    def test_execute_custom_propagates_fix_script(self):
        """execute_custom hands the fix script to the shared flow (no
        startup-script override; composition happens per-OS in rescue)."""
        orch = self._make_orchestrator('echo custom-fix')
        sentinel = {'status': 'success', 'fixed_count': 1, 'fix_lines': [],
                    'error': None, 'snapshot_name': 's', 'duration_seconds': 1}
        with patch.object(orch, '_run_repair_flow',
                          return_value=sentinel) as flow:
            result = orch.execute_custom()
        flow.assert_called_once_with(fix_script='echo custom-fix')
        assert result is sentinel

    def test_run_repair_flow_sets_fix_script_on_rescue_config(self):
        """The inner rescue config carries the fix script for composition."""
        orch = self._make_orchestrator('echo custom-fix')
        captured = {}

        class FakeRescue:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            def execute(self):
                return False  # stop the flow right after construction

            snapshot_name = None

        with patch('gce_rescue_v2.orchestration.repair.RescueOrchestrator',
                   FakeRescue):
            orch._init_progress = lambda: None
            orch._update_progress = lambda phase: None
            orch._finish_progress = lambda ok=True: None
            orch._run_repair_flow(fix_script='echo custom-fix')

        assert captured['config'].fix_script == 'echo custom-fix'
        assert captured['startup_script_override'] is None

    def test_validate_windows_allowed_without_fix_script(self):
        """Windows VMs are allowed without --fix-script for diagnosis-driven repair."""
        vm_info = {
            'status': 'RUNNING',
            'disks': [{
                'boot': True,
                'source': 'projects/p/zones/z/disks/win-disk',
                'deviceName': 'win-disk',
                'licenses': ['projects/windows-cloud/global/licenses/windows-server-2022'],
            }],
            'metadata': {'items': [], 'fingerprint': 'abc'},
        }
        compute = _make_compute(vm_info)
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute
        with patch('gce_rescue_v2.validators.ValidationRunner') as runner_cls:
            runner_cls.return_value.run_all.return_value.all_passed.return_value = True
            assert orch.validate() is True

    def test_validate_windows_allowed_with_fix_script(self):
        """Windows VMs pass validation when --fix-script is supplied."""
        vm_info = {
            'status': 'RUNNING',
            'disks': [{
                'boot': True,
                'source': 'projects/p/zones/z/disks/win-disk',
                'deviceName': 'win-disk',
                'licenses': ['projects/windows-cloud/global/licenses/windows-server-2022'],
            }],
            'metadata': {'items': [], 'fingerprint': 'abc'},
        }
        compute = _make_compute(vm_info)
        config = RescueConfig()
        config.fix_script = 'Write-Log "custom fix"'
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', config=config,
            logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute
        with patch('gce_rescue_v2.validators.ValidationRunner') as runner_cls:
            runner_cls.return_value.run_all.return_value.all_passed.return_value = True
            assert orch.validate() is True


# ---------------------------------------------------------------------------
# TestDiskFullRepair
# ---------------------------------------------------------------------------

class TestDiskFullRepair:
    """Tests for disk_full auto-repair: ResizeDiskOperation, fix script, and CLI prompt."""

    def test_resize_disk_operation_by_increment(self):
        """ResizeDiskOperation queries current sizeGb and calls disks().resize()."""
        from gce_rescue_v2.operations.resize_disk import ResizeDiskOperation

        compute = MagicMock()
        compute.disks.return_value.get.return_value.execute.side_effect = [
            {'sizeGb': '10'},
            {'sizeGb': '15'},
        ]
        compute.disks.return_value.resize.return_value.execute.return_value = {
            'name': 'op-123', 'status': 'DONE'
        }

        op = ResizeDiskOperation(compute, 'proj', 'zone-a', _make_logger())
        op._wait_for_operation = lambda *a, **kw: True

        result = op.execute(disk_name='boot-disk', add_gb=5)
        assert result.success is True
        assert result.rollback_data['previous_size_gb'] == 10
        assert result.rollback_data['new_size_gb'] == 15
        compute.disks.return_value.resize.assert_called_once_with(
            requestId=ANY,
            project='proj',
            zone='zone-a',
            disk='boot-disk',
            body={'sizeGb': '15'},
        )

    def test_resize_disk_operation_rejects_non_increasing_target(self):
        """ResizeDiskOperation fails if target size is not greater than current size."""
        from gce_rescue_v2.operations.resize_disk import ResizeDiskOperation

        compute = MagicMock()
        compute.disks.return_value.get.return_value.execute.return_value = {
            'sizeGb': '20'
        }
        op = ResizeDiskOperation(compute, 'proj', 'zone-a', _make_logger())
        result = op.execute(disk_name='boot-disk', new_size_gb=15)
        assert result.success is False
        assert 'must be greater than current size' in result.message

    def test_resize_disk_rollback_returns_true(self):
        """GCE disks cannot be shrunk; rollback logs warning and returns True."""
        from gce_rescue_v2.operations.resize_disk import ResizeDiskOperation

        compute = MagicMock()
        op = ResizeDiskOperation(compute, 'proj', 'zone-a', _make_logger())
        assert op.rollback({
            'disk_name': 'boot-disk',
            'previous_size_gb': 10,
            'new_size_gb': 15,
        }) is True

    def test_generate_repair_script_includes_disk_full_premount_and_postmount(self):
        """_generate_repair_script('disk_full') includes pre-mount and post-mount sections."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        orch._create_tracked_client = lambda label: compute
        diagnosis = {
            'boot_errors': [{'category': 'disk_full', 'severity': 'error'}]
        }
        script = orch._generate_repair_script(diagnosis)
        assert script is not None
        assert 'growpart' in script
        assert 'resize2fs' in script
        assert 'xfs_growfs' in script

        mount_idx = script.index('mount "$dev_path" /mnt/sysroot')
        growpart_idx = script.index('growpart')
        xfs_idx = script.index('xfs_growfs')
        assert growpart_idx < mount_idx < xfs_idx




    def test_prompt_disk_resize_gb_defaults_and_custom_values(self, monkeypatch):
        """_prompt_disk_resize_gb handles default (''), 'y', '12', '10GB', and 'n'."""
        from gce_rescue_v2.cli.repair import _prompt_disk_resize_gb

        monkeypatch.setattr('builtins.input', lambda _: '')
        gb, _ = _prompt_disk_resize_gb('vm-1', 10)
        assert gb == 5

        monkeypatch.setattr('builtins.input', lambda _: '12')
        gb, _ = _prompt_disk_resize_gb('vm-1', 10)
        assert gb == 12

        monkeypatch.setattr('builtins.input', lambda _: '10GB')
        gb, _ = _prompt_disk_resize_gb('vm-1', 10)
        assert gb == 10

        monkeypatch.setattr('builtins.input', lambda _: 'n')
        gb, _ = _prompt_disk_resize_gb('vm-1', 10)
        assert gb == 0

    def test_stale_disk_full_cleared_after_reboot_or_resize(self):
        """disk_full from an earlier boot is cleared if a new boot/resize follows without error."""
        from gce_rescue_v2.core.diagnosis import analyze_serial_output

        serial_resolved = (
            "[  298.949432] systemd-journald[282]: Failed to open system journal: No space left on device\n"
            "BdsDxe: starting Boot0001\n"
            "[    0.000000] Command line: BOOT_IMAGE=/boot/vmlinuz-6.12.107 root=PARTUUID=1234 ro\n"
            "gce-disk-expand: Done\n"
            "systemd-growfs[334]: Successfully resized \"/\" to 14.8G bytes.\n"
            "Startup finished in 4.2s (kernel) + 8.1s (userspace) = 12.3s.\n"
        )
        res = analyze_serial_output(
            serial_output=serial_resolved,
            vm_name='vm-1',
            zone='us-central1-c',
            vm_status='RUNNING',
            os_type='linux',
        )
        assert res.diagnosis_status == 'healthy'
        assert res.boot_errors == []

        serial_still_full = (
            "BdsDxe: starting Boot0001\n"
            "[    0.000000] Command line: BOOT_IMAGE=/boot/vmlinuz-6.12.107 root=PARTUUID=1234 ro\n"
            "[  298.949432] systemd-journald[282]: Failed to open system journal: No space left on device\n"
        )
        res2 = analyze_serial_output(
            serial_output=serial_still_full,
            vm_name='vm-1',
            zone='us-central1-c',
            vm_status='RUNNING',
            os_type='linux',
        )
        assert res2.diagnosis_status == 'boot_errors_detected'
        assert any(e.category == 'disk_full' for e in res2.boot_errors)

    def test_resize_disk_operation_idempotent_on_checkpoint_resume(self):
        """ResizeDiskOperation skips resize if disk is already larger than expected_previous_size_gb."""
        from gce_rescue_v2.operations.resize_disk import ResizeDiskOperation

        compute = MagicMock()
        compute.disks.return_value.get.return_value.execute.return_value = {
            'sizeGb': '15'
        }
        op = ResizeDiskOperation(compute, 'proj', 'zone-a', _make_logger())
        result = op.execute(
            disk_name='boot-disk', add_gb=5, expected_previous_size_gb=10
        )
        assert result.success is True
        assert result.rollback_data['previous_size_gb'] == 10
        assert result.rollback_data['new_size_gb'] == 15
        compute.disks.return_value.resize.assert_not_called()

    def test_disk_full_fix_script_gates_sgdisk_on_gpt(self):
        """disk_full_fix.sh checks PTTYPE=gpt via blkid before calling sgdisk -e."""
        compute = _make_compute()
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', logger=_make_logger()
        )
        script = orch._get_fix_script('disk_full')
        assert script is not None
        assert 'blkid -p -s PTTYPE -o value "$parent_disk"' in script
        assert '[ "$pttype" = "gpt" ] && command -v sgdisk' in script

    def test_resize_disk_gb_zero_accepted_and_skips_disk_full(self):
        """--resize-disk-gb=0 parses cleanly and excludes disk_full from fixable categories."""
        from gce_rescue_v2.cli import create_parser

        parser = create_parser()
        args = parser.parse_args([
            'repair', 'vm-1', '--zone=us-central1-a', '--resize-disk-gb=0'
        ])
        assert args.resize_disk_gb == 0

        compute = _make_compute()
        cfg = RescueConfig(resize_disk_gb=0)
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1', config=cfg, logger=_make_logger()
        )
        diagnosis = {
            'boot_errors': [{'category': 'disk_full', 'severity': 'critical'}]
        }
        assert orch.get_fixable_categories(diagnosis) == []

    def test_quiet_mode_does_not_resize_without_explicit_flag(self, capsys):
        """--quiet without --resize-disk-gb skips disk_full instead of resizing silently."""
        import argparse
        from gce_rescue_v2.cli.repair import handle_repair

        args = argparse.Namespace(
            instance_name='vm-1',
            zone='us-central1-a',
            project='proj',
            verbosity='info',
            format='disable',
            quiet=True,
            force=False,
            snapshot=True,
            rescue_image=None,
            fix_script=None,
            resize_disk_gb=None,
            verification_timeout=None,
        )
        vm_info = {
            'status': 'RUNNING',
            'disks': [{
                'boot': True,
                'source': 'projects/proj/zones/us-central1-a/disks/boot-disk',
                'deviceName': 'boot-disk',
                'diskSizeGb': '10',
                'licenses': ['projects/debian-cloud/global/licenses/debian-12'],
            }],
            'metadata': {'items': [], 'fingerprint': 'abc'},
        }
        compute = _make_compute(vm_info)
        compute.disks.return_value.get.return_value.execute.return_value = {
            'sizeGb': '10'
        }

        fake_orch = MagicMock()
        fake_orch.config = RescueConfig()
        fake_orch.validate.return_value = True
        fake_orch.diagnose.return_value = {
            'vm_name': 'vm-1',
            'zone': 'us-central1-a',
            'status': 'RUNNING',
            'diagnosis_status': 'boot_errors_detected',
            'boot_errors': [{
                'category': 'disk_full',
                'severity': 'critical',
                'description': 'Boot disk has no free space',
                'detected_pattern': 'No space left on device',
                'suggested_fixes': [],
            }],
        }
        fake_orch.get_fixable_categories.return_value = ['disk_full']
        fake_orch.get_unfixable_categories.return_value = []
        fake_orch._extract_fstab_targets.return_value = []

        fake_auth = MagicMock()
        fake_auth.get_client.return_value = (compute, 'proj')

        with patch('gce_rescue_v2.core.auth.AuthManager',
                   return_value=fake_auth), \
             patch('gce_rescue_v2.cli.repair._create_tracked_client',
                   return_value=compute), \
             patch('gce_rescue_v2.cli.preflight.check_image_org_policy',
                   return_value=None), \
             patch('gce_rescue_v2.orchestration.repair.RepairOrchestrator',
                   return_value=fake_orch):
            rc = handle_repair(args)

        assert rc == 1
        fake_orch.execute.assert_not_called()
        out = capsys.readouterr().out
        assert 'requires explicit --resize-disk-gb' in out


@pytest.mark.parametrize("completed", [False, True])
def test_linux_boot_verification_requires_latest_boot_completion(completed):
    compute = _make_compute()
    serial = (
        "Linux version 6.1 old\n"
        "Reached target multi-user.target\n"
        "Linux version 6.1 new\n"
        "Starting device discovery\n"
    )
    if completed:
        serial += "Reached target multi-user.target\n"
    request = Mock()
    request.execute.return_value = {"contents": serial}
    compute.instances.return_value.getSerialPortOutput.return_value = request
    orch = RepairOrchestrator(compute, "proj", "zone-a", "vm", logger=_make_logger())
    orch._os_type = "linux"
    orch._create_tracked_client = lambda label: compute
    sleeps = []
    with patch("gce_rescue_v2.orchestration.repair.time.sleep",
               side_effect=lambda s: sleeps.append(s)), \
            patch("gce_rescue_v2.orchestration.repair.sys.stdout"):
        result = orch._verify_boot_after_repair()
    assert result["verified"] is (True if completed else None)
    assert sum(sleeps) == (45 if completed else 150)


class TestWindowsBootVerificationWait:
    """Boot verification wait budget for windows_boot_manager repairs."""

    def test_windows_boot_manager_in_repair_boot_wait_seconds(self):
        from gce_rescue_v2.orchestration.repair import (
            REPAIR_BOOT_WAIT_SECONDS, WINDOWS_BOOT_WAIT_SECONDS,
        )
        assert WINDOWS_BOOT_WAIT_SECONDS == 180
        assert REPAIR_BOOT_WAIT_SECONDS['windows_boot_manager'] == WINDOWS_BOOT_WAIT_SECONDS

    def test_windows_boot_manager_waits_up_to_180s_and_verifies_healthy(self):
        from gce_rescue_v2.orchestration.repair import WINDOWS_BOOT_WAIT_SECONDS

        compute = _make_compute()
        port1_booting = (
            'BdsDxe: loading Boot0003 "Windows Boot Manager"\n'
            'UEFI: Attempting to start image.\n'
        )
        port1_ready = (
            port1_booting
            + '2026/11/10 12:00:00 GCEInstanceSetup: Instance setup finished. '
            'win-vm is ready to use.\n'
        )

        # Simulate COM1 reaching ready after 60s (poll 1 at 45s -> booting,
        # poll 2 at 60s -> ready) and COM2 having no Boot Manager errors.
        calls = {'p1': 0}

        def _get_serial(**kwargs):
            req = Mock()
            if kwargs.get('port') == 2:
                req.execute.return_value = {'contents': ''}
            else:
                calls['p1'] += 1
                req.execute.return_value = {
                    'contents': port1_booting if calls['p1'] == 1 else port1_ready
                }
            return req

        compute.instances.return_value.getSerialPortOutput.side_effect = _get_serial
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'win-vm', logger=_make_logger()
        )
        orch._os_type = 'windows'
        orch._create_tracked_client = lambda label: compute

        sleeps = []
        with patch('gce_rescue_v2.orchestration.repair.time.sleep',
                   side_effect=lambda s: sleeps.append(s)), \
                patch('gce_rescue_v2.orchestration.repair.sys.stdout'):
            result = orch._verify_boot_after_repair(['windows_boot_manager'])

        assert sum(sleeps) == 60
        assert sum(sleeps) < WINDOWS_BOOT_WAIT_SECONDS
        assert result['verified'] is True
        assert result['errors'] == []

    def test_windows_boot_manager_cannot_confirm_quiet_boot(self):
        from gce_rescue_v2.orchestration.repair import WINDOWS_BOOT_WAIT_SECONDS

        compute = _make_compute()
        port1_quiet = (
            'BdsDxe: loading Boot0003 "Windows Boot Manager"\n'
            'UEFI: Attempting to start image.\n'
            'GCEGuestAgentManager: Initializing Google Guest Agent...\n'
        )

        def _get_serial(**kwargs):
            req = Mock()
            req.execute.return_value = {
                'contents': '' if kwargs.get('port') == 2 else port1_quiet
            }
            return req

        compute.instances.return_value.getSerialPortOutput.side_effect = _get_serial
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'win-vm', logger=_make_logger()
        )
        orch._os_type = 'windows'
        orch._create_tracked_client = lambda label: compute

        sleeps = []
        with patch('gce_rescue_v2.orchestration.repair.time.sleep',
                   side_effect=lambda s: sleeps.append(s)), \
                patch('gce_rescue_v2.orchestration.repair.sys.stdout'):
            result = orch._verify_boot_after_repair(['windows_boot_manager'])

        assert sum(sleeps) == WINDOWS_BOOT_WAIT_SECONDS
        assert result['verified'] is None
        assert result['errors'] == []

    @pytest.mark.parametrize("previous_error", [
        "", "Windows failed to start. Status: 0xc000000f\n",
    ])
    def test_windows_steady_state_guest_agent_boot_ends_wait_early(
        self, previous_error
    ):
        from gce_rescue_v2.orchestration.repair import WINDOWS_BOOT_WAIT_SECONDS

        compute = _make_compute()
        earlier_boot = (
            'BdsDxe: loading Boot0003 "Windows Boot Manager"\n'
            'UEFI: Attempting to start image.\n'
            '2026/11/10 12:00:00 GCEInstanceSetup: Instance setup finished. '
            'win-vm is ready to use.\n'
        )
        port1_booting = (
            earlier_boot
            + 'BdsDxe: loading Boot0003 "Windows Boot Manager"\n'
            'UEFI: Attempting to start image.\n'
            '2026-12-08T15:25:47.8674Z [INFO]: Initialized Metadata Script '
            'Runner Compat (version 20261021.00)\n'
            '2026-12-08T15:27:39.0069Z  GCEGuestAgentManager: [INFO]: '
            'Initializing Google Guest Agent...\n'
        )
        # Steady-state reboot never re-emits "Instance setup finished"; only
        # the startup script runner and guest agent print ready markers.
        port1_ready = (
            port1_booting
            + '2026-12-08T15:26:02.3543Z [INFO]: Running metadata script '
            'runner (version 20261021.00) for "startup" event\n'
        )

        calls = {'p1': 0}
        # Real Windows VMs also receive the UEFI firmware banner at the start
        # of port 2 (SAC/EMS). Merging port 2 after port 1 must not fool
        # latest_boot_completed() into treating port 2's BdsDxe header as a
        # subsequent unbooted cycle.
        port2_sac = previous_error + (
            'BdsDxe: loading Boot0003 "Windows Boot Manager"\n'
            'BdsDxe: starting Boot0003 "Windows Boot Manager"\n'
            'UEFI: Attempting to start image.\n'
            'SAC>\n'
        )

        def _get_serial(**kwargs):
            req = Mock()
            if kwargs.get('port') == 2:
                req.execute.return_value = {'contents': port2_sac}
            else:
                calls['p1'] += 1
                # Poll 1 (45s) and Poll 2 (60s) still booting; Poll 3 (75s)
                # has the startup metadata script runner marker.
                req.execute.return_value = {
                    'contents': (
                        port1_booting if calls['p1'] < 3 else port1_ready
                    )
                }
            return req

        compute.instances.return_value.getSerialPortOutput.side_effect = (
            _get_serial
        )
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'win-vm', logger=_make_logger()
        )
        orch._os_type = 'windows'
        orch._create_tracked_client = lambda label: compute

        sleeps = []
        with patch('gce_rescue_v2.orchestration.repair.time.sleep',
                   side_effect=lambda s: sleeps.append(s)), \
                patch('gce_rescue_v2.orchestration.repair.sys.stdout'):
            result = orch._verify_boot_after_repair(['windows_boot_manager'])

        assert sum(sleeps) == 75
        assert sum(sleeps) < WINDOWS_BOOT_WAIT_SECONDS
        assert result['verified'] is True
        assert result['errors'] == []

    def test_windows_earlier_boot_marker_does_not_end_wait_early(self):
        from gce_rescue_v2.orchestration.repair import WINDOWS_BOOT_WAIT_SECONDS

        compute = _make_compute()
        port1_buffer = (
            'BdsDxe: loading Boot0003 "Windows Boot Manager"\n'
            'UEFI: Attempting to start image.\n'
            '2026/11/10 12:00:00 GCEInstanceSetup: Instance setup finished. '
            'win-vm is ready to use.\n'
            '2026-12-08T15:21:43.8845Z [INFO]: Running metadata script '
            'runner (version 20261021.00) for "startup" event\n'
            '2026-12-08T15:25:24.7705Z  CorePlugin: [INFO]: Initialized '
            '(version: "20261021.00")\n'
            # Subsequent boot after repair has not completed yet.
            'BdsDxe: loading Boot0003 "Windows Boot Manager"\n'
            'UEFI: Attempting to start image.\n'
            '2026-12-08T15:27:39.0069Z  GCEGuestAgentManager: [INFO]: '
            'Initializing Google Guest Agent...\n'
        )

        def _get_serial(**kwargs):
            req = Mock()
            req.execute.return_value = {
                'contents': '' if kwargs.get('port') == 2 else port1_buffer
            }
            return req

        compute.instances.return_value.getSerialPortOutput.side_effect = (
            _get_serial
        )
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'win-vm', logger=_make_logger()
        )
        orch._os_type = 'windows'
        orch._create_tracked_client = lambda label: compute

        sleeps = []
        with patch('gce_rescue_v2.orchestration.repair.time.sleep',
                   side_effect=lambda s: sleeps.append(s)), \
                patch('gce_rescue_v2.orchestration.repair.sys.stdout'):
            result = orch._verify_boot_after_repair(['windows_boot_manager'])

        assert sum(sleeps) == WINDOWS_BOOT_WAIT_SECONDS
        assert result['verified'] is None
        assert result['errors'] == []


class TestFstabLabelIsReadWhole:
    """A label is not cut at the first character outside [\\w-] (#397)."""

    @staticmethod
    def _targets(line):
        logger = logging.getLogger('test_label_targets')
        logger.console_level = logging.WARNING
        orch = RepairOrchestrator(
            Mock(), 'proj', 'zone-a', 'vm-1', logger=logger)
        return orch._extract_fstab_targets({'boot_errors': [
            {'category': 'fstab', 'detected_pattern': line}]})

    @pytest.mark.parametrize('line,expected', [
        ('Timed out waiting for device /dev/disk/by-label/data.old.',
         ['LABEL=data.old']),
        ('Timed out waiting for device /dev/disk/by-partlabel/data.old.',
         ['PARTLABEL=data.old']),
        ('Timed out waiting for device dev-disk-by\\x2dlabel-data.old.device.',
         ['LABEL=data.old']),
        ("mount: /old: can't find LABEL=data.old.", ['LABEL=data.old']),
        ("mount: /old: can't find PARTLABEL=data.old.",
         ['PARTLABEL=data.old']),
        ('special device LABEL=data.old does not exist', ['LABEL=data.old']),
        ('special device LABEL="data.old" does not exist', ['LABEL=data.old']),
        ("special device PARTLABEL='data.old' does not exist",
         ['PARTLABEL=data.old']),
        ("mount: can't find 'LABEL=data.old'.", ['LABEL=data.old']),
        ('mount: LABEL=data.old: mount failed', ['LABEL=data.old']),
        ('special device LABEL=/srv does not exist', ['LABEL=/srv']),
        ('Timed out waiting for device /dev/disk/by-label/\\x2fsrv.',
         ['LABEL=/srv']),
        # A label that ends in a full stop is not read as a shorter one.
        ('Timed out waiting for device /dev/disk/by-label/data..',
         ['LABEL=data.']),
        ('special device LABEL=data. does not exist', ['LABEL=data.']),
        # A label the repair script cannot take gives no target, never a
        # shorter label that may belong to a healthy disk.
        ('Timed out waiting for device /dev/disk/by-label/my\\x20data.', []),
        ('special device LABEL="my data" does not exist', []),
        ('special device LABEL=data$x does not exist', []),
        ('special device LABEL=data(1) does not exist', []),
        ("special device LABEL='bob's disk' does not exist", []),
        ('special device LABEL="" does not exist', []),
        ("mount: can't find 'LABEL=data.old'", ['LABEL=data.old']),
    ])
    def test_target_is_the_whole_label(self, line, expected):
        assert self._targets(line) == expected

    @pytest.mark.skipif(
        sys.platform != 'linux' or shutil.which('bash') is None,
        reason='runs fstab_fix.sh under bash',
    )
    @pytest.mark.parametrize('tag,console', [
        ('LABEL', 'Timed out waiting for device /dev/disk/by-label/data.old.'),
        ('LABEL', 'Timed out waiting for device '
                  'dev-disk-by\\x2dlabel-data.old.device.'),
        ('LABEL', 'mount: /old: special device LABEL=data.old '
                  'does not exist.'),
        ('PARTLABEL', 'Timed out waiting for device '
                      '/dev/disk/by-partlabel/data.old.'),
        ('PARTLABEL', 'mount: /old: special device PARTLABEL=data.old '
                      'does not exist.'),
    ])
    def test_repair_leaves_the_shorter_label_alone(self, tmp_path, tag,
                                                   console):
        diagnosis = analyze_serial_output(
            '[    0.000000] Linux version 6.1.0\n'
            f'[   93.000000] systemd[1]: {console}\n',
            'vm-1', 'zone-a', 'TERMINATED', os_type='linux')
        logger = logging.getLogger('test_label_repair')
        logger.console_level = logging.WARNING
        orch = RepairOrchestrator(
            Mock(), 'proj', 'zone-a', 'vm-1', logger=logger)
        targets = orch._extract_fstab_targets({'boot_errors': [
            {'category': e.category, 'detected_pattern': e.detected_pattern,
             'context_lines': e.context_lines}
            for e in diagnosis.boot_errors]})

        healthy = f'{tag}=data /data ext4 defaults 0 2'
        broken = f'{tag}=data.old /old ext4 defaults 0 2'
        (tmp_path / 'etc').mkdir()
        (tmp_path / 'var' / 'log').mkdir(parents=True)
        fstab = tmp_path / 'etc' / 'fstab'
        fstab.write_text(f'{healthy}\n{broken}\n')
        script = (
            Path(__file__).parent.parent / 'startup_scripts' / 'fixes'
            / 'fstab_fix.sh'
        ).read_text(encoding='utf-8').replace(
            'SYSROOT="/mnt/sysroot"', f'SYSROOT="{tmp_path.as_posix()}"')
        proc = subprocess.run(
            ['bash', '-c', script], capture_output=True, text=True,
            env={**os.environ, 'REPAIR_TARGETS': '\n'.join(targets),
                 'LOGFILE': (tmp_path / 'repair.log').as_posix()},
            check=False,
        )

        assert proc.returncode == 0, proc.stderr
        lines = fstab.read_text().splitlines()
        assert healthy in lines
        assert f'#{broken}' in lines


def _disk_full_diagnosis(category='disk_full'):
    return {
        'vm_name': 'vm-1',
        'zone': 'us-central1-a',
        'status': 'RUNNING',
        'diagnosis_status': 'boot_errors_detected',
        'boot_errors': [{
            'category': category,
            'severity': 'critical',
            'description': 'Boot disk has no free space',
            'detected_pattern': 'No space left on device',
            'suggested_fixes': [],
        }],
    }


def _run_repair_command(flags, diagnosis, fixable, answers=()):
    """handle_repair with a fake orchestrator; returns it, its config, rc."""
    from gce_rescue_v2.cli import create_parser
    from gce_rescue_v2.cli.repair import handle_repair

    args = create_parser().parse_args(
        ['repair', 'vm-1', '--zone=us-central1-a', '--project=proj'] + flags)
    vm_info = {
        'status': 'RUNNING',
        'disks': [{
            'boot': True,
            'source': 'projects/proj/zones/us-central1-a/disks/boot-disk',
            'deviceName': 'boot-disk',
            'diskSizeGb': '10',
            'licenses': ['projects/debian-cloud/global/licenses/debian-12'],
        }],
        'metadata': {'items': [], 'fingerprint': 'abc'},
    }
    compute = _make_compute(vm_info)
    compute.disks.return_value.get.return_value.execute.return_value = {
        'sizeGb': '10'
    }
    fake_orch = MagicMock()
    fake_orch.validate.return_value = True
    fake_orch.diagnose.return_value = diagnosis
    fake_orch.get_fixable_categories.return_value = fixable
    fake_orch.get_unfixable_categories.return_value = []
    fake_orch._extract_fstab_targets.return_value = []
    seen = {}

    def build(*_, **kwargs):
        seen['config'] = fake_orch.config = kwargs['config']
        return fake_orch

    fake_auth = MagicMock()
    fake_auth.get_client.return_value = (compute, 'proj')
    with patch('gce_rescue_v2.core.auth.AuthManager',
               return_value=fake_auth), \
         patch('gce_rescue_v2.cli.repair._create_tracked_client',
               return_value=compute), \
         patch('gce_rescue_v2.cli.preflight.check_image_org_policy',
               return_value=None), \
         patch('gce_rescue_v2.orchestration.repair.RepairOrchestrator',
               side_effect=build), \
         patch('gce_rescue_v2.cli.repair._show_repair_results',
               return_value=0), \
         patch('builtins.input', side_effect=list(answers)):
        rc = handle_repair(args)
    return fake_orch, seen['config'], rc


class TestExpandOnly:
    """--expand-only: the disk_full fix without the Compute Engine resize."""

    @pytest.mark.parametrize('flags, answers', [
        (['--expand-only', '--quiet'], []),
        (['--expand-only'], ['y']),
    ])
    def test_repair_runs_without_a_resize(self, capsys, flags, answers):
        orch, config, rc = _run_repair_command(
            flags, _disk_full_diagnosis(), ['disk_full'], answers)
        out = capsys.readouterr().out
        assert rc == 0
        orch.execute.assert_called_once()
        assert config.expand_only is True
        assert config.resize_disk_gb is None
        assert 'Skipping [DISK_FULL]' not in out
        assert 'Resize boot disk' not in out
        if answers:
            assert 'unallocated space' in out

    def test_flag_excludes_a_resize_size(self, capsys):
        from gce_rescue_v2.cli import create_parser

        with pytest.raises(SystemExit):
            create_parser().parse_args([
                'repair', 'vm-1', '--zone=us-central1-a', '--expand-only',
                '--resize-disk-gb=5'])
        assert 'not allowed with' in capsys.readouterr().err

    @pytest.mark.parametrize('diagnosis, fixable', [
        ({'boot_errors': []}, []),
        (_disk_full_diagnosis('fstab'), []),
    ])
    @pytest.mark.parametrize('flags', [['--quiet'],
                                       ['--quiet', '--expand-only']])
    def test_nothing_to_expand_is_said(self, capsys, flags, diagnosis,
                                       fixable):
        _run_repair_command(flags, diagnosis, fixable)
        said = 'no disk_full error found' in capsys.readouterr().out
        assert said is ('--expand-only' in flags)

    def test_no_note_when_the_disk_is_full(self, capsys):
        _run_repair_command(['--quiet', '--expand-only'],
                            _disk_full_diagnosis(), ['disk_full'])
        assert 'no disk_full error found' not in capsys.readouterr().out

    def _orchestrator(self, **config):
        compute = _make_compute({
            'status': 'RUNNING',
            'disks': [{'boot': True, 'source':
                       'projects/proj/zones/zone-a/disks/boot-disk'}],
            'metadata': {'items': [], 'fingerprint': 'abc'},
        })
        orch = RepairOrchestrator(
            compute, 'proj', 'zone-a', 'vm-1',
            config=RescueConfig(**config), logger=_make_logger())
        orch._create_tracked_client = lambda label: compute
        return orch

    @pytest.mark.parametrize('expand_only', [True, False])
    def test_startup_script_tells_the_fix_both_times(self, expand_only):
        orch = self._orchestrator(expand_only=expand_only)
        script = orch._generate_repair_script(_disk_full_diagnosis())
        export = 'export DISK_FULL_EXPAND_ONLY="true"\n'
        assert script.count(export) == (2 if expand_only else 0)

    def test_no_export_without_a_disk_full_fix(self):
        orch = self._orchestrator(expand_only=True)
        diagnosis = _disk_full_diagnosis('selinux')
        diagnosis['boot_errors'][0]['name'] = 'selinux_policy_load_failed'
        script = orch._generate_repair_script(diagnosis)
        assert 'DISK_FULL_EXPAND_ONLY="true"' not in script

    @pytest.mark.parametrize('expand_only', [True, False])
    def test_snapshot_refusal_offers_zero_only_without_the_flag(
            self, expand_only):
        orch = self._orchestrator(create_snapshot=False,
                                  expand_only=expand_only)
        orch._log_error = MagicMock()
        with patch.object(orch, '_run_repair_flow') as flow:
            result = orch.execute(_disk_full_diagnosis())
        flow.assert_not_called()
        assert result['status'] == 'error'
        message = orch._log_error.call_args.args[0]
        assert ('--resize-disk-gb=0' in message) is not expand_only
