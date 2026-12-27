"""
Create Snapshot operation.

Creates a safety snapshot of a Compute Engine disk prior to rescue
operations. Rollback removes only snapshots created by this operation.
"""

from uuid import uuid4
import time
from typing import Any, Dict, Optional

from googleapiclient.errors import HttpError

from .base import BaseOperation, OperationResult, extract_error_message
from ..core.error_messages import (
    ErrorSuggestion, get_error_suggestion, SNAPSHOT_CREATE_FAILED,
    SNAPSHOT_TIMEOUT)
from ..utils.snapshots import safety_snapshot_prefix


class CreateSnapshotOperation(BaseOperation):
    """Operation that creates a safety snapshot for a disk.

    The snapshot acts as a restore point before entering rescue mode. The
    rollback phase deletes the snapshot only when it was created by this
    operation (pre-existing snapshots are preserved).
    """

    # The createSnapshot request, once Compute Engine has accepted it.
    _operation: Optional[Dict[str, Any]] = None

    @property
    def name(self) -> str:
        """Display name for this operation.

        Returns:
            str: Human-friendly operation name.
        """
        return "Create Snapshot"

    def execute(self, disk_name: str, snapshot_name: str = None,
                description: str = None, timeout: int = 600, wait: bool = True,
                tracking_label: str = None) -> OperationResult:
        """
        Create a snapshot of the specified disk.

        In synchronous mode (`wait=True`), polls until the snapshot reaches
        status READY or a timeout occurs. In asynchronous mode (`wait=False`),
        starts the snapshot and returns immediately; `wait_until_ready` tells
        later whether it can be used.

        Args:
            disk_name (str): Name of the source disk to snapshot.
            snapshot_name (str, optional): Custom snapshot name. If omitted,
                an auto-generated name is used.
            description (str, optional): Snapshot description text. Defaults
                to a safety message when not provided.
            timeout (int): Maximum seconds to wait in synchronous mode.
                Default is 600.
            wait (bool): Whether to wait for completion (synchronous). If
                False, runs in async mode and returns immediately. Default True.
            tracking_label (str): Tracking label for usage analytics.
                Format: '{operation_type}-{action_group}-{action_detail}'
                Example: 'rescue-disk-snapshot'

        Returns:
            OperationResult: Result object containing success flag, message,
            and `rollback_data` with `snapshot_name`, `disk_name`, and
            creation metadata.

        Raises:
            None
        """

        # Auto-generate name if not provided
        if not snapshot_name:
            timestamp = int(time.time())
            snapshot_name = f"{safety_snapshot_prefix(disk_name)}{timestamp}"

        # Add description
        if not description:
            description = f"Pre-rescue safety snapshot of {disk_name}"

        self._log_debug(f"Executing {self.name}: {snapshot_name}")
        self._log_debug(f"  Disk: {disk_name}")
        self._log_debug(f"  Description: {description}")
        if tracking_label:
            self._log_debug(f"  Operation tracking: {tracking_label}")

        try:
            # Create snapshot
            body = {
                'name': snapshot_name,
                'description': description
            }

            self._log_debug(f"Creating snapshot with config: {body}")

            # Use tracked client if tracking_label provided
            compute = self._create_tracked_client(tracking_label) if tracking_label else self.compute
            self._operation = compute.disks().createSnapshot(
                requestId=str(uuid4()),
                project=self.project,
                zone=self.zone,
                disk=disk_name,
                body=body
            ).execute()

            # If async mode, return immediately without waiting
            if not wait:
                self._log_debug(f"Snapshot creation started (async mode - not waiting)")
                return OperationResult(
                    operation_name=self.name,
                    success=True,
                    message=f"Snapshot started: {snapshot_name} (not waiting for completion)",
                    rollback_data={
                        'snapshot_name': snapshot_name,
                        'disk_name': disk_name,
                        'created_by_operation': True,
                        'async_mode': True  # Mark as async for reference
                    }
                )

            # Wait for snapshot to complete (sync mode)
            result = self.wait_until_ready(snapshot_name, disk_name, timeout)
            if result.success:
                result.rollback_data = {
                    'snapshot_name': snapshot_name,
                    'disk_name': disk_name,
                    # We created it, so we can delete it
                    'created_by_operation': True
                }
            return result

        except Exception as e:
            return self._not_created(disk_name, extract_error_message(e))

    def wait_until_ready(self, snapshot_name: str, disk_name: str,
                         timeout: int) -> OperationResult:
        """
        Wait until a snapshot that was started can be used as a backup.

        Args:
            snapshot_name (str): Name of the snapshot.
            disk_name (str): Name of its source disk.
            timeout (int): Maximum seconds to wait.

        Returns:
            OperationResult: When it fails, `message` says why the snapshot
            cannot be used, and `details['timed_out']` is True if it may
            still become ready.
        """
        self._log_debug("Waiting for snapshot creation...")
        start_time = time.time()
        state = 'status UNKNOWN'

        while True:
            elapsed = time.time() - start_time
            if elapsed > timeout:
                return self._failed(
                    disk_name, f"Could not confirm backup snapshot"
                    f" {snapshot_name} within {timeout}s: {state}",
                    SNAPSHOT_TIMEOUT, timed_out=True)

            status = None
            try:
                status = self.compute.snapshots().get(
                    project=self.project,
                    snapshot=snapshot_name
                ).execute().get('status', 'UNKNOWN')
                state = f"status {status}"
            except Exception as e:
                # Not there yet, or never: Compute Engine can accept the
                # request and refuse the snapshot later, e.g. over quota.
                state = extract_error_message(e)
                error = self._operation_error()
                if error:
                    return self._not_created(disk_name, error)
            self._log_debug(
                f"Snapshot {snapshot_name}: {state} ({elapsed:.0f}s)")

            if status == 'READY':
                return OperationResult(
                    operation_name=self.name,
                    success=True,
                    message=f"Snapshot created: {snapshot_name}"
                            f" ({elapsed:.0f}s)"
                )
            if status == 'FAILED':
                return self._failed(
                    disk_name,
                    f"Snapshot {snapshot_name} ended in status FAILED",
                    SNAPSHOT_CREATE_FAILED)

            time.sleep(5)

    def _operation_error(self) -> Optional[str]:
        """Why Compute Engine did not create the snapshot after all.

        None if there was no such error, or if it cannot be read.
        """
        name = (self._operation or {}).get('name')
        if not name:
            return None
        try:
            operation = self.compute.zoneOperations().get(
                project=self.project, zone=self.zone, operation=name
            ).execute()
        except Exception as e:
            self._log_debug(f"Error polling operation: {e}")
            return None
        errors = operation.get('error', {}).get('errors', [])
        return '; '.join(
            e.get('message', 'Unknown error') for e in errors) or None

    def _not_created(self, disk_name: str, error_msg: str) -> OperationResult:
        """Result when there is no snapshot, with a suggestion that fits."""
        return self._failed(
            disk_name, f"Failed to create snapshot: {error_msg}",
            get_error_suggestion(error_msg, operation='snapshot'))

    def _failed(self, disk_name: str, message: str,
                suggestion: Optional[ErrorSuggestion],
                timed_out: bool = False) -> OperationResult:
        error_detail = message
        if suggestion:
            error_detail = suggestion.format(
                vm_name=disk_name,
                zone=self.zone,
                project=self.project,
                disk_name=disk_name
            )
        self._log_debug(message)
        self._log_debug(error_detail)
        return OperationResult(
            operation_name=self.name,
            success=False,
            message=message,
            error=error_detail,
            details={'timed_out': timed_out}
        )

    def rollback(self, rollback_data: dict,
                 tracking_label: Optional[str] = None) -> bool:
        """
        Delete the snapshot created by this operation.

        Only snapshots marked as created by this operation are deleted.
        Pre-existing snapshots (not created here) are preserved.

        Args:
            rollback_data (dict): Data from `execute`, including
                `snapshot_name` and `created_by_operation`.
            tracking_label (str, optional): User-Agent for the rollback's
                API call (see BaseOperation.rollback).

        Returns:
            bool: True if rollback succeeded or was not required.

        Raises:
            None
        """

        if not rollback_data.get('created_by_operation'):
            # Snapshot existed before operation, don't delete it
            self._log_debug("Snapshot existed before operation, preserving it")
            return True

        snapshot_name = rollback_data.get('snapshot_name')

        if not snapshot_name:
            self._log_debug("No snapshot to rollback")
            return True

        self._log_debug(f"Rolling back {self.name}: deleting {snapshot_name}")

        try:
            compute = self._rollback_client(tracking_label)
            compute.snapshots().delete(
                requestId=str(uuid4()),
                project=self.project,
                snapshot=snapshot_name
            ).execute()

            # Wait a bit for deletion
            time.sleep(2)

            self._log_info(f"Cleaned up snapshot: {snapshot_name}")
            return True

        except Exception as e:
            if (isinstance(e, HttpError) and e.resp.status == 404
                    and self._operation_error()):
                self._log_debug("The snapshot was never created")
                return True
            self._log_error(f"Failed to delete snapshot: {str(e)}")
            self._log_error(
                f"You can delete it manually: gcloud compute snapshots delete "
                f"{snapshot_name} --project={self.project}")
            # Report failure properly - don't mask errors!
            # The RollbackHandler will continue with other operations
            # but will report that rollback had errors
            return False
