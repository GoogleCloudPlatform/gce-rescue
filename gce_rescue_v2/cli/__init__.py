"""
GCE Rescue - gcloud-compatible Command Line Interface

Follows gcloud conventions for future integration into gcloud SDK.

Future command structure:
    gcloud compute instances rescue <instance-name> --zone=<zone>
    gcloud compute instances restore <instance-name> --zone=<zone>

Current standalone usage:
    gce-rescue rescue <instance-name> --zone=<zone>
    gce-rescue restore <instance-name> --zone=<zone>
"""

import argparse
import contextlib
import sys
from pathlib import Path
from typing import List, Optional, TextIO
from ..core.config import RescueConfig, RestoreConfig, VERSION
from ..orchestration.compose import load_fix_lib, required_fix_libs
from ..utils.colors import error_prefix
from ..utils.command_result import current_result, start_result
from ..utils.version_check import VersionChecker

# Re-export submodule symbols for backward compatibility.
# Tests and external code import these as gce_rescue_v2.cli.<name>.
from .output import (  # noqa: F401
    OutputFormatter, _Spinner, _format_duration, print_error,
)
from .preflight import get_gcloud_config, _create_tracked_client  # noqa: F401
from .checkpoint_ui import (  # noqa: F401
    _prompt_incomplete_operation,
    _handle_checkpoint_rollback,
    _handle_restore_checkpoint_rollback,
    _reconcile_rescue_state,
)
from .rescue import handle_rescue  # noqa: F401
from .restore import handle_restore  # noqa: F401
from .diagnose import handle_diagnose  # noqa: F401
from .repair import handle_repair, _show_repair_results, _show_boot_verification  # noqa: F401


# --format values that print the result document of the run on stdout.
MACHINE_FORMATS = ('json', 'yaml')


class CustomArgumentParser(argparse.ArgumentParser):
    """Custom ArgumentParser with cleaner error messages."""

    # Flags specific to each command (for helpful error messages)
    RESCUE_ONLY_FLAGS = ['--snapshot', '--no-snapshot', '--rescue-image']
    RESTORE_ONLY_FLAGS = ['--keep-rescue-disk']
    REPAIR_ONLY_FLAGS = []  # repair uses same flags as rescue for now

    def error(self, message: str):
        """Override to provide cleaner error format."""
        import re

        lines = []

        if "invalid choice:" in message:
            if "argument command:" in message:
                match = re.search(r"invalid choice: '(\w+)' \(choose from (.+)\)", message)
                if match:
                    invalid = match.group(1)
                    lines.append(f"Invalid command '{invalid}'.")
                    lines.append("")
                    lines.append("Usage: gce-rescue COMMAND VM_NAME --zone=ZONE [OPTIONS]")
                    lines.append("")
                    lines.append("Available commands:")
                    lines.append("  rescue         Boot a VM into rescue mode")
                    lines.append("  restore        Restore a VM from rescue mode")
                    lines.append("  diagnose       Diagnose VM boot issues (read-only)")
                    lines.append("  repair         Diagnose and auto-fix boot issues")
                else:
                    lines.append(f"{message}")
            else:
                flag_match = re.search(r"argument (--[\w-]+):", message)
                value_match = re.search(r"invalid choice: '(\w+)' \(choose from (.+)\)", message)
                if flag_match and value_match:
                    flag_name = flag_match.group(1)
                    invalid_value = value_match.group(1)
                    valid_options = value_match.group(2).replace("'", "")
                    lines.append(f"Invalid value '{invalid_value}' for {flag_name}.")
                    lines.append("")
                    lines.append("Valid options:")
                    for opt in valid_options.split(", "):
                        lines.append(f"  {opt.strip()}")
                else:
                    lines.append(f"{message}")
        elif "unrecognized arguments:" in message.lower():
            match = re.search(r"unrecognized arguments: (.+)", message, re.IGNORECASE)
            if match:
                unrecognized = match.group(1).strip()
                lines.append(f"Unrecognized argument: {unrecognized}")

                for flag in self.RESCUE_ONLY_FLAGS:
                    if flag in unrecognized:
                        lines.append("")
                        lines.append(f"Note: '{flag}' is only available for the"
                                     f" 'rescue' command.")
                        lines.append("")
                        lines.append("Example:")
                        lines.append(f"  $ gce-rescue rescue VM_NAME --zone=ZONE {flag}")
                        break
                for flag in self.RESTORE_ONLY_FLAGS:
                    if flag in unrecognized:
                        lines.append("")
                        lines.append(f"Note: '{flag}' is only available for the"
                                     f" 'restore' command.")
                        lines.append("")
                        lines.append("Example:")
                        lines.append(f"  $ gce-rescue restore VM_NAME --zone=ZONE {flag}")
                        break
            else:
                lines.append(f"{message.capitalize()}")
        elif "required: command" in message.lower():
            usage_lines = [
                "Usage: gce-rescue COMMAND VM_NAME --zone=ZONE [OPTIONS]",
                "",
                "Commands:",
                "  rescue         Boot a VM into rescue mode",
                "  restore        Restore a VM from rescue mode",
                "  diagnose       Diagnose VM boot issues (read-only)",
                "  repair         Diagnose and auto-fix boot issues",
                "",
                "Examples:",
                "  $ gce-rescue rescue my-vm --zone=us-central1-a",
                "  $ gce-rescue restore my-vm --zone=us-central1-a",
                "",
                "For detailed help:",
                "  $ gce-rescue --help",
                "",
                "Looking for V1? It's available as: gce-rescue-v1",
                ""
            ]
            self.exit(0, "\n".join(usage_lines) + "\n")
        elif "required:" in message.lower():
            match = re.search(r"required: (.+)", message.lower())
            if match:
                required = match.group(1)
                lines.append(f"Missing required argument: {required}")
                lines.append("")
                lines.append("Usage: gce-rescue COMMAND VM_NAME --zone=ZONE [OPTIONS]")
                lines.append("")
                lines.append("Example:")
                lines.append("  $ gce-rescue rescue my-vm --zone=us-central1-a")
            else:
                lines.append(f"{message.capitalize()}")
        else:
            lines.append(f"{message.capitalize()}")

        lines.append("")
        lines.append("For help, run:")
        lines.append("  $ gce-rescue --help")

        current_result().record_error(lines[0], 'Arguments')
        self.exit(2, f"{error_prefix()} " + "\n".join(lines) + "\n\n")


def create_parser() -> CustomArgumentParser:
    """
    Create argument parser with gcloud-compatible structure.

    Returns:
        Configured ArgumentParser
    """

    # Main parser
    parser = CustomArgumentParser(
        prog='gce-rescue',
        description='Google Compute Engine VM Rescue Tool',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
EXAMPLES
    Rescue a VM:
        $ gce-rescue rescue my-vm --zone=us-central1-a

    Rescue without snapshot (faster):
        $ gce-rescue rescue my-vm --zone=us-central1-a --no-snapshot

    Restore a VM:
        $ gce-rescue restore my-vm --zone=us-central1-a

    Automation (no prompts):
        $ gce-rescue rescue my-vm --zone=us-central1-a --quiet

    Diagnose boot issues:
        $ gce-rescue diagnose my-vm --zone=us-central1-a

    Auto-repair boot issues:
        $ gce-rescue repair my-vm --zone=us-central1-a

SUPPORTED OS
    - Linux (auto-detected): Boots Debian 12 rescue environment
    - Windows (auto-detected): Boots Windows Server 2022 rescue environment

For more information: https://github.com/GoogleCloudPlatform/gce-rescue
        """
    )

    # Global flags (gcloud standard)
    parser.add_argument(
        '--version',
        action='version',
        version=f'gce-rescue {VERSION}'
    )

    # Subcommands
    subparsers = parser.add_subparsers(
        dest='command',
        required=True,
        help='Available commands'
    )

    # RESCUE COMMAND
    rescue_parser = subparsers.add_parser(
        'rescue',
        help='Boot a VM into rescue mode',
        description='Boot a VM into rescue mode. Automatically detects OS'
                    ' (Linux/Windows) and uses appropriate rescue environment.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
EXAMPLES
    Rescue a VM:
        $ gce-rescue rescue my-vm --zone=us-central1-a

    Rescue without snapshot (faster but riskier):
        $ gce-rescue rescue my-vm --zone=us-central1-a --no-snapshot

    Rescue with a custom image:
        $ gce-rescue rescue my-vm --zone=us-central1-a \\
            --rescue-image=projects/my-project/global/images/my-rescue-image

    Rescue with a custom image family:
        $ gce-rescue rescue my-vm --zone=us-central1-a \\
            --rescue-image=projects/debian-cloud/global/images/family/debian-11

AFTER RESCUE
    Linux VMs:
        $ gcloud compute ssh my-vm --zone=us-central1-a
        Affected disk mounted at: /mnt/sysroot

    Windows VMs:
        Connect via RDP using credentials shown after rescue
        Affected disk mounted at: D:\\ (or next available drive)

TO EXIT RESCUE MODE
    $ gce-rescue restore my-vm --zone=us-central1-a
        """
    )

    _add_common_args(rescue_parser)
    _add_rescue_args(rescue_parser)

    # RESTORE COMMAND
    restore_parser = subparsers.add_parser(
        'restore',
        help='Restore a VM from rescue mode',
        description='Restore a VM to normal operation by re-attaching your'
                    ' affected boot disk.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
EXAMPLES
    Restore a VM:
        $ gce-rescue restore my-vm --zone=us-central1-a

    Restore and keep rescue disk (for analysis):
        $ gce-rescue restore my-vm --zone=us-central1-a --keep-rescue-disk

NOTES
    The rescue disk is deleted by default after restore.
        """
    )

    _add_common_args(restore_parser)
    _add_restore_args(restore_parser)

    # DIAGNOSE-BOOT COMMAND
    diagnose_parser = subparsers.add_parser(
        'diagnose',
        help='Diagnose VM boot issues (read-only)',
        description='Analyze VM serial console output to detect boot errors.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
EXAMPLES
    Diagnose a VM:
        $ gce-rescue diagnose my-vm --zone=us-central1-a

    Diagnose and output as JSON:
        $ gce-rescue diagnose my-vm --zone=us-central1-a --format=json

    Diagnose and output as YAML:
        $ gce-rescue diagnose my-vm --zone=us-central1-a --format=yaml

NOTES
    This is a read-only operation that does not modify the VM.
    It analyzes serial console output for common boot error patterns.
        """
    )

    _add_common_args(diagnose_parser)

    # REPAIR COMMAND
    bundled_scripts = ', '.join(list_bundled_fix_scripts()) or 'none'
    repair_parser = subparsers.add_parser(
        'repair',
        help='Diagnose and auto-fix boot issues',
        description='Automatically diagnose and repair boot issues. Combines'
                    ' diagnose, rescue (with embedded fix), and restore into a'
                    ' single command.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
EXAMPLES
    Repair a VM with boot issues:
        $ gce-rescue repair my-vm --zone=us-central1-a

    Repair without snapshot (faster):
        $ gce-rescue repair my-vm --zone=us-central1-a --no-snapshot

    Repair in automation (no prompts):
        $ gce-rescue repair my-vm --zone=us-central1-a --quiet

    Repair out-of-memory kills in automation:
        $ gce-rescue repair my-vm --zone=us-central1-a --quiet --machine-type=e2-medium

SUPPORTED FIXES
    - fstab: Comments out invalid UUID, device, or label entries (Linux)
    - grub: Reinstalls GRUB and regenerates its configuration (Linux)
    - initramfs: Rebuilds the initramfs of the kernel that failed to boot
      (boots the previous kernel if the rebuild fails) (Linux)
    - machine_id: Regenerates a missing, empty or invalid /etc/machine-id
      (Linux)
    - selinux: Schedules a full relabel (/.autorelabel); switches
      SELINUXTYPE= to the installed policy or reinstalls a missing one
      (selinux=0 on the kernel command line if that is not possible);
      removes an autorelabel kernel argument that relabels every boot (Linux)
    - disk_full: Resizes the boot disk, expands the root filesystem, and
      reports the largest directories (no files are deleted); with
      --expand-only the disk is not resized (Linux)
    - windows_boot_manager: Rebuilds the Windows Boot Configuration Data (BCD)
      store (Windows)
    - oom: Moves the VM to a larger machine type after confirmation
      (--machine-type with --quiet); stop and start only, no rescue mode.
      Not applied to memory cgroup kills or managed instance group VMs (Linux)
    - Custom fix scripts via --fix-script (Linux and Windows), e.g.
      --fix-script=windows_bcd_fix.ps1 or
      --fix-script=windows_safe_mode_fix.ps1 (bare names resolve to bundled
      scripts; explicit file paths also work)
      Bundled fix scripts: {bundled_scripts}

NOTES
    Diagnosis-driven repair supports Linux and Windows Boot Manager (BCD)
    failures. Other Windows failure modes can use --fix-script (e.g.
    --fix-script=windows_bcd_fix.ps1 or
    --fix-script=windows_safe_mode_fix.ps1), which skips diagnosis and runs
    the supplied PowerShell script, or use 'rescue' to fix manually.
    The VM will be stopped during repair and restarted when complete.
        """
    )

    _add_common_args(repair_parser)
    _add_repair_args(repair_parser)

    return parser


def _add_common_args(parser: argparse.ArgumentParser):
    """Add arguments common to all commands (gcloud style)."""

    # Positional arguments
    positional = parser.add_argument_group('POSITIONAL ARGUMENTS')
    positional.add_argument(
        'instance_name',
        metavar='INSTANCE_NAME',
        help='Name of the instance to operate on.'
    )

    # Required flags
    required = parser.add_argument_group('REQUIRED FLAGS')
    required.add_argument(
        '--zone',
        metavar='ZONE',
        required=True,
        help='Zone of the instance. Example: us-central1-a'
    )

    # Optional flags (gcloud standard)
    optional = parser.add_argument_group('OPTIONAL FLAGS')
    optional.add_argument(
        '--project',
        metavar='PROJECT',
        help='GCP project ID. Defaults to gcloud config project.'
    )

    # Output flags
    output = parser.add_argument_group('OUTPUT FLAGS')
    output.add_argument(
        '--format',
        metavar='FORMAT',
        choices=['json', 'yaml', 'table', 'disable'],
        default='disable',
        help='Output format: json, yaml, table, disable. Default: disable.'
             ' With json or yaml, stdout gets only the result document;'
             ' progress and messages go to stderr.'
    )
    output.add_argument(
        '--verbosity',
        metavar='VERBOSITY',
        choices=['debug', 'info', 'warning', 'error'],
        default='info',
        help='Logging verbosity: debug, info, warning, error. Default: info'
    )

    # Interactive flags
    interactive = parser.add_argument_group('OTHER FLAGS')
    interactive.add_argument(
        '--quiet',
        action='store_true',
        help='Disable interactive prompts (for automation)'
    )
    interactive.add_argument(
        '--force',
        action='store_true',
        help='Required with --quiet if VM has Local SSDs'
             ' (data on Local SSDs will be LOST)'
    )


def _positive_int(value: str) -> int:
    """argparse type: a positive integer (for timeout flags)."""
    try:
        ivalue = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{value}' is not an integer")
    if ivalue <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {ivalue}")
    return ivalue


def _non_negative_int(value: str) -> int:
    """argparse type: a non-negative integer (0 or positive, for --resize-disk-gb)."""
    try:
        ivalue = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{value}' is not an integer")
    if ivalue < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or a positive integer, got {ivalue}")
    return ivalue


def _add_verification_timeout_arg(parser: argparse.ArgumentParser):
    """Add the --verification-timeout flag (shared by rescue and repair)."""
    group = parser.add_argument_group('VERIFICATION FLAGS')
    group.add_argument(
        '--verification-timeout',
        metavar='SECONDS',
        dest='verification_timeout',
        type=_positive_int,
        default=None,
        help=(
            'Seconds to wait for the rescue VM startup script to report'
            ' completion via serial console. Overrides the OS-aware default'
            ' (Linux: 300, Windows: 600). Raise it for slow-booting VMs.'
        )
    )


def _add_rescue_args(parser: argparse.ArgumentParser):
    """Add rescue-specific arguments."""

    snapshot_group = parser.add_argument_group('SNAPSHOT FLAGS')
    snapshot_group.add_argument(
        '--snapshot',
        action='store_true',
        default=True,
        help='Create snapshot of boot disk before rescue (default: enabled)'
    )
    snapshot_group.add_argument(
        '--no-snapshot',
        dest='snapshot',
        action='store_false',
        help='Skip snapshot creation (faster but riskier)'
    )

    image_group = parser.add_argument_group('IMAGE FLAGS')
    image_group.add_argument(
        '--rescue-image',
        metavar='IMAGE_URL',
        dest='rescue_image',
        default=None,
        help=(
            'Custom rescue disk image URL. Image OS family (linux/windows),'
            ' architecture (x86_64/arm64) and firmware must match the target'
            ' VM (a VM that boots with BIOS needs an image without'
            ' UEFI_COMPATIBLE),'
            ' otherwise the rescue is blocked at pre-flight. Accepts a'
            ' specific image URL (projects/PROJECT/global/images/IMAGE)'
            ' or an image family URL'
            ' (projects/PROJECT/global/images/family/FAMILY).'
        )
    )

    fix_group = parser.add_argument_group('FIX SCRIPT FLAGS')
    fix_group.add_argument(
        '--fix-script',
        metavar='PATH',
        dest='fix_script',
        default=None,
        help=(
            'Path or bundled script name (e.g. windows_bcd_fix.ps1) to run'
            ' against the affected (broken) disk after it is mounted in'
            ' rescue mode. The disk is mounted at'
            ' /mnt/sysroot on Linux (bash script); on Windows (PowerShell'
            ' script) partitions greater than 1 GB receive the first available'
            ' drive letter starting from D: onward (locate the target volume'
            ' via Get-Volume rather than assuming D:). The script runs after'
            ' the mount completes; the VM stays in rescue mode for inspection.'
            ' Linux scripts receive OS_FLAVOR (license name, e.g.'
            ' debian-12-bookworm) and BOOT_MODE (uefi, bios or unknown)'
            ' describing the affected disk.'
        )
    )

    _add_verification_timeout_arg(parser)


def _add_repair_args(parser: argparse.ArgumentParser):
    """Add repair-specific arguments."""
    snapshot_group = parser.add_argument_group('SNAPSHOT FLAGS')
    snapshot_group.add_argument(
        '--snapshot',
        action='store_true',
        default=True,
        help='Create snapshot of boot disk before repair (default: enabled)'
    )
    snapshot_group.add_argument(
        '--no-snapshot',
        dest='snapshot',
        action='store_false',
        help='Skip snapshot creation (faster but riskier). Not possible for'
             ' filesystem and disk-full repairs'
    )

    image_group = parser.add_argument_group('IMAGE FLAGS')
    image_group.add_argument(
        '--rescue-image',
        metavar='IMAGE_URL',
        dest='rescue_image',
        default=None,
        help=(
            'Custom rescue disk image URL. Image OS family (linux/windows),'
            ' architecture (x86_64/arm64) and firmware must match the target'
            ' VM (a VM that boots with BIOS needs an image without'
            ' UEFI_COMPATIBLE),'
            ' otherwise the rescue is blocked at pre-flight. Accepts a'
            ' specific image URL (projects/PROJECT/global/images/IMAGE)'
            ' or an image family URL'
            ' (projects/PROJECT/global/images/family/FAMILY).'
        )
    )

    fix_group = parser.add_argument_group('FIX SCRIPT FLAGS')
    fix_group.add_argument(
        '--fix-script',
        metavar='PATH',
        dest='fix_script',
        default=None,
        help=(
            'Path or bundled script name (e.g. windows_bcd_fix.ps1) to run'
            ' against the affected (broken) disk after it is mounted in'
            ' rescue mode. The disk is mounted at'
            ' /mnt/sysroot (Linux, bash script); on Windows (PowerShell'
            ' script) partitions greater than 1 GB receive the first available'
            ' drive letter starting from D: onward (locate the target volume'
            ' via Get-Volume rather than assuming D:). Skips diagnosis and'
            ' applies your script instead of an auto-generated fix, then'
            ' restores the VM and verifies boot. Linux scripts receive'
            ' OS_FLAVOR (license name, e.g. debian-12-bookworm) and'
            ' BOOT_MODE (uefi, bios or unknown) describing the affected disk.'
        )
    )

    disk_group = parser.add_argument_group(
        'DISK RESIZE FLAGS').add_mutually_exclusive_group()
    disk_group.add_argument(
        '--resize-disk-gb',
        metavar='GB',
        dest='resize_disk_gb',
        type=_non_negative_int,
        default=None,
        help=(
            'Amount of space in GiB to add to the boot disk when repairing'
            ' a disk_full boot error (default: 5 GiB, 0 to skip the'
            ' disk_full repair).'
        )
    )
    disk_group.add_argument(
        '--expand-only',
        action='store_true',
        help=(
            'Repair a disk_full boot error without resizing the boot disk:'
            ' expand the root partition and filesystem into space the disk'
            ' already has, e.g. after you resized it yourself.'
        )
    )


    machine_type_group = parser.add_argument_group('MACHINE TYPE FLAGS')
    machine_type_group.add_argument(
        '--machine-type',
        metavar='TYPE',
        dest='machine_type',
        default=None,
        help=(
            'Machine type to move the VM to when repairing out-of-memory'
            ' kills (oom), e.g. e2-medium. Required with --quiet.'
        )
    )

    _add_verification_timeout_arg(parser)


def _add_restore_args(parser: argparse.ArgumentParser):
    """Add restore-specific arguments."""

    restore_group = parser.add_argument_group('RESTORE FLAGS')
    restore_group.add_argument(
        '--keep-rescue-disk',
        action='store_true',
        help='Keep rescue disk after restore instead of deleting it'
    )


def validate_args(args: argparse.Namespace) -> bool:
    """
    Validate arguments.

    Args:
        args: Parsed arguments

    Returns:
        True if valid, False with error message
    """
    # For beta, minimal validation - all flags have safe defaults
    return True


# The combined startup script is delivered via VM metadata, which caps values
# at 256 KB. Leave headroom for the mount script and composition overhead.
# Shared fix libraries a script declares are inlined into the same value, so
# they count against this budget too.
MAX_FIX_SCRIPT_BYTES = 200 * 1024

BUNDLED_FIXES_DIR = Path(__file__).parent.parent / 'startup_scripts' / 'fixes'
BUNDLED_FIX_SUFFIXES = ('.sh', '.ps1')


def list_bundled_fix_scripts() -> List[str]:
    """Return sorted filenames of fix scripts bundled with the package."""
    if not BUNDLED_FIXES_DIR.is_dir():
        return []
    return sorted(
        p.name for p in BUNDLED_FIXES_DIR.iterdir()
        if p.is_file() and p.suffix in BUNDLED_FIX_SUFFIXES
    )


def resolve_fix_script_path(path: str) -> Path:
    """Resolve --fix-script path against local files or bundled scripts.

    Existing files in the current directory and explicit paths (containing a
    path separator or drive/root prefix) resolve as-is. Bare filenames that do
    not exist locally fall back to ``BUNDLED_FIXES_DIR``.
    """
    script_path = Path(path)
    if script_path.is_file():
        return script_path

    is_bare_name = (
        bool(path)
        and '/' not in path
        and '\\' not in path
        and not script_path.is_absolute()
        and path not in ('.', '..')
    )
    if is_bare_name:
        bundled_path = BUNDLED_FIXES_DIR / path
        if bundled_path.is_file():
            return bundled_path
        available = ', '.join(list_bundled_fix_scripts()) or 'none'
        raise ValueError(
            f"--fix-script: file not found: {path}. "
            f"Available bundled fix scripts: {available}"
        )

    raise ValueError(f"--fix-script: file not found: {path}")


def read_fix_script(path: str) -> str:
    """Read and validate a custom fix script file, returning its content.

    Args:
        path: Filesystem path or bare bundled script name (from --fix-script).

    Returns:
        The script content.

    Raises:
        ValueError: If the file does not exist, cannot be read, is empty,
            declares an unknown or malformed fix library, or (together with
            the libraries it declares) exceeds the metadata size budget.
    """
    script_path = resolve_fix_script_path(path)
    try:
        content = script_path.read_text(encoding='utf-8')
    except OSError as e:
        raise ValueError(f"--fix-script: could not read {path}: {e}") from e
    if not content.strip():
        raise ValueError(f"--fix-script: file is empty: {path}")
    # A custom script may ask for a shared fix library
    # ("# gce-rescue-requires: chroot"). Custom scripts are composed only
    # once the VM is already stopped and its disk swapped, so a typo or an
    # unknown library must fail here, before any change to the VM.
    try:
        libs = [load_fix_lib(name) for name in required_fix_libs([content])]
    except ValueError as e:
        raise ValueError(f"--fix-script: {e}") from e
    size = len(content.encode('utf-8'))
    lib_size = sum(len(lib.encode('utf-8')) for lib in libs)
    if size + lib_size > MAX_FIX_SCRIPT_BYTES:
        with_libs = f" plus {lib_size} bytes of declared libraries" if lib_size else ""
        raise ValueError(
            f"--fix-script: file is too large ({size} bytes{with_libs}, max "
            f"{MAX_FIX_SCRIPT_BYTES}). The script is delivered via VM "
            f"metadata (256 KB limit); reduce the script size."
        )
    # Normalize Windows line endings: the script runs on the rescue VM, where
    # bash treats stray \r as part of the command and fails confusingly.
    return content.replace('\r\n', '\n')


def args_to_rescue_config(args: argparse.Namespace) -> RescueConfig:
    """Convert arguments to RescueConfig."""
    config = RescueConfig()

    # Snapshot setting (only configurable rescue option in beta)
    if hasattr(args, 'snapshot'):
        config.create_snapshot = args.snapshot

    # Custom rescue image (overrides auto OS/arch detection)
    if hasattr(args, 'rescue_image') and args.rescue_image:
        config.custom_rescue_image = args.rescue_image
        # Pre-resolved disk size from CLI pre-flight (avoids orchestrator re-lookup)
        if getattr(args, 'custom_rescue_image_size_gb', None) is not None:
            config.custom_rescue_image_size_gb = args.custom_rescue_image_size_gb

    # Custom fix script: read the file and store its CONTENT on the config so
    # the orchestrator stays I/O-free. Invalid paths fail fast here.
    if getattr(args, 'fix_script', None):
        config.fix_script = read_fix_script(args.fix_script)

    # Boot disk resize increment for disk_full auto-repair
    if getattr(args, 'resize_disk_gb', None) is not None:
        config.resize_disk_gb = args.resize_disk_gb

    if getattr(args, 'expand_only', False):
        config.expand_only = True

    # Machine type for the oom repair
    if getattr(args, 'machine_type', None):
        config.machine_type = args.machine_type

    # Force setting (for Local SSD VMs)
    if hasattr(args, 'force'):
        config.force = args.force

    # Explicit startup verification timeout (overrides OS-aware defaults)
    if getattr(args, 'verification_timeout', None) is not None:
        config.verification_timeout_override = args.verification_timeout

    # Verbosity to log level
    verbosity_map = {
        'debug': 'DEBUG',
        'info': 'INFO',
        'warning': 'WARNING',
        'error': 'ERROR'
    }
    config.log_level = verbosity_map.get(args.verbosity, 'INFO')

    return config


def args_to_restore_config(args: argparse.Namespace) -> RestoreConfig:
    """Convert arguments to RestoreConfig."""
    config = RestoreConfig()

    # Keep rescue disk setting (only configurable restore option in beta)
    config.delete_rescue_disk = not args.keep_rescue_disk

    # Force setting (for Local SSD VMs)
    if hasattr(args, 'force'):
        config.force = args.force

    # Verbosity to log level
    verbosity_map = {
        'debug': 'DEBUG',
        'info': 'INFO',
        'warning': 'WARNING',
        'error': 'ERROR'
    }
    config.log_level = verbosity_map.get(args.verbosity, 'INFO')

    return config


def _get_log_file() -> str:
    """Get the log file path from the active logger, if any."""
    import logging
    logger = logging.getLogger('gce_rescue')
    for handler in logger.handlers:
        if isinstance(handler, logging.FileHandler):
            return handler.baseFilename
    return ''


def _print_support_footer(exit_code: int):
    """Print support footer with email and log file reference."""
    log_file = _get_log_file()
    import os
    if exit_code != 0:
        if log_file:
            log_name = os.path.basename(log_file)
            print(f"\nStuck? We've got your back. Email: gce-rescue-dev@google.com"
                  f" (attach log: {log_name})", file=sys.stderr)
        else:
            print(f"\nStuck? We've got your back. Email: gce-rescue-dev@google.com",
                  file=sys.stderr)
    else:
        print(f"\nSaved you time? We'd love to hear about it. Email:"
              f" gce-rescue-dev@google.com", file=sys.stderr)


def _replace_unprintable_characters() -> None:
    """Print '?' for a character the output cannot show, instead of failing.

    Serial console text can hold any character, but a file, a pipe or an old
    console on Windows often uses a code page without it. A stream that has
    its own replacement already (stderr, PYTHONIOENCODING) keeps it.
    """
    for stream in (sys.stdout, sys.stderr):
        if getattr(stream, 'errors', None) in ('strict', 'surrogateescape') \
                and hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')


def main():
    """Main CLI entry point (gcloud-compatible).

    With --format=json or yaml, stdout gets one result document and nothing
    else, however the command ends. All other output goes to stderr.
    """
    start_result()
    try:
        args = create_parser().parse_args()
    except SystemExit as e:
        output_format = _requested_format(sys.argv[1:])
        if e.code and output_format in MACHINE_FORMATS:
            _print_document(argparse.Namespace(), output_format, e.code,
                            sys.stdout)
        raise

    if args.format not in MACHINE_FORMATS:
        return _run_command(args)

    stdout = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        exit_code = _run_command(args)
    _print_document(args, args.format, exit_code, stdout)
    return exit_code


def _requested_format(argv: List[str]) -> Optional[str]:
    """The --format value of a command line that could not be parsed."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--format', nargs='?')
    return parser.parse_known_args(argv)[0].format


def _print_document(args: argparse.Namespace, output_format: str,
                    exit_code: int, file: TextIO) -> None:
    """Print the result document of a json or yaml run."""
    document = current_result().document(
        getattr(args, 'command', None), getattr(args, 'instance_name', None),
        getattr(args, 'zone', None), getattr(args, 'project', None), exit_code)
    print(OutputFormatter.format_output(document, output_format).rstrip('\n'),
          file=file, flush=True)


def _run_command(args: argparse.Namespace) -> int:
    """Run the command and return its exit code."""

    _replace_unprintable_characters()
    exit_code = 0
    try:
        # Validate
        if not validate_args(args):
            exit_code = 1
        elif args.command in ('rescue', 'restore', 'diagnose', 'repair'):
            version_checker = VersionChecker(args)
            version_checker.start()
            if args.command == 'rescue':
                exit_code = handle_rescue(args)
            elif args.command == 'restore':
                exit_code = handle_restore(args)
            elif args.command == 'diagnose':
                exit_code = handle_diagnose(args)
            elif args.command == 'repair':
                exit_code = handle_repair(args)
            version_checker.display_notice()
        else:
            print_error(f"(gce-rescue) Unknown command: {args.command}")
            exit_code = 1

    except KeyboardInterrupt:
        print("\n\nOperation cancelled by user.", file=sys.stderr)
        current_result().record_not_done('INTERRUPTED')
        current_result().record_error("Operation cancelled by user.")
        return 130  # Standard exit code for SIGINT
    except Exception as e:
        print_error(f"(gce-rescue) Unexpected error: {str(e)}", None)
        if '--verbosity=debug' in sys.argv or '--verbosity debug' in sys.argv:
            import traceback
            traceback.print_exc()
        exit_code = 1

    _print_support_footer(exit_code)
    return exit_code


if __name__ == '__main__':
    sys.exit(main())
