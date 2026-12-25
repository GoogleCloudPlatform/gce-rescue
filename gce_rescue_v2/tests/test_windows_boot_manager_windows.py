"""Tests for the windows_boot_manager diagnose category (Windows, auto-repairable).

Verifies the YAML loads with the correct OS scope and flags, that every
regex fires on a realistic Windows Boot Manager failure snippet, and -
crucially - that no regex cross-fires on (i) a healthy GCE Windows boot,
(ii) a Linux emergency-mode buffer, or (iii) our own rescue-script output.
"""

import re

import pytest

from gce_rescue_v2.core.diagnosis import (
    BOOT_ERROR_PATTERNS,
    DETECT_ONLY_CATEGORIES,
    SURVIVES_BOOT_SUCCESS_CATEGORIES,
)
from gce_rescue_v2.core import fix_catalog

CATEGORY = 'windows_boot_manager'

# Mirror the engine: it strips ANSI escapes then matches every regex with
# re.MULTILINE | re.IGNORECASE (diagnosis.py analyze_serial_output).
_ANSI = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])|\r')


def _matches(regex: str, text: str) -> bool:
    """True if regex matches text the way the engine would."""
    stripped = _ANSI.sub('', text)
    return re.search(regex, stripped, re.MULTILINE | re.IGNORECASE) is not None


@pytest.fixture
def patterns():
    return [p for p in BOOT_ERROR_PATTERNS if p.category == CATEGORY]


@pytest.fixture
def regexes(patterns):
    return [r for p in patterns for r in p.patterns]


# --- Realistic failure fixtures --------------------------------------------

# Verbatim (ANSI-stripped) fragment of the observed 0xc000000e Boot Manager
# screen from rbwin-postrestore-serial.txt.
FAIL_0XC000000E = (
    "                            Windows Boot Manager                          "
    "Windows failed to start. A recent hardware or software change might be the"
    "cause. To fix the problem: "
    "1. Insert your Windows installation disc and restart your computer."
    "Status: 0xc000000e"
    "Info: A required device isn't connected or can't be accessed. "
    "ENTER=OS Selection                 ESC=UEFI Firmware Settings "
)

# Verbatim (ANSI-stripped) UEFI Server 2022 captures (win22-bcd-lab, ports 1 & 2,
# after removing EFI\Microsoft\Recovery\BCD fallback so Boot Manager halts).
# Note how OVMF ConOut ANSI cursor escapes concatenate tokens when stripped.
FAIL_0XC0000225 = (
    'Windows Boot Manager Windows failed to start. A recent hardware or '
    'software change might be thecause. To fix the problem: 1. Insert your '
    'Windows installation disc and restart your computer.2. Choose your '
    'language settings, and then click "Next."3. Click "Repair your '
    'computer."If you do not have this disc, contact your system '
    'administrator or computermanufacturer for assistance. '
    'File: \\Windows\\system32\\winload.efiStatus: 0xc0000225Info: '
    "The application or operating system couldn't be loaded because "
    'arequired file is missing or contains errors. '
    'ENTER=OS Selection ESC=Recovery'
)

FAIL_0XC000000F_WINLOAD = (
    'Windows Boot Manager Windows failed to start. A recent hardware or '
    'software change might be thecause. To fix the problem: 1. Insert your '
    'Windows installation disc and restart your computer.2. Choose your '
    'language settings, and then click "Next."3. Click "Repair your '
    'computer."If you do not have this disc, contact your system '
    'administrator or computermanufacturer for assistance. '
    'File: \\Windows\\system32\\winload.efiStatus: 0xc000000fInfo: '
    "The application or operating system couldn't be loaded because "
    'arequired file is missing or contains errors. '
    'ENTER=OS Selection ESC=Recovery'
)

FAIL_0XC000000F_BCD = (
    'Windows Boot Manager Windows failed to start. A recent hardware or '
    'software change might be thecause. To fix the problem: 1. Insert your '
    'Windows installation disc and restart your computer.2. Choose your '
    'language settings, and then click "Next."3. Click "Repair your '
    'computer."If you do not have this disc, contact your system '
    'administrator or computermanufacturer for assistance. '
    'File: \\EFI\\Microsoft\\Boot\\BCDStatus: 0xc000000fInfo: '
    'The Boot Configuration Data for your PC is missing or containserrors. '
    'ESC=UEFI Firmware Settings'
)

FAIL_0X8000002A_BCD = (
    'Windows Boot Manager Windows failed to start. A recent hardware or '
    'software change might be thecause. To fix the problem: 1. Insert your '
    'Windows installation disc and restart your computer.2. Choose your '
    'language settings, and then click "Next."3. Click "Repair your '
    'computer."If you do not have this disc, contact your system '
    'administrator or computermanufacturer for assistance. '
    'File: \\EFI\\Microsoft\\Boot\\BCDStatus: 0x8000002aInfo: '
    'The Boot Configuration Data for your PC is missing or containserrors. '
    'ESC=UEFI Firmware Settings'
)

FAIL_0XC0000034 = (
    'Windows Boot Manager Windows failed to start. A recent hardware or '
    'software change might be thecause. To fix the problem: 1. Insert your '
    'Windows installation disc and restart your computer.2. Choose your '
    'language settings, and then click "Next."3. Click "Repair your '
    'computer."If you do not have this disc, contact your system '
    'administrator or computermanufacturer for assistance. '
    'Status: 0xc0000034Info: An unexpected error has occurred. '
    'ESC=UEFI Firmware Settings'
)

# Verbatim port 2 capture from Legacy BIOS/MBR Server 2016 (win16-mbr-bcd-broken).
FAIL_0XC0000098_BIOS = (
    "Windows Boot Manager\n"
    "Windows failed to start. A recent hardware or software change might be the\n"
    "cause. To fix the problem:\n"
    "  1. Insert your Windows installation disc and restart your computer.\n"
    "  2. Choose your language settings, and then click \"Next.\"\n"
    "  3. Click \"Repair your computer.\"\n"
    "If you do not have this disc, contact your system administrator or computer\n"
    "manufacturer for assistance.\n"
    "    File: \\Boot\\BCD\n"
    "    Status: 0xc0000098\n"
    "    Info: The Boot Configuration Data file doesn't contain valid information\n"
    "          for an operating system.\n"
)

# Synthetic fixture for still-unverified 0xc000014c code.
FAIL_BCD_CORRUPT = (
    "Windows Boot Manager\n"
    "Windows failed to start.\n"
    "Status: 0xc000014c\n"
    "Info: The Boot Configuration Data file is missing some required "
    "information."
)

# Defensive fixture (GCE SeaBIOS emits 0 serial bytes when C:\bootmgr is missing).
FAIL_BOOTMGR_MISSING = "BOOTMGR is missing\nPress Ctrl+Alt+Del to restart"


# --- Negative fixtures (must NEVER match) ----------------------------------

# Healthy GCE Windows boot: contains "Windows Boot Manager" (BdsDxe), plus
# benign error/failed/not-found/Offline vocabulary from GCEGuestAgent.
HEALTHY_WINDOWS = (
    'BdsDxe: loading Boot0003 "Windows Boot Manager" from '
    'HD(2,GPT,CA3FEE5F,0x8000,0x32000)/\\EFI\\Microsoft\\Boot\\bootmgfw.efi\n'
    'UEFI: Attempting to start image.\n'
    'CSM BBS Table full.\n'
    '2026-07-10T10:39:01.2353Z  GCEGuestAgentManager: [INFO]: Initializing '
    'Google Guest Agent...\n'
    'CorePlugin: [WARNING]: Could not get previous serial number, will skip '
    'cleanup: The system cannot find the file specified.\n'
    'CorePlugin: [WARNING]: Failed to find previous certificate with error: '
    'Cannot find object or property.\n'
    '2026/07/10 10:40:15 GCEInstanceSetup: Instance setup finished. '
    'rb-win is ready to use.'
)

# Linux emergency-mode buffer.
LINUX_EMERGENCY = (
    "[   6.123456] systemd[1]: Failed to mount /home.\n"
    "You are in emergency mode. After logging in, type \"journalctl -xb\".\n"
    "[FAILED] Failed to mount /boot.\n"
    "Give root password for maintenance\n"
    "error: no such partition.\n"
    "Kernel panic - not syncing: VFS: Unable to mount root fs"
)

# Our own rescue-script output - note it logs the token "Status: Offline".
RESCUE_MARKERS = (
    '[INFO]: Metadata key("windows-startup-script-ps1"), '
    'command("powershell.exe"): === GCE Rescue Mode - Windows ===\n'
    'Target drive letter: D:\n'
    'Status: Offline\n'
    'Bringing disk online...\n'
    '=== Creating Rescue Admin Account ===\n'
    'Created new user: rescue_admin\n'
    'GCE-RESCUE-COMPLETE\n'
    '=== GCE Rescue Ready ==='
)


class TestYamlStructure:
    """Structural / metadata assertions for the shipped YAML."""

    def test_category_present(self, patterns):
        assert len(patterns) == 5

    def test_os_scope_is_windows(self, patterns):
        for p in patterns:
            assert p.os == 'windows', f"{p.name} is not scoped to windows"

    def test_names_prefixed(self, patterns):
        for p in patterns:
            assert p.name.startswith('windows_'), (
                f"Pattern '{p.name}' missing 'windows_' prefix"
            )

    def test_all_critical(self, patterns):
        for p in patterns:
            assert p.severity == 'critical'

    def test_all_have_inline_fixes(self, patterns):
        for p in patterns:
            assert len(p.fixes) > 0, f"Pattern '{p.name}' has no inline fixes"

    def test_auto_repair_enabled(self):
        # windows_boot_manager is wired to windows_bcd_fix.ps1 for auto-repair.
        assert CATEGORY not in DETECT_ONLY_CATEGORIES
        assert CATEGORY in fix_catalog.SUPPORTED_FIX_CATEGORIES

    def test_not_survives_boot_success(self):
        # A boot-manager failure blocks boot; it is not a runtime condition
        # that lingers past a later successful boot.
        assert CATEGORY not in SURVIVES_BOOT_SUCCESS_CATEGORIES

    def test_has_fix_guidance(self):
        # detect_only categories MUST carry fix_guidance (fix_catalog parity).
        assert fix_catalog.CATEGORY_FIX_GUIDANCE.get(CATEGORY)


class TestPositiveMatches:
    """Every regex must fire on a realistic Windows failure snippet."""

    def test_0xc000000e_status_code(self, regexes):
        assert any(_matches(r, FAIL_0XC000000E) for r in regexes)

    def test_0xc000000e_info_sentence(self, regexes):
        assert any(
            _matches(r, "A required device isn't connected or can't be accessed")
            for r in regexes
        )

    def test_failed_to_start_header(self, regexes):
        assert any(_matches(r, FAIL_0XC000000E) for r in regexes)

    def test_0xc0000225_needs_repair(self, regexes):
        assert any(_matches(r, FAIL_0XC0000225) for r in regexes)

    def test_0xc000000f_needs_repair_and_bcd_corrupt(self, patterns):
        needs_repair = next(
            p for p in patterns if p.name == 'windows_boot_manager_needs_repair'
        )
        bcd_corrupt = next(
            p for p in patterns if p.name == 'windows_boot_manager_bcd_corrupt'
        )
        assert any(_matches(r, FAIL_0XC000000F_WINLOAD) for r in needs_repair.patterns)
        assert any(_matches(r, FAIL_0XC000000F_BCD) for r in bcd_corrupt.patterns)

    def test_0x8000002a_and_0xc0000034_and_0xc0000098_bcd_corrupt(self, patterns):
        bcd_corrupt = next(
            p for p in patterns if p.name == 'windows_boot_manager_bcd_corrupt'
        )
        for sample in (
            FAIL_0X8000002A_BCD,
            FAIL_0XC0000034,
            FAIL_0XC0000098_BIOS,
        ):
            assert any(_matches(r, sample) for r in bcd_corrupt.patterns), (
                f"bcd_corrupt missed capture: {sample[:80]!r}"
            )

    def test_winload_path(self, regexes):
        assert any(
            _matches(r, "File: \\Windows\\system32\\winload.efi") for r in regexes
        )

    def test_bcd_corrupt_code(self, regexes):
        assert any(_matches(r, FAIL_BCD_CORRUPT) for r in regexes)

    def test_bootmgr_missing(self, regexes):
        assert any(_matches(r, FAIL_BOOTMGR_MISSING) for r in regexes)

    def test_every_regex_matches_something(self, regexes):
        """Each individual regex must match at least one failure fixture,
        proving no regex is dead."""
        fixtures = [
            FAIL_0XC000000E,
            FAIL_0XC0000225,
            FAIL_0XC000000F_WINLOAD,
            FAIL_0XC000000F_BCD,
            FAIL_0X8000002A_BCD,
            FAIL_0XC0000034,
            FAIL_0XC0000098_BIOS,
            FAIL_BCD_CORRUPT,
            FAIL_BOOTMGR_MISSING,
            # Remaining unverified status code in windows_boot_manager_bcd_corrupt.
            "Windows failed to start.\nStatus: 0xc0000102",
        ]
        for r in regexes:
            assert any(_matches(r, f) for f in fixtures), (
                f"Regex never matches any failure fixture: {r}"
            )


class TestNoCrossFire:
    """No regex may match healthy Windows, Linux, or rescue-script output."""

    def test_no_match_healthy_windows(self, regexes):
        for r in regexes:
            assert not _matches(r, HEALTHY_WINDOWS), (
                f"Regex cross-fired on a healthy Windows boot: {r}"
            )

    def test_no_match_hex_prefix_substring(self, regexes):
        # Longer hex pointers/addresses must not trigger short-code matches.
        for r in regexes:
            assert not _matches(r, "BUG: pointer 0x8000002abc000000 invalid"), (
                f"Regex cross-fired on longer hex address: {r}"
            )

    def test_no_match_linux_emergency(self, regexes):
        for r in regexes:
            assert not _matches(r, LINUX_EMERGENCY), (
                f"Regex cross-fired on a Linux emergency buffer: {r}"
            )

    def test_no_match_rescue_markers(self, regexes):
        for r in regexes:
            assert not _matches(r, RESCUE_MARKERS), (
                f"Regex cross-fired on rescue-script output: {r}"
            )
