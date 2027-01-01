"""
GCE Rescue - Repair Orchestrator

Automates the full repair flow: diagnose -> rescue (with embedded fix) -> restore.
Fix scripts are embedded directly in the startup script - no SSH, no external tools.

Supported fix categories (filesystem/initramfs/grub scripts land with this
change):
    - fstab: Comments out invalid UUID/device/label entries
    - filesystem: Repairs the filesystem (fsck) before the mount attempt
    - machine_id: Regenerates a missing or invalid /etc/machine-id
    - initramfs: Rebuilds the initramfs inside the target chroot
    - selinux: Schedules a full relabel, switches SELINUXTYPE= to the
      installed policy or reinstalls a missing one, removes an autorelabel
      kernel argument; selinux=0 on the kernel command line as a last resort
    - grub: Reinstalls/regenerates the GRUB configuration
    - windows_boot_manager: Rebuilds the Windows Boot Configuration Data (BCD) store

Usage:
    orchestrator = RepairOrchestrator(compute, project, zone, vm_name, config, logger)
    orchestrator.validate()
    diagnosis = orchestrator.diagnose()
    orchestrator.execute(diagnosis)
"""

import sys
import threading
import time
import logging
import re
from pathlib import Path
from typing import Dict, Any, Optional, List, Set, Tuple

from googleapiclient import discovery
from googleapiclient.errors import HttpError
import google_auth_httplib2
import httplib2

from ..core.auth import RetryingHttpRequest
from ..core.config import RescueConfig, RestoreConfig, VERSION, build_user_agent
from ..core.diagnosis import (
    failed_mount_point, has_oom_kill, initramfs_kernel_versions,
    is_safe_root_device, latest_boot_output, merge_windows_serial_output,
    oom_kills_only_memcg,
)
from ..core.fix_catalog import (
    BOOT_HINT_PATTERNS, GRUB_EFI_GRUBENV_PATTERN,
    INITRAMFS_REBUILD_PATTERNS, SUPPORTED_FIX_CATEGORIES,
    grub_findings_only_missing_initrd, selinux_findings_only_relabel,
)
from ..core.machine_types import (
    in_place_change_blocker, is_valid_name, machine_type_name,
    next_larger_machine_type,
)
from ..operations import (
    DiagnoseOperation, SetMachineTypeOperation, StartVMOperation,
    StopVMOperation,
)
from ..utils.colors import green, red
from ..utils.command_result import PREFLIGHT, current_result
from ..utils.snapshots import find_safety_snapshots
from ..utils.os_detection import detect_boot_mode, detect_os_flavor
# Composition helpers shared with the rescue orchestrator (re-exported here
# for backward compatibility; RESCUE_COMPLETE_MARKER is the marker used by
# the rescue startup script).
from .compose import (
    REPAIR_RESULT_MARKER, RESCUE_COMPLETE_MARKER, compose_startup_script,
    is_safe_repair_target, strip_shebang,
)
from .checkpoint import CheckpointManager
from .rescue import RescueOrchestrator
from .restore import RestoreOrchestrator

# Marker prefixes emitted by fix scripts to serial console
REPAIR_LINE_MARKER = 'GCE-REPAIR-LINE:'

# systemd device units on the console, e.g. 'dev-sdc.device' or
# 'dev-disk-by\x2duuid-<uuid>.device' (escaped form, before decoding).
_SYSTEMD_DEVICE_UNIT_RE = re.compile(r'\b(dev-[\w\\.:+-]+?)\.device\b')
# Truncated form left in detected_pattern by the loose device-timeout rule
# ('Timed out waiting for device dev-sdc'). Only plain kernel disk names are
# trusted here; a truncated 'dev-disk' would match every by-* entry.
_TIMEOUT_KERNEL_DEVICE_RE = re.compile(
    r'Timed out waiting for device dev-'
    r'((?:sd|vd|xvd|hd)[a-z]+\d*|nvme\d+n\d+(?:p\d+)?)\b',
    re.IGNORECASE,
)
# 'Dependency failed for /datadisk.' -> /datadisk. Read from full context
# lines only: the fstab_dependency_failed rule stores just 'for /d'.
_DEPENDENCY_MOUNT_RE = re.compile(
    r'Dependency failed for (/\S*?)\.?\s*$', re.IGNORECASE
)
# Context lines that report a device that failed to appear. 'Found device'
# lines name healthy disks and must never produce a target.
_FAILED_DEVICE_LINE_RE = re.compile(
    r'start job is running for|timed out|Expecting device|Dependency failed for',
    re.IGNORECASE,
)
# by-* symlink directories that map to an fstab identifier prefix.
_BY_DIR_FSTAB_PREFIX = {
    'by-uuid': 'UUID=',
    'by-label': 'LABEL=',
    'by-partuuid': 'PARTUUID=',
    'by-partlabel': 'PARTLABEL=',
}


def _systemd_unescape(text: str) -> str:
    """Decode systemd \\xNN escapes (e.g. '\\x2d' -> '-')."""
    return re.sub(
        r'\\x([0-9a-fA-F]{2})', lambda m: chr(int(m.group(1), 16)), text
    )


def systemd_device_unit_to_fstab_target(unit: str) -> Optional[str]:
    """Map a systemd device unit name to the identifier fstab uses.

    systemd names device units after the device path with '/' turned into
    '-' and a literal '-' escaped as '\\x2d', so the path is recovered by
    splitting on '-' first and decoding each piece afterwards:

        dev-sdc1.device                  -> /dev/sdc1
        dev-disk-by\\x2duuid-<U>.device   -> UUID=<U>
        dev-disk-by\\x2dlabel-<L>.device  -> LABEL=<L>
        dev-disk-by\\x2did-<ID>.device    -> /dev/disk/by-id/<ID>

    Args:
        unit: Unit name, with or without the '.device' suffix.

    Returns:
        The fstab identifier, or None when the unit is not a block device
        that fstab can reference unambiguously (device-mapper/LVM units, or
        names that were already unescaped and lost their '-'/'/' boundary).
    """
    name = unit[:-len('.device')] if unit.endswith('.device') else unit
    if not name.startswith('dev-'):
        return None
    parts = [_systemd_unescape(p) for p in name.split('-')]
    if any(not p or '/' in p for p in parts):
        return None
    path = '/' + '/'.join(parts)

    if len(parts) == 2:
        # /dev/<kernel name>; /dev/mapper and /dev/disk are directories.
        return None if parts[1] in ('mapper', 'disk') else path
    if len(parts) == 4 and parts[1] == 'disk':
        prefix = _BY_DIR_FSTAB_PREFIX.get(parts[2])
        if prefix:
            return f'{prefix}{parts[3]}'
        if parts[2].startswith('by-'):
            return path
    return None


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
        return _systemd_unescape(match.group('quoted'))
    ends_text = not match.string[match.end():].strip()
    word = word.rstrip('"\'')
    if word.endswith((':', ',', ';')) or (ends_text and word.endswith('.')):
        word = word[:-1].rstrip('"\'')
    return _systemd_unescape(word)


# Fix scripts must run in dependency order, regardless of the order categories
# appear in the diagnosis:
#   1. filesystem — fsck first, so later fixes edit files on a clean
#      (mountable) filesystem; its pre-mount block must also run before the
#      base script's mount attempt.
#   2. disk_full — expand partition/filesystem and reclaim space before
#      later fixes (initramfs, grub) write new files to the boot disk.
#   3. fstab — mount-config edits on the now-clean filesystem.
#   4. machine_id — before the repairs that run kernel and GRUB tools, which
#      read /etc/machine-id.
#   5. initramfs — rebuild the initrd after config changes.
#   6. selinux — a relabel only matters once the disk mounts and the kernel
#      boots, so it follows the disk, filesystem and initramfs fixes.
#   7. grub — last on Linux, because GRUB config regeneration must see the
#      rebuilt initrd to reference the correct images.
#   8. windows_boot_manager — Windows BCD rebuild via windows_bcd_fix.ps1.
# Categories not listed here keep their diagnosis order, after the known ones.
FIX_EXECUTION_ORDER = [
    'filesystem', 'disk_full', 'fstab', 'machine_id', 'initramfs', 'selinux',
    'grub', 'windows_boot_manager',
]

# Explicit script filename overrides for categories whose fix script does not
# follow the default '<category>_fix.sh' naming convention (e.g. Windows .ps1).
CATEGORY_FIX_SCRIPTS = {
    'windows_boot_manager': 'windows_bcd_fix.ps1',
}

# Minimum verification timeouts (seconds) per fix category. The OS default
# (300s Linux) only covers the disk mount; a forced fsck, a tool install, or
# an initramfs rebuild inside the startup script routinely runs longer, and a
# verification timeout mid-fix misreports the repair as mount_failed while
# the fix is still writing to the disk. An explicit --verification-timeout
# always wins over these floors.
REPAIR_VERIFICATION_FLOOR = {
    'filesystem': 1800,  # e2fsck -f / xfs_repair scale with disk size
    'disk_full': 1800,   # e2fsck -f before resize2fs, same scale
    'initramfs': 900,    # rebuild + possible tool install
    'grub': 900,         # grub-install + config regeneration in chroot
    'selinux': 1200,     # policy reinstall: up to 3 package-manager runs
}

# Fixes that rewrite the filesystem of the original disk (fsck, resize). The
# pre-rescue snapshot is the only way back from them, so they do not run
# without one. The value names the fix in the error message.
SNAPSHOT_REQUIRED_CATEGORIES = {
    'filesystem': 'filesystem',
    'disk_full': 'disk-full',
}

# Post-restore boot check after an initramfs repair: dracut waits about 180 s
# for the root device before it gives up, so a rebuilt initramfs that still
# lacks the disk driver looks "healthy" for the first three minutes. The
# wait ends early as soon as the boot reaches userspace.
INITRAMFS_BOOT_WAIT_SECONDS = 270

# A missing systemd device can take 90 seconds to fail on a normal boot.
BOOT_WAIT_SECONDS = 150

# Post-restore boot check after an SELinux repair: a scheduled relabel
# (/.autorelabel) runs before the boot reaches userspace, rewrites the label
# of every file (minutes on a 10-50 GB root disk) and then reboots once, so
# the first boot never prints a success marker. The wait ends early as soon
# as the boot after the relabel reaches userspace.
SELINUX_BOOT_WAIT_SECONDS = 420

# Post-restore boot check after a Windows Boot Manager (BCD) repair: Windows
# Server boot plus GCEInstanceSetup ("Instance setup finished") routinely
# takes longer than 45 s to emit completion markers on serial port 1. The
# wait ends early once the latest boot reaches userspace.
WINDOWS_BOOT_WAIT_SECONDS = 180

# Post-restore boot wait per fix category; the longest one applies.
REPAIR_BOOT_WAIT_SECONDS = {
    'initramfs': INITRAMFS_BOOT_WAIT_SECONDS,
    'selinux': SELINUX_BOOT_WAIT_SECONDS,
    'windows_boot_manager': WINDOWS_BOOT_WAIT_SECONDS,
}

# Line the base mount script logs at startup-script start. Serial output can
# span several boots of the same VM within one rescue session; only markers
# after the LAST occurrence of this banner belong to the current repair run
# (earlier ones would double-count a previous attempt's fixes).
BOOT_BANNER = '=== GCE Rescue Auto-Mount Started ==='

# Per-session completion token the rescue orchestrator substitutes into the
# startup script (SESSION_ID_PLACEHOLDER). After an interrupted repair the
# token is still embedded in the VM's startup-script metadata, so resume()
# can recover it and check the guest attribute the fix session would have
# set on completion.
_SESSION_TOKEN_RE = re.compile(r'COMPLETE-[0-9a-f]{12}')

# Device-name heuristics for filesystem findings: on the ORIGINAL (booting)
# VM the boot disk is the first device (sda / nvme0n1); LVM roots surface as
# dm-* / mapper names. Anything clearly second-disk (sdb+, nvme1+, vdb+) is
# not repairable by rescuing the boot disk.
_BOOT_DEVICE_RE = re.compile(
    r'\b(sda\d*|nvme0n1(?:p\d+)?|dm-\d+|mapper/[\w-]+)\b', re.IGNORECASE
)
_NONBOOT_DEVICE_RE = re.compile(
    r'\b(sd[b-z]\d*|nvme[1-9]\d*n\d+(?:p\d+)?|vd[b-z]\d*)\b', re.IGNORECASE
)

# Maps raw rescue/restore step labels to user-friendly display names
RESCUE_SUBSTEP_LABELS = {
    'Stopping': 'Stopping VM',
    'Snapshotting': 'Creating snapshot',
    'Creating rescue disk': 'Creating rescue disk',
    'Starting': 'Starting rescue VM',
    'Attaching affected disk': 'Mounting disk',
}
RESTORE_SUBSTEP_LABELS = {
    'Stopping': 'Stopping VM',
    'Restoring affected disk': 'Restoring boot disk',
    'Starting': 'Starting VM',
}


# How long repair waits for a boot that just started to finish or to fail. A
# mount that fails takes systemd 90 seconds, plus the start of the VM.
LATEST_BOOT_WAIT_SECONDS = 120

# Metadata of a VM whose machine type is being changed: 'PREVIOUS NEW'.
MACHINE_TYPE_CHANGE_KEY = 'gce-rescue-machine-type-change'
_MACHINE_TYPE_CHANGE_RE = re.compile(r'([a-z0-9-]{1,63}) ([a-z0-9-]{1,63})')


def interrupted_machine_type_change(
        vm: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """The machine type change that an earlier run did not finish.

    Args:
        vm: The VM as returned by the API.

    Returns:
        Tuple of (previous type, new type), or None.
    """
    for item in vm.get('metadata', {}).get('items', []):
        if item.get('key') == MACHINE_TYPE_CHANGE_KEY:
            match = _MACHINE_TYPE_CHANGE_RE.fullmatch(
                str(item.get('value', '')))
            return (match.group(1), match.group(2)) if match else None
    return None


class RepairOrchestrator:
    """Orchestrates diagnose -> rescue (with fix) -> restore."""

    def __init__(self, compute, project: str, zone: str, vm_name: str,
                 config: RescueConfig = None, logger=None, log_file: str = None,
                 session_id: str = None, mode: str = None):
        self.compute = compute
        self.project = project
        self.zone = zone
        self.vm_name = vm_name
        self.config = config or RescueConfig()
        self.logger = logger
        self.log_file = log_file
        self.session_id = session_id
        self.mode = mode

        # OS type detected during validate(); 'unknown' until then.
        # Used to OS-scope post-repair boot verification (issue #124).
        self._os_type = 'unknown'
        # Most recent instance resource fetched from the API (validate() and
        # _load_base_script() refresh it). The fix script environment
        # (OS_FLAVOR, BOOT_MODE) is derived from it; None until fetched.
        self._vm_info: Optional[Dict[str, Any]] = None
        # Fix set recorded in the User-Agent (fix/fstab+grub, fix/custom)
        # once execute()/execute_custom() has chosen it; None before that,
        # so validation and diagnosis calls carry no fix/ field.
        self._fix_label: Optional[str] = None

        # Progress tracking
        self._spinner_thread = None
        self._spinner_stop = False
        self._is_debug_mode = False
        self._progress_started = False
        self._progress_phases = []
        self._progress_lock = threading.Lock()
        self._total_steps = 3  # Rescue, Repair, Restore

        # Substep tracking (updated by progress callbacks from sub-orchestrators)
        self._current_phase = ''
        self._current_substep = ''
        self._current_line_substeps: List[str] = []

        # When True, _init_progress() skips the "Repairing instance" header
        # (caller prints its own concise header before execute())
        self._suppress_header = False

    def _log_info(self, message: str):
        if self.logger:
            self.logger.info(message)

    def _log_debug(self, message: str):
        if self.logger:
            self.logger.debug(f"[Repair] {message}", stacklevel=2)

    def _log_error(self, message: str):
        if self.logger:
            self.logger.error(message)

    def _log_failure(self, message: str, step: Optional[str] = None):
        """Log the reason why the command fails, and keep it for the result."""
        self._log_error(message)
        current_result().record_error(message, step)

    def _ua(self, step: str) -> str:
        """Build User-Agent string for the given step."""
        return build_user_agent(
            session_id=self.session_id, command='repair',
            mode=self.mode, step=step, fix=self._fix_label
        )

    def _create_tracked_client(self, user_agent: str):
        """Create a compute client with custom User-Agent for analytics."""
        credentials = self.compute._http.credentials

        def _request_builder(http, *args, **kwargs):
            headers = kwargs.setdefault('headers', {})
            headers['user-agent'] = user_agent
            auth_http = google_auth_httplib2.AuthorizedHttp(
                credentials, http=httplib2.Http()
            )
            return RetryingHttpRequest(auth_http, *args, **kwargs)

        return discovery.build(
            'compute', 'v1', credentials=credentials,
            cache_discovery=False, requestBuilder=_request_builder
        )

    def validate_rescue_permissions(self) -> bool:
        """Check disk and instance permissions only for rescue-based repairs."""
        from ..validators import IAMPermissionsValidator, ValidationRunner

        runner = ValidationRunner()
        runner.add(IAMPermissionsValidator(
            self.compute, self.project, self.zone, self.vm_name,
            tracking_label=self._ua('val-iam'),
            check_resize=bool(self.config.resize_disk_gb)
        ))
        results = runner.run_all(self.logger)
        if not results.all_passed():
            results.print_failures()
            return False
        return True

    def validate(self, *, defer_rescue_permissions: bool = False) -> bool:
        """Check credentials, VM state and OS before selecting a repair."""
        from ..validators import (
            ValidationRunner, CredentialsValidator,
            VMStateValidator,
        )

        runner = ValidationRunner()
        runner.add(CredentialsValidator(self.compute, self.project, self.zone))
        runner.add(VMStateValidator(
            self.compute, self.project, self.zone, self.vm_name,
            tracking_label=self._ua('val-vm-state')
        ))

        results = runner.run_all(self.logger)
        if not results.all_passed():
            results.print_failures()
            return False

        if not defer_rescue_permissions and not self.validate_rescue_permissions():
            return False

        # Detect the target VM's OS for repair composition and post-repair
        # boot verification.
        from ..utils.os_detection import detect_os_type
        compute = self._create_tracked_client(self._ua('val-os'))
        vm_info = compute.instances().get(
            project=self.project, zone=self.zone, instance=self.vm_name
        ).execute()
        self._vm_info = vm_info
        os_type = detect_os_type(vm_info)
        # Keep the detected OS for post-repair boot verification, so the
        # diagnosis engine only scores OS-appropriate patterns (issue #124:
        # Windows boots were scored against Linux-only patterns and always
        # verified as healthy).
        self._os_type = os_type
        # Validate a custom fix script's pre-mount markers BEFORE any VM
        # mutation (composition otherwise fails at rescue step 6, after the
        # VM was stopped and disks swapped).
        if self.config.fix_script:
            from .compose import extract_premount_blocks
            try:
                extract_premount_blocks(strip_shebang(self.config.fix_script))
            except ValueError as e:
                self._log_failure(f"Invalid --fix-script: {e}", PREFLIGHT)
                return False

        # Verify fix scripts exist for all supported categories
        fixes_dir = Path(__file__).parent.parent / 'startup_scripts' / 'fixes'
        for cat in SUPPORTED_FIX_CATEGORIES:
            script_path = fixes_dir / CATEGORY_FIX_SCRIPTS.get(cat, f'{cat}_fix.sh')
            if not script_path.exists():
                self._log_failure(
                    f"Fix script missing for category '{cat}': {script_path}\n"
                    f"The repair tool may not be installed correctly. "
                    f"Try reinstalling: pip install --force-reinstall .",
                    PREFLIGHT
                )
                return False

        self._log_debug("Validation passed")
        return True

    def diagnose(self) -> Optional[Dict[str, Any]]:
        """Run diagnosis and return the diagnosis dict (or None on failure).

        'boot_errors' holds what the latest boot shows, plus out-of-memory
        kills of earlier boots (see oom_resize_blocker). Other errors of
        earlier boots are in 'earlier_boot_errors': nothing is repaired for
        them.
        """
        return self._diagnose(stabilize=True)

    def diagnose_when_booted(self) -> Optional[Dict[str, Any]]:
        """diagnose(), once the latest boot has finished or failed.

        Waits LATEST_BOOT_WAIT_SECONDS at most.
        """
        return self._diagnose(wait_for_boot=LATEST_BOOT_WAIT_SECONDS)

    def _diagnose(self, **options) -> Optional[Dict[str, Any]]:
        diagnose_op = DiagnoseOperation(
            self.compute, self.project, self.zone, self.logger
        )
        result = diagnose_op.execute(
            self.vm_name, tracking_label=self._ua('diagnose'), **options
        )

        if not result.success:
            self._log_failure(f"Diagnosis failed: {result.message}", result.operation_name)
            return None

        diagnosis = result.rollback_data
        earlier = [e for e in diagnosis['boot_errors']
                   if e.get('earlier_boot') and e['category'] != 'oom']
        return dict(
            diagnosis, earlier_boot_errors=earlier,
            boot_errors=[e for e in diagnosis['boot_errors']
                         if e not in earlier])

    def _filesystem_errors_on_boot_disk(self, diagnosis: Dict[str, Any]) -> bool:
        """Whether the filesystem findings could concern the boot disk.

        filesystem patterns survive boot success, so a healthy-booting VM
        with a corrupt SECONDARY disk still diagnoses 'filesystem' - but a
        rescue cycle only ever fscks the boot disk, so repairing it would
        stop the VM for nothing and report NO_ISSUES. Returns False only
        when EVERY filesystem finding names a clearly non-boot device
        (sdb+/nvme1+/vdb+); ambiguous findings keep the category fixable.
        """
        saw_any = False
        for err in diagnosis.get('boot_errors', []):
            if err.get('category') != 'filesystem':
                continue
            saw_any = True
            text = ' '.join(
                str(err.get(key, ''))
                for key in ('detected_pattern', 'description', 'evidence')
            )
            if _BOOT_DEVICE_RE.search(text) or not _NONBOOT_DEVICE_RE.search(text):
                return True
        return not saw_any

    def _initramfs_rebuild_applicable(self, diagnosis: Dict[str, Any]) -> bool:
        """Whether an initramfs rebuild can address the initramfs findings.

        True when at least one initramfs finding is in
        INITRAMFS_REBUILD_PATTERNS (missing, corrupt or driver-less image).
        Findings outside that set (root= names a device that does not
        exist, /sysroot itself fails to mount, emergency shell without the
        warning naming the cause) cannot be changed by a rebuild.

        False as well when the root filesystem sits on device-mapper (an
        lvm or crypt finding, or root=/dev/mapper/...): the rescue flow
        mounts plain partitions only, so initramfs_fix.sh could only report
        "not a Linux root filesystem" after a full stop/rescue/restore cycle.
        """
        errors = diagnosis.get('boot_errors', [])
        names = [
            err.get('name', '')
            for err in errors
            if err.get('category') == 'initramfs'
        ]
        if not names:
            return True
        if any(err.get('category') in ('lvm', 'crypt') for err in errors):
            return False
        if any(str(err.get('root_device') or '').startswith(
                   ('/dev/mapper/', '/dev/dm-'))
               for err in errors if err.get('category') == 'initramfs'):
            return False
        return any(n in INITRAMFS_REBUILD_PATTERNS for n in names)

    def _grub_covered_by_initramfs(self, diagnosis: Dict[str, Any]) -> bool:
        """Whether every grub finding is just a missing initramfs image.

        See fix_catalog.grub_findings_only_missing_initrd; diagnose's report
        uses the same check so it recommends the repair that will run.
        """
        return grub_findings_only_missing_initrd(
            diagnosis.get('boot_errors', []))

    def _grub_initrd_only(self, diagnosis: Dict[str, Any]) -> bool:
        """Whether the grub findings are handed to the initramfs repair.

        True when the initramfs repair is available and every grub finding
        only reports a missing initramfs image. The GRUB line then proves
        the image is missing, so the rebuild runs even when the initramfs
        findings next to it are symptom-only (or there are none).
        """
        return ('initramfs' in SUPPORTED_FIX_CATEGORIES
                and self._grub_covered_by_initramfs(diagnosis))

    def get_fixable_categories(self, diagnosis: Dict[str, Any]) -> List[str]:
        """Return list of categories from diagnosis that have fix scripts.

        The list is sorted into FIX_EXECUTION_ORDER (filesystem, disk_full,
        fstab, machine_id, initramfs, selinux, grub) so fix scripts always
        compose in dependency order; unknown categories keep their diagnosis order
        after the known ones.
        filesystem is excluded when its findings only name non-boot devices
        (see _filesystem_errors_on_boot_disk); initramfs is excluded when a
        rebuild cannot fix any of its findings (see
        _initramfs_rebuild_applicable).
        """
        categories = []
        seen = set()
        for err in diagnosis.get('boot_errors', []):
            cat = err.get('category', '')
            if err.get('name') == GRUB_EFI_GRUBENV_PATTERN:
                continue  # GRUB itself is intact
            if cat in SUPPORTED_FIX_CATEGORIES and cat not in seen:
                seen.add(cat)
                categories.append(cat)
        if ('filesystem' in categories
                and not self._filesystem_errors_on_boot_disk(diagnosis)):
            categories.remove('filesystem')
            self._log_debug(
                "filesystem findings reference only non-boot devices; "
                "excluded from rescue-based repair"
            )
        # GRUB 'file .../initramfs-<ver>.img not found' alone is a rebuild
        # case: on BLS systems (RHEL 9 family) GRUB refuses the entry and no
        # kernel runs, so there is no initramfs finding at all. The
        # initramfs repair rebuilds the image and regenerates the GRUB
        # config, so GRUB is not reinstalled.
        grub_initrd_only = ('grub' in categories
                            and self._grub_initrd_only(diagnosis))
        if ('initramfs' in categories and not grub_initrd_only
                and not self._initramfs_rebuild_applicable(diagnosis)):
            categories.remove('initramfs')
            self._log_debug(
                "initramfs findings cannot be fixed by an initramfs "
                "rebuild; excluded from automated repair"
            )
        if grub_initrd_only:
            categories.remove('grub')
            if 'initramfs' not in categories:
                categories.append('initramfs')
            self._log_debug(
                "grub findings only report a missing initramfs image; "
                "the initramfs repair rebuilds it and regenerates the "
                "GRUB config, so GRUB is not reinstalled"
            )
        if ('selinux' in categories
                and not self._selinux_repair_applicable(diagnosis)):
            categories.remove('selinux')
            self._log_debug(
                "selinux findings only show a relabel in progress, which "
                "resolves itself; excluded from automated repair"
            )
        if ('disk_full' in categories
                and getattr(self.config, 'resize_disk_gb', None) == 0):
            categories.remove('disk_full')
            self._log_debug(
                "disk_full excluded from repair because resize_disk_gb=0"
            )
        if ('fstab' in categories and len(categories) > 1
                and not self._extract_fstab_targets(diagnosis)):
            # fstab_fix.sh only comments out entries named in the findings;
            # with none it does nothing, so it must not block the other
            # repairs (seen live: a shutdown-time 'mount: ...' line on SLES).
            categories.remove('fstab')
            self._log_debug(
                "fstab findings name no fstab entry; excluded so the other "
                "repairs can run"
            )
        # Stable sort: known categories in execution order, unknowns after
        # them in their original (diagnosis) order.
        categories.sort(
            key=lambda c: FIX_EXECUTION_ORDER.index(c)
            if c in FIX_EXECUTION_ORDER else len(FIX_EXECUTION_ORDER)
        )
        return categories

    def get_unfixable_categories(self, diagnosis: Dict[str, Any]) -> List[str]:
        """Return list of categories from diagnosis that lack fix scripts.

        Includes filesystem when its findings only name non-boot devices:
        the category has a fix script, but rescuing the boot disk cannot
        repair a secondary disk, so the user gets manual guidance instead.
        Likewise includes initramfs when a rebuild cannot fix any of its
        findings.
        """
        categories = []
        seen = set()
        for err in diagnosis.get('boot_errors', []):
            cat = err.get('category', '')
            if err.get('name') in BOOT_HINT_PATTERNS:
                continue  # explains a failure, is none itself
            if cat not in SUPPORTED_FIX_CATEGORIES and cat not in seen:
                seen.add(cat)
                categories.append(cat)
        if ('filesystem' not in categories
                and any(e.get('category') == 'filesystem'
                        for e in diagnosis.get('boot_errors', []))
                and not self._filesystem_errors_on_boot_disk(diagnosis)):
            categories.append('filesystem')
        if ('initramfs' not in categories
                and any(e.get('category') == 'initramfs'
                        for e in diagnosis.get('boot_errors', []))
                and not self._grub_initrd_only(diagnosis)
                and not self._initramfs_rebuild_applicable(diagnosis)):
            categories.append('initramfs')
        if ('selinux' not in categories
                and any(e.get('category') == 'selinux'
                        for e in diagnosis.get('boot_errors', []))
                and not self._selinux_repair_applicable(diagnosis)):
            categories.append('selinux')
        return categories

    def _selinux_repair_applicable(self, diagnosis: Dict[str, Any]) -> bool:
        """Return True if a selinux finding needs more than waiting.

        The relabel banner alone marks a normal relabel that reboots the VM
        when done; repairing then would stop the VM mid-relabel. Only a
        finding other than the banner (the policy failed to load) is
        repaired. The diagnose report uses the same check
        (selinux_findings_only_relabel), so both agree.
        """
        boot_errors = diagnosis.get('boot_errors', [])
        return (any(e.get('category') == 'selinux' for e in boot_errors)
                and not selinux_findings_only_relabel(boot_errors))

    def execute(self, diagnosis: Dict[str, Any]) -> Dict[str, Any]:
        """Execute the full repair: rescue (with fix script) -> parse results -> restore.

        Args:
            diagnosis: Diagnosis dict from diagnose()

        Returns:
            Dict with keys: status, fixed_count, fix_lines, error,
            snapshot_name, duration_seconds
        """
        fixable = self.get_fixable_categories(diagnosis)
        if not fixable:
            return {'status': 'no_fix', 'fixed_count': 0, 'fix_lines': [],
                    'error': None, 'snapshot_name': None, 'duration_seconds': 0}
        # From here on every repair API call records the fix set applied.
        # get_fixable_categories() already returns FIX_EXECUTION_ORDER order.
        self._fix_label = '+'.join(fixable)

        # Destructive-fix guard: these repairs run fsck on the user's
        # original disk - the pre-rescue snapshot is the ONLY rollback for
        # whatever fsck rewrites, so it is non-negotiable here.
        needs_snapshot = next(
            (SNAPSHOT_REQUIRED_CATEGORIES[c] for c in fixable
             if c in SNAPSHOT_REQUIRED_CATEGORIES), None)
        if needs_snapshot and not self.config.create_snapshot:
            self._log_error(
                f"{needs_snapshot.capitalize()} repair runs a destructive "
                "fsck on the original disk and requires the pre-rescue "
                "snapshot as its rollback. Re-run without --no-snapshot."
                + (" To leave the disk size alone, use --resize-disk-gb=0."
                   if 'disk_full' in fixable else "")
            )
            return {'status': 'error', 'fixed_count': 0, 'fix_lines': [],
                    'error': f'{needs_snapshot} repair requires a snapshot '
                             '(--no-snapshot was given)',
                    'snapshot_name': None, 'duration_seconds': 0}

        # Windows diagnosis-driven fixes delegate composition to RescueOrchestrator
        # via fix_script (same path as execute_custom) so rescue_mount_windows.ps1
        # placeholders (disk name, RDP password) are resolved cleanly.
        if self._os_type == 'windows':
            win_fix = '\n\n'.join(self._get_fix_script(cat) for cat in fixable)
            self._log_debug(f"Loaded Windows repair fix script ({len(win_fix)} bytes)")
            return self._run_repair_flow(
                fix_script=win_fix, fixable_categories=fixable
            )

        # Generate repair startup script (Linux)
        repair_script = self._generate_repair_script(diagnosis)
        self._log_debug(f"Generated repair script ({len(repair_script)} bytes)")

        return self._run_repair_flow(repair_script, fixable_categories=fixable)

    def execute_custom(self) -> Dict[str, Any]:
        """Execute repair with the custom fix script from config (--fix-script).

        Skips diagnosis entirely: the engineer supplied the fix, so the flow is
        rescue (mount + custom script) -> parse results -> restore -> verify.

        The fix script is propagated onto the inner rescue config (instead of
        a full startup-script override) so the rescue orchestrator composes it
        per-OS — bash for Linux, PowerShell for Windows — with all placeholders
        (disk name, Windows rescue password) resolved as usual.

        Returns:
            Dict with keys: status, fixed_count, fix_lines, error,
            snapshot_name, duration_seconds
        """
        self._fix_label = 'custom'
        return self._run_repair_flow(fix_script=self.config.fix_script)

    def oom_resize_blocker(self, diagnosis: Dict[str, Any]) -> Optional[str]:
        """Return why a larger machine type cannot fix the oom findings.

        Returns None when the machine type repair applies: the diagnosis
        has an oom finding, the latest boot has a kill, at least one kill
        in that boot was VM-wide (not a memory cgroup hitting its own
        limit), and Compute Engine supports the change for this VM.

        Kills stay in the serial buffer across reboots, so only the latest
        boot is looked at, the same as the check after the change
        (_verify_boot_after_repair with latest_boot_only=True).
        """
        if not any(e.get('category') == 'oom'
                   for e in diagnosis.get('boot_errors', [])):
            return "no out-of-memory kill was detected"
        compute = self._create_tracked_client(self._ua('oom-serial'))
        serial_output = compute.instances().getSerialPortOutput(
            project=self.project, zone=self.zone, instance=self.vm_name
        ).execute().get('contents', '')
        latest_boot = latest_boot_output(serial_output)
        if not has_oom_kill(latest_boot):
            return (
                "the out-of-memory kill is from an earlier boot; the VM has "
                "not run out of memory since it last started"
            )
        if oom_kills_only_memcg(latest_boot):
            return (
                "every kill hit a memory cgroup limit (container or service), "
                "not the VM's memory; raise that limit instead"
            )
        # Checked before the VM is stopped: the stop alone would already
        # discard the data on a Local SSD.
        vm_info = self._vm_info or {}
        unsupported = in_place_change_blocker(
            {'name': machine_type_name(vm_info.get('machineType', ''))})
        if unsupported is None and any(
                disk.get('type') == 'SCRATCH'
                for disk in vm_info.get('disks', [])):
            unsupported = "the VM has Local SSD attached"
        if unsupported:
            return (
                f"{unsupported}, and Compute Engine cannot change the machine "
                f"type of such a VM in place; move the workload to a new, "
                f"larger VM instead"
            )
        return None

    def missing_machine_type_permission(self) -> Optional[str]:
        """Return the permission the machine type change needs, if missing.

        Checked before the VM is stopped: without it the change fails
        with a 403 only once the VM is down.
        """
        permissions = [
            'compute.instances.get', 'compute.instances.stop',
            'compute.instances.start', 'compute.instances.setMachineType',
        ]
        compute = self._create_tracked_client(self._ua('val-set-machine-type'))
        granted = compute.instances().testIamPermissions(
            project=self.project, zone=self.zone, resource=self.vm_name,
            body={'permissions': permissions}
        ).execute().get('permissions', [])
        return next((p for p in permissions if p not in granted), None)

    def propose_machine_type(self) -> Dict[str, Any]:
        """Return the current machine type and the proposed larger one.

        Returns:
            Dict with 'current' (machine type name), 'proposed' (the
            machineTypes item, or None for custom types and types already
            at the largest size of their series) and 'machine_types' (the
            zone's machineTypes items by name, plus the current type when it
            is a custom type).
        """
        current = machine_type_name((self._vm_info or {}).get('machineType', ''))
        compute = self._create_tracked_client(self._ua('machine-types'))
        machine_types = []
        request = compute.machineTypes().list(project=self.project, zone=self.zone)
        while request is not None:
            response = request.execute()
            machine_types.extend(response.get('items', []))
            request = compute.machineTypes().list_next(
                previous_request=request, previous_response=response
            )
        by_name = {mt.get('name'): mt for mt in machine_types}
        if current not in by_name:
            try:
                current_type = self.find_machine_type(current)
            except HttpError as e:
                # Only its memory is unknown then; the change is possible.
                self._log_debug(f"Could not look up {current}: {e}")
                current_type = None
            if current_type:
                by_name[current] = current_type
        return {
            'current': current,
            'proposed': next_larger_machine_type(current, machine_types),
            'machine_types': by_name,
        }

    def find_machine_type(self, name: str) -> Optional[Dict[str, Any]]:
        """Look up one machine type of the zone.

        Unlike machineTypes.list, this also finds custom types.

        Returns:
            The machineTypes item, or None if there is no such type.
        """
        if not is_valid_name(name):
            return None
        compute = self._create_tracked_client(self._ua('machine-type'))
        try:
            return compute.machineTypes().get(
                project=self.project, zone=self.zone, machineType=name
            ).execute()
        except HttpError as e:
            if e.resp.status == 404:
                return None
            raise

    def save_machine_type_change(self, value: Optional[str]) -> bool:
        """Save the machine type change in progress, or remove it with None.

        A failure is not an error for the caller: it only means that an
        interrupted change cannot be finished by the next run.
        """
        metadata = CheckpointManager(self.compute, self.project, self.zone,
                                     self.vm_name, self.logger)
        try:
            items, fingerprint = metadata._get_vm_metadata()
            if items.get(MACHINE_TYPE_CHANGE_KEY) == value:
                return True
            if value is None:
                del items[MACHINE_TYPE_CHANGE_KEY]
            else:
                items[MACHINE_TYPE_CHANGE_KEY] = value
            return metadata._set_vm_metadata(items, fingerprint)
        except Exception as e:  # pylint: disable=broad-except
            self._log_debug(f"Could not save the machine type change: {e}")
            return False

    def execute_machine_type_change(
            self, machine_type: str,
            previous_type: Optional[str] = None) -> Dict[str, Any]:
        """Change the machine type; an interrupted run can be finished later.

        See _change_machine_type for the steps. The change is saved in the
        VM metadata until the VM runs again.

        Args:
            machine_type: The new machine type.
            previous_type: The type before the change, when this finishes the
                change of an interrupted run.
        """
        try:
            if previous_type is None and not self._save_new_change(machine_type):
                self._log_error(
                    "Warning: the progress could not be saved. If this run is "
                    "interrupted, start the VM yourself.")
            return self._change_machine_type(machine_type, previous_type)
        except KeyboardInterrupt:
            self._log_error(
                "\nInterrupted: the VM may be stopped. Run the same repair "
                "command again to finish the change and start the VM.")
            raise

    def _save_new_change(self, machine_type: str) -> bool:
        try:
            vm = self.compute.instances().get(
                project=self.project, zone=self.zone, instance=self.vm_name
            ).execute()
            current = machine_type_name(vm['machineType'])
        except Exception as e:  # pylint: disable=broad-except
            self._log_debug(f"Could not read the VM: {e}")
            return False
        return self.save_machine_type_change(f"{current} {machine_type}")

    def _machine_type_change_done(self) -> Dict[str, Any]:
        """Forget the saved change, unless the VM still has to be started.

        Returns:
            The VM as it is now, empty if it could not be read.
        """
        try:
            vm = self.compute.instances().get(
                project=self.project, zone=self.zone, instance=self.vm_name
            ).execute()
        except Exception as e:  # pylint: disable=broad-except
            self._log_debug(f"Could not read the VM: {e}")
            return {}
        if (vm.get('status') == 'RUNNING'
                and not self.save_machine_type_change(None)):
            self._log_debug("The saved machine type change was not removed")
        return vm

    def _change_machine_type(self, machine_type: str,
                             previous_type: Optional[str]) -> Dict[str, Any]:
        """Repair oom findings by moving the VM to a larger machine type.

        API-only flow, no rescue mode: stop -> set machine type -> start ->
        boot verification on the latest boot only (the serial buffer can
        still hold the kills of earlier boots). If the type change fails,
        the VM is started again unchanged; if the VM fails to start with the
        new type (e.g. no capacity in the zone), the original type is set
        back and the VM started with it.

        Returns:
            Dict with the same keys as execute(), plus new_machine_type and
            previous_machine_type once the type was changed. When it failed,
            also vm_status and vm_machine_type: what the VM really has at
            the end, None if it could not be read.
        """
        self._fix_label = 'oom'
        start_time = time.time()

        def result(status: str, error: Optional[str] = None, **extra):
            if status != 'success':
                vm = self._machine_type_change_done()
                extra['vm_status'] = vm.get('status')
                extra['vm_machine_type'] = (
                    machine_type_name(vm.get('machineType', '')) or None)
            return {
                'status': status,
                'fixed_count': 1 if status == 'success' else 0,
                'fix_lines': extra.pop('fix_lines', []),
                'error': error,
                'snapshot_name': None,
                'duration_seconds': time.time() - start_time,
                'new_machine_type': machine_type,
                **extra,
            }

        stop_vm = StopVMOperation(self.compute, self.project, self.zone, self.logger)
        set_type = SetMachineTypeOperation(self.compute, self.project, self.zone, self.logger)
        start_vm = StartVMOperation(self.compute, self.project, self.zone, self.logger)

        stopped = stop_vm.execute(
            vm_name=self.vm_name, timeout=self.config.vm_stop_timeout,
            discard_local_ssd=self.config.force,
            tracking_label=self._ua('vm-stop')
        )
        if not stopped.success:
            return result('failed', stopped.error or stopped.message)

        changed = set_type.execute(
            vm_name=self.vm_name, machine_type=machine_type,
            tracking_label=self._ua('set-machine-type')
        )
        if not changed.success:
            if stopped.rollback_data['original_status'] == 'RUNNING':
                self._start_again(start_vm, 'rollback-vm-stop')
            return result('failed', changed.error or changed.message)
        if previous_type:
            changed.rollback_data['previous_machine_type'] = previous_type
        previous_type = changed.rollback_data['previous_machine_type']

        started = start_vm.execute(
            vm_name=self.vm_name, timeout=self.config.vm_start_timeout,
            tracking_label=self._ua('vm-start')
        )
        if not started.success:
            self._log_error(
                f"VM did not start with {machine_type}; restoring "
                f"{previous_type}"
            )
            if set_type.rollback(
                    changed.rollback_data,
                    tracking_label=self._ua('rollback-set-machine-type')):
                self._start_again(start_vm, 'vm-start-original')
            return result('failed', started.error or started.message,
                          previous_machine_type=previous_type)

        self._machine_type_change_done()
        boot_check = self._verify_boot_after_repair(latest_boot_only=True)
        return result(
            'success',
            fix_lines=[f"Machine type changed {previous_type} -> {machine_type}"],
            previous_machine_type=previous_type,
            boot_verified=boot_check.get('verified'),
            boot_errors_after=boot_check.get('errors', []),
        )

    def _start_again(self, start_vm: StartVMOperation, step: str) -> None:
        """Start the VM after a failed change; say why if it does not start."""
        started = start_vm.execute(
            vm_name=self.vm_name, timeout=self.config.vm_start_timeout,
            tracking_label=self._ua(step)
        )
        if not started.success:
            self._log_error(
                f"The VM could not be started again: {started.message}")

    def _run_repair_flow(self, repair_script: Optional[str] = None,
                         fix_script: Optional[str] = None,
                         fixable_categories: Optional[List[str]] = None
                         ) -> Dict[str, Any]:
        """Run the repair flow with the given fix payload.

        Shared by diagnosis-driven repair (execute), which passes a fully
        composed startup script as repair_script plus its fixable_categories
        (used to scale the verification timeout and to make the snapshot
        mandatory for destructive categories), and custom fix scripts
        (execute_custom), which pass fix_script for per-OS composition inside
        the rescue orchestrator. Flow: rescue with the fix embedded -> parse
        repair results from serial console -> restore -> post-restore boot
        check.
        """
        # Initialize progress display
        self._init_progress()
        start_time = time.time()

        try:
            # Phase 1: Rescue with embedded fix script
            self._update_progress("Rescue")
            rescue_config = RescueConfig()
            rescue_config.create_snapshot = self.config.create_snapshot
            rescue_config.force = self.config.force
            # Propagate custom rescue image settings (issue #102)
            rescue_config.custom_rescue_image = self.config.custom_rescue_image
            rescue_config.custom_rescue_image_size_gb = self.config.custom_rescue_image_size_gb
            # Custom fix script (--fix-script): composed per-OS by the rescue
            # orchestrator's startup-script generation
            rescue_config.fix_script = fix_script
            # Propagate explicit --verification-timeout (issue #123); OS-aware
            # defaults come from RescueConfig itself.
            rescue_config.verification_timeout_override = (
                self.config.verification_timeout_override
            )

            categories = fixable_categories or []
            if 'disk_full' in categories and self.config.resize_disk_gb:
                rescue_config.resize_disk_gb = self.config.resize_disk_gb
            # fsck rewrites the original disk in place; if the snapshot step
            # fails there is no rollback, so its failure must abort the
            # rescue instead of being logged and skipped.
            if any(c in SNAPSHOT_REQUIRED_CATEGORIES for c in categories):
                rescue_config.require_snapshot = True
            # Raise the verification budget for long-running fix categories
            # (fsck, initramfs rebuild) unless the user set an explicit
            # timeout - see REPAIR_VERIFICATION_FLOOR.
            if rescue_config.verification_timeout_override is None and categories:
                floor = max(
                    (REPAIR_VERIFICATION_FLOOR.get(c, 0) for c in categories),
                    default=0,
                )
                if floor > rescue_config.effective_verification_timeout('linux'):
                    rescue_config.verification_timeout_override = floor
                    self._log_debug(
                        f"Verification timeout raised to {floor}s for "
                        f"long-running fix categories {categories}"
                    )

            rescue = RescueOrchestrator(
                compute=self.compute, project=self.project, zone=self.zone,
                vm_name=self.vm_name, config=rescue_config, logger=self.logger,
                log_file=self.log_file, startup_script_override=repair_script,
                suppress_progress=True,
                progress_callback=self._make_progress_callback(
                    "Rescue", RESCUE_SUBSTEP_LABELS
                ),
                session_id=self.session_id, mode=self.mode,
                fix_label=self._fix_label,
                interrupt_hint=[
                    "To roll back, or to continue if the VM is already in "
                    "rescue mode, run:",
                    f"  $ gce-rescue repair {self.vm_name} "
                    f"--zone={self.zone} --project={self.project}",
                ]
            )
            # Skip validation (already done)
            if not rescue.execute():
                current_result().record_step_failure(rescue)
                self._finish_progress(False)
                self._log_error("Rescue phase failed. Check logs for details.")
                return {
                    'status': 'rescue_failed', 'fixed_count': 0,
                    'fix_lines': [], 'error': 'Rescue phase failed',
                    'snapshot_name': rescue.snapshot_name,
                    'duration_seconds': time.time() - start_time
                }

            snapshot_name = rescue.snapshot_name
            snapshot_warning = getattr(rescue, 'snapshot_warning', None)

            # Phase 2: Parse repair results from serial console
            self._update_progress("Repair")
            with self._progress_lock:
                self._current_substep = 'Applying fix'
            repair_results = self._parse_repair_results()
            with self._progress_lock:
                if (self._current_line_substeps
                        and self._current_line_substeps[-1]
                        != 'Applying fix'):
                    self._current_line_substeps.append('Applying fix')
                elif not self._current_line_substeps:
                    self._current_line_substeps.append('Applying fix')
                self._current_substep = 'Verifying fix'
            self._log_debug(f"Repair results: {repair_results}")

            # Zip per-marker outcomes back onto the requested categories.
            # Scripts compose in exactly the get_fixable_categories() order
            # and each emits ONE result marker, so serial marker order ==
            # category order. A length mismatch means serial dropped a
            # marker - attribution would be a guess, so the key is omitted
            # entirely (correctness over completeness). Custom --fix-script
            # flows have no categories and never get the key.
            if fixable_categories:
                marker_results = repair_results.get('marker_results', [])
                if len(marker_results) == len(fixable_categories):
                    repair_results['category_outcomes'] = [
                        {'category': category, 'kind': marker['kind'],
                         'count': marker['count'], 'reason': marker['reason']}
                        for category, marker
                        in zip(fixable_categories, marker_results)
                    ]
                else:
                    self._log_debug(
                        f"Marker/category count mismatch "
                        f"({len(marker_results)} markers for "
                        f"{len(fixable_categories)} categories); omitting "
                        f"per-category outcomes"
                    )

            # If mount failed (no completion marker found by verify), don't restore
            if not rescue.verification_succeeded:
                self._finish_progress(False)
                # Be explicit when verification actually timed out (vs. an
                # unknown state), including how long we waited — mirrors the
                # rescue command's messaging (#133). Category floors can raise
                # the timeout, so the number tells the user what was tried.
                vr = getattr(rescue, 'verification_result', None)
                details = (vr.details if vr else None) or {}
                mount_error = details.get('console_error')
                if mount_error:
                    self._log_failure(
                        f"The affected disk was not mounted: {mount_error}",
                        "Verify Startup"
                    )
                elif details.get('timed_out'):
                    secs = details.get('timeout_seconds')
                    self._log_failure(
                        f"Startup verification timed out after {secs}s. "
                        "The disk may not have mounted.", "Verify Startup"
                    )
                else:
                    self._log_failure(
                        "Startup script did not complete. The disk may not have mounted.",
                        "Verify Startup"
                    )
                # Fix scripts emit LINE/RESULT markers before the completion
                # marker, so anything already parsed explains WHY the mount
                # failed (e.g. an unrepairable filesystem).
                if repair_results.get('error'):
                    self._log_error(
                        f"Reported by the fix script: {repair_results['error']}"
                    )
                for fix_line in repair_results.get('fix_lines', []):
                    self._log_error(f"  {fix_line}")
                if not mount_error:
                    self._log_error(
                        "A long-running fix (fsck, initramfs rebuild) may "
                        "still be executing - check the serial console before "
                        "restoring, or the restore can interrupt it mid-write."
                    )
                self._log_error(
                    "VM is in rescue mode for manual investigation."
                )
                self._log_error("")
                self._log_error("Connect to investigate:")
                self._log_error(
                    f"  $ gcloud compute ssh {self.vm_name} "
                    f"--zone={self.zone} --project={self.project}"
                )
                self._log_error("")
                self._log_error("When done, restore with:")
                self._log_error(
                    f"  $ gce-rescue restore {self.vm_name} "
                    f"--zone={self.zone} --project={self.project}"
                )
                return {
                    'status': 'mount_failed', 'fixed_count': 0,
                    'fix_lines': [], 'error': 'Disk mount did not complete',
                    'snapshot_name': snapshot_name,
                    'snapshot_warning': snapshot_warning,
                    'duration_seconds': time.time() - start_time
                }

            # Phase 3: Restore
            self._update_progress("Restore")
            restore_config = RestoreConfig()
            restore_config.delete_rescue_disk = True

            restore = RestoreOrchestrator(
                compute=self.compute, project=self.project, zone=self.zone,
                vm_name=self.vm_name, config=restore_config, logger=self.logger,
                log_file=self.log_file, suppress_progress=True,
                progress_callback=self._make_progress_callback(
                    "Restore", RESTORE_SUBSTEP_LABELS
                ),
                session_id=self.session_id, mode=self.mode,
                fix_label=self._fix_label,
                interrupt_hint=self._restore_interrupt_hint()
            )
            if not restore.execute():
                current_result().record_step_failure(restore)
                self._finish_progress(False)
                self._log_error("Restore phase failed.")
                self._log_error(
                    "VM may be in rescue mode. Try restoring manually:"
                )
                self._log_error(
                    f"  $ gce-rescue restore {self.vm_name} "
                    f"--zone={self.zone} --project={self.project}"
                )
                return {
                    'status': 'restore_failed',
                    'fixed_count': repair_results.get('fixed_count', 0),
                    'fix_lines': repair_results.get('fix_lines', []),
                    'error': 'Restore phase failed',
                    'snapshot_name': snapshot_name,
                    'snapshot_warning': snapshot_warning,
                    'duration_seconds': time.time() - start_time
                }

            self._finish_progress(True)

            # Post-restore boot verification
            boot_check = self._verify_boot_after_repair(categories)
            repair_results['snapshot_name'] = snapshot_name
            repair_results['snapshot_warning'] = snapshot_warning
            repair_results['duration_seconds'] = time.time() - start_time
            repair_results['boot_verified'] = boot_check.get('verified')
            repair_results['boot_errors_after'] = boot_check.get('errors', [])
            return repair_results

        except KeyboardInterrupt:
            self._stop_interrupted_progress()
            raise
        except Exception as e:
            self._finish_progress(False)
            self._log_error(f"Unexpected error during repair: {e}")
            return {
                'status': 'error', 'fixed_count': 0,
                'fix_lines': [], 'error': str(e),
                'snapshot_name': None,
                'duration_seconds': time.time() - start_time
            }

    def _find_rescue_snapshot(self) -> Optional[str]:
        """Find the pre-rescue snapshot name from VM metadata.

        During rescue, the original disk name is stored in metadata as
        'rescue-original-disk'; utils.snapshots finds its snapshots.

        Returns:
            Name of the newest snapshot, None if there is none or it failed.
        """
        try:
            compute = self._create_tracked_client(self._ua('snapshot-lookup'))
            vm_info = compute.instances().get(
                project=self.project, zone=self.zone, instance=self.vm_name
            ).execute()

            # Get original disk name from rescue metadata
            original_disk = None
            for item in vm_info.get('metadata', {}).get('items', []):
                if item.get('key') == 'rescue-original-disk':
                    original_disk = item.get('value')
                    break

            if not original_disk:
                self._log_debug("No rescue-original-disk in metadata")
                return None

            snapshots = find_safety_snapshots(
                compute, self.project, self.zone, original_disk)
            if not snapshots:
                self._log_debug(f"No safety snapshot of {original_disk} found")
                return None

            name = snapshots[0].get('name')
            if snapshots[0].get('status') == 'FAILED':
                self._log_debug(f"Rescue snapshot {name} failed")
                return None
            self._log_debug(f"Found rescue snapshot: {name}")
            return name

        except Exception as e:
            self._log_debug(f"Could not find rescue snapshot: {e}")
            return None

    def _rescue_fixes_completed(self) -> bool:
        """Whether the interrupted session's fix scripts COMPLETED.

        resume() restores immediately, and restore stops the VM - if a fix
        is still running (fsck mid-repair, initramfs mid-rebuild) that stop
        interrupts it mid-write on the very disk being repaired. Completion
        is confirmed by ANY of:
          1. Session token: the rescue startup script (still in the VM's
             metadata after an interruption) embeds a per-session
             COMPLETE-<12hex> token; the script sets the gce-rescue/status
             guest attribute to that exact token as its final step. A match
             is the deterministic signal rescue verification itself uses.
          2. Serial fallback: the current boot's serial output contains the
             completion marker (covers older sessions and guest attributes
             being unavailable).
        Returns False when neither confirms - the caller must NOT restore.
        """
        try:
            compute = self._create_tracked_client(self._ua('resume-check'))
        except Exception as e:
            self._log_debug(f"Could not create tracked client: {e}")
            compute = self.compute

        # Signal 1: session token from metadata matches the guest attribute
        token = None
        try:
            vm_info = compute.instances().get(
                project=self.project, zone=self.zone, instance=self.vm_name
            ).execute()
            for item in vm_info.get('metadata', {}).get('items', []):
                if item.get('key') in ('startup-script',
                                       'windows-startup-script-ps1'):
                    match = _SESSION_TOKEN_RE.search(item.get('value') or '')
                    if match:
                        token = match.group(0)
                        break
        except Exception as e:
            self._log_debug(f"Could not read startup-script metadata: {e}")

        if token:
            try:
                resp = compute.instances().getGuestAttributes(
                    project=self.project, zone=self.zone,
                    instance=self.vm_name, queryPath='gce-rescue/status'
                ).execute()
                values = [str(resp.get('variableValue', ''))]
                values += [
                    str(item.get('value', ''))
                    for item in resp.get('queryValue', {}).get('items', [])
                ]
                if any(v.strip().upper() == token.upper() for v in values):
                    self._log_debug(
                        "Fix completion confirmed via session guest attribute"
                    )
                    return True
            except Exception as e:
                self._log_debug(
                    f"Could not read completion guest attribute: {e}"
                )

        # Signal 2 (fallback): completion marker on the current boot's serial
        try:
            serial_response = compute.instances().getSerialPortOutput(
                project=self.project, zone=self.zone, instance=self.vm_name
            ).execute()
            windowed = self._window_to_last_boot(
                serial_response.get('contents', '')
            )
            if RESCUE_COMPLETE_MARKER in windowed:
                self._log_debug("Fix completion confirmed via serial marker")
                return True
        except Exception as e:
            self._log_debug(f"Could not check serial for completion: {e}")

        return False

    def _stop_interrupted_progress(self):
        """End the progress display after Ctrl+C.

        Its thread would write over the messages that follow, and can crash
        Python while it exits. In the final boot check the display has
        already ended, with a restored VM, so nothing is reported as failed.
        """
        if not self._spinner_stop:
            self._finish_progress(False)

    def _restore_interrupt_hint(self) -> List[str]:
        """What to do after Ctrl+C in the restore phase.

        Only restore knows how to finish an interrupted restore; another
        repair would start over on a VM with its disks half exchanged.
        """
        return [
            "To finish restoring the VM, run:",
            f"  $ gce-rescue restore {self.vm_name} "
            f"--zone={self.zone} --project={self.project}",
        ]

    def resume(self) -> Dict[str, Any]:
        """Resume an interrupted repair: parse results from serial console + restore.

        Called when the VM is already in rescue mode from a previous repair attempt.
        Skips the rescue phase entirely.

        Refuses to restore ('fix_in_progress') when the previous session's
        fix scripts cannot be confirmed complete - restoring stops the VM,
        which would interrupt a still-running fsck/rebuild mid-write.

        Returns:
            Dict with keys: status, fixed_count, fix_lines, error,
            snapshot_name, duration_seconds
        """
        self._total_steps = 2  # Repair, Restore (rescue already done)

        # Look up snapshot from the original rescue phase
        snapshot_name = self._find_rescue_snapshot()

        # Safety guard: only restore once the fix session is confirmed done.
        if not self._rescue_fixes_completed():
            self._log_error(
                "Cannot confirm that the previous repair's fix scripts have "
                "finished - the fix may still be running."
            )
            self._log_error(
                "Restoring now would stop the VM and could interrupt a "
                "long-running fix (fsck, initramfs rebuild) mid-write."
            )
            self._log_error("")
            self._log_error("Check the serial console for progress:")
            self._log_error(
                f"  $ gcloud compute instances get-serial-port-output "
                f"{self.vm_name} --zone={self.zone} --project={self.project}"
            )
            self._log_error("")
            self._log_error("Re-run repair once the fix has finished:")
            self._log_error(
                f"  $ gce-rescue repair {self.vm_name} "
                f"--zone={self.zone} --project={self.project}"
            )
            self._log_error("")
            self._log_error(
                "To restore anyway (deliberate manual override):"
            )
            self._log_error(
                f"  $ gce-rescue restore {self.vm_name} "
                f"--zone={self.zone} --project={self.project}"
            )
            return {
                'status': 'fix_in_progress', 'fixed_count': 0,
                'fix_lines': [],
                'error': 'Fix completion could not be confirmed; '
                         'the fix may still be running',
                'snapshot_name': snapshot_name,
                'duration_seconds': 0
            }

        self._init_progress()
        start_time = time.time()

        try:
            # Phase 1: Parse repair results from serial console
            self._update_progress("Repair")
            with self._progress_lock:
                self._current_substep = 'Verifying fix'
            repair_results = self._parse_repair_results()
            self._log_debug(f"Repair results: {repair_results}")

            # Phase 2: Restore
            self._update_progress("Restore")
            restore_config = RestoreConfig()
            restore_config.delete_rescue_disk = True

            restore = RestoreOrchestrator(
                compute=self.compute, project=self.project, zone=self.zone,
                vm_name=self.vm_name, config=restore_config, logger=self.logger,
                log_file=self.log_file, suppress_progress=True,
                progress_callback=self._make_progress_callback(
                    "Restore", RESTORE_SUBSTEP_LABELS
                ),
                session_id=self.session_id, mode=self.mode,
                fix_label=self._fix_label,
                interrupt_hint=self._restore_interrupt_hint()
            )
            if not restore.execute():
                current_result().record_step_failure(restore)
                self._finish_progress(False)
                self._log_error("Restore phase failed.")
                self._log_error(
                    "VM may be in rescue mode. Try restoring manually:"
                )
                self._log_error(
                    f"  $ gce-rescue restore {self.vm_name} "
                    f"--zone={self.zone} --project={self.project}"
                )
                return {
                    'status': 'restore_failed',
                    'fixed_count': repair_results.get('fixed_count', 0),
                    'fix_lines': repair_results.get('fix_lines', []),
                    'error': 'Restore phase failed',
                    'snapshot_name': snapshot_name,
                    'duration_seconds': time.time() - start_time
                }

            self._finish_progress(True)

            # Post-restore boot verification
            boot_check = self._verify_boot_after_repair()
            repair_results['snapshot_name'] = snapshot_name
            repair_results['duration_seconds'] = time.time() - start_time
            repair_results['boot_verified'] = boot_check.get('verified')
            repair_results['boot_errors_after'] = boot_check.get('errors', [])
            return repair_results

        except KeyboardInterrupt:
            self._stop_interrupted_progress()
            raise
        except Exception as e:
            self._finish_progress(False)
            self._log_error(f"Unexpected error during resume: {e}")
            return {
                'status': 'error', 'fixed_count': 0,
                'fix_lines': [], 'error': str(e),
                'snapshot_name': snapshot_name,
                'duration_seconds': time.time() - start_time
            }

    def _extract_fstab_targets(self, diagnosis: Dict[str, Any]) -> List[str]:
        """Extract specific identifiers from fstab error patterns for targeted fixing.

        Parses detected_pattern strings from diagnosis boot_errors to extract
        UUIDs, device paths, and mount points that the fix script should target.
        This prevents false-positive commenting of legitimate secondary disk entries.

        Returns:
            Deduplicated list of identifiers as fstab writes them (UUID=...,
            LABEL=..., /dev/..., mount paths). The fix script compares whole
            fields, so each value keeps its type.
        """
        targets = []
        seen = set()

        # (regex, prefix that makes the captured value an fstab identifier)
        extraction_patterns = [
            # UUID from "UUID=xxx" or "can't find UUID=xxx" (not PARTUUID=)
            (r'(?<!PART)UUID=([\w-]+)', 'UUID='),
            # UUID from /dev/disk/by-uuid/xxx paths
            (r'/by-uuid/([\w-]+)', 'UUID='),
            # Systemd device unit, already decoded: dev-disk-by-uuid-UUID.device
            (r'dev-disk-by-uuid-([\w-]+)\.device', 'UUID='),
            # PARTUUID from "PARTUUID=xxx", by-partuuid path or systemd unit
            (r'PARTUUID=([\w-]+)', 'PARTUUID='),
            (r'/by-partuuid/([\w-]+)', 'PARTUUID='),
            (r'dev-disk-by-partuuid-([\w-]+)\.device', 'PARTUUID='),
            # Raw device like /dev/sdb1
            (r'/dev/(sd[a-z]+\d*)', '/dev/'),
            # Raw NVMe devices (e.g. /dev/nvme0n1, /dev/nvme1n1p2)
            (r'/dev/(nvme\d+n\d+(?:p\d+)?)', '/dev/'),
        ]

        for err in diagnosis.get('boot_errors', []):
            if err.get('category') != 'fstab':
                continue
            pattern_text = err.get('detected_pattern', '')
            if not pattern_text:
                continue

            # Labels are read before the escapes are decoded: '\x20' is a space
            # inside a label, not the end of it.
            labels = []
            for regex, prefix in _LABEL_PATTERNS:
                match = regex.search(pattern_text)
                if match:
                    label = _console_label(match)
                    if label:
                        labels.append(prefix + label)

            # Decode systemd hex escapes (e.g. \x2d -> '-') before matching
            pattern_text = re.sub(
                r'\\x([0-9a-fA-F]{2})',
                lambda m: chr(int(m.group(1), 16)),
                pattern_text
            )

            for regex, prefix in extraction_patterns:
                match = re.search(regex, pattern_text, re.IGNORECASE)
                if match:
                    value = prefix + match.group(1)
                    if value not in seen:
                        seen.add(value)
                        targets.append(value)

            for value in labels + self._extract_systemd_unit_targets(err):
                if value not in seen:
                    seen.add(value)
                    targets.append(value)

        unsafe = [t for t in targets if not is_safe_repair_target(t)]
        if unsafe:
            # Serial console text is guest-controlled; such a value would
            # be written into the rescue VM's startup script.
            self._log_debug(
                f"Ignoring {len(unsafe)} repair target(s) with unexpected "
                f"characters")
            targets = [t for t in targets if is_safe_repair_target(t)]

        if not targets:
            self._log_debug(
                "No fstab repair targets extracted from diagnosis patterns"
            )
        else:
            self._log_debug(f"Extracted fstab repair targets: {targets}")

        return targets

    @staticmethod
    def _extract_systemd_unit_targets(err: Dict[str, Any]) -> List[str]:
        """Targets named by systemd device units and failed mount points.

        A device-timeout finding often carries only a truncated unit name
        ('Timed out waiting for device dev-sdc'), while the lines around it
        name the full unit and the mount that depended on it:

            [*     ] A start job is running for dev-sdc.device (5s / 1min 30s)
            [DEPEND] Dependency failed for /datadisk.

        Those context lines are read with narrow patterns only, so a healthy
        neighbour ('Mounted /boot/efi.', 'Found device ...') never becomes a
        target. The root and /sysroot mounts are never returned.
        """
        targets: List[str] = []
        pattern_text = err.get('detected_pattern', '') or ''
        lines = [pattern_text] + [
            line for line in (err.get('context_lines') or [])
            if isinstance(line, str)
        ]

        match = _TIMEOUT_KERNEL_DEVICE_RE.search(pattern_text)
        if match:
            targets.append(f'/dev/{match.group(1)}')

        for line in lines:
            if not _FAILED_DEVICE_LINE_RE.search(line):
                continue
            for unit in _SYSTEMD_DEVICE_UNIT_RE.findall(line):
                value = systemd_device_unit_to_fstab_target(unit)
                if value:
                    targets.append(value)

        mount_points = [failed_mount_point(pattern_text)]
        for line in err.get('context_lines') or []:
            if not isinstance(line, str):
                continue
            match = _DEPENDENCY_MOUNT_RE.search(line)
            if match:
                mount_points.append(match.group(1))

        for mount_point in mount_points:
            mount_point = mount_point.rstrip('/')
            if (not mount_point or mount_point == '/sysroot'
                    or mount_point.startswith('/sysroot/')):
                continue
            targets.append(mount_point)

        return targets

    def _load_base_script(self) -> str:
        """Load rescue_mount.sh with the disk placeholder resolved.

        Looks up the VM's boot disk name via the API, validates it, and
        substitutes it into the base mount script.

        Raises:
            ValueError: If the boot disk cannot be determined or has an
                invalid name.
        """
        # Load base rescue mount script
        script_dir = Path(__file__).parent.parent / 'startup_scripts'
        base_script_path = script_dir / 'rescue_mount.sh'

        with open(base_script_path, 'r', encoding='utf-8') as f:
            base_script = f.read()

        # Get original disk name for placeholder replacement
        compute = self._create_tracked_client(self._ua('script-vm-info'))
        vm_info = compute.instances().get(
            project=self.project, zone=self.zone, instance=self.vm_name
        ).execute()
        self._vm_info = vm_info
        original_disk = None
        for disk in vm_info.get('disks', []):
            if disk.get('boot'):
                original_disk = disk['source'].split('/')[-1]
                break

        if not original_disk:
            raise ValueError("Could not determine original boot disk name")

        # Validate disk name
        if not re.match(r'^[a-z]([-a-z0-9]*[a-z0-9])?$', original_disk):
            raise ValueError(f"Disk name contains invalid characters: {original_disk}")

        # Replace disk placeholder
        return base_script.replace('DISK_NAME_PLACEHOLDER', original_disk)

    def _generate_repair_script(self, diagnosis: Dict[str, Any]) -> str:
        """Generate combined startup script: rescue_mount.sh + fix script(s).

        Loads rescue_mount.sh, appends the fix script(s) selected from
        diagnosis, and relocates the completion marker to the very end.
        """
        base_script = self._load_base_script()

        # Get fix scripts for fixable categories
        fixable = self.get_fixable_categories(diagnosis)
        fix_scripts = []
        for category in fixable:
            fix_script = self._get_fix_script(category)
            fix_scripts.append(fix_script)

        if not fix_scripts:
            raise ValueError(
                f"No fix scripts were loaded for categories {fixable}. "
                f"Cannot proceed with repair."
            )

        # Extract repair targets from diagnosis for targeted fixing
        targets = self._extract_fstab_targets(diagnosis)

        # initramfs repair targets the kernel that failed to boot; None
        # keeps GCE_FAILING_KERNEL out of scripts that do not need it.
        failing_kernel = None
        root_device = None
        if 'initramfs' in fixable:
            failing_kernel = self._extract_failing_kernel(diagnosis)
            root_device = self._extract_root_device(diagnosis)

        # Fix script environment: where the affected disk came from and how
        # it boots, both taken from the instance resource fetched above so
        # scripts need not re-detect the distribution or probe the rescue
        # VM's firmware. Empty when no instance data is available.
        vm_info = self._vm_info or {}
        os_flavor = detect_os_flavor(vm_info)
        boot_mode = detect_boot_mode(vm_info)
        self._log_debug(
            f"Fix script environment: OS_FLAVOR={os_flavor} BOOT_MODE={boot_mode}"
        )
        # selinux repair tells a relabel that already ran (and did not let
        # the VM boot) from a policy load failure by the finding names.
        selinux_findings = None
        if 'selinux' in fixable:
            selinux_findings = self._extract_selinux_findings(diagnosis)

        return compose_startup_script(base_script, fix_scripts, targets,
                                      failing_kernel=failing_kernel,
                                      root_device=root_device,
                                      os_flavor=os_flavor,
                                      boot_mode=boot_mode,
                                      selinux_findings=selinux_findings)

    def _extract_selinux_findings(self, diagnosis: Dict[str, Any]) -> List[str]:
        """Return the distinct selinux pattern names in the diagnosis.

        compose_startup_script re-validates the names before they are
        injected into the startup script as GCE_SELINUX_FINDINGS.
        """
        names: List[str] = []
        for err in diagnosis.get('boot_errors', []):
            if err.get('category') != 'selinux':
                continue
            name = err.get('name') or ''
            if name and name not in names:
                names.append(name)
        self._log_debug(f"selinux findings from diagnosis: {names}")
        return names

    def _extract_failing_kernel(self, diagnosis: Dict[str, Any]) -> str:
        """Return the version of the kernel that failed to boot, or ''.

        Taken from the kernel_version recorded on initramfs findings and on
        GRUB 'initramfs image not found' findings (see
        initramfs_kernel_versions). If the findings disagree (they came from
        different boots in the serial buffer) or none carries a version,
        returns '' and the fix script targets the newest installed kernel
        instead. Values that fail is_safe_kernel_version() are ignored (the
        value is injected into a shell script).
        """
        versions = initramfs_kernel_versions(diagnosis.get('boot_errors', []))
        if len(versions) == 1:
            self._log_debug(f"Failing kernel from diagnosis: {versions[0]}")
            return versions[0]
        if versions:
            self._log_debug(
                f"initramfs findings name different kernels {versions}; "
                f"the fix script will target the newest installed kernel"
            )
        else:
            self._log_debug(
                "No failing kernel version in diagnosis; the fix script "
                "will target the newest installed kernel"
            )
        return ''

    def _extract_root_device(self, diagnosis: Dict[str, Any]) -> str:
        """Return the root= device of the boot that failed, or ''.

        Taken from the root_device recorded on initramfs findings, with the
        same rules as _extract_failing_kernel: one unique value is used,
        disagreeing or missing values give '' (the fix script then skips
        its root-device check). Values failing is_safe_root_device() are
        ignored (the value is injected into a shell script).
        """
        devices = []
        for err in diagnosis.get('boot_errors', []):
            if err.get('category') != 'initramfs':
                continue
            device = err.get('root_device') or ''
            if is_safe_root_device(device) and device not in devices:
                devices.append(device)
        if len(devices) == 1:
            self._log_debug(f"Root device from diagnosis: {devices[0]}")
            return devices[0]
        if devices:
            self._log_debug(
                f"initramfs findings name different root devices {devices}; "
                f"the fix script will not check the root device"
            )
        return ''

    def _get_fix_script(self, category: str) -> str:
        """Load fix script template for a category.

        Raises:
            FileNotFoundError: If the fix script file does not exist.
            ValueError: If the fix script file is empty.
        """
        fixes_dir = Path(__file__).parent.parent / 'startup_scripts' / 'fixes'
        script_path = fixes_dir / CATEGORY_FIX_SCRIPTS.get(category, f'{category}_fix.sh')

        if not script_path.exists():
            raise FileNotFoundError(
                f"Fix script missing for category '{category}': {script_path}. "
                f"Cannot proceed with repair — the fix would not be applied."
            )

        with open(script_path, 'r', encoding='utf-8') as f:
            content = f.read()

        if not content.strip():
            raise ValueError(
                f"Fix script for category '{category}' is empty: {script_path}. "
                f"Cannot proceed with repair — the fix would not be applied."
            )

        # Remove shebang line if present (already in base script)
        if content.startswith('#!/bin/bash'):
            content = content.split('\n', 1)[1]

        return content

    def _parse_repair_results(self) -> Dict[str, Any]:
        """Parse repair results from serial console output.

        Looks for GCE-REPAIR-LINE: and GCE-REPAIR-RESULT: markers.
        Checks both default port and port 2 as fallback.

        Each fix script emits exactly one GCE-REPAIR-RESULT marker, so a
        multi-category repair produces several. They are aggregated into the
        single status contract the CLI consumes (cli/repair.py):
          - fixed_count is the SUM of all SUCCESS counts.
          - 'failed' if ANY script reported FAILED; error joins all failure
            reasons with '; '. Partial success is represented within this
            status: fixed_count and fix_lines still carry the fixes that DID
            apply, which the CLI's 'failed' branch already prints.
          - else 'success' if any script reported SUCCESS.
          - else 'no_issues' if any script reported NO_ISSUES.
          - else 'unknown' (no markers found).

        Alongside the aggregate, marker_results preserves the PER-SCRIPT
        outcomes in serial order (one entry per GCE-REPAIR-RESULT marker):
        {'kind': 'success'|'no_issues'|'failed', 'count': int,
        'reason': Optional[str]}. Fix scripts compose in category order, so
        the caller can zip this back onto the categories it requested.

        Returns:
            Dict with: status, fixed_count, fix_lines, error, marker_results
        """
        serial_output = ''
        try:
            compute = self._create_tracked_client(self._ua('serial-parse'))
            # Try default port first (matches verify_startup behavior)
            serial_response = compute.instances().getSerialPortOutput(
                project=self.project, zone=self.zone,
                instance=self.vm_name
            ).execute()
            serial_output = self._window_to_last_boot(
                serial_response.get('contents', '')
            )

            # If no repair markers found, try port 2 as fallback
            if REPAIR_RESULT_MARKER not in serial_output:
                self._log_debug("No repair markers on default port, trying port 2")
                serial_response = compute.instances().getSerialPortOutput(
                    project=self.project, zone=self.zone,
                    instance=self.vm_name, port=2
                ).execute()
                port2_output = self._window_to_last_boot(
                    serial_response.get('contents', '')
                )
                if REPAIR_RESULT_MARKER in port2_output:
                    serial_output = port2_output
        except Exception as e:
            self._log_debug(f"Could not fetch serial console: {e}")
            return {
                'status': 'unknown', 'fixed_count': 0,
                'fix_lines': [], 'error': f'Could not read serial console: {e}',
                'marker_results': []
            }

        # Single pass: collect fix lines and aggregate result markers. The
        # per-segment counter tracks [FIXED] lines since the previous result
        # marker, so a SUCCESS marker with an unparseable count falls back to
        # the count of ITS OWN script's fixes (not every script's lines).
        fix_lines = []
        saw_success = False
        saw_no_issues = False
        fixed_count = 0
        segment_fixed_lines = 0
        failures: List[str] = []
        marker_results: List[Dict[str, Any]] = []

        for line in serial_output.split('\n'):
            if REPAIR_LINE_MARKER in line:
                idx = line.index(REPAIR_LINE_MARKER)
                content = line[idx + len(REPAIR_LINE_MARKER):].strip()
                fix_lines.append(content)
                if content.startswith('[FIXED]'):
                    segment_fixed_lines += 1
            elif REPAIR_RESULT_MARKER in line:
                idx = line.index(REPAIR_RESULT_MARKER)
                result_str = line[idx + len(REPAIR_RESULT_MARKER):].strip()

                if result_str.startswith('SUCCESS:'):
                    saw_success = True
                    try:
                        count = int(result_str.split(':')[1])
                    except (ValueError, IndexError):
                        count = segment_fixed_lines
                    fixed_count += count
                    marker_results.append(
                        {'kind': 'success', 'count': count, 'reason': None}
                    )
                elif result_str.startswith('NO_ISSUES:'):
                    saw_no_issues = True
                    marker_results.append(
                        {'kind': 'no_issues', 'count': 0, 'reason': None}
                    )
                elif result_str.startswith('FAILED:'):
                    reason = result_str.split(':', 1)[1] if ':' in result_str else 'Unknown'
                    failures.append(reason)
                    marker_results.append(
                        {'kind': 'failed', 'count': 0, 'reason': reason}
                    )
                segment_fixed_lines = 0

        error = None
        if failures:
            # Any failure makes the whole repair 'failed'; fixed_count and
            # fix_lines still reflect the fixes that DID apply (partial
            # success), which the CLI's failed branch prints.
            status = 'failed'
            error = '; '.join(failures)
        elif saw_success:
            status = 'success'
        elif saw_no_issues:
            status = 'no_issues'
            fixed_count = 0
        else:
            status = 'unknown'
            fixed_count = 0

        if status == 'unknown':
            self._log_debug(
                f"No repair markers found in serial output "
                f"({len(serial_output)} bytes)"
            )

        return {
            'status': status, 'fixed_count': fixed_count,
            'fix_lines': fix_lines, 'error': error,
            'marker_results': marker_results
        }

    @staticmethod
    def _window_to_last_boot(serial_output: str) -> str:
        """Slice serial output to the current boot's startup-script run.

        Serial output accumulates across VM restarts within a session, so
        markers from a PREVIOUS repair attempt would be aggregated (and
        double-counted) into this one. Only content after the last mount
        banner belongs to the current run; output without the banner is
        returned whole (pre-banner failures, custom scripts).
        """
        serial_output = serial_output.replace('\r', '')
        idx = serial_output.rfind(BOOT_BANNER)
        if idx != -1:
            return serial_output[idx:]
        return serial_output

    def _verify_boot_after_repair(
            self, categories: Optional[List[str]] = None,
            latest_boot_only: bool = False) -> Dict[str, Any]:
        """Check if the VM boots successfully after repair.

        Waits for the VM to generate new serial console output after restore,
        then analyzes it for boot errors. The wait ends early once the latest
        boot reaches userspace (see latest_boot_completed). After an
        initramfs repair the budget is longer: an initramfs that still lacks
        the disk driver only fails after dracut's device-wait timeout
        (about three minutes), which a fixed 45 s wait would call healthy.
        After an SELinux repair it is longer still: the scheduled relabel
        runs, then reboots (see REPAIR_BOOT_WAIT_SECONDS). After a Windows
        Boot Manager repair it waits longer for Windows startup and guest
        agent / metadata script completion markers on serial port 1.

        Args:
            categories: Fix categories that were applied (None for custom
                fix scripts).
            latest_boot_only: Analyze only the latest boot, for findings
                that survive a successful boot (e.g. oom kills of the
                boots before the repair).

        Returns:
            Dict with: verified (bool/None), errors (list of error descriptions)
        """
        from ..core.diagnosis import analyze_serial_output, latest_boot_completed

        POLL_SECONDS = 15
        deadline = max(
            [BOOT_WAIT_SECONDS]
            + [REPAIR_BOOT_WAIT_SECONDS.get(c, 0) for c in categories or []]
        )
        self._log_debug(
            f"Waiting up to {deadline}s for VM to boot before verification"
        )

        def _fetch_serial():
            compute = self._create_tracked_client(self._ua('boot-verify'))
            serial_response = compute.instances().getSerialPortOutput(
                project=self.project, zone=self.zone,
                instance=self.vm_name
            ).execute()
            port1_output = serial_response.get('contents', '')
            serial_output = port1_output

            # Windows boot-manager / EMS errors surface on serial port 2, not
            # the default port 1. Merge port 2 for Windows so post-repair
            # diagnosis sees the same buffer diagnose analyzed, while keeping
            # port 1 separate for latest_boot_completed() because port 2 also
            # begins with OVMF BdsDxe/UEFI banners that would otherwise look
            # like a later boot after port 1.
            if self._os_type == 'windows':
                try:
                    port2_response = compute.instances().getSerialPortOutput(
                        project=self.project, zone=self.zone,
                        instance=self.vm_name, port=2
                    ).execute()
                    port2_output = port2_response.get('contents', '')
                    serial_output = merge_windows_serial_output(
                        port1_output, port2_output, 'RUNNING'
                    )
                except Exception as e:
                    self._log_debug(
                        f"Could not fetch serial port 2 for boot verify: {e}"
                    )
            return port1_output, serial_output

        try:
            serial_output = ''
            waited = 0
            while True:
                step = min(
                    45 if waited == 0 else POLL_SECONDS, deadline - waited
                )
                for i in range(step):
                    sys.stdout.write(
                        f"\rVerifying boot (waiting {deadline - waited - i}s "
                        f"for serial output)..."
                    )
                    sys.stdout.flush()
                    time.sleep(1)
                waited += step
                port1_output, serial_output = _fetch_serial()
                boot_completed = latest_boot_completed(port1_output)
                if boot_completed:
                    self._log_debug(
                        f"Boot completed after {waited}s; verifying now"
                    )
                    break
                if waited >= deadline:
                    break

            if latest_boot_only:
                serial_output = latest_boot_output(serial_output)
            if not serial_output or len(serial_output.strip()) < 50:
                sys.stdout.write("\r" + " " * 60 + "\r")
                sys.stdout.flush()
                self._log_debug("Serial output too short for boot verification")
                return {'verified': None, 'errors': []}

            diagnosis = analyze_serial_output(
                serial_output=serial_output,
                vm_name=self.vm_name,
                zone=self.zone,
                vm_status='RUNNING',
                os_type=self._os_type
            )

            sys.stdout.write("\r" + " " * 60 + "\r")
            sys.stdout.flush()

            # Hints do not show that the boot failed.
            errors = [e for e in diagnosis.boot_errors
                      if e.name not in BOOT_HINT_PATTERNS]
            if (diagnosis.diagnosis_status == 'healthy'
                    or (diagnosis.boot_errors and not errors)):
                if not boot_completed:
                    self._log_debug("Boot completion could not be confirmed")
                    return {'verified': None, 'errors': []}
                self._log_debug("Boot verification: VM is booting normally")
                return {'verified': True, 'errors': []}
            elif diagnosis.diagnosis_status == 'boot_errors_detected':
                error_descs = [
                    f"{e.category}: {e.description}"
                    for e in errors if not e.earlier_boot
                ]
                if not error_descs:
                    if diagnosis.latest_boot == 'completed':
                        return {'verified': True, 'errors': []}
                    error_descs = [
                        f"boot: the VM has not finished booting after {waited}s"]
                self._log_debug(
                    f"Boot verification: {len(error_descs)} error(s) still detected"
                )
                return {'verified': False, 'errors': error_descs}
            else:
                return {'verified': None, 'errors': []}

        except Exception as e:
            sys.stdout.write("\r" + " " * 60 + "\r")
            sys.stdout.flush()
            self._log_debug(f"Boot verification failed: {e}")
            return {'verified': None, 'errors': []}

    # --- Progress display ---

    def _make_progress_callback(self, phase: str, label_map: Dict[str, str]):
        """Return a callback that updates the current substep display.

        Args:
            phase: Phase name shown to user (e.g. "Rescue", "Restore")
            label_map: Maps raw step labels to user-friendly names
        """
        def callback(raw_label: str):
            display_label = label_map.get(raw_label, raw_label)
            with self._progress_lock:
                self._current_phase = phase
                # Record previous substep in trail before moving to next
                if (self._current_substep
                        and self._current_substep != display_label
                        and (not self._current_line_substeps
                             or self._current_line_substeps[-1]
                             != self._current_substep)):
                    self._current_line_substeps.append(
                        self._current_substep
                    )
                self._current_substep = display_label
        return callback

    def _init_progress(self):
        """Initialize multi-line progress display."""
        console_level = getattr(
            self.logger, 'console_level', self.logger.level
        ) if self.logger else logging.INFO
        self._is_debug_mode = console_level <= logging.DEBUG
        self._progress_phases = []
        self._progress_lock = threading.Lock()
        self._current_phase = ''
        self._current_substep = ''
        self._current_line_substeps: List[str] = []

        if not self._is_debug_mode:
            if not self._suppress_header:
                sys.stdout.write(f"Repairing instance [{self.vm_name}]:\n")
                sys.stdout.flush()
            self._spinner_stop = False
            self._spinner_thread = threading.Thread(
                target=self._run_spinner, daemon=True
            )
            self._spinner_thread.start()

        self._progress_started = True

    def _run_spinner(self):
        """Run spinner showing current phase line with substep trail.

        Output format per phase:
          Rescue:  Stopping VM -> Creating snapshot -> Creating rescue disk..\\
        When phase completes:
          Rescue:  Stopping VM -> Creating snapshot -> Creating rescue disk  done.
        """
        # The stream of the command: it can outlive the redirect in main().
        stdout = sys.stdout
        dots = ['.  ', '.. ', '...']
        idx = 0

        while not self._spinner_stop:
            with self._progress_lock:
                phase = self._current_phase
                substep = self._current_substep
                substeps = list(self._current_line_substeps)

            if not phase:
                time.sleep(0.4)
                continue

            # Build the substep trail for the current phase line
            trail = " -> ".join(substeps) if substeps else ""
            if substep and (not substeps or substeps[-1] != substep):
                if trail:
                    trail += f" -> {substep}"
                else:
                    trail = substep

            phase_num = len(self._progress_phases)
            prefix = f"  ({phase_num}/{self._total_steps}) {phase + ':':<9}"
            if trail:
                line = f"\r{prefix} {trail}{dots[idx]}"
            else:
                line = f"\r{prefix} {dots[idx]}"

            stdout.write(f"{line:<120}")
            stdout.flush()
            idx = (idx + 1) % len(dots)
            time.sleep(0.4)

    def _update_progress(self, phase: str):
        """Start a new phase, finalizing the previous phase line."""
        with self._progress_lock:
            prev_phase = self._current_phase
            prev_substeps = list(self._current_line_substeps)
            prev_substep = self._current_substep

            self._progress_phases.append(phase)
            self._current_phase = phase
            self._current_substep = ''
            self._current_line_substeps = []

        # Include last active substep in the trail
        if prev_substep and (not prev_substeps
                             or prev_substeps[-1] != prev_substep):
            prev_substeps.append(prev_substep)

        # Finalize previous phase line (if any) as "done."
        if prev_phase and not self._is_debug_mode:
            trail = " -> ".join(prev_substeps) if prev_substeps else ""
            prev_num = len(self._progress_phases) - 1
            prefix = f"  ({prev_num}/{self._total_steps}) {prev_phase + ':':<9}"
            done = green("done.")
            if trail:
                final = f"\r{prefix} {trail}  {done}"
            else:
                final = f"\r{prefix} {done}"
            sys.stdout.write(f"{final:<120}\n")
            sys.stdout.flush()

        self._log_debug(f"Phase: {phase}")

    def _finish_progress(self, success: bool = True, error: str = None):
        """Finalize the last active phase line with done./FAILED.

        When `error` (a pre-formatted, user-facing block) is supplied for a
        failure, it is printed AFTER the FAILED line so it never interleaves
        with the live spinner. Operations record the same detail to the log
        file; in debug mode the spinner is off and the detail is already in the
        console logs, so it is not reprinted here.
        """
        if self._progress_started:
            self._spinner_stop = True
            if self._spinner_thread:
                self._spinner_thread.join(timeout=0.5)

            if not self._is_debug_mode:
                with self._progress_lock:
                    phase = self._current_phase
                    substeps = list(self._current_line_substeps)
                    substep = self._current_substep

                # Include current substep if not already recorded
                if substep and (not substeps or substeps[-1] != substep):
                    substeps.append(substep)

                trail = " -> ".join(substeps) if substeps else ""
                phase_num = len(self._progress_phases)
                prefix = f"  ({phase_num}/{self._total_steps}) {phase + ':':<9}" if phase else "  "
                status_label = green("done.") if success else red("FAILED.")

                if trail:
                    final = f"\r{prefix} {trail}  {status_label}"
                else:
                    final = f"\r{prefix} {status_label}"

                sys.stdout.write(f"{final:<120}\n")
                sys.stdout.flush()

        if error and not getattr(self, '_is_debug_mode', False):
            print(f"\n{error}", file=sys.stderr)
