"""Diagnosis keeps the newest match, and every distinct fstab match of the latest boot."""

import logging
from unittest.mock import Mock

from gce_rescue_v2.core.diagnosis import analyze_serial_output
from gce_rescue_v2.orchestration.repair import RepairOrchestrator

_UUID_A = '6c78e5d3-3672-4c05-8f65-fe4b9c1233a7'
_UUID_B = '0a1b2c3d-1111-2222-3333-444455556666'
_ESC_A = _UUID_A.replace('-', '\\x2d')
_ESC_B = _UUID_B.replace('-', '\\x2d')
_PAD = 'systemd[1]: Reached target Basic System.\n' * 3


def _analyze(serial, status='TERMINATED'):
    return analyze_serial_output(serial, 'vm-1', 'zone-a', status)


def _diagnosis_dict(result):
    return {'boot_errors': [
        {'category': e.category, 'detected_pattern': e.detected_pattern,
         'context_lines': e.context_lines, 'name': e.name}
        for e in result.boot_errors
    ]}


def _targets(result):
    logger = logging.getLogger('test_latest_match')
    logger.console_level = logging.WARNING
    orch = RepairOrchestrator(Mock(), 'proj', 'zone-a', 'vm-1', logger=logger)
    return orch._extract_fstab_targets(_diagnosis_dict(result))


def _two_device_timeouts(first='A', second='B'):
    esc = {'A': _ESC_A, 'B': _ESC_B}
    return (
        f"[  95.1] systemd[1]: Timed out waiting for device "
        f"dev-disk-by\\x2duuid-{esc[first]}.device.\n"
        + "[  95.15] systemd[1]: Starting Network Manager...\n" * 3 +
        f"[  95.2] systemd[1]: Timed out waiting for device "
        f"dev-disk-by\\x2duuid-{esc[second]}.device.\n"
        "You are in emergency mode. After logging in, type \"journalctl -xb\".\n"
        "Give root password for maintenance\n"
    )


class TestFstabCollectsEveryDeviceOfLatestBoot:

    def test_two_device_timeouts_in_one_boot_are_both_reported(self):
        result = _analyze(_PAD + _two_device_timeouts())
        patterns = [e.detected_pattern for e in result.boot_errors
                    if e.name == 'fstab_device_timeout']
        assert len(patterns) == 2
        assert any(_ESC_A in p for p in patterns)
        assert any(_ESC_B in p for p in patterns)

    def test_two_device_timeouts_are_both_repair_targets(self):
        targets = _targets(_analyze(_PAD + _two_device_timeouts()))
        assert f'UUID={_UUID_A}' in targets
        assert f'UUID={_UUID_B}' in targets

    def test_same_device_repeated_is_reported_once(self):
        serial = _PAD + _two_device_timeouts('A', 'A')
        result = _analyze(serial)
        timeouts = [e for e in result.boot_errors
                    if e.name == 'fstab_device_timeout']
        assert len(timeouts) == 1
        assert _targets(result) == [f'UUID={_UUID_A}']

    def test_emergency_mode_stays_a_single_untargeted_finding(self):
        """Without any specific cause the several emergency lines stay one finding."""
        serial = (_PAD + "You are in emergency mode.\n"
                  "Give root password for maintenance\n"
                  "Entering emergency mode.\n")
        result = _analyze(serial)
        assert [e.name for e in result.boot_errors] == ['fstab_emergency_mode']

    def test_fstab_entry_from_an_earlier_boot_is_not_a_target(self):
        old_boot = (
            "[    0.000000] Linux version 5.10.0-21-cloud-amd64 (debian)\n"
            + _two_device_timeouts('A', 'A'))
        new_boot = (
            "[    0.000000] Linux version 5.10.0-21-cloud-amd64 (debian)\n"
            + _PAD + _two_device_timeouts('B', 'B'))
        result = _analyze(old_boot + new_boot)
        targets = _targets(result)
        assert targets == [f'UUID={_UUID_B}']
        assert all(_ESC_A not in e.detected_pattern for e in result.boot_errors)

    def test_without_match_in_latest_boot_newest_earlier_match_is_kept(self):
        serial = (
            "[    0.000000] Linux version 5.10.0-21-cloud-amd64 (debian)\n"
            + _two_device_timeouts('A', 'B')
            + "[    0.000000] Linux version 5.10.0-21-cloud-amd64 (debian)\n"
            + _PAD)
        result = _analyze(serial)
        timeouts = [e for e in result.boot_errors
                    if e.name == 'fstab_device_timeout']
        assert len(timeouts) == 1
        assert _ESC_B in timeouts[0].detected_pattern


class TestNewestMatchAcrossExpressions:

    def test_current_disk_full_not_hidden_by_older_line_of_other_expression(self):
        """An old ENOSPC line matched by the first expression used to win
        over the current ext4 error and the reboot marker then cleared it."""
        serial = (
            "[  242.1] systemd-journald[312]: Failed to write entry, "
            "ignoring: No space left on device\n"
            "[    0.000000] Linux version 5.10.0-21-cloud-amd64 (debian)\n"
            "[   30.5] Started Journal Service.\n"
            "[   52.8] EXT4-fs warning (device sda1): ext4_dx_add_entry:2: "
            "Directory index full, no space left (ENOSPC)\n"
        )
        result = _analyze(serial, status='RUNNING')
        assert result.diagnosis_status == 'boot_errors_detected'
        finding = next(e for e in result.boot_errors
                       if e.name == 'disk_full_no_space')
        assert 'EXT4-fs warning' in finding.detected_pattern

    def test_same_line_prefers_the_earlier_listed_expression(self):
        """The specific escaped form is listed before the loose dev-\\w+ one."""
        serial = _PAD + (
            f"systemd[1]: Timed out waiting for device "
            f"dev-disk-by\\x2duuid-{_ESC_A}.device.\n")
        result = _analyze(serial)
        finding = next(e for e in result.boot_errors
                       if e.name == 'fstab_device_timeout')
        assert _ESC_A in finding.detected_pattern


_FILLER = "[  96.0] systemd[1]: Starting Network Manager...\n" * 4


class TestFstabDependencyAndMountFailures:

    def test_two_failed_mounts_are_two_repair_targets(self):
        serial = (
            _PAD + "[DEPEND] Dependency failed for /mnt/a.\n" + _FILLER
            + "[DEPEND] Dependency failed for /mnt/b.\n" + _FILLER)
        result = _analyze(serial)
        deps = [e for e in result.boot_errors
                if e.name == 'fstab_dependency_failed']
        assert len(deps) == 2
        targets = _targets(result)
        assert '/mnt/a' in targets
        assert '/mnt/b' in targets

    def test_cut_short_matches_of_different_lines_are_not_merged(self):
        """'Dependency failed for /m' is the same text for both lines."""
        serial = (
            _PAD + "[DEPEND] Dependency failed for /mnt/a.\r\n" + _FILLER
            + "[DEPEND] Dependency failed for /mnt/b.\n"
            + "[DEPEND] Dependency failed for /mnt/b.  \n")
        result = _analyze(serial)
        deps = [e for e in result.boot_errors
                if e.name == 'fstab_dependency_failed']
        assert len(deps) == 2

    def test_two_failed_mounts_are_two_mount_failed_findings(self):
        serial = (
            _PAD + "[FAILED] Failed to mount /mnt/a.\n" + _FILLER
            + "[FAILED] Failed to mount /mnt/b.\n" + _FILLER)
        result = _analyze(serial)
        failed = [e.detected_pattern for e in result.boot_errors
                  if e.name == 'fstab_mount_failed']
        assert len(failed) == 2
        assert any('/mnt/a' in p for p in failed)
        assert any('/mnt/b' in p for p in failed)

    def test_retries_of_one_mount_are_one_finding(self):
        """Each retry logs a new PID; the newest one is kept."""
        serial = _PAD + ''.join(
            f"[  {pid}.0] mount[{pid}]: /mnt/a: mount failed\n" + _FILLER
            for pid in (810, 811, 812))
        failed = [e.detected_pattern for e in _analyze(serial).boot_errors
                  if e.name == 'fstab_mount_failed']
        assert failed == ['mount[812]: /mnt/a: mount failed']

    def test_root_cause_still_drops_the_generic_symptoms(self):
        serial = (
            _PAD + "[DEPEND] Dependency failed for /mnt/a.\n" + _FILLER
            + "[DEPEND] Dependency failed for /mnt/b.\n"
            + "[FAILED] Failed to mount /mnt/a.\n" + _FILLER
            + _two_device_timeouts('A', 'A'))
        names = [e.name for e in _analyze(serial).boot_errors]
        assert 'fstab_dependency_failed' not in names
        assert 'fstab_mount_failed' not in names
        assert 'fstab_device_timeout' in names

    def test_emergency_and_fsck_stay_single_findings(self):
        serial = (
            _PAD + "You are in emergency mode.\n" + _FILLER
            + "Entering emergency mode.\n" + _FILLER
            + "systemd-fsck[210]: fsck failed with exit status 4\n" + _FILLER
            + "systemd-fsck[211]: FILE SYSTEM CHECK FAILED\n")
        names = [e.name for e in _analyze(serial).boot_errors]
        assert names.count('fstab_emergency_mode') <= 1
        assert names.count('fstab_fsck_failed') == 1
