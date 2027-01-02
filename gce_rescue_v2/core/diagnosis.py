"""Analysis engine for VM boot diagnostics.

Loads detection patterns and fix suggestions from YAML files in the
diagnose_rules/ directory, then analyzes serial console output for
common boot failures.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Tuple
import re
import logging

import yaml

from .fix_catalog import (
    BOOT_HINT_PATTERNS,
    GRUB_EFI_GRUBENV_PATTERN,
    KERNEL_DEBUG_PATTERN,
)

logger = logging.getLogger(__name__)

VALID_SEVERITIES = {'critical', 'error', 'warning'}
VALID_OS_SCOPES = {'linux', 'windows', 'any'}


@dataclass
class BootErrorPattern:
    """Defines a pattern for detecting specific boot error types."""
    name: str
    category: str  # fstab, grub, kernel, filesystem
    patterns: List[str]  # Regex patterns to match
    severity: str  # critical, error, warning
    description: str
    fixes: List[str] = field(default_factory=list)  # Suggested fixes
    # Category-level flags, copied onto each pattern of the category:
    # survives_boot_success: findings are NOT cleared by the RUNNING +
    #   boot-success-marker suppression (failures that don't block boot).
    # detect_only: runtime condition, not on-disk boot config — never a
    #   suppressing "root cause" in dedupe.
    survives_boot_success: bool = False
    detect_only: bool = False
    # os: OS scope for the category ('linux', 'windows' or 'any').
    #   Patterns only run against serial output from a matching OS;
    #   'any' (the default) runs everywhere. Prevents cross-fire, e.g.
    #   Windows boot-manager patterns matching text in a Linux buffer.
    os: str = 'any'
    # ignore_after_boot: matches printed after the same boot has finished
    #   are ignored (e.g. a 'mount' that failed in a startup script).
    ignore_after_boot: bool = False


@dataclass
class DetectedError:
    """Represents a detected boot error."""
    name: str  # Pattern name (e.g. fstab_uuid_not_found) for fix lookup
    category: str
    severity: str
    description: str
    detected_pattern: str
    suggested_fixes: List[str]
    context_lines: List[str] = field(default_factory=list)  # Lines around the error
    matched_line_index: int = -1  # Index of the matched line within context_lines
    # Version of the kernel whose boot produced this finding (e.g.
    # '5.14.0-427.13.1.el9_4.x86_64'). Only populated for categories in
    # KERNEL_VERSION_CATEGORIES and for GRUB 'initramfs image not found'
    # findings (taken from the image file name); '' when unknown. Always passes
    # is_safe_kernel_version() - it is injected into the repair script.
    kernel_version: str = ''
    # root= value of the kernel command line of the boot that produced this
    # finding (e.g. 'UUID=1234-...', '/dev/sda1'). Only populated for
    # categories in KERNEL_VERSION_CATEGORIES; '' when unknown. Always
    # passes is_safe_root_device() - it is injected into the repair script.
    root_device: str = ''
    earlier_boot: bool = False

    def format_fixes(self, vm_name: str, zone: str) -> List[str]:
        """Format suggested fixes with actual VM name and zone."""
        formatted = []
        for fix in self.suggested_fixes:
            fix = fix.replace("VM_NAME", vm_name)
            fix = fix.replace("ZONE", zone)
            formatted.append(fix)
        return formatted


@dataclass
class DiagnosisResult:
    """Complete diagnosis result for a VM."""
    vm_name: str
    zone: str
    status: str  # VM status (RUNNING, TERMINATED, etc.)
    diagnosis_status: str  # healthy, boot_errors_detected, unable_to_diagnose
    boot_errors: List[DetectedError] = field(default_factory=list)
    recommendations: List[str] = field(default_factory=list)
    # 'completed', 'not_completed', or 'unknown' when neither the start nor
    # the end of the latest boot is on the console any more.
    latest_boot: str = 'unknown'


# Severity ordering for sorted display (lower = higher priority)
SEVERITY_ORDER = {'critical': 0, 'error': 1, 'warning': 2}

# Serial console markers indicating a fresh boot or root filesystem expansion.
# Any disk_full log line that appeared prior to the latest of these markers is
# treated as stale from a previous boot iteration.
# The two kernel markers also appear on a syslog-prefixed copy of the kernel
# log, which is not a new boot.
_DISK_FULL_BOOT_MARKERS = (
    r'Command line: BOOT_IMAGE=',
    r'Linux version \d+\.\d+',
)
_DISK_FULL_RESET_MARKERS = (
    *_DISK_FULL_BOOT_MARKERS,
    r'BdsDxe: starting Boot',
    r'gce-disk-expand: Done',
    r'systemd-growfs\[\d+\]: Successfully resized',
    r'EXT[2-4]-fs \([^)]+\): resized filesystem to',
    r'GCE-REPAIR-LINE:\[FIXED\] disk_full:',
)


def _validate_pattern_file(data: dict, filename: str) -> None:
    """Validate YAML structure and regex syntax at load time.

    Args:
        data: Parsed YAML data
        filename: Name of the YAML file (for error messages)

    Raises:
        ValueError: If the YAML structure is invalid
    """
    required_top_level = ['category', 'patterns']
    for key in required_top_level:
        if key not in data:
            raise ValueError(f"{filename}: missing required field '{key}'")

    if not isinstance(data['patterns'], list) or len(data['patterns']) == 0:
        raise ValueError(f"{filename}: 'patterns' must be a non-empty list")

    for flag in ('survives_boot_success', 'detect_only'):
        if flag in data and not isinstance(data[flag], bool):
            raise ValueError(
                f"{filename}: '{flag}' must be a boolean"
            )

    if 'os' in data and data['os'] not in VALID_OS_SCOPES:
        raise ValueError(
            f"{filename}: 'os' must be one of: "
            f"{', '.join(sorted(VALID_OS_SCOPES))} (got '{data['os']}')"
        )

    required_pattern_fields = ['name', 'severity', 'description', 'regex']
    for i, pattern in enumerate(data['patterns']):
        for pf in required_pattern_fields:
            if pf not in pattern:
                raise ValueError(
                    f"{filename}: pattern #{i + 1} missing required field '{pf}'"
                )

        if pattern['severity'] not in VALID_SEVERITIES:
            raise ValueError(
                f"{filename}: pattern '{pattern['name']}' has invalid severity "
                f"'{pattern['severity']}' (must be one of: {', '.join(sorted(VALID_SEVERITIES))})"
            )

        if not isinstance(pattern.get('ignore_after_boot', False), bool):
            raise ValueError(
                f"{filename}: pattern '{pattern['name']}': "
                f"'ignore_after_boot' must be a boolean"
            )

        if not isinstance(pattern['regex'], list) or len(pattern['regex']) == 0:
            raise ValueError(
                f"{filename}: pattern '{pattern['name']}' must have at least one regex"
            )

        for regex in pattern['regex']:
            try:
                re.compile(regex)
            except re.error as e:
                raise ValueError(
                    f"{filename}: pattern '{pattern['name']}' has invalid regex "
                    f"'{regex}': {e}"
                ) from e


def _load_patterns_from_yaml(
    patterns_dir: Path = None,
) -> List[BootErrorPattern]:
    """Load patterns from YAML files in the diagnose_rules/ directory.

    Args:
        patterns_dir: Directory containing YAML pattern files.
            Defaults to the diagnose_rules/ directory next to this module.

    Returns:
        List of BootErrorPattern objects.

    Raises:
        ValueError: If no YAML files found or validation fails
    """
    if patterns_dir is None:
        patterns_dir = Path(__file__).parent / 'diagnose_rules'

    yaml_files = sorted(patterns_dir.glob('*.yaml'))
    if not yaml_files:
        raise ValueError(f"No pattern YAML files found in {patterns_dir}")

    all_patterns: List[BootErrorPattern] = []

    for yaml_file in yaml_files:
        data = yaml.safe_load(yaml_file.read_text(encoding='utf-8'))
        _validate_pattern_file(data, yaml_file.name)

        category = data['category']
        survives = bool(data.get('survives_boot_success', False))
        detect_only = bool(data.get('detect_only', False))
        os_scope = data.get('os', 'any')

        for p in data['patterns']:
            all_patterns.append(BootErrorPattern(
                name=p['name'],
                category=category,
                patterns=p['regex'],
                severity=p['severity'],
                description=p['description'],
                fixes=list(p.get('fixes', [])),
                survives_boot_success=survives,
                detect_only=detect_only,
                os=os_scope,
                ignore_after_boot=p.get('ignore_after_boot', False),
            ))

    return all_patterns


# Load patterns at module level (fail fast if patterns are broken)
BOOT_ERROR_PATTERNS = _load_patterns_from_yaml()

# Category behavior sets derived from the YAML flags — the analysis engine
# never hardcodes category names.
SURVIVES_BOOT_SUCCESS_CATEGORIES = frozenset(
    p.category for p in BOOT_ERROR_PATTERNS if p.survives_boot_success)
DETECT_ONLY_CATEGORIES = frozenset(
    p.category for p in BOOT_ERROR_PATTERNS if p.detect_only)
IGNORE_AFTER_BOOT_PATTERNS = frozenset(
    p.name for p in BOOT_ERROR_PATTERNS if p.ignore_after_boot)

# The boot stops at this finding, unlike at the others of its category, so a
# later successful boot shows that it is resolved.
ROOT_FSCK_PATTERN = 'filesystem_manual_fsck'


def _survives_boot_success(err: 'DetectedError') -> bool:
    """Whether a finding can still apply after a successful boot."""
    return (err.category in SURVIVES_BOOT_SUCCESS_CATEGORIES
            and err.name != ROOT_FSCK_PATTERN)


# Categories whose findings record the version of the kernel that failed to
# boot. initramfs repair rebuilds the initramfs of exactly that kernel.
KERNEL_VERSION_CATEGORIES = frozenset({'initramfs'})

# Lines a Linux (or Windows) boot prints only once userspace is up. Used to
# tell a finished boot from one that is still in progress or hung.
BOOT_SUCCESS_MARKERS = [
    # Ignore startup messages from user-session systemd processes.
    r'(?m)^(?!.*systemd\[(?!1\])\d+\]).*Startup finished in',
    r'Reached target .*multi-user\.target',
    r'Started .*OpenBSD Secure Shell server',
    r'Started .*Google Compute Engine Startup Scripts',
    # Windows: GCEInstanceSetup emits this line once after first-boot
    # sysprep/specialize completes; subsequent normal reboots omit it and only
    # log guest-agent / metadata-script-runner markers instead. Without a
    # Windows-side marker, ordering-based suppression in analyze_serial_output
    # could never clear stale Windows findings from an earlier boot, and post-
    # repair boot verification would burn its full wait budget on every reboot.
    r'Instance setup finished',
    # New Go guest agent (2025/2026+ images, verified on Windows Server
    # 2016/2019/2022/2025): GCEMetadataScriptRunner logs the startup event on
    # every boot once Windows userspace & Task Scheduler are up (~70-115s),
    # while CorePlugin / GCEGuestAgentManager / GCEGuestCompatManager log their
    # "... Initialized" lines once ready (avoiding the pre-ready
    # "Initializing Google Guest Agent..." line).
    r'Running metadata script runner .* for "startup" event',
    r'CorePlugin: \[INFO\]: Initialized\b',
    r'GCEGuestAgentManager: \[INFO\]: Google Guest Agent .* Initialized',
    r'GCEGuestCompatManager: \[INFO\]: Google Guest Compat Manager .* Initialized',
    # Legacy Go guest agent & metadata script runner (older Windows images):
    r'GCE(?:Guest|Windows)Agent: GCE Agent Started',
    r'GCEMetadataScripts(?:\.exe)?: Starting startup scripts',
]


def latest_boot_output(serial_output: str) -> str:
    """Return the part of serial_output that belongs to the most recent boot.

    The serial buffer can hold several boots (a reboot or reset keeps the
    earlier ones); the latest boot starts at the last boot boundary
    ('Linux version', UEFI BdsDxe/image start, or SeaBIOS / 'Booting from'
    banner). A boot with firmware lines starts at the first of them, not at
    its 'Linux version'. Lines with a syslog prefix (rsyslog printing the
    kernel log a second time) are not boundaries, and neither are the kdump
    crash kernel, which belongs to the boot that panicked, and the next boot
    option that the firmware tries after a failed one. Without a boundary the
    whole buffer is returned.
    """
    if not serial_output:
        return ''
    start = 0
    stage = None  # firmware stage reached in the current boot
    kernel_seen = False
    previous_end = 0
    for match in _boundaries(_BOOT_BOUNDARY_RE, serial_output):
        text = match.group(0)
        option_failed = _BOOT_OPTION_FAILED_RE.search(
            serial_output, previous_end, match.start())
        previous_end = match.end()
        if match.group(1):  # 'Linux version'
            if kernel_seen and _is_crash_kernel(serial_output, match.end()):
                continue
            if stage is not None and not kernel_seen:
                kernel_seen = True
                continue
            stage, kernel_seen = None, True
        else:
            # Stages of one firmware block: 0 'BdsDxe: loading' / 'failed to
            # load', 1 'BdsDxe: starting', 2 'UEFI: Attempting' / 'Booting
            # from'. SeaBIOS always opens a new boot.
            new_stage = (2 if text.startswith(('UEFI', 'Booting'))
                         else 1 if text.startswith('BdsDxe: starting') else 0)
            if (not text.startswith('SeaBIOS') and not kernel_seen
                    and stage is not None
                    and (new_stage > stage or new_stage == stage == 0
                         or option_failed)):
                stage = new_stage
                continue
            stage, kernel_seen = new_stage, False
        start = match.start()
    return serial_output[start:]


# fstab findings that point at one entry (device, UUID or mount point).
# Several different entries can fail in the same boot, and each one is its
# own repair target. Emergency mode and fsck stay a single finding.
_FSTAB_MULTI_MATCH_NAMES = frozenset({
    'fstab_uuid_not_found',
    'fstab_device_timeout',
    'fstab_device_not_exist',
    'fstab_mount_failed',
    'fstab_dependency_failed',
})


_ANSI_RE = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')

# What a failed-mount line can name, most telling first. A device wins over
# a mount point, so 'mount: /mnt/a: special device /dev/sdb does not exist'
# belongs to /dev/sdb.
_FSTAB_SUBJECT_RES = tuple(re.compile(r, re.IGNORECASE) for r in (
    r'\b((?:PART)?(?:UUID|LABEL)=[^\s:,;\'")]+)',
    r'(/dev/[^\s:,;\'")]+)',
    r'waiting for device (\S+)',
    r'\b(dev-[\w\\.:@+-]+\.device)\b',
    r'([\w\\.:@+-]+\.mount)\b',
    r'(?:Failed to mount|Dependency failed for) (/[^\s:,;\'")]+)',
    r'\bmount[\w.]*(?:\[\d+\])?: (/[^\s:,;\'")]+)',
    r'\bmounting \S+ on (/[^\s:,;\'")]+)',
    r'\bmounting ([^\s:]+:/[^\s:,;\'")]*)',
    r'special device (\S+) does not exist',
))


def _fstab_subject(text: str) -> str:
    """Device or mount point a failed-mount line is about, '' if none.

    Different spellings of one entry give the same result: 'UUID=X',
    '/dev/disk/by-uuid/X' and the systemd unit 'dev-disk-by\\x2duuid-X.device',
    or '/mnt/a' and 'mnt-a.mount'.
    """
    text = _ANSI_RE.sub('', text)
    for regex in _FSTAB_SUBJECT_RES:
        match = regex.search(text)
        if not match:
            continue
        name = match.group(1).rstrip('.')
        tag, sep, value = name.partition('=')
        if sep and tag.upper() in ('UUID', 'LABEL', 'PARTUUID', 'PARTLABEL'):
            return f'/dev/disk/by-{tag.lower()}/{value}'
        unit = re.sub(r'\.(?:device|mount)$', '', name)
        if '/' in name or (unit == name and not name.startswith('dev-')):
            return name
        # systemd unit names: '-' stands for '/', a real '-' is '\x2d'
        return '/' + '/'.join(
            re.sub(r'\\x([0-9a-fA-F]{2})',
                   lambda m: chr(int(m.group(1), 16)), part)
            for part in unit.split('-'))
    return ''


def systemd_unescape(text: str) -> str:
    """Decode systemd \\xNN escapes (e.g. '\\x2d' -> '-')."""
    return re.sub(
        r'\\x([0-9a-fA-F]{2})', lambda m: chr(int(m.group(1), 16)), text
    )


# A filesystem or partition label is not limited to the characters of a UUID,
# so these take the whole word (or the quoted text) and leave it to
# is_safe_repair_target() to accept it. udev writes '/' in a by-label name as
# '\\x2f', so a real '/' ends the name there.
_LABEL_VALUE = r'(?:(["\'])(?P<quoted>.*?)\1(?!\w)|(?P<word>\S+))'
_LABEL_PATTERNS = (
    (re.compile(r'(?<!PART)LABEL=' + _LABEL_VALUE, re.IGNORECASE), 'LABEL='),
    (re.compile(r'/by-label/(?P<word>[^\s/]+)', re.IGNORECASE), 'LABEL='),
    (re.compile(r'PARTLABEL=' + _LABEL_VALUE, re.IGNORECASE), 'PARTLABEL='),
    (re.compile(r'/by-partlabel/(?P<word>[^\s/]+)', re.IGNORECASE),
     'PARTLABEL='),
)


def _console_label(match: re.Match) -> str:
    """Label of a _LABEL_PATTERNS match, without the message around it.

    From an unquoted word it removes closing quotes, one ':', ',' or ';',
    and one full stop at the end of the matched text. A full stop that the
    match goes on after stays, so that a label ending in '.' is not read as
    a shorter one.
    """
    word = match.groupdict().get('word')
    if word is None:
        return systemd_unescape(match.group('quoted'))
    ends_text = not match.string[match.end():].strip()
    word = word.rstrip('"\'')
    if word.endswith((':', ',', ';')) or (ends_text and word.endswith('.')):
        word = word[:-1].rstrip('"\'')
    return systemd_unescape(word)


def console_label_targets(text: str) -> List[str]:
    """LABEL= and PARTLABEL= targets that a console message names.

    The values are whole and not yet checked: pass each one to
    is_safe_repair_target() before using it.
    """
    targets = []
    for regex, prefix in _LABEL_PATTERNS:
        match = regex.search(text)
        if match:
            label = _console_label(match)
            if label:
                targets.append(prefix + label)
    return targets


# fstab repair targets (UUID=..., LABEL=..., /dev/..., mount points) come
# from serial console text, which the guest controls, and are written into
# a double-quoted shell variable. Only characters such identifiers use are
# allowed: no quotes, $, backticks, spaces or control characters.
_SAFE_REPAIR_TARGET_RE = re.compile(r'^[A-Za-z0-9/_.:@+=,-]{1,255}\Z')


def is_safe_repair_target(value: object) -> bool:
    """True if `value` may be written into the REPAIR_TARGETS variable."""
    return isinstance(value, str) and bool(_SAFE_REPAIR_TARGET_RE.match(value))


# No path after 'Dependency failed for': that rule stores only 'for /d'.
_FAILED_MOUNT_RE = re.compile(
    r'Failed to mount (/\S*?)[.:]?(?:\s|$)'
    r'|(?:Failed to mount|Dependency failed for) ([^\s/]+\.mount)\b',
    re.IGNORECASE)


def failed_mount_point(detected_pattern: str) -> str:
    """Mount point that the fstab repair can look for, '' if none.

    The root, kernel file systems, snaps and the initrd's /sysroot are not
    disk entries of fstab. Other characters are refused by the repair script.
    """
    match = _FAILED_MOUNT_RE.search(detected_pattern)
    if not match:
        return ''
    path = match.group(1) or _fstab_subject(match.group(2))
    if (f'{path}/'.startswith(('//', '/dev/', '/proc/', '/snap/', '/sys/',
                               '/sysroot/'))
            or not re.fullmatch(r'/[A-Za-z0-9/_.:@+=,-]+', path)):
        return ''
    return path


def _select_matches(pattern_def, text: str, in_latest_boot, after_boot,
                    device_missing):
    """Pick the match(es) that represent a pattern definition.

    One candidate per line: when several expressions match the same line, the
    one listed first (the more specific) wins. Normally the newest line is
    returned. For the device-naming fstab patterns the latest boot gives one
    match per device or mount point, so a retry with a new PID, time or
    counter in its text is not a new finding. Of the lines about one entry
    the earlier listed expression wins, then the newest line: a later
    'mnt-a.mount: Failed with result' must not replace 'Dependency failed
    for mnt-a.mount', which is what names the repair target. Lines that name
    neither share their newest match. Without a candidate in the latest boot
    the newest one is returned as before.

    Args:
        pattern_def: The BootErrorPattern.
        text: Console text.
        in_latest_boot: Tells for a position in text whether the latest boot
            printed it.
        after_boot: Tells for a position in text whether the boot that
            printed it had already finished.
        device_missing: Tells for a match whether the boot that printed it
            reports that the device it names does not exist.
    """
    by_line = {}  # line start -> (expression index, match)
    for idx, regex_pattern in enumerate(pattern_def.patterns):
        try:
            found = [m for m in re.finditer(
                         regex_pattern, text, re.MULTILINE | re.IGNORECASE)
                     if not (pattern_def.ignore_after_boot
                             and after_boot(m.start()))
                     and not device_missing(m)]
        except re.error as e:
            logger.error(f"Invalid regex pattern: {regex_pattern} - {e}")
            continue
        if not found:
            continue
        last = found[-1]
        line_start = text.rfind('\n', 0, last.start()) + 1
        if line_start not in by_line or idx < by_line[line_start][0]:
            by_line[line_start] = (idx, last)
        if pattern_def.name in _FSTAB_MULTI_MATCH_NAMES:
            for m in found[:-1]:
                start = text.rfind('\n', 0, m.start()) + 1
                if start not in by_line or idx < by_line[start][0]:
                    by_line[start] = (idx, m)
    if not by_line:
        return []
    ordered = [by_line[k] for k in sorted(by_line)]
    if pattern_def.name in _FSTAB_MULTI_MATCH_NAMES:
        latest = [(i, m) for i, m in ordered if in_latest_boot(m.start())]
        if latest:
            unique = {}
            for idx, m in latest:
                start = text.rfind('\n', 0, m.start()) + 1
                end = text.find('\n', m.start())
                end = end if end >= 0 else len(text)
                # From the match on first: a '\r' progress line may precede
                # it on the same line and name another device.
                key = (_fstab_subject(text[m.start():end])
                       or _fstab_subject(text[start:end]))
                if key and key in unique and unique[key][0] < idx:
                    continue
                unique.pop(key, None)  # keep the result oldest first
                unique[key] = (idx, m)
            return [m for _, m in unique.values()]
    return [ordered[-1][1]]


def _is_crash_kernel(text: str, pos: int) -> bool:
    """Whether the 'Linux version' ending at pos is the kdump crash kernel."""
    next_banner = _LINUX_VERSION_RE.search(text, pos)
    end = min(next_banner.start() if next_banner else len(text), pos + 20000)
    return _CRASH_KERNEL_RE.search(text, pos, end) is not None


def _crash_kernel_parts(text: str) -> list:
    """(start, end) of what every kdump crash kernel in text printed."""
    boundaries = _boundaries(_BOOT_BOUNDARY_RE, text)
    ends = [m.start() for m in boundaries[1:]] + [len(text)]
    return [(match.start(), end) for match, end in zip(boundaries, ends)
            if match.group(1) and _is_crash_kernel(text, match.end())]


def _split_ports(serial_output: str):
    """The console text of port 1 and of port 2 ('' if it was not merged)."""
    port1, header, port2 = serial_output.rpartition(PORT2_HEADER)
    return (port1, port2) if header else (serial_output, '')


def restarted_since(serial_output: str, previous: str) -> bool:
    """Whether a boot started after the console text `previous` was read."""
    # Port 1 only: the ports do not show the start at the same moment.
    now, before = (without_latest_boot(_split_ports(text)[0])
                   for text in (serial_output, previous))
    # The console drops its oldest text, so `now` can also be shorter.
    return len(now) > len(before) or now[-2000:] != before[-2000:]


def without_latest_boot(serial_output: str) -> str:
    """The console text as it was before the latest boot started."""
    port1, port2 = (text[:len(text) - len(latest_boot_output(text))]
                    for text in _split_ports(serial_output))
    return f'{port1}{PORT2_HEADER}{port2}' if port2 else port1


def latest_boot_completed(serial_output: str) -> bool:
    """Whether the most recent boot in serial_output reached userspace.

    Only markers printed after `latest_boot_output()` count, so a successful
    boot earlier in the buffer cannot vouch for a boot that is still hanging
    (for example in the dracut device-wait loop or a stalled Windows boot).
    Without a banner the whole buffer is searched. The crash kernel that saves
    a memory dump after a panic does not count.
    """
    tail = latest_boot_output(serial_output)
    crash_kernels = _crash_kernel_parts(tail)
    return any(not any(start <= match.start() < end
                       for start, end in crash_kernels)
               for marker in BOOT_SUCCESS_MARKERS
               for match in re.finditer(marker, tail, re.IGNORECASE))


# Separates the ports in the merged text. Each port has its own boot starts.
PORT2_HEADER = '\n--- serial port 2 ---\n'


def merge_windows_serial_output(port1: str, port2: str, vm_status: str) -> str:
    """Combine the two console histories without dating EMS errors by port."""
    if not port2:
        return port1
    # Port 2 has its own boot boundaries. Keep all its evidence unless
    # port 1 confirms the latest boot completed and port 2 shows a new
    # boot after the error. Without a boundary latest_boot_output keeps
    # the whole buffer, including a potentially current failure.
    if vm_status == 'RUNNING' and latest_boot_completed(port1):
        port2 = latest_boot_output(port2)
    return f"{port1}{PORT2_HEADER}{port2}"


def _boot_spans(serial_output: str) -> List[Tuple[int, int]]:
    """Return the (start, end) span of every boot in serial_output."""
    bounds = [0]
    bounds += [m.start()
               for m in _boundaries(_BOOT_BOUNDARY_RE, serial_output)]
    bounds.append(len(serial_output))
    return list(zip(bounds, bounds[1:]))


def finished_boot_spans(serial_output: str) -> List[Tuple[int, int]]:
    """Return the (start, end) spans printed after their own boot finished.

    Each span runs from the first success marker of a boot to the start of
    the next boot, so a finished boot never vouches for the one after it.
    """
    spans = []
    for start, end in _boot_spans(serial_output):
        boot = serial_output[start:end]
        found = [re.search(marker, boot, re.IGNORECASE)
                 for marker in BOOT_SUCCESS_MARKERS]
        done = [m.end() for m in found if m]
        if done:
            spans.append((start + min(done), end))
    return spans


# 'mount: /mnt/data: special device /dev/sdz does not exist.'
_MISSING_DEVICE_RE = re.compile(
    r'\bdevice (/dev/\S+) does not exist', re.IGNORECASE)


# OOM kill evidence: the kill line ('Memory cgroup out of memory: Killed
# process' for a cgroup kill) and, on 4.19+ kernels, the oom-kill summary
# line with its constraint (CONSTRAINT_MEMCG for a cgroup kill).
_OOM_KILL_RE = re.compile(
    r'(Memory cgroup )?out of memory: Kill(?:ed)? process \d+', re.IGNORECASE)
_OOM_CONSTRAINT_RE = re.compile(r'oom-kill:constraint=(\w+)')
# The invocation header that opens every OOM report (same anchor as the
# oom rule in diagnose_rules/oom.yaml).
_OOM_INVOKED_RE = re.compile(r'invoked oom-killer: gfp_mask=')


def has_oom_kill(serial_output: str) -> bool:
    """Whether serial_output holds any OOM kill evidence.

    Checks the same lines as the oom rule: the kill line, the 4.19+
    oom-kill summary line, or the 'invoked oom-killer' header.
    """
    if not serial_output:
        return False
    return any(regex.search(serial_output)
               for regex in (_OOM_KILL_RE, _OOM_CONSTRAINT_RE, _OOM_INVOKED_RE))


def oom_kills_only_memcg(serial_output: str) -> bool:
    """Whether every OOM kill in serial_output is a memory cgroup kill.

    A cgroup kill means a container or service hit its own memory limit:
    a larger machine type does not help. False when there is no kill
    evidence or at least one kill was a global (VM-wide) OOM.
    """
    if not serial_output:
        return False
    evidence = [bool(m.group(1)) for m in _OOM_KILL_RE.finditer(serial_output)]
    evidence += [m.group(1) == 'CONSTRAINT_MEMCG'
                 for m in _OOM_CONSTRAINT_RE.finditer(serial_output)]
    return bool(evidence) and all(evidence)

# A kernel release string as printed by the kernel and used in /boot file
# names, e.g. 6.1.0-18-cloud-amd64, 5.14.0-427.13.1.el9_4.x86_64,
# 5.14.21-150500.55.39-default, 6.8.0-1015-gcp. The value is injected into
# a shell script, so only this conservative ASCII set is accepted: no '/',
# whitespace, quotes, '$', '`' or '\'.
_SAFE_KERNEL_VERSION_RE = re.compile(r"[0-9][A-Za-z0-9_.+~-]{0,127}")
_KVER = r'([0-9][A-Za-z0-9_.+~-]{0,127})'

# Syslog line prefix (RFC 3164 or RFC 3339 timestamp, host, tag) in front of
# a console line that rsyslog printed a second time.
_SYSLOG_PREFIX_RE = re.compile(
    r'[ \t]*(?:[A-Z][a-z]{2} [ \d]\d \d\d:\d\d:\d\d'
    r'|\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)?)'
    r' \S+ [^\s:\[]+(?:\[\d+\])?: ')


def _has_syslog_prefix(text: str, pos: int) -> bool:
    """Whether the line holding text[pos] starts with a syslog prefix."""
    return _SYSLOG_PREFIX_RE.match(text, text.rfind('\n', 0, pos) + 1) is not None


def _boundaries(regex, text: str, pos: int = 0, endpos: int = None):
    """Matches of regex that are not on a syslog-prefixed line."""
    end = len(text) if endpos is None else endpos
    return [m for m in regex.finditer(text, pos, end)
            if not _has_syslog_prefix(text, m.start())]


def _prefer_direct(regex, text: str, pos: int = 0, endpos: int = None):
    """Console matches of regex, or the syslog-prefixed ones if none."""
    return (_boundaries(regex, text, pos, endpos)
            or list(regex.finditer(text, pos,
                                   len(text) if endpos is None else endpos)))


# Start of a boot: '[    0.000000] Linux version 6.1.0-18-cloud-amd64 (...'
_LINUX_VERSION_RE = re.compile(r'\bLinux version ' + _KVER + r'(?=\s)')
# Boundaries marking a fresh Linux or Windows boot attempt in the serial
# ring buffer so an earlier boot's success marker cannot vouch for a later boot.
_BOOT_BOUNDARY_RE = re.compile(
    '|'.join([
        '(' + _LINUX_VERSION_RE.pattern + ')',
        r'BdsDxe: (?:loading|starting|failed to load) Boot[0-9A-Fa-f]{4}\b',
        r'UEFI: Attempting to start image\.',
        r'SeaBIOS \(version ',
        r'Booting from (?:Hard Disk|Floppy|DVD/CD)',
    ])
)
# The firmware gave up on a boot option and tries the next one.
_BOOT_OPTION_FAILED_RE = re.compile(
    r'BdsDxe: failed to start Boot[0-9A-Fa-f]{4}\b|^Boot failed', re.MULTILINE)
# Command line of the crash kernel that kdump starts after a panic.
_CRASH_KERNEL_RE = re.compile(
    r'command line: .*\b(?:elfcorehdr=|reset_devices\b)', re.IGNORECASE)
# Kernel command line: 'BOOT_IMAGE=(hd0,gpt2)/vmlinuz-5.14.0-427.el9.x86_64'
_BOOT_IMAGE_RE = re.compile(r'\bBOOT_IMAGE=\S*?vmlinuz-' + _KVER + r'(?=\s|$)')
# Panic trace header printed after the panic line:
# 'CPU: 0 PID: 1 Comm: swapper/0 Not tainted 6.1.0-18-cloud-amd64 #1 ...'
# 'CPU: 1 UID: 0 PID: 1 Comm: swapper/0 Tainted: G   W   6.12.0 #1 ...'
_PANIC_COMM_RE = re.compile(
    r'\bComm: \S+ (?:Not tainted|Tainted:[A-Z ]*?)\s+' + _KVER + r'\s+#'
)


def is_safe_kernel_version(value: str) -> bool:
    """Whether value is a well-formed kernel release string (shell-safe)."""
    return (isinstance(value, str)
            and _SAFE_KERNEL_VERSION_RE.fullmatch(value) is not None)


# GRUB finding naming a missing initramfs image. The image file name carries
# the kernel version: initramfs-<ver>.img (RHEL family), initrd.img-<ver>
# (Debian family), initrd-<ver> (SUSE).
GRUB_INITRD_NOT_FOUND_PATTERN = 'grub_kernel_not_found'
_GRUB_INITRD_FILE_RE = re.compile(
    r'/(?:initramfs-' + _KVER + r'\.img|initrd\.img-' + _KVER
    + r'|initrd-' + _KVER + r')[\'"]?\s+not found'
)


def extract_grub_initrd_kernel_version(detected_pattern: str) -> str:
    """Return the kernel version named by a GRUB 'initrd not found' line.

    GRUB wraps long lines on the serial console, so line breaks inside the
    matched text are removed first. The version comes from the file name,
    not from a 'Linux version' banner: GRUB failed before any kernel ran,
    so the last banner belongs to an earlier boot, possibly of another
    kernel.

    Returns:
        The kernel version, or '' when the line names no initramfs image
        (e.g. a missing vmlinuz) or the version fails is_safe_kernel_version().
    """
    if not detected_pattern:
        return ''
    text = re.sub(r'[\r\n]+', '', detected_pattern)
    match = _GRUB_INITRD_FILE_RE.search(text)
    if not match:
        return ''
    candidate = next((g for g in match.groups() if g), '')
    return candidate if is_safe_kernel_version(candidate) else ''


def initramfs_kernel_versions(boot_errors) -> list:
    """Distinct kernel versions named by findings the initramfs repair acts on.

    Those are initramfs findings and GRUB 'initramfs image not found'
    findings. Values failing is_safe_kernel_version() are skipped. Works on
    the diagnosis dicts (boot_errors list of dicts) used by the CLI and the
    orchestrator. Order of first appearance is kept.
    """
    versions = []
    for err in boot_errors or []:
        if (err.get('category') != 'initramfs'
                and err.get('name') != GRUB_INITRD_NOT_FOUND_PATTERN):
            continue
        version = err.get('kernel_version') or ''
        if is_safe_kernel_version(version) and version not in versions:
            versions.append(version)
    return versions


def extract_kernel_version(serial_output: str, match_pos: int) -> str:
    """Return the version of the kernel whose boot printed the match.

    Serial buffers accumulate several boots, so the version must come from
    the boot that produced the finding at match_pos, in this order:
      1. The last 'Linux version X' banner before match_pos (the banner
         opens every boot, so this is the boot that failed) - unless the
         same boot's 'BOOT_IMAGE=.../vmlinuz-Y' names another version. Y
         then wins: it names the boot entry (vmlinuz-Y + its initramfs)
         that GRUB loaded, and X shows that /boot/vmlinuz-Y holds another
         kernel's binary (the repair script detects that and falls back).
      2. The last 'BOOT_IMAGE=.../vmlinuz-X' before match_pos (the banner
         may have rotated out of the buffer).
      3. The first panic 'Comm: ... Not tainted X #' line after match_pos,
         if it is printed before the next boot's banner.

    Args:
        serial_output: Serial output (ANSI codes already stripped).
        match_pos: Character offset of the finding in serial_output.

    Returns:
        The kernel version, or '' when none is found or the candidate fails
        is_safe_kernel_version().
    """
    if not serial_output or match_pos is None or match_pos < 0:
        return ''
    before = serial_output[:match_pos]

    candidate = ''
    banners = _prefer_direct(_LINUX_VERSION_RE, before)
    if banners:
        candidate = banners[-1].group(1)
        # BOOT_IMAGE of the same boot: after the banner, before the match.
        # A rescue entry (vmlinuz-0-rescue-<machine-id>) is a copy of some
        # kernel and names no release, so the banner is kept for it.
        same_boot = _prefer_direct(_BOOT_IMAGE_RE, before, banners[-1].end())
        if (same_boot and is_safe_kernel_version(same_boot[-1].group(1))
                and not same_boot[-1].group(1).startswith('0-rescue-')):
            candidate = same_boot[-1].group(1)
    else:
        images = _prefer_direct(_BOOT_IMAGE_RE, before)
        if images:
            candidate = images[-1].group(1)
        else:
            after = serial_output[match_pos:]
            next_boot = _boundaries(_LINUX_VERSION_RE, after)
            if next_boot:
                after = after[:next_boot[0].start()]
            comm = _PANIC_COMM_RE.search(after)
            if comm:
                candidate = comm.group(1)

    return candidate if is_safe_kernel_version(candidate) else ''


# root= value as it appears on a kernel command line: UUID=..., LABEL=...,
# PARTUUID=..., /dev/sda1, /dev/mapper/vg-root, /dev/disk/by-uuid/... The
# value is injected into a shell script, so only this ASCII set is
# accepted: no whitespace, quotes, '$', '`', '\' or ';'.
_SAFE_ROOT_DEVICE_RE = re.compile(r"[A-Za-z0-9_.:/=+-]{1,200}")
# '[    0.000000] Kernel command line: BOOT_IMAGE=/vmlinuz-... root=UUID=... ro'
_CMDLINE_RE = re.compile(r'\bKernel command line: ([^\n]*)')
# The kernel and both initramfs flavours honour the LAST root= argument.
_ROOT_ARG_RE = re.compile(r'(?:^|\s)root=(\S+)')


def is_safe_root_device(value: str) -> bool:
    """Whether value is a plain root= device string (shell-safe)."""
    return (isinstance(value, str)
            and _SAFE_ROOT_DEVICE_RE.fullmatch(value) is not None)


def extract_root_device(serial_output: str, match_pos: int) -> str:
    """Return the root= argument of the boot that printed the match.

    Uses the last 'Kernel command line:' line before match_pos (a console
    line, else a syslog-prefixed copy), but only
    when no 'Linux version' banner sits between that line and the match
    (otherwise the command line belongs to an earlier boot). When root=
    appears several times the last one wins, as in the kernel.

    Returns:
        The root= value, or '' when none is found or the candidate fails
        is_safe_root_device().
    """
    if not serial_output or match_pos is None or match_pos < 0:
        return ''
    before = serial_output[:match_pos]
    banners = _prefer_direct(_LINUX_VERSION_RE, before)
    # A console command line wins; a syslog copy is the fallback.
    for cmdlines in (_boundaries(_CMDLINE_RE, before),
                     list(_CMDLINE_RE.finditer(before))):
        if cmdlines and not any(
                b.start() >= cmdlines[-1].end() for b in banners):
            cmdline = cmdlines[-1]
            break
    else:
        return ''
    roots = _ROOT_ARG_RE.findall(cmdline.group(1))
    if not roots:
        return ''
    candidate = roots[-1].strip('"\'')
    return candidate if is_safe_root_device(candidate) else ''


def _extract_context_lines(
    serial_output: str, match_text: str, context_lines: int = 3,
    match_pos: int = None
) -> Tuple[List[str], int]:
    """Extract lines around a matched pattern for context.

    Args:
        serial_output: Full serial console output
        match_text: The matched text to find context for
        context_lines: Number of lines before and after to include
        match_pos: Character offset of the actual regex match. When given,
            the matched line is derived from this offset directly — never
            by re-searching for match_text. This matters when the matched
            text also appears on earlier lines (e.g. a generic
            'Kernel panic - not syncing' whose lookahead rejected an older
            panic line): re-searching would anchor the evidence on the
            wrong (first) occurrence, while the matcher deliberately uses
            the last one.

    Returns:
        Tuple of (context lines cleaned of ANSI codes, index of matched line)
    """
    # Split output into lines
    lines = serial_output.split('\n')

    if match_pos is not None:
        # Line index = number of newlines before the match offset
        match_line_idx = serial_output.count('\n', 0, match_pos)
        if match_line_idx >= len(lines):
            match_line_idx = -1
    else:
        # Fallback: find the first line containing the match text
        match_line_idx = -1
        for i, line in enumerate(lines):
            if match_text in line:
                match_line_idx = i
                break

    if match_line_idx == -1:
        return [match_text], 0  # Fallback: single line, index 0

    # Extract context window
    start_idx = max(0, match_line_idx - context_lines)
    end_idx = min(len(lines), match_line_idx + context_lines + 1)

    # Track matched line's position relative to the window
    relative_match_idx = match_line_idx - start_idx

    raw_context = lines[start_idx:end_idx]

    # Clean ANSI escape codes, filter empty lines, track index shift
    ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
    cleaned = []
    final_match_idx = -1
    for i, line in enumerate(raw_context):
        if not line.strip():
            continue
        cleaned_line = ansi_escape.sub('', line).strip()
        if i == relative_match_idx:
            final_match_idx = len(cleaned)
        cleaned.append(cleaned_line)

    # Cap at 7 lines
    cleaned = cleaned[:7]
    if final_match_idx >= 7:
        final_match_idx = -1  # Matched line got truncated

    return cleaned, final_match_idx


def analyze_serial_output(
    serial_output: str, vm_name: str, zone: str, vm_status: str,
    os_type: str = 'unknown', project: str = ''
) -> DiagnosisResult:
    """Analyze serial console output for boot errors.

    Args:
        serial_output: Raw serial console output from VM
        vm_name: Name of the VM
        zone: Zone where VM is located
        vm_status: Current VM status (RUNNING, TERMINATED, etc.)
        os_type: Detected OS type ('linux', 'windows' or 'unknown').
            Patterns scoped to a specific OS only run when it matches;
            'unknown' (detection failed or unavailable) runs every
            pattern, matching pre-OS-scoping behavior.
        project: Project of the VM, for the commands in the recommendations

    Returns:
        DiagnosisResult with detected errors and recommendations
    """
    logger.debug(f"Analyzing serial output for {vm_name} (status: {vm_status})")

    # Strip ANSI escape codes that interfere with pattern matching.
    # Serial console output from systemd often contains color/formatting
    # codes like \x1b[0;31m that break regex matches.
    if serial_output:
        ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])|\r')
        serial_output = ansi_escape.sub('', serial_output)

    # Check if serial output is empty or too short
    if not serial_output or len(serial_output.strip()) < 50:
        logger.warning("Serial output is empty or too short")
        return DiagnosisResult(
            vm_name=vm_name,
            zone=zone,
            status=vm_status,
            diagnosis_status="unable_to_diagnose",
            recommendations=[
                "Serial console output is empty or too short to analyze",
                "VM may be newly created or serial console may be disabled",
                "Try again after VM has had time to boot and generate logs"
            ]
        )

    detected_errors: List[DetectedError] = []
    finished_spans = finished_boot_spans(serial_output)

    def _after_boot(pos: int) -> bool:
        return any(start <= pos < end for start, end in finished_spans)

    missing_devices = [
        (start, end, set(_MISSING_DEVICE_RE.findall(serial_output, start, end)))
        for start, end in _boot_spans(serial_output)]

    def _device_missing(match) -> bool:
        device = match.groupdict().get('device')
        return any(start <= match.start() < end and device in missing
                   for start, end, missing in missing_devices)

    # Check each pattern. Serial console buffers accumulate across reboots,
    # so use the newest matching line over all of the pattern's expressions
    # (see _select_matches); fstab device findings keep one match per device
    # or mount point of the latest boot.
    ports = _split_ports(serial_output)
    boot_starts = [len(text) - len(latest_boot_output(text)) for text in ports]
    port2_start = len(serial_output) - len(ports[1])

    def _in_latest_boot(pos: int) -> bool:
        if ports[1] and pos >= port2_start:
            return pos - port2_start >= boot_starts[1]
        return pos >= boot_starts[0]

    for pattern_def in BOOT_ERROR_PATTERNS:
        # OS scoping: skip patterns authored for a different OS. 'any'
        # patterns always run; an 'unknown' os_type (detection failed,
        # e.g. the caller lacks instances.get) runs everything so the
        # degraded-permission path behaves exactly as before scoping.
        if (pattern_def.os != 'any'
                and os_type in ('linux', 'windows')
                and pattern_def.os != os_type):
            continue
        multi = pattern_def.name in _FSTAB_MULTI_MATCH_NAMES
        for match in _select_matches(
                pattern_def, serial_output, _in_latest_boot, _after_boot,
                _device_missing):
            logger.info(f"Detected pattern: {pattern_def.name} - {match.group(0)}")

            boot_pos = match.start()
            if pattern_def.name in BOOT_HINT_PATTERNS:
                # A boot without firmware lines starts at 'Linux version'.
                # GRUB's lines and the time stamp before it belong to it.
                following = _BOOT_BOUNDARY_RE.search(serial_output, boot_pos)
                if following and following.group(1):  # 'Linux version'
                    boot_pos = following.start()
            earlier_boot = not _in_latest_boot(boot_pos)
            # Avoid duplicate errors for the same category
            if any(err.category == pattern_def.category
                   and err.earlier_boot == earlier_boot
                   and err.description == pattern_def.description
                   and (not multi or err.name != pattern_def.name)
                   for err in detected_errors):
                continue
            # Extract context around the error, anchored on the
            # actual match offset (not a re-search of the text)
            context, match_idx = _extract_context_lines(
                serial_output, match.group(0),
                context_lines=1,
                match_pos=match.start()
            )

            # Use inline fixes from the pattern definition
            fixes = list(pattern_def.fixes)

            kernel_version = ''
            root_device = ''
            if pattern_def.category in KERNEL_VERSION_CATEGORIES:
                kernel_version = extract_kernel_version(
                    serial_output, match.start()
                )
                root_device = extract_root_device(
                    serial_output, match.start()
                )
            elif pattern_def.name == GRUB_INITRD_NOT_FOUND_PATTERN:
                # '' for a missing vmlinuz. No root_device: no
                # kernel ran, so no command line belongs to it.
                kernel_version = extract_grub_initrd_kernel_version(
                    match.group(0)
                )
            elif pattern_def.name == GRUB_EFI_GRUBENV_PATTERN:
                vendor = match.group(0).split('/grubenv')[0].rsplit('/', 1)[1]
                fixes = [fix.replace('VENDOR', vendor) for fix in fixes]
            elif pattern_def.name == KERNEL_DEBUG_PATTERN:
                version = match.group(0).split()[-1].rsplit('+', 1)[0]
                fixes = [fix.replace('VERSION', version) for fix in fixes]

            detected_errors.append(DetectedError(
                name=pattern_def.name,
                category=pattern_def.category,
                severity=pattern_def.severity,
                description=pattern_def.description,
                detected_pattern=match.group(0),
                suggested_fixes=fixes,
                context_lines=context,
                matched_line_index=match_idx,
                kernel_version=kernel_version,
                root_device=root_device,
                earlier_boot=earlier_boot
            ))

    # A new default kernel is only kept when grubenv exists.
    for debug in detected_errors:
        if debug.name == KERNEL_DEBUG_PATTERN:
            debug.suggested_fixes[:0] = [
                fix for err in detected_errors for fix in err.suggested_fixes
                if err.name == GRUB_EFI_GRUBENV_PATTERN
                and err.earlier_boot == debug.earlier_boot]

    # Deduplicate with two tiers:
    # Tier 1 (catch-all): emergency mode - remove if ANY other error exists
    # Tier 2 (generic symptom): mount failed, dependency failed - remove
    #         only if a specific root cause error exists
    _CATCH_ALL = {
        "System entered emergency mode due to boot failure",
        "Boot stopped at the BusyBox initramfs prompt (Debian-family)",
    }
    _GENERIC_SYMPTOM = {
        "Failed to mount filesystem listed in /etc/fstab",
        "Mount point dependency failed (device not available)",
    }
    # Snapshot the full evidence set before dedupe: the boot-success
    # suppression below must reason over everything that matched (positions,
    # emergency-mode presence), not just the deduped survivors.
    all_detected = list(detected_errors)

    # A finding only counts as a suppressing "root cause" if it can actually
    # explain a boot failure: detect-only categories (YAML flag
    # 'detect_only') describe runtime conditions, not on-disk boot config;
    # survives-boot-success categories (e.g. ssh) describe failures that by
    # definition do NOT block boot and so can never explain emergency mode;
    # and warnings are informational. None of these may hide critical
    # boot-failure findings like emergency mode.
    def _is_boot_root_cause(err: DetectedError) -> bool:
        return (err.category not in DETECT_ONLY_CATEGORIES
                and not _survives_boot_success(err)
                and err.severity != 'warning')

    def _drop_symptoms(errors: List[DetectedError]) -> List[DetectedError]:
        # A root filesystem check that failed is not an /etc/fstab fault.
        if any(e.name == ROOT_FSCK_PATTERN for e in errors):
            errors = [e for e in errors if e.name != 'fstab_fsck_failed']
        if len(errors) > 1:
            # Tier 1 is additionally gated on CRITICAL severity: emergency mode
            # is itself a critical boot-blocker, so only a finding that names a
            # critical root cause may replace it. Error-level companions (e.g.
            # systemd_no_console, which fires on EVERY emergency entry because
            # root is locked on GCP images, or an ordering-cycle report) are
            # symptoms/context — letting them suppress the catch-all demotes a
            # real emergency incident to a lone ERROR whose fix text points at
            # a "failure reported above" that no longer exists.
            has_non_catchall = any(
                _is_boot_root_cause(e) and e.severity == 'critical'
                and e.description not in _CATCH_ALL
                for e in errors
            )
            if has_non_catchall:
                errors = [
                    e for e in errors
                    if e.description not in _CATCH_ALL
                ]
        if len(errors) > 1:
            # Tier 2 is category-scoped AND root-cause gated: a generic symptom
            # is only demoted when a genuine root-cause finding of the SAME
            # category exists. A finding from an unrelated category (e.g. a
            # stale ssh auth error or a cpu_lockup runtime condition in the
            # serial buffer) must never erase fstab boot-blockers, and
            # warnings/runtime findings never demote anything.
            root_cause_categories = {
                e.category for e in errors
                if _is_boot_root_cause(e) and e.description not in _GENERIC_SYMPTOM
            }
            errors = [
                e for e in errors
                if e.description not in _GENERIC_SYMPTOM
                or e.category not in root_cause_categories
            ]
        return errors

    # An error of an earlier boot neither explains nor hides one of the
    # latest boot.
    current = _drop_symptoms([e for e in detected_errors if not e.earlier_boot])
    earlier = _drop_symptoms([e for e in detected_errors if e.earlier_boot])
    reported = {(e.category, e.description) for e in current}
    detected_errors = current + [
        e for e in earlier if (e.category, e.description) not in reported]

    # Boot success detection: if VM is RUNNING and the LATEST boot completed
    # successfully, clear non-emergency errors entirely.
    # The tool's purpose is diagnosing boot failures — if the VM booted,
    # nofail/timeout errors are not actionable and just add noise.
    #
    # Key: we check ordering — the boot success marker must appear AFTER
    # the last detected error. If errors appear after the last "Startup
    # finished", the VM failed on the most recent boot.
    _BOOT_SUCCESS_MARKERS = BOOT_SUCCESS_MARKERS
    # Categories flagged 'survives_boot_success' in their YAML (e.g. ssh,
    # filesystem) describe failures that do not block boot — sshd dies but
    # boot completes, or a corrupt nofail secondary disk lets the VM boot
    # while the disk stays broken. A "Startup finished" marker does not mean
    # they are resolved, so they are exempt from boot-success suppression.
    suppressible = [
        e for e in detected_errors
        if not _survives_boot_success(e)
    ]
    if vm_status == 'RUNNING' and suppressible:
        # Find the position of the last boot success marker
        last_success_pos = -1
        crash_kernels = _crash_kernel_parts(serial_output)
        for marker in _BOOT_SUCCESS_MARKERS:
            for match in re.finditer(marker, serial_output, re.IGNORECASE):
                if any(start <= match.start() < end
                       for start, end in crash_kernels):
                    continue
                last_success_pos = max(last_success_pos, match.end())

        # Find the position of the last detected error. Use the full
        # pre-dedupe evidence set: a finding removed by dedupe (e.g.
        # emergency mode) still proves the latest boot failed.
        # Skip survives-boot-success categories: they are exempt from
        # suppression anyway, so a post-marker ssh/filesystem line must not
        # veto the clearing of stale boot-blocker noise from an older boot.
        # Hints do not show that the boot failed.
        last_error_pos = -1
        for err in all_detected:
            if (_survives_boot_success(err)
                    or err.name in BOOT_HINT_PATTERNS):
                continue
            for match in re.finditer(
                re.escape(err.detected_pattern), serial_output, re.IGNORECASE
            ):
                if (err.name in IGNORE_AFTER_BOOT_PATTERNS
                        and _after_boot(match.start())):
                    continue
                last_error_pos = max(last_error_pos, match.end())
        # Boot succeeded only if success marker appears AFTER all errors
        boot_completed = (
            last_success_pos > 0 and last_success_pos > last_error_pos
        )

        if boot_completed:
            # No emergency-mode veto here: boot_completed already requires
            # the last success marker to sit AFTER the last occurrence of
            # every non-surviving finding in all_detected — including the
            # emergency-mode line itself (fstab/initramfs, neither of which
            # survives boot success). Any emergency evidence at this point
            # is therefore provably from an older, resolved boot in the
            # accumulating serial buffer; keeping a presence-based veto
            # made every resolved emergency incident report CRITICAL
            # forever until the buffer rotated.
            logger.debug(
                f"VM booted successfully (success at pos {last_success_pos}, "
                f"last error at pos {last_error_pos}) — clearing "
                f"{len(suppressible)} non-blocking error(s)"
            )
            detected_errors = [
                e for e in detected_errors
                if _survives_boot_success(e)
            ]

    # Reboot / disk-resize boundary check for disk_full:
    # disk_full has survives_boot_success=True because a VM can finish booting
    # and fill its disk later during the SAME boot. However, if the VM was
    # subsequently rebooted in-guest (or its root filesystem was expanded) and
    # no disk_full error occurred after that new boot / resize boundary, the
    # earlier disk_full match is stale from a previous boot iteration.
    if vm_status == 'RUNNING' and any(
        e.category == 'disk_full' for e in detected_errors
    ):
        last_reset_pos = -1
        for marker in _DISK_FULL_RESET_MARKERS:
            for match in re.finditer(marker, serial_output, re.IGNORECASE):
                if (marker in _DISK_FULL_BOOT_MARKERS
                        and _has_syslog_prefix(serial_output, match.start())):
                    continue
                last_reset_pos = max(last_reset_pos, match.end())

        if last_reset_pos > 0:
            last_disk_full_pos = -1
            for err in all_detected:
                if err.category != 'disk_full':
                    continue
                for match in re.finditer(
                    re.escape(err.detected_pattern),
                    serial_output,
                    re.IGNORECASE,
                ):
                    last_disk_full_pos = max(last_disk_full_pos, match.end())

            if last_reset_pos > last_disk_full_pos:
                logger.debug(
                    f"Clearing stale disk_full finding from previous boot "
                    f"(reset/resize marker at pos {last_reset_pos}, "
                    f"last disk_full error at pos {last_disk_full_pos})"
                )
                detected_errors = [
                    e for e in detected_errors if e.category != 'disk_full'
                ]

    # A missing grubenv alone is no fault: the VM boots without it.
    detected_errors = [
        e for e in detected_errors
        if e.name != GRUB_EFI_GRUBENV_PATTERN
        or any(other is not e and other.earlier_boot == e.earlier_boot
               for other in detected_errors)
    ]

    # Only the latest boot can justify a change. What an earlier boot printed
    # stays in the report as history, without fix commands.
    for err in detected_errors:
        if err.earlier_boot:
            err.suggested_fixes = []
            if err.category == 'oom':
                err.description = "The out-of-memory kill is from an earlier boot"
    if latest_boot_completed(ports[0]):
        latest_boot = 'completed'
    elif _boundaries(_BOOT_BOUNDARY_RE, ports[0]):
        latest_boot = 'not_completed'
    else:
        latest_boot = 'unknown'

    # Determine diagnosis status and recommendations
    if detected_errors and all(e.earlier_boot for e in detected_errors):
        diagnosis_status = "boot_errors_detected"
        recommendations = [
            "The errors are from an earlier boot; the latest boot shows none",
            "No repair is needed: the latest boot finished"
            if latest_boot == 'completed'
            else "The latest boot has not finished yet; run diagnose again"
        ]
    elif detected_errors:
        diagnosis_status = "boot_errors_detected"
        recommendations = [
            f"Found {len(detected_errors)} boot error(s) in serial console output",
            f"Use 'gce-rescue rescue {vm_name} --zone={zone}"
            + (f" --project={project}" if project else "")
            + "' to enter rescue mode",
            "Review the suggested fixes above for each detected error"
        ]
    else:
        diagnosis_status = "healthy"
        recommendations = [
            "No boot errors detected in serial console output",
            "VM appears to be booting normally"
        ]

        # Additional context based on VM status
        if vm_status == "TERMINATED":
            recommendations.append("Note: VM is currently stopped")
        elif vm_status == "RUNNING":
            recommendations.append("VM is currently running")

    return DiagnosisResult(
        vm_name=vm_name,
        zone=zone,
        status=vm_status,
        diagnosis_status=diagnosis_status,
        boot_errors=detected_errors,
        recommendations=recommendations,
        latest_boot=latest_boot
    )
