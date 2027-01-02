"""Checkpoint recovery UI for interrupted operations."""

import re
import sys
import time
from typing import Any, Dict, List, Optional, TextIO, Tuple

from googleapiclient.errors import HttpError

from ..orchestration.checkpoint import (
    CheckpointManager, CheckpointData, boot_disk_info, rescue_mode_disk_info,
)
from ..operations.set_metadata import RESCUE_MODE_KEY
from ..orchestration.ownership import (
    ConfirmDisk, OriginalDiskProof, OwnershipChecker, attach_disk_command,
    auto_delete_command, delete_snapshot_command, describe_disk_command,
    detach_disk_command, zonal_disk_name, zonal_disk_source,
)
from ..orchestration.vm_progress import (
    disk_role, has_rescue_mode, resume_step,
)
from ..utils.colors import error_prefix, warning_prefix, clear_lines
from ..utils.command_result import PREFLIGHT, current_result
from ..utils.safe_text import safe_text
from .output import _Spinner, print_error
from .preflight import _create_tracked_client

# Failed step in the result document when an interrupted run is undone.
ROLLBACK = 'Rollback'


def _warn_ignored_checkpoint(checkpoint_mgr: CheckpointManager, vm_name: str,
                             file: Optional[TextIO] = None) -> None:
    """Tell the user a checkpoint was found in metadata but not used.

    Args:
        checkpoint_mgr: Manager that just loaded the checkpoint.
        vm_name: VM name
        file: Stream to write to (stderr by default)
    """
    reason = getattr(checkpoint_mgr, "invalid_reason", None)
    if not reason:
        return
    file = file or sys.stderr
    print(f"{warning_prefix()} Ignoring the gce-rescue checkpoint on instance"
          f" [{vm_name}]: {safe_text(reason)}.",
          file=file)
    print("  It was changed after gce-rescue wrote it, or was not written by"
          " gce-rescue.", file=file)
    print("  If an earlier run was interrupted, check the instance's disks"
          " before you continue.", file=file)


def _check_saved_progress(compute, project: str, zone: str, vm_name: str,
                          checkpoint: CheckpointData
                          ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """
    Compare the saved progress with the VM, before it is continued.

    Sets the step to continue after in the checkpoint (not in the metadata).

    Args:
        compute: GCP compute client
        project: GCP project ID
        zone: GCP zone
        vm_name: VM name
        checkpoint: Checkpoint data from the interrupted run

    Returns:
        The VM (None if it could not be read), and why the run cannot be
        continued (None if it can).
    """
    try:
        vm = _read_vm(compute, project, zone, vm_name, 'resume-check')
    except Exception:  # pylint: disable=broad-except
        return None, None  # the steps that follow report the API error
    if not isinstance(vm, dict) or checkpoint.rollback_started():
        return vm, None
    checkpoint.current_step, problem = resume_step(checkpoint, vm)
    return vm, problem


def _prompt_incomplete_operation(checkpoint: CheckpointData, operation_type: str,
                                 problem: Optional[str] = None) -> str:
    """
    Prompt user about incomplete operation (interactive mode only).

    Args:
        checkpoint: Checkpoint data from incomplete operation
        operation_type: 'rescue' or 'restore'
        problem: Why the run cannot be continued, if it cannot

    Returns:
        'continue', 'rollback', or 'abort'
    """
    # Get next step name for continue option
    next_step = checkpoint.current_step + 1
    step_names = {
        1: "Stop VM", 2: "Detach Boot Disk", 3: "Create Snapshot",
        4: "Create Rescue Disk", 5: "Attach Rescue Disk", 6: "Set Metadata",
        7: "Start VM", 8: "Attach Original Disk", 9: "Verify Startup"
    }
    if operation_type == 'restore':
        step_names = {
            1: "Stop VM", 2: "Detach Rescue Disk", 3: "Detach Original Disk",
            4: "Attach Original Disk", 5: "Set Metadata", 6: "Start VM",
            7: "Delete Rescue Disk"
        }
    next_step_name = step_names.get(next_step, f"Step {next_step}")
    # Checkpoint fields come from VM metadata: escape before printing.
    last_step_name = safe_text(
        checkpoint.get_last_completed_operation() or "None", max_len=64)
    started = safe_text(checkpoint.started_at[:19].replace('T', ' '))

    # Track lines for clearing after continue
    lines_printed = 0

    print(f"\n{warning_prefix()} An incomplete {operation_type} operation was detected"
          f" for this instance.")
    lines_printed += 2  # includes leading newline
    print("")
    lines_printed += 1
    print(f"  Started:    {started} ({checkpoint.get_age_display()})")
    lines_printed += 1
    print(f"  Progress:   {safe_text(checkpoint.current_step)} of"
          f" {safe_text(checkpoint.total_steps)} steps completed")
    lines_printed += 1
    print(f"  Last step:  {last_step_name}")
    lines_printed += 1
    print("")
    lines_printed += 1
    print("What would you like to do?")
    lines_printed += 1
    rolling_back = checkpoint.rollback_started() or bool(problem)
    if problem:
        print(f"  {problem}")
    elif rolling_back:
        print("  Rollback was started; forward progress may have been undone.")
    else:
        print(f"  [1] Continue  Resume from \"{next_step_name}\"")
    lines_printed += 1
    print("  [2] Rollback  Undo completed steps and restore original state")
    lines_printed += 1
    print("  [3] Abort     Do nothing and exit")
    lines_printed += 1
    print("")
    lines_printed += 1

    while True:
        try:
            response = input("Enter your choice (2/3): " if rolling_back else
                             "Enter your choice (1/2/3): ").strip()
            lines_printed += 1  # input line
            if response == '1' and not rolling_back:
                # Clear the warning message when continuing
                clear_lines(lines_printed)
                return 'continue'
            elif response == '2':
                return 'rollback'
            elif response == '3':
                return 'abort'
            else:
                print("Please enter 2 or 3." if rolling_back else
                      "Please enter 1, 2, or 3.")
                lines_printed += 1
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            return 'abort'


def _print_quiet_checkpoint_block(checkpoint: CheckpointData, command: str,
                                  vm_name: str, zone: str, project: str,
                                  file: Optional[TextIO] = None) -> None:
    """
    Explain an incomplete operation found in --quiet mode.

    Unattended runs must never resume or roll back on their own, because
    either choice changes disks and metadata the user has not reviewed.
    Instead this prints what was found and the commands that let the user
    choose interactively.

    Args:
        checkpoint: Checkpoint data from the incomplete operation
        command: The command that found it ('repair', 'rescue', ...)
        vm_name: VM name
        zone: GCP zone
        project: GCP project ID
        file: Stream to write to (stderr by default)
    """
    file = file or sys.stderr
    last_step = safe_text(
        checkpoint.get_last_completed_operation() or "None", max_len=64)
    started = safe_text(checkpoint.started_at[:19].replace('T', ' '))
    flags = f"--zone={zone} --project={project}"

    message = (f"An incomplete {checkpoint.operation} operation was "
               f"detected for instance [{vm_name}].")
    print(f"{error_prefix()} {message}", file=file)
    current_result().record_error(message, PREFLIGHT)
    print("", file=file)
    print(f"  Started:    {started} ({checkpoint.get_age_display()})", file=file)
    print(f"  Progress:   {safe_text(checkpoint.current_step)} of"
          f" {safe_text(checkpoint.total_steps)} steps completed", file=file)
    print(f"  Last step:  {last_step}", file=file)
    print("", file=file)
    print(f"{command} --quiet does not resume or roll back an interrupted "
          f"operation automatically. Nothing was changed.", file=file)
    print("", file=file)
    print("To roll back the completed steps and retry, run without --quiet "
          "and choose Rollback:", file=file)
    print(f"  $ gce-rescue {command} {vm_name} {flags}", file=file)
    print("", file=file)
    # Resuming is offered by the command that owns the checkpoint (rescue
    # for repair's own rescue phase).
    if not checkpoint.rollback_started():
        print(f"To resume the interrupted {checkpoint.operation} instead, run "
              f"without --quiet and choose Continue:", file=file)
        print(f"  $ gce-rescue {checkpoint.operation} {vm_name} {flags}", file=file)


def _print_partial_rescue(checkpoint: CheckpointData, vm_name: str, zone: str,
                          project: str) -> None:
    """Explain that restore cannot undo a rescue that was interrupted."""
    print_error(f"The rescue of instance [{vm_name}] was interrupted"
                f" after {safe_text(checkpoint.current_step)} of"
                f" {safe_text(checkpoint.total_steps)} steps, so there is"
                f" nothing to restore yet. Nothing was changed.")
    print("", file=sys.stderr)
    print("Run rescue and choose Rollback to finish undoing it:" if
          checkpoint.rollback_started() else
          "Run rescue and choose Continue to finish it, or Rollback to undo it:",
          file=sys.stderr)
    print(f"  $ gce-rescue rescue {vm_name} --zone={zone} --project={project}",
          file=sys.stderr)


def _print_interrupted_restore(checkpoint: CheckpointData, vm_name: str,
                               zone: str, project: str) -> None:
    """Explain that repair cannot run until the restore is finished."""
    print_error(f"The restore of instance [{vm_name}] was interrupted"
                f" after {safe_text(checkpoint.current_step)} of"
                f" {safe_text(checkpoint.total_steps)} steps. It has to be"
                f" finished before repair can run. Nothing was changed.")
    print("", file=sys.stderr)
    print("Run restore and choose Rollback to finish undoing it:" if
          checkpoint.rollback_started() else
          "Run restore and choose Continue to finish it:", file=sys.stderr)
    print(f"  $ gce-rescue restore {vm_name} --zone={zone} --project={project}",
          file=sys.stderr)


def _confirm_disk(question: str, details: List[str], name: str) -> bool:
    """Ask the operator about a disk gce-rescue could not confirm.

    The operator has to type the disk name: a quick "y" is too easy to
    give to a prompt that a forged checkpoint can bring up.
    """
    print(f"\n{warning_prefix()} {question}", file=sys.stderr)
    for line in details:
        print(f"  {line}", file=sys.stderr)
    try:
        answer = input("Type the disk name to use it, or press Enter to skip: ").strip()
    except EOFError:
        answer = ''
    return answer == name


# Rollback steps whose undo detaches a disk from the VM or deletes the
# rescue disk. They are dropped when the boot disk cannot be put back, so
# the VM is never left without a boot disk.
_UNDO_REMOVES_DISK = ("Attach Rescue Disk", "Attach Original Disk",
                      "Create Rescue Disk")

# A Compute Engine resource name, for a disk named in rollback data that
# is printed in a command.
_GCE_NAME = re.compile(r'^[a-z]([-a-z0-9]{0,61}[a-z0-9])?\Z')


def _vet_checkpoint_rollback(compute, project: str, zone: str, vm_name: str,
                             checkpoint: CheckpointData, state_tracker,
                             logger=None,
                             confirm: Optional[ConfirmDisk] = None,
                             notes: Optional[List[str]] = None) -> List[str]:
    """
    Drop rollback steps that would touch a resource not shown to be this VM's.

    Rollback replays steps recorded in the checkpoint, which is VM metadata
    that people other than the operator can write. Every step that deletes,
    attaches or detaches a disk is checked against what Compute Engine
    reports (see orchestration.ownership), and the attach settings are
    rebuilt from trusted values:

    - A rescue disk is deleted only if gce-rescue made it for this VM and
      it is attached now or was never attached.
    - Safety snapshots are never deleted by a rollback.
    - A disk is detached only if it is this VM's rescue disk, or shown to
      be its original boot disk.
    - A disk is re-attached only if it is this VM's rescue disk, or shown
      to be its original boot disk. When that cannot be shown (a rescue
      with --no-snapshot, or one made by an older version), `confirm`
      asks the operator.
    - Re-attached disks are zonal disks of this project and zone, in
      read-write mode; auto-delete is turned on only when the ownership
      marker recorded it.
    - If the boot disk cannot be put back, nothing is detached or deleted,
      so the VM keeps the boot disk it has now.

    Steps that fail these checks are removed from `state_tracker`, and the
    command to do the step by hand is returned so the user can run it
    after checking.

    Args:
        compute: GCP compute client
        project: GCP project ID
        zone: GCP zone
        vm_name: VM name
        checkpoint: Checkpoint data
        state_tracker: StateTracker built from the checkpoint (changed in place)
        logger: Optional logger
        confirm: Asks the operator about a disk that could not be
            confirmed. None skips such steps.
        notes: If given, other messages for the user are appended (kept
            snapshots and disks, auto-delete to turn back on).

    Returns:
        Commands for the steps that were skipped, in rollback order.
    """
    checker = OwnershipChecker(compute, project, zone, vm_name, logger)
    notes = notes if notes is not None else []
    context = checkpoint.context or {}
    rescue_disk = context.get('rescue_disk_name')
    snapshot = context.get('snapshot_name')
    for op in state_tracker.operations:
        if op.operation_name == "Create Snapshot" and op.rollback_data:
            snapshot = snapshot or op.rollback_data.get('snapshot_name')

    def _original(disk: str, action: str):
        """Proof (or operator confirmation) that `disk` is the original."""
        proof = checker.original_disk_proof(disk, rescue_disk=rescue_disk)
        if proof:
            return proof
        if checker.confirm_original_disk(disk, confirm, action,
                                         rescue_disk=rescue_disk,
                                         snapshot=snapshot):
            return OriginalDiskProof()
        return None

    skipped = []
    kept = []
    boot_not_restored = False
    for op in reversed(state_tracker.operations):
        data = dict(op.rollback_data or {})
        name = op.operation_name
        command = None
        if name == "Create Rescue Disk":
            disk = data.get('disk_name')
            if disk and not checker.is_disposable_rescue_disk(disk):
                notes.append(
                    f"Disk [{disk}] named in the checkpoint was not deleted:"
                    f" gce-rescue could not confirm it is a rescue disk made"
                    f" for instance [{vm_name}] in this run. If it is a"
                    f" leftover rescue disk, check it and delete it yourself:")
                notes.append("  $ " + describe_disk_command(disk, zone, project))
                continue
        elif name == "Create Snapshot":
            snap = data.get('snapshot_name')
            if data.get('created_by_operation') and snap:
                if checker.is_own_snapshot(snap):
                    notes.append(
                        f"Safety snapshot [{snap}] was kept. Delete it when"
                        f" you no longer need it:")
                    notes.append(f"  $ {delete_snapshot_command(snap, project)}")
                else:
                    notes.append(
                        f"Snapshot [{snap}] named in the checkpoint was not"
                        f" taken by gce-rescue for instance [{vm_name}]; it"
                        f" was left as it is.")
            continue
        elif name in ("Attach Rescue Disk", "Attach Original Disk"):
            device = data.get('device_name')
            disk = checker.device_disk(device)
            if not disk:
                # Nothing attached under that name: nothing to undo.
                continue
            if name == "Attach Rescue Disk":
                ok = checker.is_rescue_disk(disk)
            else:
                ok = _original(disk, f"Detach it from [{vm_name}]") is not None
            if not ok:
                command = detach_disk_command(vm_name, zone, project, device)
        elif name in ("Detach Boot Disk", "Detach Original Disk",
                      "Detach Rescue Disk"):
            info = data.get('disk_info')
            boot = name != "Detach Original Disk"
            if not isinstance(info, dict):
                # Nothing says how the disk was attached, so it cannot be
                # put back (and DetachDiskOperation.rollback needs it).
                recorded = data.get('disk_name')
                skipped.append(attach_disk_command(
                    vm_name, zone, project,
                    recorded if isinstance(recorded, str)
                    and _GCE_NAME.match(recorded) else '<disk>', boot=boot))
                boot_not_restored = boot_not_restored or boot
                continue
            disk = zonal_disk_name(info.get('source'), project, zone)
            auto_delete = False
            ok = False
            if disk and disk in checker.attached_disks() and not any(
                    k.operation_name in ("Attach Rescue Disk",
                                         "Attach Original Disk")
                    and checker.device_disk(
                        (k.rollback_data or {}).get('device_name')) == disk
                    for k in kept):
                if boot == (disk == checker.boot_disk()):
                    continue  # an earlier rollback already put it back
                # Still attached and nothing in this rollback detaches it
                # first: re-attaching would fail.
                notes.append(
                    f"Disk [{disk}] is still attached to instance [{vm_name}],"
                    f" so it was not re-attached"
                    f"{' as the boot disk' if boot else ''}.")
                boot_not_restored = boot_not_restored or boot
                continue
            if not disk:
                ok = False
            elif name == "Detach Rescue Disk":
                ok = checker.is_rescue_disk(disk)
            else:
                proof = _original(disk, f"Attach it to [{vm_name}]"
                                  f"{' as the boot disk' if boot else ''}")
                ok = proof is not None
                if proof and proof.auto_delete:
                    auto_delete = True
                elif ok and boot and info.get('autoDelete') is True:
                    notes.append(
                        f"Auto-delete was not turned back on for disk"
                        f" [{disk}]. If it was on before the rescue, run:")
                    notes.append("  $ " + auto_delete_command(
                        vm_name, zone, project, disk))
            if ok:
                clean = {
                    'source': zonal_disk_source(project, zone, disk),
                    'boot': boot,
                    'autoDelete': auto_delete,
                    'deviceName': info.get('deviceName') or disk,
                    'mode': 'READ_WRITE',
                }
                if info.get('interface') in ('SCSI', 'NVME'):
                    clean['interface'] = info['interface']
                data['disk_info'] = clean
                op.rollback_data = data
            else:
                command = attach_disk_command(
                    vm_name, zone, project, disk or '<disk>', boot=boot)
                boot_not_restored = boot_not_restored or boot
        if command:
            skipped.append(command)
        else:
            kept.append(op)

    # Undoing an attach that detaches the current boot disk is only safe
    # when a checked step puts a boot disk back. A forged checkpoint can
    # list such an attach with no detach step at all.
    current_boot = checker.boot_disk()
    detaches_boot = bool(current_boot) and any(
        k.operation_name in ("Attach Rescue Disk", "Attach Original Disk")
        and checker.device_disk((k.rollback_data or {}).get('device_name'))
        == current_boot for k in kept)
    restores_boot = any(
        k.operation_name in ("Detach Boot Disk", "Detach Rescue Disk")
        for k in kept)
    if detaches_boot and not restores_boot:
        boot_not_restored = True

    if boot_not_restored:
        # Detaching the current boot disk, or deleting the rescue disk,
        # would leave the VM with no disk to boot from.
        dropped = [op for op in kept if op.operation_name in _UNDO_REMOVES_DISK]
        if dropped:
            kept = [op for op in kept if op not in dropped]
            notes.append(
                f"The boot disk was not put back, so no disk was detached"
                f" from or deleted for instance [{vm_name}]. After you attach"
                f" the right boot disk, detach and delete the rescue disk"
                f" yourself.")
    state_tracker.operations = list(reversed(kept))
    return skipped


def _print_skipped_rollback(skipped: List[str], vm_name: str,
                            notes: Optional[List[str]] = None) -> None:
    """List the rollback steps that were skipped, with their commands."""
    if skipped:
        print(f"{warning_prefix()} Skipped {len(skipped)} rollback step"
              f"{'s' if len(skipped) != 1 else ''}: gce-rescue could not"
              f" confirm the disk belongs to instance [{vm_name}].",
              file=sys.stderr)
        print("  Check it, and if it does, run:", file=sys.stderr)
        for command in skipped:
            print(f"  $ {command}", file=sys.stderr)
    for line in notes or []:
        print(line, file=sys.stderr)


# VM states that change by themselves, e.g. right after an interrupted stop.
_CHANGING_STATES = ('STOPPING', 'PROVISIONING', 'STAGING')


def _record_rollback(success: bool) -> None:
    """Record how the rollback of an interrupted run ended."""
    if success:
        current_result().record_not_done('ROLLED_BACK')
    else:
        current_result().record_error(
            "Some steps could not be rolled back.", ROLLBACK)


def _read_vm(compute, project: str, zone: str, vm_name: str,
             tracking_label: str, timeout: int = 300) -> Dict[str, Any]:
    """Read the VM, waiting while it is still stopping or starting."""
    tracked = _create_tracked_client(compute, tracking_label)
    deadline = time.time() + timeout
    while True:
        vm = tracked.instances().get(
            project=project, zone=zone, instance=vm_name
        ).execute()
        if vm.get('status') not in _CHANGING_STATES or time.time() > deadline:
            return vm
        time.sleep(5)


def _disk_attachments(vm: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """The attached disks by disk name."""
    return {d['source'].split('/')[-1]: d
            for d in vm.get('disks', []) if d.get('source')}


def _drop_undone_steps(compute, project: str, zone: str, vm_name: str,
                       checkpoint: CheckpointData, state_tracker,
                       logger=None) -> None:
    """
    Drop the steps of a rescue that do not have to be undone any more.

    When the VM boots from its original disk again, an earlier rollback or the
    user has put it back, and it can be in use: it is not stopped, and its
    metadata, which can have changed since, is not replaced.
    """
    context = checkpoint.context or {}
    try:
        vm = _read_vm(compute, project, zone, vm_name, 'rescue-reconcile')
    except Exception as e:  # pylint: disable=broad-except
        if logger:
            logger.debug(f"[Reconcile] Could not fetch VM state: {e}")
        return
    if (not isinstance(vm, dict)
            or disk_role(vm, context.get('original_disk_name')) != 'boot'):
        return
    done = {"Start VM"}
    if vm.get('status') == 'RUNNING':
        done.add("Stop VM")
    if (not disk_role(vm, context.get('rescue_disk_name'))
            and not has_rescue_mode(vm)):
        done.add("Set Metadata")
    state_tracker.operations = [
        op for op in state_tracker.operations if op.operation_name not in done]


def _add_reconciled(state_tracker, name: str, step: int,
                    rollback_data: Dict[str, Any]) -> None:
    """Add a step that ran but was not saved, in its place in the order."""
    state_tracker.add_operation(
        operation_name=name, success=True,
        message="Detected via reconciliation (completed but not checkpointed)",
        rollback_data=rollback_data, step_number=step)
    state_tracker.operations.sort(key=lambda op: op.step_number)


def _is_back(compute, project: str, zone: str, vm_name: str,
             boot_disk: Optional[str], status: Optional[str],
             logger=None) -> bool:
    """Whether a finished rollback left the VM as it should be.

    Args:
        boot_disk: The disk the VM should boot from, if known.
        status: The status the VM should have, if known.
    """
    try:
        vm = _read_vm(compute, project, zone, vm_name, 'rollback-check')
    except Exception as e:  # pylint: disable=broad-except
        # Every step reported success; only this extra look failed.
        if logger:
            logger.debug(f"[Reconcile] Could not check the VM: {e}")
        return True
    if not isinstance(vm, dict) or 'disks' not in vm:
        return True
    boot = [name for name, d in _disk_attachments(vm).items() if d.get('boot')]
    return ((not boot_disk or boot == [boot_disk])
            and (status != 'RUNNING' or vm.get('status') == 'RUNNING'))


def _reconcile_restore_state(compute, project: str, zone: str, vm_name: str,
                             checkpoint: CheckpointData, state_tracker,
                             logger=None) -> Optional[str]:
    """
    Add the restore step that ran but was not saved, from the VM's state.

    Args:
        compute: GCP compute client
        project: GCP project ID
        zone: GCP zone
        vm_name: VM name
        checkpoint: Checkpoint data from metadata
        state_tracker: StateTracker to add missing operations to
        logger: Optional logger

    Returns:
        Why the restore cannot be rolled back: 'complete' when its last
        step, deleting the rescue disk, already ran, or 'metadata' when the
        rescue metadata is gone and was not saved. None if it can be.
    """
    context = checkpoint.context or {}
    original = context.get('original_disk_name')
    rescue = context.get('rescue_disk_name')
    if not original or not rescue:
        return None
    try:
        vm = _read_vm(compute, project, zone, vm_name, 'restore-reconcile')
    except Exception as e:  # pylint: disable=broad-except
        if logger:
            logger.debug(f"[Reconcile] Could not fetch VM state: {e}")
        return None

    saved = {op.name for op in checkpoint.completed_operations}
    disks = _disk_attachments(vm)
    status = vm.get('status')
    restored = bool(disks.get(original, {}).get('boot'))

    if (restored and status == 'RUNNING' and rescue not in disks
            and not has_rescue_mode(vm)):
        try:
            compute.disks().get(project=project, zone=zone, disk=rescue).execute()
        except HttpError as e:
            if e.resp.status == 404:
                return 'complete'
        except Exception as e:  # pylint: disable=broad-except
            if logger:
                logger.debug(f"[Reconcile] Could not read disk {rescue}: {e}")

    items = vm.get('metadata', {}).get('items', [])
    if ("Attach Original Disk" in saved and "Set Metadata" not in saved
            and not any(item.get('key') == RESCUE_MODE_KEY for item in items)):
        return 'metadata'

    if "Stop VM" not in saved and (status == 'TERMINATED' or restored):
        _add_reconciled(state_tracker, "Stop VM", 1, {
            'vm_name': vm_name,
            'original_status': context.get('original_status') or 'RUNNING'})
    if "Detach Rescue Disk" not in saved and rescue not in disks:
        _add_reconciled(state_tracker, "Detach Rescue Disk", 2, {
            'vm_name': vm_name,
            'disk_info': rescue_mode_disk_info(
                rescue, context.get('rescue_device_name'), True, project, zone)})
    if ("Detach Original Disk" not in saved
            and (original not in disks or restored)):
        _add_reconciled(state_tracker, "Detach Original Disk", 3, {
            'vm_name': vm_name,
            'disk_info': rescue_mode_disk_info(
                original, context.get('original_device_name'), False, project,
                zone)})
    if "Attach Original Disk" not in saved and restored:
        _add_reconciled(state_tracker, "Attach Original Disk", 4, {
            'vm_name': vm_name,
            'device_name': disks[original].get('deviceName')})
    if "Start VM" not in saved and restored and status == 'RUNNING':
        _add_reconciled(state_tracker, "Start VM", 6, {
            'vm_name': vm_name, 'original_status': 'TERMINATED'})
    return None


def _boots_from_original(compute, project: str, zone: str, vm_name: str,
                         checkpoint: CheckpointData) -> bool:
    """Whether the original disk is the boot disk of the VM."""
    try:
        vm = _read_vm(compute, project, zone, vm_name, 'restore-reconcile')
    except Exception:  # pylint: disable=broad-except
        return False
    return isinstance(vm, dict) and disk_role(
        vm, (checkpoint.context or {}).get('original_disk_name')) == 'boot'


def _handle_restore_checkpoint_rollback(compute, project: str, zone: str, vm_name: str,
                                        checkpoint: CheckpointData, logger=None) -> bool:
    """
    Rollback restore operation to return to rescue mode.

    Args:
        compute: GCP compute client
        project: GCP project ID
        zone: GCP zone
        vm_name: VM name
        checkpoint: Checkpoint data
        logger: Optional logger

    Returns:
        True if rollback succeeded
    """
    from ..orchestration.rollback import RollbackHandler
    from ..orchestration.state import StateTracker
    from ..operations import (
        StopVMOperation, DetachDiskOperation, AttachDiskOperation,
        SetMetadataOperation, StartVMOperation
    )

    # Create operations map for restore operations
    operations_map = {
        "Stop VM": StopVMOperation(compute, project, zone, logger),
        "Detach Rescue Disk": DetachDiskOperation(compute, project, zone, logger),
        "Detach Original Disk": DetachDiskOperation(compute, project, zone, logger),
        "Attach Original Disk": AttachDiskOperation(compute, project, zone, logger),
        "Set Metadata": SetMetadataOperation(compute, project, zone, logger),
        "Start VM": StartVMOperation(compute, project, zone, logger),
    }

    # Build state tracker from checkpoint
    state_tracker = StateTracker()
    for op in checkpoint.completed_operations:
        state_tracker.add_operation(
            operation_name=op.name,
            success=True,
            message="Completed in previous session",
            rollback_data=op.rollback_data,
            step_number=op.step
        )

    # Also undo a step that ran but was not saved (Ctrl+C during the request).
    blocked = _reconcile_restore_state(compute, project, zone, vm_name,
                                       checkpoint, state_tracker, logger)
    if blocked == 'metadata':
        print_error(f"Cannot roll back: the original metadata of"
                    f" instance [{vm_name}] is already back and the rescue"
                    f" metadata is gone. Nothing was changed.", ROLLBACK)
        print("Run the same command again and choose Continue to finish the"
              " restore.", file=sys.stderr)
        return False
    if blocked == 'complete':
        CheckpointManager(compute, project, zone, vm_name,
                          logger).clear_checkpoint()
        print(f"\nThe restore of instance [{vm_name}] was already complete: it"
              f" runs from its original disk and the rescue disk is deleted."
              f" Nothing was rolled back.")
        current_result().status = 'RUNNING'
        return True

    notes: List[str] = []
    skipped = _vet_checkpoint_rollback(compute, project, zone, vm_name,
                                       checkpoint, state_tracker, logger,
                                       confirm=_confirm_disk, notes=notes)

    # Without the rescue disk as boot disk there is no way back to rescue mode:
    # do not stop a VM that already boots from its original disk.
    if skipped and _boots_from_original(compute, project, zone, vm_name, checkpoint):
        print_error(f"Nothing was rolled back: instance [{vm_name}] already"
                    f" boots from its original disk, and a disk that rescue"
                    f" mode needs was not confirmed.", ROLLBACK)
        print("The progress is still saved. To finish the restore, run the"
              " same command again and choose Continue.", file=sys.stderr)
        return False

    # Check if there's anything to rollback
    rollback_ops = state_tracker.get_rollback_operations()
    if not rollback_ops:
        checkpoint_mgr = CheckpointManager(compute, project, zone, vm_name, logger)
        if skipped:
            _print_skipped_rollback(skipped, vm_name, notes)
            print("The progress is still saved. Run the same command again to"
                  " retry the rollback.", file=sys.stderr)
        else:
            checkpoint_mgr.clear_checkpoint()
            if notes:
                _print_skipped_rollback(skipped, vm_name, notes)
                print(f"Checkpoint cleared for instance [{vm_name}].")
            else:
                print(f"\nNo changes were made."
                      f" Checkpoint cleared for instance [{vm_name}].")
        _record_rollback(not skipped)
        return not skipped

    # Perform rollback with progress indicator
    if not CheckpointManager(compute, project, zone, vm_name, logger).mark_rollback_started(checkpoint):
        print(f"{error_prefix()} Cannot save rollback intent; nothing was undone.", file=sys.stderr)
        return False
    print(f"\nRolling back to rescue mode for instance [{vm_name}]:")
    spinner = _Spinner("  Undoing changes")
    spinner.start()
    handler = RollbackHandler(logger)
    try:
        success = handler.rollback(state_tracker, operations_map)
    except KeyboardInterrupt:
        spinner.stop()
        print("Rollback interrupted. The progress is still saved. Run the same"
              " command again to finish it.", file=sys.stderr)
        raise
    if success and not skipped:
        success = _is_back(compute, project, zone, vm_name,
                           (checkpoint.context or {}).get('rescue_disk_name'),
                           (checkpoint.context or {}).get('original_status'), logger)
    spinner.stop()

    # Keep the saved progress if any step was skipped: the next run needs it.
    if success and not skipped:
        checkpoint_mgr = CheckpointManager(compute, project, zone, vm_name, logger)
        checkpoint_mgr.clear_checkpoint()

    _print_skipped_rollback(skipped, vm_name, notes)
    if success and skipped:
        print(f"Rollback of instance [{vm_name}] finished except for"
              f" the skipped steps above.")
        print("The progress is still saved. Run the same command again to"
              " retry the rollback.", file=sys.stderr)
        success = False
    elif success:
        print(f"Instance [{vm_name}] is back in rescue mode.")
    else:
        print_error("Rollback completed with errors."
                    " Manual intervention may be required.", ROLLBACK)
        print("The progress is still saved. Run the same command again to"
              " retry the rollback.", file=sys.stderr)

    _record_rollback(success)
    return success


def _reconcile_rescue_state(compute, project: str, zone: str, vm_name: str,
                            checkpoint: CheckpointData, state_tracker,
                            logger=None) -> None:
    """
    Reconcile checkpoint state with actual VM disk state.

    Inspects the real VM via GCP API and adds any operations that completed
    server-side but weren't checkpointed (e.g., Ctrl+C during API call).

    Args:
        compute: GCP compute client
        project: GCP project ID
        zone: GCP zone
        vm_name: VM name
        checkpoint: Checkpoint data from metadata
        state_tracker: StateTracker to add missing operations to
        logger: Optional logger
    """
    def _log(msg):
        if logger:
            logger.debug(f"[Reconcile] {msg}")

    context = checkpoint.context or {}
    original_disk_name = context.get('original_disk_name')
    rescue_disk_name = context.get('rescue_disk_name')

    if not original_disk_name:
        _log("No original_disk_name in checkpoint context, skipping reconciliation")
        return

    # Get actual VM state
    try:
        vm = _read_vm(compute, project, zone, vm_name, 'rescue-reconcile')
    except Exception as e:
        _log(f"Could not fetch VM state: {e}")
        return

    attached = _disk_attachments(vm)
    attached_disk_names = list(attached)
    status = vm.get('status')

    checkpointed_op_names = {op.name for op in checkpoint.completed_operations}

    # Check 0: VM stopped but not in checkpoint
    if status == 'TERMINATED' and "Stop VM" not in checkpointed_op_names:
        _log("VM is stopped but not in checkpoint - adding to rollback")
        _add_reconciled(state_tracker, "Stop VM", 1, {
            'vm_name': vm_name,
            'original_status': context.get('original_status') or 'RUNNING'})

    # Check 1: Original boot disk detached but not in checkpoint
    if original_disk_name not in attached_disk_names:
        if "Detach Boot Disk" not in checkpointed_op_names:
            _log(f"Original boot disk '{original_disk_name}' is detached but not in"
                 f" checkpoint - adding to rollback")
            state_tracker.add_operation(
                operation_name="Detach Boot Disk",
                success=True,
                message="Detected via reconciliation (completed but not checkpointed)",
                rollback_data={
                    'vm_name': vm_name,
                    'disk_info': boot_disk_info(context, project, zone)
                },
                step_number=2
            )

    # Check 2: Rescue disk exists and is attached but not in checkpoint
    if rescue_disk_name and rescue_disk_name in attached_disk_names:
        if "Attach Rescue Disk" not in checkpointed_op_names:
            _log(f"Rescue disk '{rescue_disk_name}' is attached but not in"
                 f" checkpoint - adding to rollback")
            # Need to add Create Rescue Disk first (so rollback deletes it)
            if "Create Rescue Disk" not in checkpointed_op_names:
                state_tracker.add_operation(
                    operation_name="Create Rescue Disk",
                    success=True,
                    message="Detected via reconciliation",
                    rollback_data={'disk_name': rescue_disk_name},
                    step_number=4
                )
            state_tracker.add_operation(
                operation_name="Attach Rescue Disk",
                success=True,
                message="Detected via reconciliation",
                rollback_data={
                    'vm_name': vm_name,
                    'device_name': rescue_disk_name
                },
                step_number=5
            )

    # Check 3: Rescue disk exists (not attached) but creation not in checkpoint
    if rescue_disk_name and "Create Rescue Disk" not in checkpointed_op_names:
        if rescue_disk_name not in attached_disk_names:
            try:
                tracked_disk = _create_tracked_client(compute, 'rescue-reconcile')
                tracked_disk.disks().get(
                    project=project, zone=zone, disk=rescue_disk_name
                ).execute()
                _log(f"Rescue disk '{rescue_disk_name}' exists but not in"
                     f" checkpoint - adding to rollback")
                state_tracker.add_operation(
                    operation_name="Create Rescue Disk",
                    success=True,
                    message="Detected via reconciliation",
                    rollback_data={'disk_name': rescue_disk_name},
                    step_number=4
                )
            except Exception:
                pass  # Disk doesn't exist, nothing to reconcile

    # Check 4: Rescue metadata set but not in checkpoint
    metadata_obj = vm.get('metadata', {})
    metadata_items = metadata_obj.get('items', [])
    has_rescue_metadata = any(item.get('key') == 'rescue-mode' for item in metadata_items)
    if has_rescue_metadata and "Set Metadata" not in checkpointed_op_names:
        _log("Rescue metadata found but not in checkpoint - adding to rollback")
        # Reconstruct pre-rescue metadata by removing rescue keys and restoring backups
        from ..operations.set_metadata import restore_pre_rescue_items
        restored_items = restore_pre_rescue_items(metadata_items)
        original_metadata = {
            'fingerprint': metadata_obj.get('fingerprint', ''),
            'items': restored_items
        }
        state_tracker.add_operation(
            operation_name="Set Metadata",
            success=True,
            message="Detected via reconciliation",
            rollback_data={
                'vm_name': vm_name,
                'original_metadata': original_metadata
            },
            step_number=6
        )

    # Check 5: VM started from the rescue disk but not in checkpoint
    on_rescue_disk = bool(attached.get(rescue_disk_name, {}).get('boot'))
    if (on_rescue_disk and status == 'RUNNING'
            and "Start VM" not in checkpointed_op_names):
        _log("VM runs from the rescue disk but not in checkpoint - adding to rollback")
        _add_reconciled(state_tracker, "Start VM", 7, {
            'vm_name': vm_name, 'original_status': 'TERMINATED'})

    # Check 6: Original disk attached as secondary but not in checkpoint
    if (on_rescue_disk and original_disk_name in attached
            and "Attach Original Disk" not in checkpointed_op_names):
        _log("Original disk is attached but not in checkpoint - adding to rollback")
        _add_reconciled(state_tracker, "Attach Original Disk", 8, {
            'vm_name': vm_name,
            'device_name': attached[original_disk_name].get('deviceName')})

    state_tracker.operations.sort(key=lambda op: op.step_number)


def _handle_checkpoint_rollback(compute, project: str, zone: str, vm_name: str,
                                checkpoint: CheckpointData, logger=None) -> bool:
    """
    Rollback from checkpoint.

    Args:
        compute: GCP compute client
        project: GCP project ID
        zone: GCP zone
        vm_name: VM name
        checkpoint: Checkpoint data
        logger: Optional logger

    Returns:
        True if rollback succeeded
    """
    from ..orchestration.rollback import RollbackHandler
    from ..orchestration.state import StateTracker, OperationState
    from ..operations import (
        StopVMOperation, DetachDiskOperation, AttachDiskOperation,
        SetMetadataOperation, StartVMOperation, DeleteDiskOperation,
        CreateSnapshotOperation, CreateDiskOperation
    )

    # Create operations map
    operations_map = {
        "Stop VM": StopVMOperation(compute, project, zone, logger),
        "Detach Boot Disk": DetachDiskOperation(compute, project, zone, logger),
        "Create Snapshot": CreateSnapshotOperation(compute, project, zone, logger),
        "Create Rescue Disk": CreateDiskOperation(compute, project, zone, logger),
        "Attach Rescue Disk": AttachDiskOperation(compute, project, zone, logger),
        "Set Metadata": SetMetadataOperation(compute, project, zone, logger),
        "Start VM": StartVMOperation(compute, project, zone, logger),
        "Attach Original Disk": AttachDiskOperation(compute, project, zone, logger),
    }

    # Build state tracker from checkpoint
    state_tracker = StateTracker()
    for op in checkpoint.completed_operations:
        state_tracker.add_operation(
            operation_name=op.name,
            success=True,
            message="Completed in previous session",
            rollback_data=op.rollback_data,
            step_number=op.step
        )

    # Reconcile with actual VM state to catch operations that completed
    # server-side but weren't checkpointed (e.g., Ctrl+C during API call)
    if checkpoint.operation == 'rescue':
        _reconcile_rescue_state(
            compute, project, zone, vm_name, checkpoint, state_tracker, logger
        )
        _drop_undone_steps(
            compute, project, zone, vm_name, checkpoint, state_tracker, logger
        )

    notes: List[str] = []
    skipped = _vet_checkpoint_rollback(compute, project, zone, vm_name,
                                       checkpoint, state_tracker, logger,
                                       confirm=_confirm_disk, notes=notes)

    # Check if there's anything to rollback
    rollback_ops = state_tracker.get_rollback_operations()
    if not rollback_ops:
        # Nothing was changed. Clear only a fully handled checkpoint.
        checkpoint_mgr = CheckpointManager(compute, project, zone, vm_name, logger)
        if skipped:
            _print_skipped_rollback(skipped, vm_name, notes)
            print("The progress is still saved. Run the same command again to"
                  " retry the rollback.", file=sys.stderr)
        else:
            checkpoint_mgr.clear_checkpoint()
            if notes:
                _print_skipped_rollback(skipped, vm_name, notes)
                print(f"Checkpoint cleared for instance [{vm_name}].")
            else:
                print(f"\nNo changes were made."
                      f" Checkpoint cleared for instance [{vm_name}].")
        _record_rollback(not skipped)
        return not skipped

    # Perform rollback with progress indicator
    if not CheckpointManager(compute, project, zone, vm_name, logger).mark_rollback_started(checkpoint):
        print(f"{error_prefix()} Cannot save rollback intent; nothing was undone.", file=sys.stderr)
        return False
    print(f"\nRolling back instance [{vm_name}]:")
    spinner = _Spinner("  Undoing changes")
    spinner.start()
    handler = RollbackHandler(logger)
    try:
        success = handler.rollback(state_tracker, operations_map)
    except KeyboardInterrupt:
        spinner.stop()
        print("Rollback interrupted. The progress is still saved. Run the same"
              " command again to finish it.", file=sys.stderr)
        raise
    if success and not skipped:
        success = _is_back(compute, project, zone, vm_name,
                           (checkpoint.context or {}).get('original_disk_name'),
                           (checkpoint.context or {}).get('original_status'), logger)
    spinner.stop()

    # Keep the saved progress if any step was skipped: the next run needs it.
    if success and not skipped:
        checkpoint_mgr = CheckpointManager(compute, project, zone, vm_name, logger)
        checkpoint_mgr.clear_checkpoint()

    _print_skipped_rollback(skipped, vm_name, notes)
    if success and skipped:
        print(f"Rollback of instance [{vm_name}] finished except for"
              f" the skipped steps above.")
        print("The progress is still saved. Run the same command again to"
              " retry the rollback.", file=sys.stderr)
        success = False
    elif success:
        print(f"Instance [{vm_name}] has been restored to its original state.")
    else:
        print_error("Rollback completed with errors."
                    " Manual intervention may be required.", ROLLBACK)
        print("The progress is still saved. Run the same command again to"
              " retry the rollback.", file=sys.stderr)

    _record_rollback(success)
    return success


def _roll_back_failed_resume(compute, project: str, zone: str, vm_name: str,
                             operation: str, logger=None) -> None:
    """Undo a resumed run that failed, including the runs before it."""
    checkpoint = CheckpointManager(
        compute, project, zone, vm_name, logger).load_checkpoint()
    if not checkpoint or checkpoint.operation != operation:
        print_error(f"Could not read the saved progress of instance"
                    f" [{vm_name}], so nothing was rolled back. Run the same"
                    f" command again to continue or roll back.", ROLLBACK)
        return
    handler = (_handle_checkpoint_rollback if operation == 'rescue'
               else _handle_restore_checkpoint_rollback)
    handler(compute, project, zone, vm_name, checkpoint, logger)
