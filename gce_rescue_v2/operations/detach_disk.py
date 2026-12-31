"""
Detach Disk operation.

Detaches a Compute Engine persistent disk from a VM instance. Rollback re-
attaches the disk using the captured original configuration.
"""

from uuid import uuid4
import time
from typing import Optional
from .base import BaseOperation, OperationResult, extract_error_message
from ..core.error_messages import get_error_suggestion, DISK_DETACH_FAILED


class DetachDiskOperation(BaseOperation):
    """Operation that detaches a disk from a VM.

    The operation captures the current attachment configuration to enable
    accurate re-attachment during rollback.
    """

    @property
    def name(self) -> str:
        """Display name for this operation.

        Returns:
            str: Human-friendly operation name.
        """
        return "Detach Disk"

    def execute(self, vm_name: str, device_name: str, tracking_label: str = None) -> OperationResult:
        """
        Detach a disk from the specified VM instance.

        Args:
            vm_name (str): Name of the target VM instance.
            device_name (str): Device name of the disk to detach (e.g.,
                the `deviceName` field from instance.disks[]).
            tracking_label (str): Tracking label for usage analytics.
                Format: '{operation_type}-{action_group}-{action_detail}'
                Example: 'restore-disk-detach-rescue'

        Returns:
            OperationResult: Result including `rollback_data` with `vm_name`
            and `disk_info` for re-attachment.

        Raises:
            None
        """

        self._log_debug(f"Executing {self.name}: {device_name} from {vm_name}")
        if tracking_label:
            self._log_debug(f"  Operation tracking: {tracking_label}")

        try:
            # Get current disk configuration for rollback
            vm = self.compute.instances().get(
                project=self.project,
                zone=self.zone,
                instance=vm_name
            ).execute()

            # Find the disk being detached
            disk_info = None
            for disk in vm.get('disks', []):
                if disk['deviceName'] == device_name:
                    disk_info = {
                        'source': disk['source'],
                        'boot': disk.get('boot', False),
                        'autoDelete': disk.get('autoDelete', False),
                        'deviceName': disk['deviceName'],
                        'mode': disk.get('mode', 'READ_WRITE')
                    }
                    if disk.get('interface'):
                        disk_info['interface'] = disk['interface']
                    break

            if not disk_info:
                return OperationResult(
                    operation_name=self.name,
                    success=False,
                    message=f"Disk {device_name} not found on VM"
                )

            self._log_debug(f"Detaching disk: {disk_info}")

            # Use tracked client if tracking_label provided
            compute = self._create_tracked_client(tracking_label) if tracking_label else self.compute
            # Detach the disk
            operation = compute.instances().detachDisk(
                requestId=str(uuid4()),
                project=self.project,
                zone=self.zone,
                instance=vm_name,
                deviceName=device_name
            ).execute()

            # Wait for operation to complete
            rollback_data = {'vm_name': vm_name, 'disk_info': disk_info}
            detached = self._wait_for_disk(
                operation, vm_name, device_name, attached=False)
            if not detached:
                error_detail = DISK_DETACH_FAILED.format(
                    vm_name=vm_name,
                    zone=self.zone,
                    project=self.project,
                    disk_name=device_name
                )
                self._log_debug(error_detail)
                return OperationResult(
                    operation_name=self.name,
                    success=False,
                    message="Timeout waiting for disk detach operation",
                    error=error_detail,
                    rollback_data=dict(rollback_data, operation=operation)
                    if detached is None else None
                )

            self._log_debug("Disk detached")

            return OperationResult(
                operation_name=self.name,
                success=True,
                message=f"Disk detached",
                rollback_data=rollback_data
            )

        except Exception as e:
            error_msg = extract_error_message(e)
            suggestion = get_error_suggestion(error_msg, operation='detach_disk')
            if suggestion:
                error_detail = suggestion.format(
                    vm_name=vm_name,
                    zone=self.zone,
                    project=self.project,
                    disk_name=device_name
                )
            else:
                error_detail = f"Failed to detach disk: {error_msg}"
            self._log_debug(error_detail)
            return OperationResult(
                operation_name=self.name,
                success=False,
                message=f"Failed to detach disk: {error_msg}",
                error=error_detail
            )

    def wait_again(self, rollback_data: dict) -> Optional[bool]:
        """Wait for a detach that still ran when `execute()` gave up."""
        return self._wait_for_disk(
            rollback_data['operation'], rollback_data['vm_name'],
            rollback_data['disk_info']['deviceName'], attached=False)

    def rollback(self, rollback_data: dict,
                 tracking_label: Optional[str] = None) -> bool:
        """
        Re-attach the disk that was detached by this operation.

        Args:
            rollback_data (dict): Data from `execute()` including `vm_name`
                and `disk_info` (source, boot, autoDelete, deviceName, mode).
            tracking_label (str, optional): User-Agent for the rollback's
                API call (see BaseOperation.rollback).

        Returns:
            bool: True if rollback succeeded; False if re-attachment failed.

        Raises:
            None
        """

        try:
            vm_name = rollback_data['vm_name']
            disk_info = rollback_data['disk_info']

            self._log_debug(f"Rolling back {self.name}: re-attaching disk")
            self._log_info(f"  Re-attaching disk...")

            # Re-attach the disk
            attach_body = {
                'source': disk_info['source'],
                'boot': disk_info['boot'],
                'autoDelete': disk_info['autoDelete'],
                'deviceName': disk_info['deviceName'],
                'mode': disk_info['mode']
            }
            if disk_info.get('interface'):
                attach_body['interface'] = disk_info['interface']

            compute = self._rollback_client(tracking_label)
            operation = compute.instances().attachDisk(
                requestId=str(uuid4()),
                project=self.project,
                zone=self.zone,
                instance=vm_name,
                body=attach_body
            ).execute()

            # Wait for operation to complete; a failed operation must not
            # be reported as rolled back.
            if not self._wait_for_disk(operation, vm_name,
                                       disk_info['deviceName'], attached=True):
                self._log_error(f"Rollback failed: {self.name} did not complete")
                return False

            self._log_info(f"  [OK] Disk re-attached")
            return True

        except Exception as e:
            self._log_error(f"Rollback failed: {str(e)}")
            return False
