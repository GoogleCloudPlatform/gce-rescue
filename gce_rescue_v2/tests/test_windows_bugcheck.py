"""Tests for the windows_bugcheck diagnose category.

windows_bugcheck detects Windows kernel STOP errors (bugchecks / BSOD) on the
serial console. Every pattern is os-scoped to Windows and detect-only. These
tests verify the YAML loads with the right flags, that each regex matches a
realistic Windows STOP snippet, and — critically — that no regex fires on a
healthy Windows boot, a Linux emergency-mode buffer, or our own rescue-mode
script output.
"""

from pathlib import Path
import re

import pytest
import yaml

from gce_rescue_v2.core.diagnosis import (
    BOOT_ERROR_PATTERNS,
    analyze_serial_output,
)
from gce_rescue_v2.core import fix_catalog

CATEGORY = 'windows_bugcheck'
YAML_PATH = (
    Path(__file__).parent.parent
    / 'core' / 'diagnose_rules' / 'windows_bugcheck.yaml'
)

# --- Negative fixtures (must never match a windows_bugcheck regex) ---------

# Verbatim live GCE Windows Server 2022 port 2 captures (EMS enabled).
LIVE_BSOD_0X7B_PORT2 = (
    '   <?xml> <BP>\n'
    '<INSTANCE CLASSNAME="BLUESCREEN">\n'
    '<PROPERTY NAME="STOPCODE" TYPE="string"><VALUE>"0x7B"</VALUE></PROPERTY>'
    '<machine-info>\n'
    '<name>WIN-TEOBPH38E3F</name>\n'
    '<guid>80e7e92a-247e-f960-7af0-015d3af6a8d6</guid>\n'
    '<processor-architecture>AMD64</processor-architecture>\n'
    '<os-version>10.0</os-version>\n'
    '<os-build-number>20348</os-build-number>\n'
    '<os-product>Windows Server Datacenter</os-product>\n'
    '<os-service-pack>None</os-service-pack>\n'
    '</machine-info>\n\n'
    '</INSTANCE>\n'
    '</BP> \n'
    '!SAC>\n'
    'INACCESSIBLE_BOOT_DEVICE\n\n\n'
    '0xFFFF818250006838\n'
    '0xFFFFFFFFC0000034\n'
    '0x0000000000000000\n'
    '0x0000000000000001\n'
)

LIVE_BSOD_0XDEADDEAD_PORT2 = (
    '   <?xml> <BP>\n'
    '<INSTANCE CLASSNAME="BLUESCREEN">\n'
    '<PROPERTY NAME="STOPCODE" TYPE="string">'
    '<VALUE>"0xDEADDEAD"</VALUE></PROPERTY><machine-info>\n'
    '<name>WIN-TEOBPH38E3F</name>\n'
    '<guid>80e7e92a-247e-f960-7af0-015d3af6a8d6</guid>\n'
    '<processor-architecture>AMD64</processor-architecture>\n'
    '<os-version>10.0</os-version>\n'
    '<os-build-number>20348</os-build-number>\n'
    '<os-product>Windows Server Datacenter</os-product>\n'
    '<os-service-pack>None</os-service-pack>\n'
    '</machine-info>\n\n'
    '</INSTANCE>\n'
    '</BP> \n'
    '!SAC>\n'
    '0xdeaddead\n\n'
    '0x0000000000000000\n'
    '0x0000000000000000\n'
    '0x0000000000000000\n'
    '0x0000000000000000\n\n'
    '  5% 100%\n'
)

LIVE_PVPANIC_PORT1 = (
    'Dumping stack trace: \n'
    '0xFFFFF803348A17DF (pvpanic.sys+0x17DF)\n'
    '0xFFFFF803348A16EB (pvpanic.sys+0x16EB)\n'
    '0xFFFFF8032D958E63 (ntoskrnl.exe+0x558E63)\n'
    'Current Process: powershell.exe\n'
)

# Healthy Windows Server 2022 GCE boot: firmware BdsDxe lines (which print
# the literal "Windows Boot Manager"), GCEGuestAgent output, and benign
# warnings containing the words error/failed/Offline/not found.
HEALTHY_WINDOWS = (
    'BdsDxe: loading Boot0003 "Windows Boot Manager" from '
    'HD(2,GPT,CA3FEE5F,0x8000,0x32000)/\\EFI\\Microsoft\\Boot\\bootmgfw.efi\n'
    'UEFI: Attempting to start image.\n'
    '2026-07-10T10:39:01.2353Z  GCEGuestAgentManager: [INFO]: Initializing '
    'Google Guest Agent...\n'
    'CorePlugin: [WARNING]: Failed to find previous certificate with error: '
    'unable to find certificate: Cannot find object or property.\n'
    'CorePlugin: [WARNING]: ... The system cannot find the file specified.\n'
    '2026/07/10 10:40:15 GCEInstanceSetup: Instance setup finished. '
    'rb-win is ready to use.\n'
)

# A broken *Linux* boot (systemd emergency mode) — windows patterns must be
# inert against it even though it is a genuine failure buffer.
LINUX_EMERGENCY = (
    '[    5.123456] systemd[1]: Failed to mount /boot.\n'
    'You are in emergency mode. After logging in, type "journalctl -xb".\n'
    'Give root password for maintenance (or press Control-D to continue):\n'
    '[   10.001] EXT4-fs (sda1): Remounting filesystem read-only\n'
)

# Our own rescue-mode PowerShell startup script output.
RESCUE_MARKERS = (
    '[INFO]: Metadata key("windows-startup-script-ps1"), '
    'command("powershell.exe"): === GCE Rescue Mode - Windows ===\n'
    'Target drive letter: D:\n'
    'Status: Offline\n'
    'Bringing disk online...\n'
    'Created new user: rescue_admin\n'
    'GCE-RESCUE-COMPLETE\n'
    '=== Startup script completed successfully ===\n'
)

NEGATIVE_FIXTURES = {
    'healthy_windows': HEALTHY_WINDOWS,
    'linux_emergency': LINUX_EMERGENCY,
    'rescue_markers': RESCUE_MARKERS,
}


def _bugcheck_patterns():
    return [p for p in BOOT_ERROR_PATTERNS if p.category == CATEGORY]


class TestWindowsBugcheckYaml:
    """The YAML loads with the flags the engine + fix_catalog require."""

    def test_yaml_loads_and_is_scoped_to_windows(self):
        patterns = _bugcheck_patterns()
        assert patterns, "windows_bugcheck category produced no patterns"
        assert all(p.os == 'windows' for p in patterns)

    def test_is_detect_only(self):
        patterns = _bugcheck_patterns()
        assert all(p.detect_only for p in patterns)
        # detect_only categories must NOT survive boot success by default.
        assert all(not p.survives_boot_success for p in patterns)

    def test_all_patterns_critical(self):
        # Every bugcheck is boot/OS-fatal, so all are critical severity.
        assert all(p.severity == 'critical' for p in _bugcheck_patterns())

    def test_pattern_name_prefix_convention(self):
        assert all(
            p.name.startswith('windows_bugcheck_')
            for p in _bugcheck_patterns()
        )

    def test_auto_repair_false_and_has_fix_guidance(self):
        data = yaml.safe_load(YAML_PATH.read_text(encoding='utf-8'))
        assert data['auto_repair'] is False
        assert data['detect_only'] is True
        assert data.get('fix_guidance')

    def test_not_in_auto_repair_catalog_but_is_detect_only(self):
        # Guards the fix_catalog/diagnosis detect-only parity contract.
        assert CATEGORY not in fix_catalog.SUPPORTED_FIX_CATEGORIES
        assert CATEGORY in fix_catalog.DETECT_ONLY_CATEGORIES


class TestWindowsBugcheckPositiveMatches:
    """Each pattern matches a realistic Windows STOP snippet."""

    # (pattern_name, matching snippet). Both the bugcheck-name form and the
    # STOP-code form are exercised where the pattern carries both.
    POSITIVE_CASES = [
        (
            'windows_bugcheck_inaccessible_boot_device',
            'A problem has been detected...\n'
            '*** STOP: 0x0000007B (0xFFFFF880009A97E8)\n'
            'INACCESSIBLE_BOOT_DEVICE\n',
        ),
        (
            'windows_bugcheck_unmountable_boot_volume',
            'STOP: 0x000000ED UNMOUNTABLE_BOOT_VOLUME\n',
        ),
        (
            'windows_bugcheck_critical_process_died',
            'Your PC ran into a problem. Stop code: CRITICAL_PROCESS_DIED\n',
        ),
        (
            'windows_bugcheck_system_thread_exception',
            'STOP: 0x1000007E SYSTEM_THREAD_EXCEPTION_NOT_HANDLED '
            '(0xFFFFFFFFC0000005, ..., nvlddmkm.sys)\n',
        ),
        (
            'windows_bugcheck_generic',
            'A problem has been detected and Windows has been shut down '
            'to prevent damage to your computer.\n',
        ),
    ]

    @pytest.mark.parametrize('name,snippet', POSITIVE_CASES)
    def test_pattern_matches_failure_snippet(self, name, snippet):
        pattern = next(p for p in _bugcheck_patterns() if p.name == name)
        matched = any(
            re.search(rx, snippet, re.MULTILINE | re.IGNORECASE)
            for rx in pattern.patterns
        )
        assert matched, f"{name} did not match its failure snippet"

    def test_stop_code_form_matches_lowercase_hex(self):
        # Serial output renders codes lowercase; the engine matches
        # case-insensitively, so the STOP-code regex must still fire.
        pattern = next(
            p for p in _bugcheck_patterns()
            if p.name == 'windows_bugcheck_inaccessible_boot_device'
        )
        snippet = 'stop: 0x0000007b\n'
        matched = any(
            re.search(rx, snippet, re.MULTILINE | re.IGNORECASE)
            for rx in pattern.patterns
        )
        assert matched

    def test_live_0x7b_ems_xml_matches_specific_and_generic(self):
        result = analyze_serial_output(
            LIVE_BSOD_0X7B_PORT2, 'win22', 'us-central1-a', 'RUNNING',
            os_type='windows',
        )
        names = {e.name for e in result.boot_errors}
        assert 'windows_bugcheck_inaccessible_boot_device' in names
        assert 'windows_bugcheck_generic' in names

    def test_live_0xdeaddead_ems_xml_matches_generic(self):
        # Regression: unpadded XML STOPCODE without a symbolic name must not
        # be misclassified as healthy on Windows Server 2022.
        result = analyze_serial_output(
            LIVE_BSOD_0XDEADDEAD_PORT2, 'win22', 'us-central1-a', 'RUNNING',
            os_type='windows',
        )
        assert result.diagnosis_status == 'boot_errors_detected'
        names = {e.name for e in result.boot_errors}
        assert 'windows_bugcheck_generic' in names

    def test_live_pvpanic_port1_matches_generic(self):
        result = analyze_serial_output(
            LIVE_PVPANIC_PORT1, 'win22', 'us-central1-a', 'RUNNING',
            os_type='windows',
        )
        assert result.diagnosis_status == 'boot_errors_detected'
        names = {e.name for e in result.boot_errors}
        assert 'windows_bugcheck_generic' in names

    def test_every_regex_matches_something(self):
        """Every individual regex across all windows_bugcheck patterns fires
        on at least one realistic fixture (no dead rules)."""
        fixtures = [
            LIVE_BSOD_0X7B_PORT2,
            LIVE_BSOD_0XDEADDEAD_PORT2,
            LIVE_PVPANIC_PORT1,
            'Your device ran into a problem and needs to restart.\n'
            '<PROPERTY NAME="STOPCODE" TYPE="string"><VALUE>"0xED"</VALUE></PROPERTY>\n'
            'UNMOUNTABLE_BOOT_VOLUME\n',
            'Your PC ran into a problem and needs to restart.\n'
            '<PROPERTY NAME="STOPCODE" TYPE="string"><VALUE>"0xEF"</VALUE></PROPERTY>\n'
            'CRITICAL_PROCESS_DIED\n',
            '<PROPERTY NAME="STOPCODE" TYPE="string"><VALUE>"0x7E"</VALUE></PROPERTY>\n'
            'SYSTEM_THREAD_EXCEPTION_NOT_HANDLED\n',
            '<INSTANCE CLASSNAME="BLUESCREEN"></INSTANCE>\n',
            'A problem has been detected and Windows has been shut down to '
            'prevent damage to your computer.\n'
            '*** STOP: 0x0000007B\nSTOP: 0x000000ED\nSTOP: 0x000000EF\n'
            'STOP: 0x1000007E\n',
        ]
        for p in _bugcheck_patterns():
            for rx in p.patterns:
                assert any(
                    re.search(rx, f, re.MULTILINE | re.IGNORECASE)
                    for f in fixtures
                ), f"Regex never matched any fixture in {p.name}: {rx}"


class TestWindowsBugcheckNoFalsePositives:
    """No pattern fires on healthy/foreign/rescue buffers."""

    def _all_regexes(self):
        rxs = []
        for p in _bugcheck_patterns():
            rxs.extend(p.patterns)
        return rxs

    @pytest.mark.parametrize('fixture_name', list(NEGATIVE_FIXTURES))
    def test_no_regex_matches_negative_fixture(self, fixture_name):
        buffer = NEGATIVE_FIXTURES[fixture_name]
        for rx in self._all_regexes():
            assert not re.search(rx, buffer, re.MULTILINE | re.IGNORECASE), (
                f"regex {rx!r} unexpectedly matched {fixture_name}"
            )


class TestWindowsBugcheckOsScoping:
    """End-to-end: the engine only surfaces these on Windows/unknown VMs."""

    BSOD = (
        'BdsDxe: starting Boot0001 "UEFI Google PersistentDisk"\n'
        'A problem has been detected and Windows has been shut down '
        'to prevent damage to your computer.\n'
        '*** STOP: 0x0000007B (0xFFFFF880009A97E8)\n'
        'INACCESSIBLE_BOOT_DEVICE\n'
    ) * 2  # pad past the 50-char guard, mimic a boot-loop buffer

    def _has_bugcheck(self, result):
        return any(e.category == CATEGORY for e in result.boot_errors)

    def test_detected_on_windows_vm(self):
        result = analyze_serial_output(
            self.BSOD, 'win-vm', 'zone-a', 'RUNNING', os_type='windows'
        )
        assert self._has_bugcheck(result)

    def test_skipped_on_linux_vm(self):
        result = analyze_serial_output(
            self.BSOD, 'lin-vm', 'zone-a', 'RUNNING', os_type='linux'
        )
        assert not self._has_bugcheck(result)

    def test_runs_on_unknown_os(self):
        # Degraded-permission path (os_type unknown) must still surface it.
        result = analyze_serial_output(
            self.BSOD, 'vm', 'zone-a', 'RUNNING', os_type='unknown'
        )
        assert self._has_bugcheck(result)

    def test_healthy_windows_boot_is_clean(self):
        result = analyze_serial_output(
            HEALTHY_WINDOWS, 'win-vm', 'zone-a', 'RUNNING', os_type='windows'
        )
        assert not self._has_bugcheck(result)
