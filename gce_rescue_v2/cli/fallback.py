"""What repair does when a boot hangs and no diagnose pattern matches.

It saves an evidence bundle, offers rescue mode and prints what to check on the
disk. It does not change anything on the disk.
"""

import argparse
import sys
from typing import Any, Dict

from ..core.config import OS_TYPE_LINUX
from ..operations import CollectEvidenceOperation
from ..utils.colors import warning_prefix
from ..utils.command_result import current_result
from .output import print_error
from .rescue import handle_rescue

JOURNAL_COMMAND = ('sudo journalctl -D /mnt/sysroot/var/log/journal'
                   ' -n 200 --no-pager')
# Some systems, such as Rocky Linux, keep no journal on the disk by default.
SYSLOG_COMMAND = ('sudo tail -n 200 /mnt/sysroot/var/log/{syslog,messages}'
                  ' 2>/dev/null')

# The most common manual checks. The commands only read.
LINUX_CHECKLIST = (
    ('Last messages in the journal', JOURNAL_COMMAND),
    ('Last messages in the log files, if there is no journal on the disk',
     SYSLOG_COMMAND),
    ('Full disk, or no free inodes',
     'df -h /mnt/sysroot; df -i /mnt/sysroot'),
    ('Entries in fstab for disks that do not exist',
     'cat /mnt/sysroot/etc/fstab; lsblk -f'),
    ('Missing or empty kernel and initramfs files (/boot can be a partition of'
     ' its own)', 'ls -l /mnt/sysroot/boot'),
    ('Packages changed before the failure',
     'sudo tail -n 30 /mnt/sysroot/var/log/{dpkg,dnf.rpm,yum}.log'
     ' 2>/dev/null'),
    ('Configuration changed in the last 7 days',
     'sudo find /mnt/sysroot/etc -type f -mtime -7'),
)


def run_fallback(args: argparse.Namespace, compute, project: str,
                 diagnosis: Dict[str, Any], logger=None,
                 tracking_label: str = None) -> int:
    """Save the evidence and, unless --quiet is set, offer rescue mode.

    Args:
        args: Arguments of the repair command.
        compute: Compute API client.
        project: Project ID.
        diagnosis: The diagnosis of the VM.
        logger: Optional logger.
        tracking_label: Optional User-Agent for reading the evidence.

    Returns:
        1, because the VM is not repaired.
    """
    location = f"{args.instance_name} --zone={args.zone} --project={project}"
    saved = _save_evidence(args, compute, project, logger, tracking_label)

    print("", file=sys.stderr)
    print("The VM may only be slow. Run repair again in a few minutes:",
          file=sys.stderr)
    print(f"  $ gce-rescue repair {location}", file=sys.stderr)

    # Stopping the VM wipes its serial console, so without a bundle the
    # evidence would be lost.
    if args.quiet or not saved:
        print("Or look at the disk in rescue mode:", file=sys.stderr)
        print(f"  $ gce-rescue rescue {location}", file=sys.stderr)
        return 1

    print("Or look at the disk in rescue mode now.", file=sys.stderr)
    try:
        # It shows its plan and asks before it changes the VM.
        exit_code = handle_rescue(args)
    except EOFError:
        print("\nNo answer. The VM was not changed.", file=sys.stderr)
        return 1

    result = current_result()
    if result.status == 'RESCUE_MODE':
        result.record_not_done('RESCUE_MODE')
        if exit_code == 0 and diagnosis.get('os_type') == OS_TYPE_LINUX:
            _print_checklist()
    return 1


def _save_evidence(args: argparse.Namespace, compute, project: str, logger,
                   tracking_label: str) -> bool:
    """Write the evidence bundle and say where it is."""
    reason = ('--quiet does not enter rescue mode' if args.quiet else
              'it can contain private data; read it in rescue mode')
    result = CollectEvidenceOperation(
        compute, project, args.zone, logger
    ).execute(vm_name=args.instance_name, journal_skipped_reason=reason,
              tracking_label=tracking_label)
    print("", file=sys.stderr)
    if not result.success:
        print_error(result.message, result.operation_name)
        return False
    path = result.details['path']
    current_result().fields['evidenceBundle'] = path
    print(f"Evidence saved to: {path}", file=sys.stderr)
    print(f"{warning_prefix()} It can contain private data. Review it before"
          " you share it.", file=sys.stderr)
    return True


def _print_checklist() -> None:
    """Print what to look at on the affected disk."""
    print("Common causes to check in the rescue VM:")
    for number, (check, command) in enumerate(LINUX_CHECKLIST, 1):
        print(f"{number}. {check}:")
        print(f"   $ {command}")
    print("")
