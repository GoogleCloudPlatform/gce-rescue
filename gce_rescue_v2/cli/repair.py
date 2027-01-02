"""Repair command handler."""

import argparse
import logging
import sys
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List, TextIO, Tuple

import httplib2
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError

from ..core.config import build_user_agent, DEFAULT_DISK_RESIZE_INCREMENT_GB
from ..core.diagnosis import initramfs_kernel_versions
from ..core.fix_catalog import (
    BOOT_HINT_PATTERNS, SELINUX_RELABEL_IN_PROGRESS_MESSAGE,
    selinux_findings_only_relabel,
)
from ..core.machine_types import in_place_change_blocker
from ..utils.colors import error_prefix, warning_prefix, clear_lines, green, bold
from ..utils.command_result import PREFLIGHT, current_result
from ..utils.logger import setup_logging
from ..utils.safe_text import safe_text
from ..orchestration.checkpoint import CheckpointManager
from .output import _Spinner, _format_duration, print_error
from .preflight import (
    get_gcloud_config, _create_tracked_client, _parse_api_error,
    check_local_ssd_quiet_gate,
)
from .checkpoint_ui import (
    _handle_checkpoint_rollback, _print_interrupted_restore,
    _print_quiet_checkpoint_block, _read_vm, _warn_ignored_checkpoint,
)

# Human-readable labels for fix categories, shared by the repair plan
# display and the per-category result lines.
FIX_LABELS = {
    'fstab': 'Fix fstab',
    'filesystem': 'Fix filesystem',
    'disk_full': 'Fix disk full',
    'machine_id': 'Fix machine ID',
    'initramfs': 'Rebuild initramfs',
    'selinux': 'Fix SELinux',
    'grub': 'Fix GRUB',
    'windows_boot_manager': 'Repair Windows BCD',
}


# Reason in the result document when a full disk was found but not resized.
DISK_FULL_SKIPPED = "The boot disk is full and was not resized."


def _get_boot_disk_size_gb(
    compute: Any, vm: Optional[Dict[str, Any]], project: str, zone: str
) -> Tuple[Optional[str], Optional[int]]:
    """Return (boot_disk_name, current_size_gb) if resolvable, else (None, None)."""
    if not isinstance(vm, dict):
        return None, None
    for disk in vm.get('disks', []):
        if isinstance(disk, dict) and disk.get('boot'):
            source = disk.get('source', '')
            disk_name = source.split('/')[-1] if source else None
            if not disk_name:
                return None, None
            try:
                disk_info = compute.disks().get(
                    project=project, zone=zone, disk=disk_name
                ).execute()
                if isinstance(disk_info, dict) and 'sizeGb' in disk_info:
                    return disk_name, int(disk_info['sizeGb'])
            except Exception:
                pass
            return disk_name, None
    return None, None


def _prompt_disk_resize_gb(
    disk_name: Optional[str], current_size_gb: Optional[int]
) -> Tuple[Optional[int], int]:
    """Prompt the user for boot disk resize increment in GB.

    Returns:
        Tuple of (resize_gb_or_None_on_abort, lines_printed_to_terminal).
    """
    default_gb = DEFAULT_DISK_RESIZE_INCREMENT_GB
    lines_printed = 0
    print("")
    lines_printed += 1
    if disk_name and current_size_gb is not None:
        print(f"  Boot disk [{disk_name}] ({current_size_gb} GB) is full.")
    else:
        print("  Boot disk is full.")
    lines_printed += 1

    prompt = (
        f"  Increase boot disk size? "
        f"Enter GB to add (e.g. 10 or 10GB), 'y' for +{default_gb} GB, "
        f"or 'n' to skip [default: {default_gb}]: "
    )
    while True:
        try:
            raw = input(prompt).strip().lower()
            lines_printed += 1
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            current_result().record_aborted()
            return None, lines_printed

        if raw in ('', 'y', 'yes'):
            return default_gb, lines_printed
        if raw in ('n', 'no', '0'):
            return 0, lines_printed

        cleaned = (
            raw.lstrip('+')
            .removesuffix('gib')
            .removesuffix('gb')
            .removesuffix('g')
            .strip()
        )
        try:
            parsed = int(cleaned)
            if parsed > 0:
                return parsed, lines_printed
        except ValueError:
            pass

        print(
            f"  Please enter a positive number in GB (e.g. 10 or 10GB), "
            f"'y' (for +{default_gb} GB), or 'n' (skip resize)."
        )
        lines_printed += 1



def _show_boot_verification(boot_verified: Optional[bool],
                            boot_errors: List[str],
                            vm_name: str, zone: str, project: str) -> None:
    """Display boot verification result after repair."""
    if boot_verified is True:
        print(green("Boot verification: VM is booting normally."))
    elif boot_verified is False:
        print("")
        print(f"{warning_prefix()} VM may still have boot issues:")
        for err in boot_errors:
            print(f"  - {safe_text(err)}")
        print("")
        print("Consider using rescue mode for manual investigation:")
        print(f"  $ gce-rescue rescue {vm_name} --zone={zone}"
              f" --project={project}")
    else:
        print(f"{warning_prefix()} Boot could not be confirmed. Check the serial console:")
        print(f"  $ gcloud compute instances get-serial-port-output {vm_name}"
              f" --zone={zone} --project={project}")


def _show_no_change_outcomes(result: Dict[str, Any],
                             file: Optional[TextIO] = None) -> None:
    """Print a [NO_CHANGE] line for each category whose fix found nothing.

    Without these, a category whose fix script ran and reported NO_ISSUES
    would simply vanish from the results. Categories with success/failed
    outcomes keep their existing presentation (fix lines / error text), so
    only 'no_issues' outcomes are rendered here. The key is absent when the
    orchestrator could not attribute markers to categories.
    """
    for outcome in result.get('category_outcomes', []):
        if outcome.get('kind') != 'no_issues':
            continue
        category = outcome.get('category', '')
        label = FIX_LABELS.get(category, f'Fix {category}')
        print(f"  [NO_CHANGE] {label}: no issues found - nothing to fix",
              file=file or sys.stdout)


def _fill_command_placeholders(text: str, vm_name: str, zone: str = '',
                               project: str = '') -> str:
    """Fill the VM_NAME/ZONE/PROJECT placeholders of a fix script message.

    Fix scripts do not know the VM, zone or project, so guidance they emit
    ("run gce-rescue rescue VM_NAME --zone=ZONE --project=PROJECT first")
    carries placeholders. Unknown values leave the placeholder in place.
    """
    if not text:
        return text
    text = text.replace('VM_NAME', vm_name)
    if zone:
        text = text.replace('--zone=ZONE', f'--zone={zone}')
    if project:
        text = text.replace('--project=PROJECT', f'--project={project}')
    return text


def _show_backup_snapshot(result: Dict[str, Any], indent: str = '',
                          file: Optional[TextIO] = None) -> None:
    """Name the backup snapshot, or say why there is none to rely on."""
    if result.get('snapshot_warning'):
        print(f"{indent}{warning_prefix()} {result['snapshot_warning']}",
              file=file)
    elif result.get('snapshot_name'):
        print(f"{indent}Backup snapshot: {result['snapshot_name']}", file=file)


def _record_repair(result: Dict[str, Any], fix_lines: List[str],
                   error: Optional[str]) -> None:
    """Keep the outcome of a repair for the result document.

    A run can do two repairs (boot files, then the machine type): the second
    one adds to the first.
    """
    current = current_result()
    current.status = 'RUNNING'
    fields = current.fields
    boot_errors = [safe_text(e) for e in result.get('boot_errors_after', [])]
    fields.update({
        'repairStatus': result.get('status', 'unknown'),
        'fixes': fields.get('fixes', []) + fix_lines,
        'fixedCount': fields.get('fixedCount', 0) + result.get('fixed_count', 0),
        'bootVerified': result.get('boot_verified'),
        'bootErrors': boot_errors,
        'snapshotName': (result.get('snapshot_name')
                         or fields.get('snapshotName')),
    })
    if result.get('snapshot_warning'):
        fields['snapshotWarning'] = result['snapshot_warning']
    # Only used when the command fails; the failed step was recorded first.
    if error:
        current.record_error(error, 'Repair')
    elif result.get('boot_verified') is False:
        current.record_error("VM may still have boot issues: "
                             + '; '.join(boot_errors), 'Boot Verification')


def _show_repair_results(result: Dict[str, Any], vm_name: str,
                         zone: str = '', project: str = '') -> int:
    """Display repair results and return exit code."""
    status = result.get('status', 'unknown')
    # Fix lines and errors come from the VM's serial console: escape them.
    fix_lines = [
        safe_text(_fill_command_placeholders(line, vm_name, zone, project))
        for line in result.get('fix_lines', [])
    ]
    fixed_count = result.get('fixed_count', 0)
    error = _fill_command_placeholders(result.get('error'), vm_name, zone,
                                       project)
    if error is not None:
        error = safe_text(error)
    _record_repair(result, fix_lines, error)
    snapshot_name = result.get('snapshot_name')
    duration = result.get('duration_seconds', 0)

    duration_str = _format_duration(duration) if duration else ''

    boot_verified = result.get('boot_verified')
    boot_errors_after = result.get('boot_errors_after', [])

    if status == 'success':
        print("")
        print("Repair results:")
        for line in fix_lines:
            colored_line = line.replace('[FIXED]', green('[FIXED]'), 1)
            print(f"  {colored_line}")
        _show_no_change_outcomes(result)
        issue_word = "issue" if fixed_count == 1 else "issues"
        print(f"  {fixed_count} {issue_word} fixed.")
        if any('fstab' in line.lower() for line in fix_lines):
            print(f"  Original fstab backed up to: /etc/fstab.gce-repair-backup")
        _show_backup_snapshot(result, indent='  ')
        print("")
        completion = f"Repair complete. Instance [{vm_name}] is now running."
        if duration_str:
            completion += f" ({duration_str})"
        print(completion)
        _show_boot_verification(boot_verified, boot_errors_after, vm_name,
                                zone, project)
        return 1 if boot_verified is False else 0

    elif status == 'no_issues':
        print("")
        print("Repair results:")
        print("  No issues needed fixing (boot configuration was already valid).")
        _show_backup_snapshot(result, indent='  ')
        print("")
        completion = f"Repair complete. Instance [{vm_name}] is now running."
        if duration_str:
            completion += f" ({duration_str})"
        print(completion)
        _show_boot_verification(boot_verified, boot_errors_after, vm_name,
                                zone, project)
        return 1 if boot_verified is False else 0

    elif status == 'no_fix':
        print("No automated fix available for the detected issues.")
        return 1

    elif status == 'failed':
        print("", file=sys.stderr)
        print(f"{warning_prefix()} Fix script reported a problem: {error}", file=sys.stderr)
        if fix_lines:
            print("Partial results:", file=sys.stderr)
            for line in fix_lines:
                print(f"  {line}", file=sys.stderr)
            if any('fstab' in line.lower() for line in fix_lines):
                print(f"  Original fstab backed up to: /etc/fstab.gce-repair-backup",
                      file=sys.stderr)
        _show_no_change_outcomes(result, file=sys.stderr)
        print("", file=sys.stderr)
        print(f"Instance [{vm_name}] has been restored and is running.", file=sys.stderr)
        _show_backup_snapshot(result, file=sys.stderr)
        if snapshot_name and not result.get('snapshot_warning'):
            print("To revert to the pre-repair state:", file=sys.stderr)
            print(f"  https://console.cloud.google.com/compute/snapshotsDetail"
                  f"/projects/{project}/global/snapshots/{snapshot_name}",
                  file=sys.stderr)
        print("The issue may require manual intervention.", file=sys.stderr)
        return 1

    elif status == 'mount_failed':
        print("", file=sys.stderr)
        print_error(error)
        print("", file=sys.stderr)
        _show_backup_snapshot(result, file=sys.stderr)
        print("VM is in rescue mode for manual investigation.", file=sys.stderr)
        print("Connect via SSH and inspect the disk, then restore:", file=sys.stderr)
        ssh_cmd = f"  $ gcloud compute ssh {vm_name} --zone={zone}"
        if project:
            ssh_cmd += f" --project={project}"
        print(ssh_cmd, file=sys.stderr)
        restore_cmd = f"  $ gce-rescue restore {vm_name}"
        if zone:
            restore_cmd += f" --zone={zone}"
        if project:
            restore_cmd += f" --project={project}"
        print(restore_cmd, file=sys.stderr)
        return 1

    elif status == 'fix_in_progress':
        # resume() refused to restore: the previous session's fix scripts
        # could not be confirmed complete, and restoring stops the VM -
        # which would interrupt a still-running fsck/rebuild mid-write.
        print("", file=sys.stderr)
        print_error(error)
        print("", file=sys.stderr)
        print("The VM was left in rescue mode; nothing was restored.",
              file=sys.stderr)
        print("Check the serial console for fix progress:", file=sys.stderr)
        serial_cmd = f"  $ gcloud compute instances get-serial-port-output {vm_name}"
        if zone:
            serial_cmd += f" --zone={zone}"
        if project:
            serial_cmd += f" --project={project}"
        print(serial_cmd, file=sys.stderr)
        print("Re-run repair once the fix has finished:", file=sys.stderr)
        repair_cmd = f"  $ gce-rescue repair {vm_name}"
        if zone:
            repair_cmd += f" --zone={zone}"
        if project:
            repair_cmd += f" --project={project}"
        print(repair_cmd, file=sys.stderr)
        print("To restore anyway (may interrupt a running fix):",
              file=sys.stderr)
        restore_cmd = f"  $ gce-rescue restore {vm_name}"
        if zone:
            restore_cmd += f" --zone={zone}"
        if project:
            restore_cmd += f" --project={project}"
        print(restore_cmd, file=sys.stderr)
        return 1

    elif status == 'rescue_failed':
        print("", file=sys.stderr)
        print_error(error)
        _show_backup_snapshot(result, file=sys.stderr)
        return 1

    elif status == 'restore_failed':
        print("", file=sys.stderr)
        print_error("Restore failed after repair.")
        if fix_lines:
            print("Repair did complete:", file=sys.stderr)
            for line in fix_lines:
                print(f"  {line}", file=sys.stderr)
        print("", file=sys.stderr)
        _show_backup_snapshot(result, file=sys.stderr)
        print("VM may still be in rescue mode. Try restoring manually:", file=sys.stderr)
        restore_cmd = f"  $ gce-rescue restore {vm_name}"
        if zone:
            restore_cmd += f" --zone={zone}"
        if project:
            restore_cmd += f" --project={project}"
        print(restore_cmd, file=sys.stderr)
        return 1

    elif status == 'unknown':
        # All phases completed but repair markers not found in serial output.
        # The fix may have applied but there is no confirmation.
        print("")
        print(f"{warning_prefix()} Repair completed but could not confirm fix results"
              f" from serial console.")
        print("")
        completion = f"Instance [{vm_name}] has been restored and is running."
        if duration_str:
            completion += f" ({duration_str})"
        print(completion)
        _show_backup_snapshot(result)
        _show_boot_verification(boot_verified, boot_errors_after, vm_name,
                                zone, project)
        # Unconfirmed fix + post-restore boot STILL failing = the repair did
        # not work; automation must see a non-zero exit (a VM was observed
        # restored still kernel-panicking with exit 0 here). boot_verified
        # None (inconclusive, e.g. serial disabled) keeps exit 0 with the
        # warning above.
        if boot_verified is False:
            print(
                f"\n{error_prefix()} Boot verification still detects errors - "
                f"the repair likely did not apply.", file=sys.stderr
            )
            return 1
        return 0

    else:
        print(f"\n{error_prefix()} Unexpected result: {status}", file=sys.stderr)
        if error:
            print(f"  {error}", file=sys.stderr)
        return 1


def _run_custom_fix_script(args: argparse.Namespace, orchestrator,
                           project: str, fix_script: str,
                           local_ssds: list = None) -> int:
    """Run repair with a custom fix script (--fix-script), skipping diagnosis.

    Shows the supplied script and the repair plan, asks for confirmation
    (skipped with --quiet), then runs rescue -> custom fix -> restore.
    """
    script_lines = fix_script.splitlines()
    script_name = Path(args.fix_script).name

    if not args.quiet:
        # Build the confirmation block as a list so we can clear exactly as many
        # lines as we printed, without a manual running tally.
        preview = script_lines[:15]
        block = [
            f"Repair: {args.instance_name} ({args.zone})",
            "",
            f"  Custom fix script: {args.fix_script} ({len(script_lines)} lines)",
        ]
        block += [f"    | {line}" for line in preview]
        if len(script_lines) > len(preview):
            block.append(
                f"    | ... ({len(script_lines) - len(preview)} more lines)"
            )
        block += ["", "  Repair plan:"]
        step = 1
        if getattr(args, 'snapshot', True):
            block.append(f"    {step}. Create backup snapshot of boot disk")
            step += 1
        block.append(f"    {step}. Enter rescue mode (stop VM, swap boot disk)")
        step += 1
        block.append(
            f"    {step}. Run the custom fix script against the affected disk"
        )
        step += 1
        block.append(f"    {step}. Restore original boot disk and start VM")
        block += ["", "  Diagnosis is skipped: the script runs exactly as provided."]
        if local_ssds:
            block += [
                "",
                f"  {warning_prefix()} Data on Local SSDs"
                f" ({', '.join(local_ssds)}) will be permanently lost.",
            ]
        block.append("")

        for line in block:
            print(line)

        try:
            response = input("  Proceed? [y/N]: ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            current_result().record_aborted()
            return 1
        if response not in ('y', 'yes'):
            print("\nAborted by user.")
            current_result().record_aborted()
            return 0

        # Clear the confirmation block (+1 for the prompt line); the concise
        # header below replaces it.
        clear_lines(len(block) + 1)

    # Concise repair header
    print(f"Repairing instance [{args.instance_name}]:")
    print(f"  Fix:    Custom script ({script_name})")
    plan_parts = []
    if getattr(args, 'snapshot', True):
        plan_parts.append("Snapshot")
    plan_parts.extend(["Rescue", "Custom fix", "Restore"])
    print(f"  Plan:   {' -> '.join(plan_parts)}")
    print("")

    orchestrator._suppress_header = True
    result = orchestrator.execute_custom()
    return _show_repair_results(result, args.instance_name,
                                zone=args.zone, project=project)


def _memory_gb(machine_type: Optional[Dict[str, Any]]) -> str:
    """Format a machineTypes item's memory, e.g. '4 GB'."""
    memory_mb = (machine_type or {}).get('memoryMb')
    return f"{memory_mb / 1024:g} GB" if memory_mb else "unknown memory"


# What a lookup at the Compute Engine API can fail with.
_LOOKUP_ERRORS = (HttpError, httplib2.HttpLib2Error, GoogleAuthError, OSError)


def _lookup_error(exc: Exception) -> str:
    reason = exc.reason if isinstance(exc, HttpError) else exc
    return (f"the Compute Engine API lookup failed: "
            f"{safe_text(str(reason))}")


def _look_up_machine_type(oom: Dict[str, Any], machine_type: str,
                          orchestrator) -> None:
    """Add a type that the zone's list does not have, such as a custom one."""
    if machine_type not in oom['machine_types']:
        found = orchestrator.find_machine_type(machine_type)
        if found:
            oom['machine_types'][machine_type] = found


def _check_machine_type(oom: Dict[str, Any], machine_type: str, zone: str,
                        project: str) -> Tuple[Optional[str], Optional[str]]:
    """Validate a requested machine type against the zone's types.

    Returns:
        (error, warning): error when the type cannot be used, warning
        when it has no more memory than the current one.
    """
    if machine_type == oom['current']:
        return f"The VM already uses machine type {machine_type}.", None
    target = oom['machine_types'].get(machine_type)
    if target is None:
        return (f"Machine type {machine_type} is not available in zone "
                f"{zone}. List the available types with: gcloud compute "
                f"machine-types list --zones={zone} --project={project}"), None
    unsupported = in_place_change_blocker(target)
    if unsupported:
        return (f"{unsupported}; Compute Engine cannot change a VM to it in "
                f"place."), None
    current = oom['machine_types'].get(oom['current'])
    if current and target.get('memoryMb', 0) <= current.get('memoryMb', 0):
        return None, (f"{machine_type} ({_memory_gb(target)}) has no more "
                      f"memory than {oom['current']} ({_memory_gb(current)}).")
    return None, None


def _prepare_oom_repair(args: argparse.Namespace, orchestrator,
                        diagnosis: Dict[str, Any], config, project: str,
                        has_other_fixes: bool
                        ) -> Tuple[Optional[Dict[str, Any]], Optional[int]]:
    """Decide the machine type repair for oom findings, before any change.

    Returns:
        (oom, exit_code). oom is None when the repair does not apply;
        otherwise a dict with 'current', 'proposed', 'machine_types',
        'target' (None until the interactive prompt) and 'skipped'
        (--quiet without --machine-type, or a failed lookup; 'skip_reason'
        says which). exit_code is set when the command must stop here.
    """
    has_oom = any(err.get('category') == 'oom'
                  for err in diagnosis.get('boot_errors', []))
    if not has_oom:
        if config.machine_type:
            print(f"  {warning_prefix()} --machine-type ignored: no "
                  f"out-of-memory kill was detected.")
        return None, None

    oom = None
    message = None
    try:
        blocker = orchestrator.oom_resize_blocker(diagnosis)
        if blocker:
            print(f"  {warning_prefix()} [OOM] machine type not changed: "
                  f"{blocker}.")
            if not has_other_fixes:
                current_result().record_error(
                    f"Machine type not changed: {blocker}.", 'Repair')
            return None, None
        missing = orchestrator.missing_machine_type_permission()
        if missing:
            message = (f"[OOM] machine type not changed: missing permission "
                       f"{missing} (included in "
                       f"roles/compute.instanceAdmin.v1).")
        else:
            proposal = orchestrator.propose_machine_type()
            if config.machine_type:
                _look_up_machine_type(proposal, config.machine_type,
                                      orchestrator)
            oom = proposal
    except _LOOKUP_ERRORS as exc:
        # These lookups only serve the machine type change, so a failure
        # must not stop the other repairs.
        message = f"[OOM] machine type not changed: {_lookup_error(exc)}"

    if oom is None:
        if not has_other_fixes:
            print_error(message)
            return None, 1
        print(f"  {warning_prefix()} {message}")
        return {'target': None, 'skipped': True, 'skip_reason': message}, None

    oom.update(target=None, skipped=False)

    if config.machine_type:
        error, warning = _check_machine_type(oom, config.machine_type,
                                             args.zone, project)
        if error:
            print_error(error)
            return None, 1
        if warning:
            print(f"  {warning_prefix()} {warning}")
        oom['target'] = config.machine_type
    elif args.quiet:
        oom['skipped'] = True
        proposed = oom['proposed']['name'] if oom['proposed'] else 'TYPE'
        print(f"  {warning_prefix()} Skipping [OOM] repair: changing the "
              f"machine type requires explicit --machine-type=<TYPE> when "
              f"using --quiet.")
        if oom['proposed']:
            print(f"  Suggested: {proposed} ({_memory_gb(oom['proposed'])}, "
                  f"currently {oom['current']})")
        print("  Re-run with an explicit machine type:")
        print(f"    $ gce-rescue repair {args.instance_name} "
              f"--zone={args.zone} --project={project} "
              f"--quiet --machine-type={proposed}")
        oom['skip_reason'] = ("Skipped the out-of-memory repair: with --quiet "
                              "it needs --machine-type.")
        if not has_other_fixes:
            current_result().record_error(oom['skip_reason'], 'Repair')
            return oom, 1
    return oom, None


def _prompt_machine_type(oom: Dict[str, Any], orchestrator, zone: str,
                         project: str, advice: List[str]
                         ) -> Tuple[Optional[str], int]:
    """Prompt for the machine type of the oom repair.

    Args:
        oom: The machine type repair from _prepare_oom_repair().
        orchestrator: Looks up a type that is not in the zone's list.
        zone: Zone of the VM.
        project: Project of the VM.
        advice: Lines shown before the question, for a one-time event.

    Returns:
        Tuple of (machine_type, '' to skip, or None on abort;
        lines_printed_to_terminal).
    """
    current = oom['machine_types'].get(oom['current'])
    proposed = oom['proposed']
    intro = [
        "",
        f"  The VM ran out of memory on [{oom['current']}] "
        f"({_memory_gb(current)}).",
        *advice,
        "  If it keeps happening, use a larger machine type. It costs more "
        "to run.",
    ]
    for line in intro:
        print(line)
    lines_printed = len(intro)
    if proposed:
        prompt = (f"  Change machine type? Enter a type, 'y' for "
                  f"{proposed['name']} ({_memory_gb(proposed)}), or 'n' to "
                  f"skip [default: {proposed['name']}]: ")
    else:
        print("  No larger machine type of the same series in this zone.")
        lines_printed += 1
        prompt = "  Change machine type? Enter a type, or 'n' to skip: "

    while True:
        try:
            raw = input(prompt).strip().lower()
            lines_printed += 1
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            current_result().record_aborted()
            return None, lines_printed

        if raw in ('n', 'no'):
            return '', lines_printed
        if raw in ('', 'y', 'yes'):
            if proposed:
                return proposed['name'], lines_printed
            print("  Please enter a machine type, or 'n' to skip.")
            lines_printed += 1
            continue
        try:
            _look_up_machine_type(oom, raw, orchestrator)
            error, warning = _check_machine_type(oom, raw, zone, project)
        except _LOOKUP_ERRORS as exc:
            error = f"Machine type {raw} not checked: {_lookup_error(exc)}"
        if error:
            print(f"  {error}")
            lines_printed += 1
            continue
        if warning:
            print(f"  {warning_prefix()} {warning}")
            lines_printed += 1
        return raw, lines_printed


def _show_machine_type_results(result: Dict[str, Any], vm_name: str,
                               zone: str = '', project: str = '') -> int:
    """Display the oom machine type repair result and return exit code."""
    new_type = result.get('new_machine_type')
    _record_repair(result, result.get('fix_lines', []), result.get('error'))
    current_result().fields.update({
        'previousMachineType': result.get('previous_machine_type'),
        'newMachineType': new_type,
    })
    if result.get('status') == 'success':
        print("")
        print("Repair results:")
        for line in result.get('fix_lines', []):
            print(f"  {green('[FIXED]')} {line}")
        print("")
        completion = f"Repair complete. Instance [{vm_name}] is now running."
        duration = result.get('duration_seconds')
        if duration:
            completion += f" ({_format_duration(duration)})"
        print(completion)
        boot_errors = result.get('boot_errors_after', [])
        if result.get('boot_verified') is False and any(
                err.startswith('oom:') for err in boot_errors):
            print("")
            print(f"{warning_prefix()} Out-of-memory kills still occur with "
                  f"{new_type}. Run repair again to move to a larger type.")
        else:
            _show_boot_verification(result.get('boot_verified'), boot_errors,
                                    vm_name, zone, project)
        return 1 if result.get('boot_verified') is False else 0

    print("", file=sys.stderr)
    print(f"{error_prefix()} Machine type change to {new_type} failed: "
          f"{result.get('error')}", file=sys.stderr)
    # The change can still finish after the time limit, so this is what the
    # VM has now, not what the steps above were meant to do.
    status = result.get('vm_status')
    current_type = result.get('vm_machine_type')
    if status and current_type:
        state = {'RUNNING': 'running', 'TERMINATED': 'stopped'}.get(
            status, status)
        kind = 'the new' if current_type == new_type else 'its original'
        print(f"Instance [{vm_name}] is {state} with {kind} machine type "
              f"{current_type}.", file=sys.stderr)
    if status == 'TERMINATED':
        print("Start it with:", file=sys.stderr)
        print(f"  $ gcloud compute instances start {vm_name} "
              f"--zone={zone} --project={project}", file=sys.stderr)
    elif status != 'RUNNING':
        print("Check the instance state:", file=sys.stderr)
        print(f"  $ gcloud compute instances describe {vm_name} "
              f"--zone={zone} --project={project} "
              f"--format='value(status,machineType)'", file=sys.stderr)
    return 1


def _external_ips(vm: Optional[Dict[str, Any]]) -> List[str]:
    """Return the external IPs of the VM's network interfaces."""
    return [access['natIP']
            for iface in (vm or {}).get('networkInterfaces', [])
            for access in iface.get('accessConfigs', [])
            if access.get('natIP')]


def _other_findings_block(other_errors: List[Dict[str, Any]]) -> List[str]:
    """List the findings a machine type change does not repair."""
    if not other_errors:
        return []
    block = [f"  {warning_prefix()} Also found, not repaired by changing "
             f"the machine type:"]
    seen = set()
    for err in other_errors:
        if err['category'] in seen:
            continue
        seen.add(err['category'])
        block.append(f"    [{err['category'].upper()}] {err['description']}")
    return block


def _run_oom_only_repair(args: argparse.Namespace, orchestrator,
                         oom: Dict[str, Any], project: str,
                         local_ssds: List[str],
                         other_errors: List[Dict[str, Any]],
                         external_ips: List[str]) -> int:
    """Repair a diagnosis whose only repairable finding is oom."""
    other_block = _other_findings_block(other_errors)
    if not args.quiet:
        intro_block = [
            f"Repair: {args.instance_name} ({args.zone})",
            "",
            "  Found out-of-memory kills (oom)",
            *other_block,
            "  Run 'diagnose' for details.",
        ]
        for line in intro_block:
            print(line)
        total_printed_lines = len(intro_block)
        if oom['target'] is None:
            advice = [
                "  If this happened only once, answer 'n' and try a restart "
                "first:",
                f"    $ gcloud compute instances reset {args.instance_name} "
                f"--zone={args.zone} --project={project}",
            ]
            target, prompt_lines = _prompt_machine_type(
                oom, orchestrator, args.zone, project, advice)
            total_printed_lines += prompt_lines
            if target is None:
                return 1
            if not target:
                print("")
                print("  Skipped machine type change.")
                current_result().record_aborted()
                return 0
            oom['target'] = target

        plan_block = [
            "",
            "  Repair plan:",
            "    1. Stop VM",
            f"    2. Change machine type {oom['current']} -> {oom['target']}",
            "    3. Start VM and verify boot",
            f"  {warning_prefix()} The VM will be stopped. Capacity to "
            f"restart it is not guaranteed.",
        ]
        for ip in external_ips:
            plan_block.append(f"  {warning_prefix()} If the external IP {ip} "
                              f"is ephemeral, it will change.")
        if local_ssds:
            plan_block.append(
                f"  {warning_prefix()} Data on Local SSDs"
                f" ({', '.join(local_ssds)}) will be permanently lost."
            )
        plan_block.append("")
        for line in plan_block:
            print(line)
        total_printed_lines += len(plan_block)

        try:
            response = input("  Proceed? [y/N]: ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            current_result().record_aborted()
            return 1
        if response not in ('y', 'yes'):
            print("\nAborted by user.")
            current_result().record_aborted()
            return 0
        clear_lines(total_printed_lines + 1)
    else:
        for line in other_block:
            print(line)

    print(f"Repairing instance [{args.instance_name}]:")
    print("  Issue:  [OOM] The kernel out-of-memory killer terminated a process")
    print(f"  Plan:   Stop -> Change machine type ({oom['current']} -> "
          f"{oom['target']}) -> Start")
    print("")
    result = orchestrator.execute_machine_type_change(oom['target'])
    return _show_machine_type_results(result, args.instance_name,
                                      zone=args.zone, project=project)


def _finish_machine_type_change(args: argparse.Namespace, vm_status: str,
                                orchestrator, change: Tuple[str, str],
                                project: str) -> Optional[int]:
    """Finish the machine type change of an interrupted run.

    Returns:
        The exit code, or None when the VM runs and there is nothing to
        finish, so the repair can go on.
    """
    previous, new = change
    if vm_status == 'RUNNING':
        orchestrator.save_machine_type_change(None)
        return None
    if vm_status != 'TERMINATED':
        return None  # reported by the caller

    print(f"{warning_prefix()} An earlier run was interrupted while it changed "
          f"the machine type of instance [{args.instance_name}] from "
          f"{previous} to {new}. The instance is stopped.")
    print("")
    # As for a new change, --quiet needs the type on the command line.
    if args.quiet and getattr(args, 'machine_type', None) != new:
        print("Finish the change and start the instance:", file=sys.stderr)
        print(f"  $ gce-rescue repair {args.instance_name} --zone={args.zone} "
              f"--project={project} --quiet --machine-type={new}",
              file=sys.stderr)
        print("Or start it as it is:", file=sys.stderr)
        print(f"  $ gcloud compute instances start {args.instance_name} "
              f"--zone={args.zone} --project={project}", file=sys.stderr)
        current_result().record_error(
            f"An earlier run was interrupted while it changed the machine "
            f"type from {previous} to {new}. The instance is stopped.",
            PREFLIGHT)
        return 1
    if not args.quiet:
        try:
            response = input("Finish the change and start the instance? "
                             "[y/N]: ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            current_result().record_aborted()
            return 1
        if response not in ('y', 'yes'):
            print("Nothing was changed. Start the instance as it is:")
            print(f"  $ gcloud compute instances start {args.instance_name} "
                  f"--zone={args.zone} --project={project}")
            current_result().record_aborted()
            return 1
        print("")
    result = orchestrator.execute_machine_type_change(
        new, previous_type=previous)
    return _show_machine_type_results(result, args.instance_name,
                                      zone=args.zone, project=project)


def _run_oom_after_repair(result: Dict[str, Any], args: argparse.Namespace,
                          orchestrator, oom: Dict[str, Any],
                          project: str) -> int:
    """Run the machine type repair once the rescue-based repair is done.

    Skipped when that repair did not finish: the VM may still be in rescue
    mode, and stopping or starting it then would get in the way.
    """
    if result.get('status') not in ('success', 'no_issues'):
        print("", file=sys.stderr)
        current_result().record_error(
            "Machine type not changed because the repair before it did not "
            "complete.", 'Repair')
        print(f"{warning_prefix()} [OOM] machine type change not attempted "
              f"because the repair above did not complete. Once the VM "
              f"boots, change it with:", file=sys.stderr)
        print(f"  $ gcloud compute instances stop {args.instance_name} "
              f"--zone={args.zone} --project={project}", file=sys.stderr)
        print(f"  $ gcloud compute instances set-machine-type "
              f"{args.instance_name} --zone={args.zone} --project={project} "
              f"--machine-type={oom['target']}", file=sys.stderr)
        return 1
    print("")
    print(f"Changing machine type of [{args.instance_name}]: "
          f"{oom['current']} -> {oom['target']}")
    oom_result = orchestrator.execute_machine_type_change(oom['target'])
    code = _show_machine_type_results(oom_result, args.instance_name,
                                      zone=args.zone, project=project)
    # An inconclusive last check cannot clear an earlier failed boot check.
    if oom_result.get('boot_verified') is None and result.get('boot_verified') is False:
        return 1
    return code


def _rescue_image_unusable(args: argparse.Namespace, compute, vm,
                           project: str, session_id: str, mode: str) -> bool:
    """Pre-flight: print the error and return True if the image cannot be used.

    Catches constraints/compute.trustedImageProjects (issue #122) and an image
    with another firmware setting than the VM (issue #364) BEFORE stopping the
    VM (zero downtime). Fails open if the policy or the image can't be read.
    Only called on paths that need a rescue disk; skipped without VM info.
    """
    if not vm:
        return False
    from . import preflight as _preflight
    image_project = _preflight.resolve_rescue_image_project(
        vm, rescue_image_url=getattr(args, 'rescue_image', None)
    )
    policy_err = _preflight.check_image_org_policy(
        compute, project, image_project, command='repair',
        instance_name=args.instance_name, zone=args.zone,
    )
    if policy_err:
        print_error(policy_err)
        return True
    firmware_err = _preflight.check_rescue_image_firmware(
        compute, vm, project, args.zone, args.instance_name,
        session_id=session_id, command='repair', mode=mode,
        rescue_image_url=getattr(args, 'rescue_image', None),
    )
    if firmware_err:
        print_error(firmware_err)
        return True
    return False


def _latest_boot_unknown(diagnosis: Dict[str, Any]) -> bool:
    """Whether the latest boot shows no error but has not finished either."""
    return (diagnosis.get('latest_boot') == 'not_completed'
            and all(e.get('earlier_boot')
                    or e.get('name') in BOOT_HINT_PATTERNS
                    for e in diagnosis['boot_errors']))


def _show_earlier_errors(diagnosis: Dict[str, Any], stream=None) -> None:
    """List the errors that only earlier boots show."""
    earlier = diagnosis.get('earlier_boot_errors')
    if not earlier:
        return
    print("  From an earlier boot (not repaired):", file=stream)
    for err in earlier:
        print(f"    [{err['category'].upper()}] {err['description']}",
              file=stream)


def _show_unknown_boot(diagnosis: Dict[str, Any], args: argparse.Namespace,
                       project: str) -> None:
    """Say that the latest boot neither finished nor failed in time."""
    location = f"{args.instance_name} --zone={args.zone} --project={project}"
    print_error(f"The latest boot of instance [{args.instance_name}] neither"
                " finished nor showed an error. Nothing was changed.",
                'Diagnose VM')
    _show_earlier_errors(diagnosis, sys.stderr)
    print("", file=sys.stderr)
    print("Run repair again in a few minutes:", file=sys.stderr)
    print(f"  $ gce-rescue repair {location}", file=sys.stderr)
    print("Or look at the disk in rescue mode:", file=sys.stderr)
    print(f"  $ gce-rescue rescue {location}", file=sys.stderr)


def handle_repair(args: argparse.Namespace) -> int:
    """Handle repair command."""
    from ..core.auth import AuthManager

    # Analytics: generate session ID and detect execution mode
    session_id = uuid.uuid4().hex[:12]
    is_auto = (
        args.quiet if hasattr(args, 'quiet') else False
    ) or (
        getattr(args, 'format', 'disable') in ('json', 'yaml', 'value')
    ) or not sys.stdout.isatty()
    mode = 'auto' if is_auto else 'interactive'

    # Get project from args or gcloud config
    project = args.project or get_gcloud_config('core/project')

    if not project:
        print_error("No project specified.")
        print("", file=sys.stderr)
        print("Please specify a project using one of these methods:", file=sys.stderr)
        print("  1. --project=PROJECT_ID flag", file=sys.stderr)
        print("  2. gcloud config set project PROJECT_ID", file=sys.stderr)
        print("  3. Set CLOUDSDK_CORE_PROJECT environment variable", file=sys.stderr)
        return 1

    # Get compute client
    try:
        auth = AuthManager()
        compute, project = auth.get_client(project)
    except Exception as e:
        print_error(f"Authentication failed: {e}", 'Authentication')
        return 1
    current_result().fields['project'] = project

    # Setup logging
    debug = args.verbosity == 'debug'
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_file = f"{args.instance_name}-repair-{timestamp}.log"
    logger = setup_logging(
        level='DEBUG' if debug else 'INFO',
        log_file=log_file,
        debug=debug
    )

    logger.debug(f"GCE Rescue - Repair")
    logger.debug(f"Log file: {log_file}")
    logger.debug(f"VM: {args.instance_name}, Zone: {args.zone}, Project: {project}")

    # Create repair orchestrator. Custom-image resolved size (if any) is
    # mutated onto orchestrator.config after the pre-flight check below.
    from ..orchestration.repair import (
        LATEST_BOOT_WAIT_SECONDS, RepairOrchestrator,
        interrupted_machine_type_change,
    )
    from . import args_to_rescue_config
    config = args_to_rescue_config(args)

    orchestrator = RepairOrchestrator(
        compute=compute, project=project, zone=args.zone,
        vm_name=args.instance_name, config=config, logger=logger,
        log_file=log_file, session_id=session_id, mode=mode
    )

    # Pre-flight: check VM state (rescue mode, running, etc.)
    spinner = _Spinner("Checking VM state")
    if not debug:
        spinner.start()
    try:
        vm_ua = build_user_agent(
            session_id=session_id, command='repair', mode=mode,
            step='vm-state'
        )
        tracked = _create_tracked_client(compute, vm_ua)
        vm = tracked.instances().get(
            project=project, zone=args.zone, instance=args.instance_name
        ).execute()
    except Exception as e:
        if not debug:
            spinner.stop()
        logger.debug(f"Could not fetch VM info: {e}")
        # Nothing below can be decided without the VM: not its saved
        # progress, its Local SSDs or whether it is in rescue mode.
        print_error(_parse_api_error(
            e, args.instance_name, args.zone, project))
        return 1

    if not debug:
        spinner.stop()

    if vm:
        # An interrupted restore comes before everything else: it can leave
        # the VM in rescue mode, stopped, or running with a rescue disk left
        # over, and only 'restore' can finish it.
        checkpoint_mgr = CheckpointManager(
            compute, project, args.zone, args.instance_name, logger
        )
        checkpoint = checkpoint_mgr.detect_incomplete()
        _warn_ignored_checkpoint(checkpoint_mgr, args.instance_name)
        if checkpoint and checkpoint.operation == 'restore':
            _print_interrupted_restore(
                checkpoint, args.instance_name, args.zone, project)
            return 1

        # Validate --rescue-image BEFORE any destructive ops. Same shared
        # helper used by handle_rescue. Resolved size is mutated onto the
        # orchestrator's config so the inner rescue phase uses it.
        from . import preflight as _preflight
        if getattr(args, 'rescue_image', None):
            size_gb, err = _preflight.validate_custom_rescue_image(
                compute, vm, args.rescue_image,
                session_id=session_id, command='repair', mode=mode,
            )
            if err:
                print_error(err)
                return 1
            orchestrator.config.custom_rescue_image_size_gb = size_gb

        # Local SSD safety gate (shared with rescue). In --quiet mode require
        # --force; otherwise proceed but make the data loss explicit and ensure
        # the stop discards Local SSDs (force) so it doesn't fail mid-operation.
        local_ssds, ssd_err = check_local_ssd_quiet_gate(
            vm, args.instance_name, args.zone, 'repair',
            args.quiet, getattr(args, 'force', False), project,
        )
        if ssd_err:
            print_error(ssd_err)
            return 1
        if local_ssds:
            # Stopping the VM destroys Local SSD data; force the discard so the
            # stop succeeds (matches rescue). The data-loss warning is shown in
            # the confirmation plan blocks below, right before the Proceed prompt.
            config.force = True

        vm_status = vm.get('status', 'UNKNOWN')
        metadata_items = vm.get('metadata', {}).get('items', [])
        in_rescue = any(item.get('key') == 'rescue-mode' for item in metadata_items)

        # Incomplete rescue checkpoint (from interrupted repair).
        # Detection also runs in --quiet mode: starting a fresh rescue over a
        # half-finished one would orphan its disks. Quiet runs only report it.
        # 'rescue-mode' is set before the original disk is attached again, so
        # a VM that has it can still be in the middle of a rescue.
        if checkpoint and (not in_rescue or checkpoint.is_partial_rescue()):
            if checkpoint and args.quiet:
                logger.warning(
                    "Incomplete %s checkpoint found (step %s of %s, started "
                    "%s); not resuming or rolling back in --quiet mode",
                    checkpoint.operation, checkpoint.current_step,
                    checkpoint.total_steps, checkpoint.started_at,
                )
                _print_quiet_checkpoint_block(
                    checkpoint, 'repair', args.instance_name, args.zone,
                    project,
                )
                return 1
            if checkpoint:
                print(f"\n{warning_prefix()} An incomplete rescue operation was "
                      f"detected for instance [{args.instance_name}].")
                print("")
                print(f"  Started:    {checkpoint.started_at[:19].replace('T', ' ')} "
                      f"({checkpoint.get_age_display()})")
                print(f"  Progress:   {checkpoint.current_step} of "
                      f"{checkpoint.total_steps} steps completed")
                last_step = checkpoint.get_last_completed_operation() or "None"
                print(f"  Last step:  {last_step}")
                print("")
                print("This must be resolved before repair can proceed.")
                print("")
                print("  [1] Rollback  Undo completed steps and restore original state")
                print("  [2] Abort     Do nothing and exit")
                print("")

                while True:
                    try:
                        response = input("Enter your choice (1/2): ").strip()
                        if response == '1':
                            success = _handle_checkpoint_rollback(
                                compute, project, args.zone,
                                args.instance_name, checkpoint, logger
                            )
                            if success:
                                print("")
                                print("Run repair again to fix boot issues:")
                                print(
                                    f"  $ gce-rescue repair "
                                    f"{args.instance_name} --zone={args.zone} "
                                    f"--project={project}"
                                )
                            return 0 if success else 1
                        elif response == '2':
                            current_result().record_aborted()
                            return 0
                        else:
                            print("Please enter 1 or 2.")
                    except (KeyboardInterrupt, EOFError):
                        print("\nAborted.")
                        current_result().record_aborted()
                        return 1

        change = interrupted_machine_type_change(vm)
        if change and not in_rescue:
            # The interrupted run can have left it stopping or starting.
            vm = _read_vm(compute, project, args.zone, args.instance_name,
                          build_user_agent(session_id=session_id,
                                           command='repair', mode=mode,
                                           step='vm-state'))
            vm_status = vm.get('status', 'UNKNOWN')
            exit_code = _finish_machine_type_change(
                args, vm_status, orchestrator, change, project)
            if exit_code is not None:
                return exit_code

        # If not in rescue mode, must be RUNNING
        if not in_rescue and vm_status != 'RUNNING':
            print_error(f"Instance [{args.instance_name}] is {vm_status}.")
            print("", file=sys.stderr)
            print("Repair requires the VM to be running for serial console diagnosis.",
                  file=sys.stderr)
            if vm_status == 'TERMINATED':
                print("Start the VM first:", file=sys.stderr)
                print(f"  $ gcloud compute instances start {args.instance_name}"
                      f" --zone={args.zone} --project={project}", file=sys.stderr)
            return 1

        if in_rescue:
            print(f"{warning_prefix()} Instance [{args.instance_name}] is in rescue mode "
                  f"from a previous operation.")
            if args.quiet:
                flags = f"--zone={args.zone} --project={project}"
                print("Run without --quiet to check repair results and restore the VM:")
                print(f"  $ gce-rescue repair {args.instance_name} {flags}")
                print("Or restore the original boot disk directly:")
                print(f"  $ gce-rescue restore {args.instance_name} {flags}")
                current_result().record_error(
                    f"Instance [{args.instance_name}] is in rescue mode from "
                    f"a previous operation.", PREFLIGHT)
                return 1
            print("")
            print("  [1] Continue  Check repair results and restore the VM")
            print("  [2] Abort     Do nothing and exit")
            print("")

            while True:
                try:
                    response = input("Enter your choice (1/2): ").strip()
                    if response == '1':
                        break
                    elif response == '2':
                        current_result().record_aborted()
                        return 0
                    else:
                        print("Please enter 1 or 2.")
                except (KeyboardInterrupt, EOFError):
                    print("\nAborted.")
                    current_result().record_aborted()
                    return 1

            print("")
            result = orchestrator.resume()
            return _show_repair_results(result, args.instance_name,
                                        zone=args.zone, project=project)

        os_err = _preflight.check_fix_script_os(vm, args.fix_script)
        if os_err:
            print_error(os_err)
            return 1

    # Validate (credentials, IAM, Shielded/Confidential, OS detection)
    spinner = _Spinner("Validating permissions")
    if not debug:
        spinner.start()
    # Only the diagnosis can tell whether this repair needs rescue mode.
    valid = orchestrator.validate(defer_rescue_permissions=not config.fix_script)
    if not debug:
        spinner.stop()
    if not valid:
        return 1

    # Custom fix script (--fix-script): skip diagnosis, run the supplied fix
    if config.fix_script:
        if _rescue_image_unusable(args, compute, vm, project, session_id, mode):
            return 1
        return _run_custom_fix_script(args, orchestrator, project,
                                      config.fix_script, local_ssds=local_ssds)

    # Diagnose
    spinner = _Spinner("Analyzing serial console output")
    if not debug:
        spinner.start()
    diagnosis = orchestrator.diagnose()
    if not debug:
        spinner.stop()
    if diagnosis is None:
        return 1

    # Errors stay on the console after a restart. Only those of the latest
    # boot are repaired, so an unfinished one has to show its result first.
    if _latest_boot_unknown(diagnosis):
        print("The latest boot has not finished yet. Waiting up to "
              f"{LATEST_BOOT_WAIT_SECONDS} seconds for it...")
        spinner = _Spinner("Waiting for the latest boot")
        if not debug:
            spinner.start()
        diagnosis = orchestrator.diagnose_when_booted()
        if not debug:
            spinner.stop()
        if diagnosis is None:
            return 1
        if _latest_boot_unknown(diagnosis):
            _show_unknown_boot(diagnosis, args, project)
            return 1

    # Replaced once a repair ran
    current_result().status = 'RUNNING'
    current_result().fields['repairStatus'] = 'no_fix'

    # Analyze diagnosis results
    diagnosis['project'] = project
    boot_errors = diagnosis.get('boot_errors', [])
    fixable = orchestrator.get_fixable_categories(diagnosis)
    unfixable = orchestrator.get_unfixable_categories(diagnosis)
    snapshot_enabled = getattr(args, 'snapshot', True)
    if config.expand_only and not any(
            e['category'] == 'disk_full' for e in boot_errors):
        print("Note: no disk_full error found, "
              "so --expand-only has no effect.")

    # Non-repair paths: compact message and return
    if not boot_errors:
        print(f"Repair: {args.instance_name} ({args.zone})")
        print("")
        print("  No boot issues found. Nothing to repair.")
        _show_earlier_errors(diagnosis)
        print("  Run 'diagnose' for details.")
        current_result().fields['repairStatus'] = 'no_issues'
        return 0

    if fixable and not orchestrator.validate_rescue_permissions():
        return 1
    if fixable and _rescue_image_unusable(args, compute, vm, project,
                                          session_id, mode):
        return 1

    oom, oom_exit = _prepare_oom_repair(
        args, orchestrator, diagnosis, config, project,
        has_other_fixes=bool(fixable)
    )
    if oom_exit is not None:
        return oom_exit
    # An explicit zero excludes disk_full from the orchestrator's fixable list.
    disk_full = any(e['category'] == 'disk_full' for e in boot_errors)
    oom_blocked = oom is None and 'oom' in unfixable
    if oom_blocked or (oom is not None and not oom['skipped']):
        unfixable = [c for c in unfixable if c != 'oom']
        if oom is not None and not fixable:
            other_errors = [e for e in boot_errors
                            if e['category'] in unfixable]
            code = _run_oom_only_repair(args, orchestrator, oom, project,
                                        local_ssds, other_errors, _external_ips(vm))
            if disk_full and config.resize_disk_gb == 0:
                current_result().record_error(DISK_FULL_SKIPPED, 'Repair')
            return 1 if disk_full and config.resize_disk_gb == 0 else code
    if oom_blocked and not fixable and not unfixable:
        return 0 if all(e.get('earlier_boot') for e in boot_errors) else 1

    # The relabel banner alone is a relabel in progress, not a fault:
    # repair leaves it alone and rescue mode would interrupt it.
    relabel_in_progress = ('selinux' in unfixable
                           and selinux_findings_only_relabel(boot_errors))

    if not fixable:
        print(f"Repair: {args.instance_name} ({args.zone})")
        print("")
        manual = [c for c in unfixable
                  if not (relabel_in_progress and c == 'selinux')]
        if relabel_in_progress:
            print(f"  [SELINUX] {SELINUX_RELABEL_IN_PROGRESS_MESSAGE}")
            if not manual:
                current_result().record_error(
                    SELINUX_RELABEL_IN_PROGRESS_MESSAGE, 'Repair')
                return 0 if all(e['category'] == 'selinux' or e.get('earlier_boot')
                                or e.get('name') in BOOT_HINT_PATTERNS
                                for e in boot_errors) else 1
        current_result().record_error(
            f"No automated fix is available for: {', '.join(manual)}.",
            'Repair')
        for cat in manual:
            print(
                f"  Detected [{cat.upper()}] issue but automated fix is not yet available."
            )
        print("  Run 'diagnose' for details.")
        print("")
        print("  Use rescue mode for manual repair:")
        print(
            f"    $ gce-rescue rescue {args.instance_name} "
            f"--zone={args.zone} --project={project}"
        )
        return 1

    # Guard: if fstab errors detected but no specific entries identified,
    # auto-repair can't know which lines to comment out.
    fstab_targets = orchestrator._extract_fstab_targets(diagnosis)
    if 'fstab' in fixable and not fstab_targets:
        print(f"Repair: {args.instance_name} ({args.zone})")
        print("")
        print("  Auto-repair could not identify specific fstab entries to fix.")
        current_result().record_error(
            "Auto-repair could not identify specific fstab entries to fix.",
            'Repair')
        print("  Run 'diagnose' for details.")
        print("")
        print("  Use rescue mode for manual repair:")
        print(
            f"    $ gce-rescue rescue {args.instance_name} "
            f"--zone={args.zone} --project={project}"
        )
        return 1

    boot_disk_name, current_size_gb = (None, None)
    if 'disk_full' in fixable:
        boot_disk_name, current_size_gb = _get_boot_disk_size_gb(
            compute, vm, project, args.zone
        )
        if config.resize_disk_gb == 0:
            if hasattr(orchestrator, 'config'):
                orchestrator.config.resize_disk_gb = 0
            fixable = [c for c in fixable if c != 'disk_full']
            if not fixable:
                current_result().record_error(DISK_FULL_SKIPPED, 'Repair')
                print(f"Repair: {args.instance_name} ({args.zone})")
                print("")
                print("  Skipped boot disk resize (--resize-disk-gb=0).")
                print(
                    "  Use rescue mode to inspect and free disk space manually:"
                )
                print(
                    f"    $ gce-rescue rescue {args.instance_name} "
                    f"--zone={args.zone} --project={project}"
                )
                return 1
        elif (args.quiet and config.resize_disk_gb is None
                and not config.expand_only):
            config.resize_disk_gb = 0
            if hasattr(orchestrator, 'config'):
                orchestrator.config.resize_disk_gb = 0
            fixable = [c for c in fixable if c != 'disk_full']
            skip_msg = (
                "Skipping [DISK_FULL] repair: resizing a boot disk is "
                "permanent and requires explicit --resize-disk-gb=<GB> "
                "when using --quiet."
            )
            if not fixable:
                current_result().record_error(skip_msg, 'Repair')
                print(f"Repair: {args.instance_name} ({args.zone})")
                print("")
                print(f"  {skip_msg}")
                print("")
                print("  Re-run with an explicit size to resize automatically:")
                print(
                    f"    $ gce-rescue repair {args.instance_name} "
                    f"--zone={args.zone} --project={project} "
                    f"--quiet --resize-disk-gb={DEFAULT_DISK_RESIZE_INCREMENT_GB}"
                )
                return 1
            print(f"  {warning_prefix()} {skip_msg}")

    # Repair path: show compact summary + plan, get confirmation, then clear
    if not args.quiet:
        # Build the confirmation block as a list so we can clear exactly as many
        # lines as we printed, without a manual running tally.
        intro_block = [f"Repair: {args.instance_name} ({args.zone})", ""]

        # Compact issue summary grouped by category
        category_counts: Dict[str, int] = Counter(
            err['category'] for err in boot_errors
        )
        severity_counts: Dict[str, Dict[str, int]] = {}
        for err in boot_errors:
            cat = err['category']
            sev = err.get('severity', 'error')
            if cat not in severity_counts:
                severity_counts[cat] = Counter()
            severity_counts[cat][sev] += 1

        for cat, count in category_counts.items():
            sev_parts = []
            for sev in ('critical', 'error', 'warning'):
                if severity_counts[cat].get(sev, 0) > 0:
                    sev_parts.append(f"{severity_counts[cat][sev]} {sev}")
            sev_str = ', '.join(sev_parts)
            issue_word = 'issue' if count == 1 else 'issues'
            intro_block.append(
                f"  Found {count} {cat} {issue_word} ({sev_str})"
            )

        # Unfixable warnings
        if unfixable:
            for cat in unfixable:
                if relabel_in_progress and cat == 'selinux':
                    intro_block.append(
                        "  [SELINUX] relabel in progress; not repaired "
                        "(it reboots the VM when done)"
                    )
                    continue
                intro_block.append(
                    f"  {warning_prefix()} [{cat.upper()}] requires manual repair"
                )

        intro_block.append("  Run 'diagnose' for details.")

        total_printed_lines = 0
        intro_printed = False
        if ('disk_full' in fixable and config.resize_disk_gb is None
                and not config.expand_only):
            for line in intro_block:
                print(line)
            total_printed_lines += len(intro_block)
            intro_printed = True
            chosen_gb, prompt_lines = _prompt_disk_resize_gb(
                boot_disk_name, current_size_gb
            )
            total_printed_lines += prompt_lines
            if chosen_gb is None:
                return 1
            config.resize_disk_gb = chosen_gb
            if hasattr(orchestrator, 'config'):
                orchestrator.config.resize_disk_gb = chosen_gb
            if chosen_gb == 0:
                fixable = [c for c in fixable if c != 'disk_full']
                if not fixable:
                    current_result().record_error(DISK_FULL_SKIPPED, 'Repair')
                    print("")
                    print("  Skipped boot disk resize.")
                    print(
                        "  Use rescue mode to inspect and free disk space manually:"
                    )
                    print(
                        f"    $ gce-rescue rescue {args.instance_name} "
                        f"--zone={args.zone} --project={project}"
                    )
                    return 1
            elif not orchestrator.validate_rescue_permissions():
                return 1
            plan_block: List[str] = ["", "  Repair plan:"]
        else:
            plan_block = intro_block + ["", "  Repair plan:"]

        if oom is not None and oom['target'] is None and not oom['skipped']:
            if not intro_printed:
                for line in intro_block:
                    print(line)
                total_printed_lines += len(intro_block)
                plan_block = ["", "  Repair plan:"]
            advice = [
                "  If this happened only once, answer 'n': this repair "
                "restarts the VM anyway.",
            ]
            target, prompt_lines = _prompt_machine_type(
                oom, orchestrator, args.zone, project, advice)
            total_printed_lines += prompt_lines
            if target is None:
                return 1
            if target:
                oom['target'] = target
            else:
                oom = None

        step = 1
        if snapshot_enabled:
            plan_block.append(f"    {step}. Create backup snapshot of boot disk")
            step += 1
        plan_block.append(
            f"    {step}. Enter rescue mode (stop VM, swap boot disk)"
        )
        step += 1
        # Build fix descriptions with extracted identifiers
        resize_gb = (
            config.resize_disk_gb
            if config.resize_disk_gb is not None
            else DEFAULT_DISK_RESIZE_INCREMENT_GB
        )
        if config.expand_only:
            disk_full_desc = (
                "Expand filesystem into unallocated space (no disk resize), "
                "and list largest directories"
            )
        elif current_size_gb is not None:
            new_size_gb = current_size_gb + resize_gb
            disk_full_desc = (
                f"Resize boot disk (+{resize_gb} GB -> {new_size_gb} GB), "
                f"expand filesystem, and list largest directories"
            )
        else:
            disk_full_desc = (
                f"Resize boot disk (+{resize_gb} GB), "
                f"expand filesystem, and list largest directories"
            )


        fix_descriptions = {
            'filesystem': 'Repair filesystem errors (fsck before mount)',
            'disk_full': disk_full_desc,
            'fstab': 'Fix /etc/fstab (comment out invalid entries)',
            'machine_id': 'Regenerate /etc/machine-id',
            'initramfs': 'Rebuild the initramfs for the installed kernel',
            'selinux': ('Repair the SELinux policy or schedule a full '
                        'relabel'),
            'grub': 'Reinstall GRUB and regenerate its configuration',
            'windows_boot_manager': 'Rebuild Windows Boot Configuration Data (BCD) store',
        }
        if fstab_targets:
            from ..utils.report_formatter import _extract_identifier
            identifiers = []
            for err in boot_errors:
                if err.get('category') != 'fstab':
                    continue
                ident = _extract_identifier(err.get('detected_pattern', ''))
                if ident and ident not in identifiers:
                    identifiers.append(ident)
            if identifiers:
                target_str = ', '.join(bold(i) for i in identifiers)
                fix_descriptions['fstab'] = (
                    f'Fix /etc/fstab (comment out {target_str})'
                )
        if 'initramfs' in fixable:
            kernels = initramfs_kernel_versions(boot_errors)
            kernel_str = (bold(kernels[0]) if len(kernels) == 1
                          else 'the newest installed kernel')
            fix_descriptions['initramfs'] = (
                f'Rebuild the initramfs for {kernel_str} '
                f'(boot the previous kernel if the rebuild fails)'
            )
        for cat in fixable:
            desc = fix_descriptions.get(cat, f'Fix {cat}')
            plan_block.append(f"    {step}. {desc}")
            step += 1
        plan_block.append(
            f"    {step}. Restore original boot disk and start VM"
        )
        if oom is not None and oom['target']:
            plan_block.append(
                f"    {step + 1}. Stop VM, change machine type "
                f"{oom['current']} -> {oom['target']}, start VM"
            )
        if local_ssds:
            plan_block.append(
                f"  {warning_prefix()} Data on Local SSDs"
                f" ({', '.join(local_ssds)}) will be permanently lost."
            )
        plan_block.append("")

        for line in plan_block:
            print(line)
        total_printed_lines += len(plan_block)

        # Confirmation
        try:
            response = input("  Proceed? [y/N]: ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            current_result().record_aborted()
            return 1

        if response not in ('y', 'yes'):
            print("\nAborted by user.")
            current_result().record_aborted()
            return 0

        # Clear diagnosis + plan + confirmation (+1 for the prompt line)
        clear_lines(total_printed_lines + 1)

    # Print concise repair header
    print(f"Repairing instance [{args.instance_name}]:")
    if len(boot_errors) == 1:
        err = boot_errors[0]
        print(f"  Issue:  [{err['category'].upper()}] {err['description']}")
    else:
        for i, err in enumerate(boot_errors[:3]):
            label = "  Issues:" if i == 0 else "         "
            print(f"{label} [{err['category'].upper()}] {err['description']}")
        if len(boot_errors) > 3:
            print(f"          ... and {len(boot_errors) - 3} more")

    plan_parts = []
    if snapshot_enabled:
        plan_parts.append("Snapshot")
    plan_parts.append("Rescue")
    for cat in fixable:
        plan_parts.append(FIX_LABELS.get(cat, f'Fix {cat}'))
    plan_parts.append("Restore")
    if oom is not None and oom['target']:
        plan_parts.append("Change machine type")
    print(f"  Plan:   {' -> '.join(plan_parts)}")
    print("")

    # Execute repair (concise header already printed)
    orchestrator._suppress_header = True
    result = orchestrator.execute(diagnosis)
    exit_code = _show_repair_results(result, args.instance_name,
                                     zone=args.zone, project=project)
    if oom is not None:
        if oom['skipped']:
            current_result().record_error(oom['skip_reason'], 'Repair')
            return 1
        exit_code = _run_oom_after_repair(result, args, orchestrator, oom, project)
    if disk_full and config.resize_disk_gb == 0:
        current_result().record_error(DISK_FULL_SKIPPED, 'Repair')
        return 1
    return exit_code
