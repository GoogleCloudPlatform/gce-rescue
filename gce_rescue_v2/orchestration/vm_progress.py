"""
GCE Rescue - Saved progress against the real VM

The saved progress of an interrupted run says which steps were done. The VM
can have changed since: a rollback was interrupted, or the user started the VM
or moved a disk. Continuing would then skip steps that are no longer done and
report a success that is none.
"""

from typing import Any, Dict, Optional, Tuple

from ..operations.set_metadata import RESCUE_MODE_KEY
from .checkpoint import CheckpointData

MISMATCH = ("The instance has changed since this run was interrupted, so it"
            " cannot be continued.")


def disk_role(vm: Dict[str, Any], disk_name: Optional[str]) -> Optional[str]:
    """How a disk is attached: 'boot', 'data', or None if it is not."""
    for disk in vm.get('disks', []):
        if disk_name and (disk.get('source') or '').endswith(f'/disks/{disk_name}'):
            return 'boot' if disk.get('boot') else 'data'
    return None


def has_rescue_mode(vm: Dict[str, Any]) -> bool:
    """Whether the rescue metadata is set."""
    return any(item.get('key') == RESCUE_MODE_KEY
               for item in (vm.get('metadata') or {}).get('items', []))


def has_local_ssd(vm: Dict[str, Any]) -> bool:
    """Whether a Local SSD is attached."""
    return any(disk.get('type') == 'SCRATCH' for disk in vm.get('disks', []))


def _rescue_step(saved: int, running: bool, original: Optional[str],
                 rescue: Optional[str], rescue_mode: bool) -> Optional[int]:
    """Step a rescue can continue after, None if the VM does not match."""
    # The last step that the state of the VM shows as done.
    done = None
    if rescue == 'boot' and original != 'boot':
        if running and rescue_mode:
            done = 8 if original else 7
        elif not running and (rescue_mode or not original):
            done = 6 if rescue_mode else 5
    elif not running and not rescue:
        done = 1 if original == 'boot' else 4 if not original else None
    if done is None:
        return None
    if done >= saved:
        return saved
    # The VM was stopped, or the original disk was detached: do that again.
    return done if done in (6, 7) else None


def _restore_step(saved: int, running: bool, original: Optional[str],
                  rescue: Optional[str], rescue_mode: bool) -> Optional[int]:
    """Step a restore can continue after, None if the VM does not match.

    A restore can also go on from an earlier state than the saved one: every
    step leads to the VM running from its original disk.
    """
    if original == 'boot' and not rescue:
        if saved < 4:
            return 3  # the original disk is back, so do not detach it again
        if rescue_mode:
            return 4
        return saved if running else min(saved, 5)
    if running:
        return 0 if rescue == 'boot' else None
    if rescue == 'boot':
        return 1
    if rescue or original == 'boot':
        return None
    return 2 if original else 3


def resume_step(checkpoint: CheckpointData, vm: Dict[str, Any]) -> Tuple[int, Optional[str]]:
    """
    Compare the saved progress with the VM before a run is continued.

    Args:
        checkpoint: Saved progress of the interrupted run
        vm: The VM as Compute Engine reports it, not starting or stopping

    Returns:
        The step to continue after, and why the run cannot be continued
        (None if it can). It is not the saved step when the last steps have
        to be done again, e.g. because the VM was stopped, or when more of
        them are done than were saved.
    """
    saved = checkpoint.current_step
    context = checkpoint.context or {}
    original_disk = context.get('original_disk_name')
    status = vm.get('status')
    if (saved < 1 or not original_disk or 'disks' not in vm
            or status not in ('RUNNING', 'TERMINATED')):
        return saved, None
    find = _restore_step if checkpoint.operation == 'restore' else _rescue_step
    step = find(saved, status == 'RUNNING', disk_role(vm, original_disk),
                disk_role(vm, context.get('rescue_disk_name')),
                has_rescue_mode(vm))
    return (saved, MISMATCH) if step is None else (step, None)
