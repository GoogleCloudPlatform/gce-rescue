"""
GCE Rescue - Rollback Handler

Handles rollback of operations when something fails.
Undoes operations in reverse order with dependency checking.
"""

from typing import Callable, List, Optional, Set
from .state import StateTracker, OperationState
from ..operations.base import BaseOperation
from ..utils.command_result import current_result


# Define operation dependencies for safe rollback
# Key = operation that depends on successful rollback of Value
# If Value rollback fails, Key should be skipped
ROLLBACK_DEPENDENCIES = {
    # Don't start VM if boot disk re-attach failed ("Detach Rescue Disk" is
    # the same step of a restore)
    "Stop VM": ["Detach Boot Disk", "Detach Rescue Disk"],
    # A rescue is undone in this order. While the original disk is still
    # attached as a second disk it cannot become the boot disk, so the VM
    # keeps running from the rescue disk.
    "Start VM": ["Attach Original Disk"],
    "Set Metadata": ["Attach Original Disk"],
    "Attach Rescue Disk": ["Attach Original Disk", "Start VM"],
    "Create Rescue Disk": ["Attach Rescue Disk"],
    # Undoing a restore starts with "Start VM"; the boot disk cannot be
    # detached from a running VM.
    "Attach Original Disk": ["Stop VM", "Start VM"],
    "Detach Original Disk": ["Attach Original Disk"],
    "Detach Boot Disk": ["Attach Rescue Disk"],
    "Detach Rescue Disk": ["Attach Original Disk"],
}

# Critical operations - if these fail during rollback, abort remaining rollbacks
CRITICAL_ROLLBACK_OPS = [
    "Detach Boot Disk",  # Without boot disk reattached, VM will be broken
]


class RollbackHandler:
    """
    Handles rollback of operations with dependency checking.

    When an operation fails, this undoes all previous successful operations
    in reverse order, returning the system to its original state.

    Dependency checking ensures we don't leave the VM in a broken state.
    For example: If re-attaching the boot disk fails, we skip starting the VM
    (because starting without a boot disk would fail anyway).

    Example:
        handler = RollbackHandler(logger)

        # Operation sequence:
        # 1. Stop VM [OK]
        # 2. Create Disk [OK]
        # 3. Attach Disk [X] FAILED

        # Rollback:
        handler.rollback(state_tracker, operations_map)
        # → Undo operation 2 (delete disk)
        # → Undo operation 1 (restart VM)
    """

    def __init__(self, logger=None):
        """
        Initialize rollback handler.

        Args:
            logger: Optional logger for output
        """
        self.logger = logger
        self.failed_rollbacks: Set[str] = set()  # Track which rollbacks failed

    def _log_info(self, message: str):
        """Log info message."""
        if self.logger:
            self.logger.info(message)

    def _log_error(self, message: str):
        """Log error message."""
        if self.logger:
            self.logger.error(message)

    def _log_debug(self, message: str):
        """Log debug message with component prefix."""
        if self.logger:
            self.logger.debug(f"[Rollback] {message}", stacklevel=2)

    def _should_skip_rollback(self, op_name: str) -> bool:
        """
        Check if rollback should be skipped due to failed dependencies.

        Args:
            op_name: Name of the operation to check

        Returns:
            True if rollback should be skipped, False otherwise
        """
        dependencies = ROLLBACK_DEPENDENCIES.get(op_name, [])

        for dep in dependencies:
            if dep in self.failed_rollbacks:
                return True

        return False

    def wait_for_late_step(self, state_tracker: StateTracker,
                           operations_map: dict) -> bool:
        """
        Wait for a cloud operation that still ran when its step gave up.

        It can change the disks at any time, so nothing is undone before it
        has ended. If it made its change, the step counts as done and is
        undone as well.

        Args:
            state_tracker: Tracker with operation states
            operations_map: Map of operation names to operation instances

        Returns:
            False if the operation still runs, so nothing may be undone
        """
        for step in state_tracker.get_failed_operations():
            running = (step.rollback_data or {}).get('operation')
            if not running:
                continue
            self._log_info("")
            self._log_info("Waiting for the cloud operation, which is still"
                           " running...")
            operation = operations_map[step.operation_name]
            done = operation.wait_again(step.rollback_data)
            if done is None:
                self._log_error("")
                self._log_error("The cloud operation is still running, so"
                                " nothing was rolled back. The progress is"
                                " still saved.")
                self._log_error("To see its status:")
                self._log_error(
                    f"  gcloud compute operations describe {running['name']}"
                    f" --zone={operation.zone} --project={operation.project}")
                self._log_error("Once it is DONE, run the same command again to"
                                " continue or roll back.")
                return False
            # The command failed because of this step, also if it is done now.
            current_result().record_error(step.message, step.operation_name)
            step.success = done
        return True

    def rollback(self, state_tracker: StateTracker,
                 operations_map: dict,
                 label_for: Optional[Callable[[str], Optional[str]]] = None
                 ) -> bool:
        """
        Rollback all successful operations in reverse order with dependency checking.

        Args:
            state_tracker: Tracker with operation states
            operations_map: Map of operation names to operation instances
                           e.g., {"Stop VM": stop_vm_operation}
            label_for: Optional callable mapping an operation name to the
                User-Agent for its rollback API calls (orchestrators build
                step/rollback-<original-step>). When omitted, or when it
                returns None, the operation rolls back with its default
                client.

        Returns:
            True if all rollbacks succeeded, False if any failed

        Dependency checking:
            - If a critical rollback fails (e.g., re-attach boot disk),
              dependent rollbacks are skipped to avoid making things worse
            - Example: If boot disk re-attach fails, VM start is skipped
        """

        # Reset failed rollbacks tracker
        self.failed_rollbacks = set()

        rollback_ops = state_tracker.get_rollback_operations()

        if not rollback_ops:
            self._log_debug("No operations to rollback")
            return True

        self._log_info("")
        self._log_info("Rolling back operations...")
        self._log_debug(f"Rolling back {len(rollback_ops)} operations in reverse order")

        all_succeeded = True
        critical_failure = False

        for op_state in rollback_ops:
            op_name = op_state.operation_name
            self._log_debug(f"Rolling back: {op_name}")

            # Check if we should skip due to failed dependencies
            if self._should_skip_rollback(op_name):
                self._log_error(f"  [SKIP] {op_name}: skipped due to failed dependency")
                self._log_error(f"         (Cannot undo it safely after previous rollback failure)")
                # Steps that depend on this one are skipped too.
                self.failed_rollbacks.add(op_name)
                all_succeeded = False
                continue

            # Get the operation instance
            operation = operations_map.get(op_name)

            if not operation:
                self._log_error(f"  [X] Cannot rollback {op_name}: operation not found")
                self.failed_rollbacks.add(op_name)
                all_succeeded = False
                continue

            if not op_state.rollback_data:
                self._log_debug(f"  → {op_name}: no rollback needed")
                continue

            # Perform rollback (tagged for usage tracking when a label
            # builder was supplied; operations without one keep working)
            try:
                label = label_for(op_name) if label_for else None
                if label:
                    success = operation.rollback(
                        op_state.rollback_data, tracking_label=label
                    )
                else:
                    success = operation.rollback(op_state.rollback_data)

                if success:
                    self._log_debug(f"  [OK] Rolled back: {op_name}")
                else:
                    self._log_error(f"  [X] Failed to rollback: {op_name}")
                    self.failed_rollbacks.add(op_name)
                    all_succeeded = False

                    # Check if this was a critical operation
                    if op_name in CRITICAL_ROLLBACK_OPS:
                        critical_failure = True
                        self._log_error(f"  [!] CRITICAL: {op_name} rollback failed!")
                        self._log_error(f"      VM may be in an inconsistent state.")

            except Exception as e:
                self._log_error(f"  [X] Error rolling back {op_name}: {str(e)}")
                self.failed_rollbacks.add(op_name)
                all_succeeded = False

                if op_name in CRITICAL_ROLLBACK_OPS:
                    critical_failure = True

        # Final status
        if all_succeeded:
            self._log_info("[OK] Rollback completed successfully")
        elif critical_failure:
            self._log_error("")
            self._log_error("=" * 60)
            self._log_error("[CRITICAL] Rollback failed - VM may be in broken state!")
            self._log_error("=" * 60)
            self._log_error("")
            self._log_error("Manual intervention required:")
            self._log_error("  1. Check VM status: gcloud compute instances describe <vm>"
                            " --zone=<zone> --project=<project>")
            self._log_error("  2. Check attached disks")
            self._log_error("  3. Manually reattach boot disk if needed")
            self._log_error("  4. Start VM manually once disk is attached")
        else:
            self._log_error("[X] Rollback completed with errors")
            self._log_error("Manual intervention may be required")

        return all_succeeded
