"""
Unit tests for Windows VM support.

Tests:
1. OS detection for Windows VMs
2. OS detection for Linux VMs
3. Correct startup script selection
4. Correct rescue image selection
"""

import re
from pathlib import Path
from unittest.mock import Mock, patch
import pytest

from gce_rescue_v2.core.config import OS_TYPE_LINUX, OS_TYPE_WINDOWS, RescueConfig
from gce_rescue_v2.utils.os_detection import detect_os_type, get_os_display_name

_WINDOWS_MOUNT_SCRIPT = (
    Path(__file__).parent.parent / 'startup_scripts' / 'rescue_mount_windows.ps1'
)
_BCD_FIX_SCRIPT = (
    Path(__file__).parent.parent / 'startup_scripts' / 'fixes' / 'windows_bcd_fix.ps1'
)

LINUX_BOOT_DISK = {
    'boot': True,
    'source': '/projects/p/zones/z/disks/linux-disk',
    'deviceName': 'linux-disk',
    'licenses': ['projects/debian-cloud/global/licenses/debian-12'],
}
WINDOWS_FEATURE = {'guestOsFeatures': [{'type': 'WINDOWS'}]}
WINDOWS_LICENSE = {'licenses': [
    'projects/windows-cloud/global/licenses/windows-server-2022-dc']}


class TestOSDetection:
    """Tests for OS detection functionality."""

    def test_detect_linux_default(self):
        """Linux should be default when no Windows indicators present."""
        vm = {
            'disks': [
                {'boot': True, 'source': '/projects/p/zones/z/disks/my-disk'}
            ]
        }
        assert detect_os_type(vm) == OS_TYPE_LINUX

    def test_detect_windows_guest_os_features(self):
        """Windows should be detected via guestOsFeatures."""
        vm = {
            'disks': [
                {
                    'boot': True,
                    'source': '/projects/p/zones/z/disks/windows-disk',
                    'guestOsFeatures': [
                        {'type': 'UEFI_COMPATIBLE'},
                        {'type': 'WINDOWS'}
                    ]
                }
            ]
        }
        assert detect_os_type(vm) == OS_TYPE_WINDOWS

    def test_detect_windows_license(self):
        """Windows should be detected via license URL."""
        vm = {
            'disks': [
                {
                    'boot': True,
                    'source': '/projects/p/zones/z/disks/windows-disk',
                    'licenses': [
                        'https://compute.googleapis.com/compute/v1/projects/windows-cloud/global/licenses/windows-server-2022'
                    ]
                }
            ]
        }
        assert detect_os_type(vm) == OS_TYPE_WINDOWS

    def test_detect_windows_source_image(self):
        """Windows should be detected via source image name."""
        vm = {
            'disks': [
                {
                    'boot': True,
                    'source': '/projects/windows-cloud/zones/z/disks/windows-server-2022'
                }
            ]
        }
        assert detect_os_type(vm) == OS_TYPE_WINDOWS

    @pytest.mark.parametrize('source', [
        '/projects/p/zones/z/disks/windows-exporter',
        '/projects/windows-tools/zones/z/disks/web-1',
    ])
    def test_license_wins_over_windows_in_the_disk_path(self, source):
        """Users choose the disk and project names, not the license."""
        vm = {'disks': [{**LINUX_BOOT_DISK, 'source': source}]}
        assert detect_os_type(vm) == OS_TYPE_LINUX

    @pytest.mark.parametrize('data_first', [False, True])
    @pytest.mark.parametrize('data_disk', [WINDOWS_FEATURE, WINDOWS_LICENSE])
    def test_windows_data_disk_on_linux_vm(self, data_disk, data_first):
        """The boot disk decides, whatever else is attached (#381)."""
        disks = [LINUX_BOOT_DISK, {'boot': False, **data_disk}]
        if data_first:
            disks.reverse()
        assert detect_os_type({'disks': disks}) == OS_TYPE_LINUX

    @pytest.mark.parametrize('data_first', [False, True])
    @pytest.mark.parametrize('boot_disk', [WINDOWS_FEATURE, WINDOWS_LICENSE])
    def test_linux_data_disk_on_windows_vm(self, boot_disk, data_first):
        disks = [{'boot': True, **boot_disk},
                 {**LINUX_BOOT_DISK, 'boot': False}]
        if data_first:
            disks.reverse()
        assert detect_os_type({'disks': disks}) == OS_TYPE_WINDOWS

    @pytest.mark.parametrize('win_disk', [WINDOWS_FEATURE, WINDOWS_LICENSE])
    def test_all_disks_are_checked_without_a_boot_flag(self, win_disk):
        linux_disk = {'licenses': LINUX_BOOT_DISK['licenses']}
        assert detect_os_type(
            {'disks': [linux_disk, win_disk]}) == OS_TYPE_WINDOWS
        assert detect_os_type({'disks': [linux_disk]}) == OS_TYPE_LINUX

    def test_get_os_display_name(self):
        """Display names should be human-readable."""
        assert get_os_display_name(OS_TYPE_WINDOWS) == "Windows"
        assert get_os_display_name(OS_TYPE_LINUX) == "Linux"


class TestRescueOrchestratorWindows:
    """Tests for Windows handling in rescue orchestrator."""

    def test_windows_uses_powershell_script_key(self):
        """Windows VMs should use windows-startup-script-ps1 metadata key."""
        from gce_rescue_v2.orchestration.rescue import RescueOrchestrator

        mock_compute = Mock()
        mock_compute.instances().get().execute.return_value = {
            'disks': [
                {
                    'boot': True,
                    'source': '/projects/p/zones/z/disks/win-disk',
                    'deviceName': 'win-disk',
                    'guestOsFeatures': [{'type': 'WINDOWS'}]
                }
            ]
        }

        orchestrator = RescueOrchestrator(
            compute=mock_compute,
            project='test-project',
            zone='us-central1-a',
            vm_name='windows-vm',
            config=RescueConfig(),
            logger=None
        )

        orchestrator._get_original_disk_info()
        assert orchestrator.os_type == OS_TYPE_WINDOWS

    def test_linux_uses_startup_script_key(self):
        """Linux VMs should use startup-script metadata key."""
        from gce_rescue_v2.orchestration.rescue import RescueOrchestrator

        mock_compute = Mock()
        mock_compute.instances().get().execute.return_value = {
            'disks': [
                {
                    'boot': True,
                    'source': '/projects/p/zones/z/disks/linux-disk',
                    'deviceName': 'linux-disk'
                }
            ]
        }

        orchestrator = RescueOrchestrator(
            compute=mock_compute,
            project='test-project',
            zone='us-central1-a',
            vm_name='linux-vm',
            config=RescueConfig(),
            logger=None
        )

        orchestrator._get_original_disk_info()
        assert orchestrator.os_type == OS_TYPE_LINUX

    @pytest.mark.parametrize('data_first', [False, True])
    def test_windows_data_disk_keeps_the_linux_rescue(self, data_first):
        """A Linux VM is rescued as Linux with a Windows data disk (#381)."""
        from gce_rescue_v2.orchestration.rescue import RescueOrchestrator

        disks = [LINUX_BOOT_DISK, {
            'boot': False,
            'source': '/projects/p/zones/z/disks/win-data',
            'deviceName': 'win-data',
            **WINDOWS_FEATURE, **WINDOWS_LICENSE}]
        if data_first:
            disks.reverse()
        mock_compute = Mock()
        mock_compute.instances().get().execute.return_value = {'disks': disks}
        orchestrator = RescueOrchestrator(
            compute=mock_compute, project='test-project', zone='us-central1-a',
            vm_name='linux-vm', config=RescueConfig(), logger=None)

        orchestrator._get_original_disk_info()
        assert orchestrator.os_type == OS_TYPE_LINUX
        assert orchestrator.original_disk_name == 'linux-disk'
        script = orchestrator._generate_startup_script()
        assert script.startswith('#!/bin/bash')

    def test_windows_in_the_disk_name_keeps_the_linux_rescue(self):
        from gce_rescue_v2.orchestration.rescue import RescueOrchestrator

        mock_compute = Mock()
        mock_compute.instances().get().execute.return_value = {'disks': [{
            **LINUX_BOOT_DISK,
            'source': '/projects/p/zones/z/disks/windows-exporter',
            'deviceName': 'windows-exporter'}]}
        orchestrator = RescueOrchestrator(
            compute=mock_compute, project='test-project', zone='us-central1-a',
            vm_name='windows-exporter', config=RescueConfig(), logger=None)

        orchestrator._get_original_disk_info()
        assert orchestrator.os_type == OS_TYPE_LINUX
        script = orchestrator._generate_startup_script()
        assert script.startswith('#!/bin/bash')


class TestRestoreOrchestratorWindows:
    """Tests for Windows handling in restore orchestrator."""

    def test_clean_metadata_removes_windows_keys(self):
        """Restore removes the script key a Windows rescue sets, not the other one."""
        from gce_rescue_v2.orchestration.restore import RestoreOrchestrator

        mock_compute = Mock()
        mock_compute.instances().get().execute.return_value = {
            'metadata': {
                'items': [
                    {'key': 'rescue-mode', 'value': '123456'},
                    {'key': 'windows-startup-script-ps1', 'value': '# script'},
                    {'key': 'startup-script', 'value': 'set by the user'},
                    {'key': 'rescue-original-disk', 'value': 'my-disk'},
                    {'key': 'rescue-os-type', 'value': 'windows'},
                    {'key': 'user-data', 'value': 'keep-this'}
                ]
            },
            'disks': []
        }

        orchestrator = RestoreOrchestrator(
            compute=mock_compute,
            project='test-project',
            zone='us-central1-a',
            vm_name='test-vm',
            logger=None
        )

        clean_items = orchestrator._get_clean_metadata()

        # Should only keep non-rescue metadata
        keys = [item['key'] for item in clean_items]
        assert 'user-data' in keys
        assert 'rescue-mode' not in keys
        assert 'windows-startup-script-ps1' not in keys
        assert 'startup-script' in keys
        assert 'rescue-original-disk' not in keys
        assert 'rescue-os-type' not in keys


class TestConfigWindows:
    """Tests for Windows configuration settings."""

    def test_config_has_windows_settings(self):
        """RescueConfig should have Windows-specific settings."""
        config = RescueConfig()

        assert hasattr(config, 'windows_rescue_image_family')
        assert hasattr(config, 'windows_rescue_image_project')
        assert hasattr(config, 'windows_rescue_disk_size_gb')

        # Windows disk should be larger than Linux
        assert config.windows_rescue_disk_size_gb > config.rescue_disk_size_gb

    def test_windows_image_settings(self):
        """Windows image settings should be correct."""
        config = RescueConfig()

        assert config.windows_rescue_image_family == 'windows-2022'
        assert config.windows_rescue_image_project == 'windows-cloud'
        assert config.windows_rescue_disk_size_gb == 50
        assert config.disk_create_timeout == 600


class TestWindowsGuidCollisionPrevention:
    """Issue #126 is PREVENTED, not repaired: the orchestrator rescues with a
    different image family than the target's, so the GPT disk GUID collision
    (which makes Windows regenerate the target's GUID and invalidate its BCD)
    never happens. The mount script keeps GUID-change detection as a tripwire
    and warns loudly - it must never rewrite the BCD automatically (unsafe on
    BitLocker disks; drops custom BCD entries)."""

    def _script(self) -> str:
        return _WINDOWS_MOUNT_SCRIPT.read_text(encoding='utf-8')

    def _orchestrator(self):
        from gce_rescue_v2.orchestration.rescue import RescueOrchestrator
        orch = RescueOrchestrator(
            compute=Mock(), project='p', zone='z', vm_name='vm',
            config=RescueConfig(), logger=None
        )
        orch.original_disk_name = 'win-disk'
        return orch

    def _tracked(self, source_image, family):
        tracked = Mock()
        tracked.disks().get().execute.return_value = {'sourceImage': source_image}
        tracked.images().get().execute.return_value = {'family': family}
        return tracked

    # --- orchestrator: family auto-selection (the prevention) ---

    def test_same_family_target_selects_alternate(self):
        orch = self._orchestrator()
        tracked = self._tracked(
            'projects/windows-cloud/global/images/windows-server-2022-dc-v1',
            'windows-2022'
        )
        with patch.object(orch, '_create_tracked_compute', return_value=tracked):
            assert orch._select_windows_rescue_family() == 'windows-2019'

    def test_different_family_target_keeps_configured(self):
        orch = self._orchestrator()
        tracked = self._tracked(
            'projects/windows-cloud/global/images/windows-server-2019-dc-v1',
            'windows-2019'
        )
        with patch.object(orch, '_create_tracked_compute', return_value=tracked):
            assert orch._select_windows_rescue_family() == 'windows-2022'

    def test_2019_configured_alternates_to_2022(self):
        from gce_rescue_v2.orchestration.rescue import RescueOrchestrator
        assert RescueOrchestrator._alternate_windows_family('windows-2019') == 'windows-2022'
        assert RescueOrchestrator._alternate_windows_family('windows-2022') == 'windows-2019'
        assert RescueOrchestrator._alternate_windows_family('windows-2025') == 'windows-2019'

    def test_custom_image_without_family_keeps_configured(self):
        orch = self._orchestrator()
        tracked = self._tracked(
            'projects/my-proj/global/images/golden-win', ''
        )
        with patch.object(orch, '_create_tracked_compute', return_value=tracked):
            assert orch._select_windows_rescue_family() == 'windows-2022'

    def test_lookup_failure_keeps_configured(self):
        orch = self._orchestrator()
        tracked = Mock()
        tracked.disks().get().execute.side_effect = Exception('api down')
        with patch.object(orch, '_create_tracked_compute', return_value=tracked):
            assert orch._select_windows_rescue_family() == 'windows-2022'

    # --- mount script: detection stays, automatic repair is gone ---

    def test_guid_captured_before_online(self):
        text = self._script()
        # The pre-online capture must precede the Set-Disk online call.
        capture = text.index('$originalGuid = (Get-Disk')
        online = text.index('Set-Disk -Number $disk.Number -IsOffline $false')
        assert capture < online, "GUID must be captured before the disk is onlined"

    def test_guid_never_restored(self):
        # Writing the old GUID back recreates the live collision (rescue disk
        # still online) and Windows re-resolves it later (live-tested).
        assert '-Guid $originalGuid' not in self._script()

    def test_change_detection_feeds_warning(self):
        text = self._script()
        assert 'if ($currentGuid -ne $originalGuid)' in text
        assert '$guidChangedDisks += $disk.Number' in text
        assert 'foreach ($diskNumber in $guidChangedDisks)' in text

    def test_no_automatic_bcd_rewrite(self):
        # Reviewer-agreed (#149): never rewrite the BCD automatically - it can
        # push BitLocker disks into recovery and drops custom BCD entries.
        text = self._script()
        assert 'BCD Realignment' not in text
        assert '/f UEFI' not in text
        assert 'Remove-PartitionAccessPath' not in text  # no temp ESP mounting

    def test_warning_names_the_consequence_and_remediation(self):
        text = self._script()
        assert 'may NOT BOOT after restore' in text
        # Remediation must reference only what ships with this branch: the
        # manual bcdboot command, plus the tracking issue for the bundled
        # script (#150) - not a script file that is not in the repo.
        assert 'bcdboot <windows-drive>:\\Windows' in text
        assert '#150' in text
        assert 'windows_bcd_fix.ps1' not in text
        assert 'BitLocker' in text

    def test_references_issue_126(self):
        assert '#126' in self._script()


class TestWindowsBcdFixScript:
    """The canned BCD-repair fix script (--fix-script) must honor the repair
    marker protocol, rebuild the BCD from the offline install via bcdboot,
    and be included in built wheel distributions."""

    def _script(self) -> str:
        return _BCD_FIX_SCRIPT.read_text(encoding='utf-8')

    def test_script_exists(self):
        assert _BCD_FIX_SCRIPT.exists()

    def test_emits_result_and_fixed_line_markers(self):
        text = self._script()
        assert 'GCE-REPAIR-RESULT:' in text
        assert 'GCE-REPAIR-LINE:[FIXED]' in text

    def test_single_result_emission_block(self):
        """SUCCESS / NO_ISSUES / FAILED are mutually exclusive branches at the
        end - exactly one result marker fires per run."""
        text = self._script()
        assert 'GCE-REPAIR-RESULT:SUCCESS:$Fixes' in text
        assert 'GCE-REPAIR-RESULT:NO_ISSUES:0' in text
        assert 'GCE-REPAIR-RESULT:FAILED:$FixReason' in text
        marker = text.index('Single result-emission point')
        for match in re.finditer(r'GCE-REPAIR-RESULT:', text):
            assert match.start() > marker

    def test_never_calls_exit(self):
        # 'exit' would abort the composed startup script before the completion
        # marker. Ignore comment lines and quoted strings.
        for line in self._script().splitlines():
            code = line.split('#', 1)[0]
            code = re.sub(r'"[^"]*"', '""', code)
            code = re.sub(r"'[^']*'", "''", code)
            assert not re.search(r'\bexit\b', code), f"must not call exit: {line!r}"

    def test_uses_bcdboot_offline_and_checks_exit_code(self):
        text = self._script()
        assert 'bcdboot.exe' in text
        assert '/s $bootDrive /f UEFI' in text
        assert '/s $bootDrive /f BIOS' in text
        assert '$_.IsActive' in text
        assert '$bootPartition = $windowsPartition' in text
        assert '$LASTEXITCODE' in text
        for line in text.splitlines():
            code = line.split('#', 1)[0]
            if '/f BIOS' in code:
                assert '/s $bootDrive' in code, f'BIOS bcdboot missing /s: {line!r}'

    def test_locates_windows_by_config_hive_and_validates_filesystems(self):
        text = self._script()
        assert 'Windows\\System32\\config\\SYSTEM' in text
        assert 'NTFS|ReFS' in text
        assert 'FAT32' in text

    def test_free_drive_letter_scans_d_through_z_ps51_compatible(self):
        text = self._script()
        assert 'function Get-FreeDriveLetter' in text
        assert "[int][char]'D'..[int][char]'Z'" in text
        # Windows PowerShell 5.1 rejects character range syntax 'D'..'Z'
        assert "'D'..'Z'" not in text

    def test_backs_up_existing_bcd_and_handles_missing_store(self):
        text = self._script()
        assert 'Test-Path $bcdPath' in text
        assert 'Test-Path $backupPath' in text
        assert '.gce-repair-backup' in text

    def test_preserves_existing_backup_and_aborts_on_backup_failure(self):
        text = self._script()
        assert 'Keeping existing BCD backup' in text
        assert '[System.IO.File]::Copy($bcdPath, $backupPath, $false)' in text
        assert 'Could not back up existing BCD store' in text
        assert '-Force -ErrorAction SilentlyContinue' not in text
        backup_section = text[text.index('$isBcdStore'):text.index('# 3. Run bcdboot.exe')]
        assert '-Force' not in backup_section
        assert 'SilentlyContinue' not in backup_section
        assert backup_section.index('Could not back up existing BCD store') > backup_section.index(
            'backed up to ${backupPath}'
        )

    def test_releases_temp_esp_letter(self):
        assert 'Remove-PartitionAccessPath' in self._script()

    def test_flushes_boot_partition_before_releasing_temp_letter(self):
        text = self._script()
        assert 'Write-VolumeCache -DriveLetter $bootLetter' in text
        bcdboot_pos = text.index('bcdboot.exe')
        flush_pos = text.index('Write-VolumeCache -DriveLetter $bootLetter')
        release_pos = text.rindex('Remove-PartitionAccessPath')
        assert bcdboot_pos < flush_pos < release_pos

    def test_refuses_bitlocker_locked_volumes(self):
        text = self._script()
        assert 'BitLocker-locked' in text
        assert 'manage-bde -unlock' in text

    def test_bitlocker_detection_never_assumes_tools(self):
        assert 'Get-Command manage-bde.exe' in self._script()

    def test_locked_volume_heuristic_is_filesystem_based(self):
        assert "FileSystemType -eq 'Unknown'" in self._script()

    def test_documents_custom_entry_scope(self):
        text = self._script()
        assert 'migrates entries' in text
        assert 'BCD.gce-repair-backup' in text
        assert 'custom BCD entries' in text

    def test_uses_lf_line_endings(self):
        assert b'\r' not in _BCD_FIX_SCRIPT.read_bytes()

    def test_composes_cleanly_with_windows_mount_script(self):
        from gce_rescue_v2.orchestration.compose import (
            RESCUE_COMPLETE_MARKER, compose_startup_script_windows,
        )
        base = _WINDOWS_MOUNT_SCRIPT.read_text(encoding='utf-8')
        fix = self._script()
        combined = compose_startup_script_windows(base, [fix])
        bcd_pos = combined.index('bcdboot.exe')
        complete_pos = combined.index(f'Write-Log "{RESCUE_COMPLETE_MARKER}"')
        assert bcd_pos < complete_pos

    def test_packaged_in_wheel_configs_and_gitattributes(self):
        repo_root = Path(__file__).resolve().parents[2]
        setup_py = (repo_root / 'setup.py').read_text(encoding='utf-8')
        pyproject = (repo_root / 'gce_rescue_v2' / 'pyproject.toml').read_text(
            encoding='utf-8'
        )
        gitattributes = (repo_root / '.gitattributes').read_text(encoding='utf-8')
        assert 'startup_scripts/fixes/*.ps1' in setup_py
        assert 'startup_scripts/fixes/*.ps1' in pyproject
        assert '*.ps1 text eol=lf' in gitattributes


_SAFE_MODE_FIX_SCRIPT = (
    Path(__file__).parent.parent
    / 'startup_scripts'
    / 'fixes'
    / 'windows_safe_mode_fix.ps1'
)


class TestWindowsSafeModeFixScript:
    """The canned Safe-Mode + SAC/Boot-EMS fix script (--fix-script) must
    honor the repair marker protocol, configure safeboot/bootems/ems via
    bcdedit.exe /store, and compose cleanly with rescue_mount_windows.ps1."""

    def _script(self) -> str:
        return _SAFE_MODE_FIX_SCRIPT.read_text(encoding='utf-8')

    def test_script_exists(self):
        assert _SAFE_MODE_FIX_SCRIPT.exists()

    def test_emits_result_and_fixed_line_markers(self):
        text = self._script()
        assert 'GCE-REPAIR-RESULT:' in text
        assert 'GCE-REPAIR-LINE:[FIXED]' in text
        assert 'GCE-REPAIR-LINE:[INFO]' in text
        assert 'bcdedit /deletevalue {default} safeboot' in text

    def test_single_result_emission_block(self):
        text = self._script()
        assert 'GCE-REPAIR-RESULT:SUCCESS:$Fixes' in text
        assert 'GCE-REPAIR-RESULT:NO_ISSUES:0' in text
        assert 'GCE-REPAIR-RESULT:FAILED:$FixReason' in text
        marker = text.index('Single result-emission point')
        for match in re.finditer(r'GCE-REPAIR-RESULT:', text):
            assert match.start() > marker

    def test_never_calls_exit(self):
        for line in self._script().splitlines():
            code = line.split('#', 1)[0]
            code = re.sub(r'"[^"]*"', '""', code)
            code = re.sub(r"'[^']*'", "''", code)
            assert not re.search(r'\bexit\b', code), f"must not call exit: {line!r}"

    def test_sets_safeboot_bootems_and_ems_offline(self):
        text = self._script()
        assert 'bcdedit.exe' in text
        assert '/store $bcdPath /set "{default}" safeboot network' in text
        assert '/store $bcdPath /set "{bootmgr}" bootems Yes' in text
        assert '/store $bcdPath /set "{default}" ems Yes' in text
        assert '.gce-safe-mode-backup' in text
        assert '.gce-repair-backup' not in text
        assert text.index('Write-VolumeCache -DriveLetter $bootLetter') < text.rindex(
            'Remove-PartitionAccessPath'
        )

    def test_preserves_existing_backup_and_aborts_on_backup_failure(self):
        text = self._script()
        assert 'Test-Path $backupPath' in text
        assert 'Keeping existing BCD backup' in text
        assert '[System.IO.File]::Copy($bcdPath, $backupPath, $false)' in text
        assert 'Could not back up existing BCD store' in text
        assert '-Force -ErrorAction SilentlyContinue' not in text
        backup_section = text[text.index('$backupPath ='):text.index('# 3. Configure Safe Mode')]
        assert '-Force' not in backup_section
        assert 'SilentlyContinue' not in backup_section
        assert backup_section.index('Could not back up existing BCD store') > backup_section.index(
            'backed up to ${backupPath}'
        )

    def test_refuses_bitlocker_and_uses_lf_line_endings(self):
        text = self._script()
        assert 'BitLocker-locked' in text
        assert 'manage-bde -unlock' in text
        assert b'\r' not in _SAFE_MODE_FIX_SCRIPT.read_bytes()

    def test_composes_cleanly_with_windows_mount_script(self):
        from gce_rescue_v2.orchestration.compose import (
            RESCUE_COMPLETE_MARKER, compose_startup_script_windows,
        )
        base = _WINDOWS_MOUNT_SCRIPT.read_text(encoding='utf-8')
        fix = self._script()
        combined = compose_startup_script_windows(base, [fix])
        bcdedit_pos = combined.index('bcdedit.exe')
        complete_pos = combined.index(f'Write-Log "{RESCUE_COMPLETE_MARKER}"')
        assert bcdedit_pos < complete_pos
