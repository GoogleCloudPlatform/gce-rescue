"""
GCE Rescue - Operations Module

This module provides individual operations with rollback support.
Each operation does ONE thing and can undo itself.

Usage:
    from operations import (
        StopVMOperation,
        StartVMOperation,
        CreateDiskOperation,
        AttachDiskOperation,
        DetachDiskOperation,
        SetMetadataOperation,
        DeleteDiskOperation
    )

    # Execute an operation
    operation = StopVMOperation(compute, project, zone, logger)
    result = operation.execute(vm_name='my-instance')

    if result.success:
        print(f"[OK] {result.message}")
        # Save rollback data for later
        rollback_data = result.rollback_data
    else:
        print(f"[X] {result.message}")

    # Later, if we need to rollback
    if need_rollback:
        operation.rollback(rollback_data)
"""

from .base import BaseOperation, OperationResult
from .stop_vm import StopVMOperation
from .start_vm import StartVMOperation
from .create_disk import CreateDiskOperation
from .attach_disk import AttachDiskOperation
from .detach_disk import DetachDiskOperation
from .set_metadata import SetMetadataOperation
from .delete_disk import DeleteDiskOperation
from .create_snapshot import CreateSnapshotOperation
from .verify_startup import VerifyStartupOperation
from .diagnose import DiagnoseOperation
from .resize_disk import ResizeDiskOperation
from .set_machine_type import SetMachineTypeOperation
from .collect_evidence import CollectEvidenceOperation

__all__ = [
    # Base classes
    'BaseOperation',
    'OperationResult',

    # Operations
    'StopVMOperation',
    'StartVMOperation',
    'CreateDiskOperation',
    'AttachDiskOperation',
    'DetachDiskOperation',
    'SetMetadataOperation',
    'DeleteDiskOperation',
    'CreateSnapshotOperation',
    'VerifyStartupOperation',
    'DiagnoseOperation',
    'ResizeDiskOperation',
    'SetMachineTypeOperation',
    'CollectEvidenceOperation',
]
