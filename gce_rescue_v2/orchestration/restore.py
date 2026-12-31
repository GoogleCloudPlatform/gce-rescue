"""
GCE Rescue - Restore Orchestrator

Coordinates the restore workflow (exit rescue mode):
1. Validates VM is in rescue mode
2. Stops VM
3. Detaches rescue disk
4. Detaches original disk
5. Re-attaches original disk as boot
6. Removes rescue metadata
7. Starts VM
8. Deletes rescue disk
"""

import time
from typing import Any, Dict, List, Optional

from googleapiclient.errors import HttpError

from ..core.config import RestoreConfig, build_user_agent
from ..utils.command_result import PREFLIGHT, current_result
from ..utils.os_detection import detect_os_type, detect_architecture, detect_os_flavor
from ..utils.snapshots import find_safety_snapshots
from ..validators import (
    ValidationRunner,
    CredentialsValidator,
    IAMPermissionsValidator,
    VMRestoreStateValidator
)
from ..operations import (
    StopVMOperation,
    DetachDiskOperation,
    AttachDiskOperation,
    SetMetadataOperation,
    StartVMOperation,
    DeleteDiskOperation
)
from ..operations.set_metadata import (
    RESCUE_MODE_KEY, find_boot_attachment, restore_pre_rescue_items,
)
from .state import StateTracker
from .rollback import RollbackHandler
from .checkpoint import (
    CheckpointManager, CheckpointData, rescue_mode_disk_info,
)
from .ownership import (
    RESCUE_DISK_NAME, OwnershipChecker, attach_disk_command,
    auto_delete_command, describe_disk_command,
)

# User-Agent step of each restore operation (the tracking_label passed to its
# execute()), keyed by its operations_map name. Rollback calls are tagged
# step/rollback-<step>.
RESTORE_ROLLBACK_STEPS = {
    "Stop VM": 'vm-stop',
    "Detach Rescue Disk": 'disk-detach-rescue',
    "Detach Original Disk": 'disk-detach-orig',
    "Attach Original Disk": 'disk-attach-orig',
    "Set Metadata": 'meta-restore-orig',
    "Start VM": 'vm-start',
}


class RestoreOrchestrator:
    """
    Orchestrates the restore workflow.

    This coordinates all the steps to exit rescue mode:
    1. Stop VM
    2. Detach rescue disk
    3. Detach original disk
    4. Re-attach original disk as boot
    5. Remove rescue metadata
    6. Start VM
    7. Delete rescue disk

    If anything fails, rolls back to rescue mode.

    Example:
        orchestrator = RestoreOrchestrator(
            compute=compute,
            project=project,
            zone=zone,
            vm_name='my-vm',
            config=config,
            logger=logger
        )

        if orchestrator.validate() and orchestrator.execute():
            print("Restored!")
    """

    def __init__(self, compute, project: str, zone: str, vm_name: str,
                 config: RestoreConfig = None, logger=None, log_file: str = None,
                 suppress_progress: bool = False, progress_callback=None,
                 session_id: str = None, mode: str = None,
                 fix_label: Optional[str] = None,
                 interrupt_hint: Optional[List[str]] = None):
        """
        Initialize restore orchestrator.

        Args:
            compute: GCP compute client
            project: GCP project ID
            zone: GCP zone
            vm_name: Name of VM to restore
            config: Optional restore configuration
            logger: Optional logger
            log_file: Log file path of this session
            suppress_progress: Suppress progress spinner (for embedding in repair)
            progress_callback: Optional callback(phase_label) invoked on each step
            fix_label: Fix set of the repair run this restore belongs to
                (fix/ in the User-Agent); None outside repair.
            interrupt_hint: Lines printed after Ctrl+C, saying how to go on.
                Set by repair, whose own run cannot resume this one.
        """
        self.compute = compute
        self.project = project
        self.zone = zone
        self.vm_name = vm_name
        self.config = config or RestoreConfig()
        self.logger = logger
        self.log_file = log_file
        self._suppress_progress = suppress_progress
        self._progress_callback = progress_callback
        self.session_id = session_id
        self.mode = mode
        self.fix_label = fix_label
        self.interrupt_hint = interrupt_hint or [
            "Run the same command again to resume or rollback."
        ]

        # OS info (detected during disk info retrieval)
        self.os_type = None
        self.architecture = None
        self.os_flavor = None

        # State tracking
        self.state_tracker = StateTracker()
        self.rollback_handler = RollbackHandler(logger)
        self.operations_map = {}

        # Store disk info
        self.rescue_disk_name = None
        self.rescue_device_name = None
        # Set once the rescue disk is shown to be gce-rescue's for this VM;
        # it is only deleted then (see orchestration.ownership).
        self._rescue_disk_owned = False
        self.original_disk_name = None
        self.original_device_name = None
        # Pre-rescue boot attachment recorded by rescue (#170); None when the
        # VM was rescued by a version that did not record it
        self.original_boot_attachment = None
        # Asks the operator about a disk named in the checkpoint that
        # cannot be shown to be this VM's (set by the CLI when resuming
        # interactively). None: such a resume stops instead.
        self.confirm_disk = None
        self._checker = None
        # Auto-delete of the boot disk before rescue, from an ownership
        # marker (never from metadata); None when no marker records it.
        self._marker_auto_delete = None

        # Progress tracking for spinner with phases
        import threading
        self._spinner_thread = None
        self._spinner_stop = False
        self._is_debug_mode = False
        self._progress_started = False
        self._progress_phases = []
        self._progress_lock = threading.Lock()
        self._total_steps = 3  # Stopping, Restoring affected disk, Starting

        # Checkpoint manager for resumable operations
        self.checkpoint_manager = CheckpointManager(
            compute, project, zone, vm_name, logger
        )

        # Resume state (set when resuming from checkpoint)
        self._resume_from_step = 0  # 0 = fresh start, >0 = resume from this step
        self._resumed_context = None  # Context from checkpoint
        # VM status before the restore; a resumed run finds the VM stopped.
        self.original_status = None
        # A resumed run failed: undo it from the saved progress, which also
        # has the steps of the runs before it.
        self.rollback_from_checkpoint = False
        # The VM runs from its original disk again. From here on nothing is
        # rolled back: only cleaning up is left.
        self._vm_restored = False
        # Only a checkpoint of this restore is removed, never one that an
        # interrupted rescue left (#297).
        self._has_checkpoint = False

    def _init_progress(self):
        """Initialize spinner with phases display."""
        import sys
        import logging
        import threading

        if self._suppress_progress:
            self._progress_started = False
            return

        # Check if we're in debug mode (use console_level if available, fallback to logger.level)
        console_level = getattr(self.logger, 'console_level', self.logger.level) if self.logger else logging.INFO
        self._is_debug_mode = console_level <= logging.DEBUG
        self._progress_phases = []
        self._progress_lock = threading.Lock()

        # If resuming, initialize phases from completed steps
        if self._resume_from_step > 0:
            # Map step numbers to phases (phases are added at these steps)
            # Step 1: Stopping, Step 2: Restoring affected disk, Step 6: Starting
            step_to_phase = {
                1: "Stopping",
                2: "Restoring affected disk",
                6: "Starting"
            }
            for step in sorted(step_to_phase.keys()):
                if step <= self._resume_from_step:
                    self._progress_phases.append(step_to_phase[step])

        if not self._is_debug_mode:
            # Print header line
            sys.stdout.write(f"Restoring instance [{self.vm_name}]:\n")
            sys.stdout.flush()
            # Start spinner thread
            self._spinner_stop = False
            self._spinner_thread = threading.Thread(target=self._run_spinner, daemon=True)
            self._spinner_thread.start()

        self._progress_started = True

    def _run_spinner(self):
        """Run spinner animation with phases in background thread."""
        import sys
        import time

        # The stream of the command: it can outlive the redirect in main().
        stdout = sys.stdout
        dots = ['.  ', '.. ', '...']
        idx = 0

        while not self._spinner_stop:
            with self._progress_lock:
                current_step = len(self._progress_phases)
                if self._progress_phases:
                    # Show completed phases, then current phase with dots
                    completed = self._progress_phases[:-1]
                    current = self._progress_phases[-1]
                    if completed:
                        phases_str = " -> ".join(completed) + " -> " + current + dots[idx]
                    else:
                        phases_str = current + dots[idx]
                else:
                    phases_str = dots[idx]

            line = f"\r ({current_step}/{self._total_steps}) [{phases_str}"
            stdout.write(line)
            stdout.flush()
            idx = (idx + 1) % len(dots)
            time.sleep(0.4)

    def _update_progress(self, phase: str):
        """Add a new phase to the progress display."""
        with self._progress_lock:
            self._progress_phases.append(phase)
        if self._progress_callback:
            self._progress_callback(phase)
        self._log_debug(f"Phase: {phase}")

    def _finish_progress(self, success: bool = True, error: str = None):
        """Finish spinner display with final status.

        When `error` (a pre-formatted, user-facing block) is supplied for a
        failure, it is printed AFTER the FAILED line so it never interleaves
        with the live spinner. Operations record the same detail to the log
        file; in debug mode the spinner is off and the detail is already in the
        console logs, so it is not reprinted here.
        """
        import sys

        if self._progress_started:
            # Stop spinner thread
            self._spinner_stop = True
            if self._spinner_thread:
                self._spinner_thread.join(timeout=0.5)

            if not self._is_debug_mode:
                with self._progress_lock:
                    phases_str = " -> ".join(self._progress_phases)
                    current_step = len(self._progress_phases)

                if success:
                    sys.stdout.write(f"\r ({self._total_steps}/{self._total_steps}) [{phases_str}] done.\n")
                else:
                    sys.stdout.write(f"\r ({current_step}/{self._total_steps}) [{phases_str}] FAILED.\n")
                sys.stdout.flush()

        if error and not getattr(self, '_is_debug_mode', False):
            print(f"\n{error}", file=sys.stderr)

    def _log_info(self, message: str):
        """Log info message."""
        if self.logger:
            self.logger.info(message)

    def _log_debug(self, message: str):
        """Log debug message with component prefix."""
        if self.logger:
            self.logger.debug(f"[Restore] {message}", stacklevel=2)

    def _log_error(self, message: str):
        """Log error message."""
        if self.logger:
            self.logger.error(message)

    def _log_failure(self, message: str, step: Optional[str] = None):
        """Log the reason why the command fails, and keep it for the result."""
        self._log_error(message)
        current_result().record_error(message, step)

    def _rollback_label(self, operation_name: str) -> str:
        """User-Agent for rolling back one operation of this restore.

        Same fields as the forward call, with step/rollback-<step>, so a
        session's rollback shows up in usage tracking.
        """
        step = RESTORE_ROLLBACK_STEPS.get(
            operation_name, operation_name.lower().replace(' ', '-')
        )
        return self._ua(f'rollback-{step}')

    def _ua(self, step: str) -> str:
        """Build User-Agent string for the given step."""
        return build_user_agent(
            session_id=self.session_id, command='restore',
            os_type=self.os_type, arch=self.architecture,
            flavor=self.os_flavor, mode=self.mode, step=step,
            fix=self.fix_label
        )

    def set_resume_state(self, checkpoint: CheckpointData):
        """
        Set resume state from a checkpoint.

        Call this before execute() to resume from an interrupted operation.

        Args:
            checkpoint: Checkpoint data from previous interrupted operation
        """
        if checkpoint.rollback_started():
            raise ValueError("Rollback has started; finish rollback before resuming.")
        self._resume_from_step = checkpoint.current_step
        self._resumed_context = checkpoint.context
        self.checkpoint_manager.set_session_id(checkpoint.session_id)

        # Restore context from checkpoint
        if self._resumed_context:
            self.rescue_disk_name = self._resumed_context.get('rescue_disk_name')
            self.rescue_device_name = self._resumed_context.get('rescue_device_name')
            self.original_disk_name = self._resumed_context.get('original_disk_name')
            self.original_device_name = self._resumed_context.get('original_device_name')
            self.original_boot_attachment = self._resumed_context.get('original_boot_attachment')
            self.original_status = self._resumed_context.get('original_status')

        self._log_debug(f"Resume state set: continuing from step {self._resume_from_step + 1}")

    def _should_skip_step(self, step: int) -> bool:
        """Check if a step should be skipped (already completed in previous session)."""
        return step <= self._resume_from_step

    def _is_disk_attached(self, disk_name: str) -> bool:
        """Check if a disk is attached to the VM."""
        try:
            vm = self.compute.instances().get(
                project=self.project,
                zone=self.zone,
                instance=self.vm_name
            ).execute()
            for disk in vm.get('disks', []):
                if disk.get('source', '').endswith(f'/disks/{disk_name}'):
                    return True
            return False
        except Exception:
            return False

    def _is_disk_boot(self, disk_name: str) -> bool:
        """Check if a disk is attached as boot disk."""
        try:
            vm = self.compute.instances().get(
                project=self.project,
                zone=self.zone,
                instance=self.vm_name
            ).execute()
            for disk in vm.get('disks', []):
                if disk.get('source', '').endswith(f'/disks/{disk_name}') and disk.get('boot'):
                    return True
            return False
        except Exception:
            return False

    def _disk_exists(self, disk_name: str) -> bool:
        """Check if a disk exists."""
        try:
            self.compute.disks().get(
                project=self.project,
                zone=self.zone,
                disk=disk_name
            ).execute()
            return True
        except Exception:
            return False

    def _get_vm_status(self) -> str:
        """Get current VM status."""
        try:
            vm = self.compute.instances().get(
                project=self.project,
                zone=self.zone,
                instance=self.vm_name
            ).execute()
            return vm.get('status', 'UNKNOWN')
        except Exception:
            return 'UNKNOWN'

    def _get_checkpoint_context(self) -> dict:
        """Get context dict for checkpoint."""
        return {
            'vm_name': self.vm_name,
            'zone': self.zone,
            'rescue_disk_name': self.rescue_disk_name,
            'rescue_device_name': self.rescue_device_name,
            'original_disk_name': self.original_disk_name,
            'original_device_name': self.original_device_name,
            'original_boot_attachment': self.original_boot_attachment,
            'original_status': self.original_status,
        }

    def validate(self) -> bool:
        """
        Run pre-flight validation.

        Checks:
        - Credentials
        - IAM permissions
        - VM is in rescue mode

        Returns:
            True if all validations passed
        """

        runner = ValidationRunner()

        # Add validators with tracking labels
        runner.add(CredentialsValidator(self.compute, self.project, self.zone))
        runner.add(IAMPermissionsValidator(self.compute, self.project, self.zone, self.vm_name, tracking_label=self._ua('val-iam')))
        runner.add(VMRestoreStateValidator(self.compute, self.project, self.zone, self.vm_name, tracking_label=self._ua('val-vm-state')))

        # Run validations
        results = runner.run_all(self.logger)

        if not results.all_passed():
            results.print_failures()
            return False

        self._log_debug("All validations passed")
        return True

    def execute(self) -> bool:
        """
        Execute the restore workflow.

        Returns:
            True if restore succeeded
        """

        self._log_debug(f"Restoring instance '{self.vm_name}'...")

        # Total internal steps for checkpoint tracking
        total_checkpoint_steps = 7  # Stop, DetachRescue, DetachOrig, AttachOrig, SetMeta, Start, DeleteRescue

        try:
            # Get disk info (before progress display) if not resuming
            if not self._resume_from_step or not self.rescue_disk_name:
                self._get_disk_info()
            elif not self._verify_resumed_disks():
                # Before the progress display starts: this may ask the operator.
                return False

            # Initialize progress display
            self._init_progress()

            # Checkpoint from a version that did not carry the boot
            # attachment: read it from rescue metadata while it still exists.
            if (self._resume_from_step and self.original_boot_attachment is None
                    and not self._should_skip_step(4)):
                self._load_boot_attachment()

            # Check snapshot status (warn if failed or missing)
            if not self._resume_from_step:
                self._check_snapshot_status()

            # Create initial checkpoint if not resuming
            if not self._resume_from_step:
                self.checkpoint_manager.create_checkpoint(
                    operation_type='restore',
                    total_steps=total_checkpoint_steps,
                    context=self._get_checkpoint_context()
                )
                self._has_checkpoint = True

            # Create operations
            stop_vm = StopVMOperation(self.compute, self.project, self.zone, self.logger)
            detach_rescue = DetachDiskOperation(self.compute, self.project, self.zone, self.logger)
            detach_original = DetachDiskOperation(self.compute, self.project, self.zone, self.logger)
            attach_original = AttachDiskOperation(self.compute, self.project, self.zone, self.logger)
            set_metadata = SetMetadataOperation(self.compute, self.project, self.zone, self.logger)
            start_vm = StartVMOperation(self.compute, self.project, self.zone, self.logger)
            delete_rescue = DeleteDiskOperation(self.compute, self.project, self.zone, self.logger)

            # Build operations map
            self.operations_map = {
                "Stop VM": stop_vm,
                "Detach Rescue Disk": detach_rescue,
                "Detach Original Disk": detach_original,
                "Attach Original Disk": attach_original,
                "Set Metadata": set_metadata,
                "Start VM": start_vm
                # Note: DeleteDiskOperation NOT in map (can't rollback deletion)
            }

            # Step 1: Stop VM
            if not self._should_skip_step(1):
                self._update_progress("Stopping")
                self._log_debug(f"Stopping instance {self.vm_name}...")
                # Auto-detect Local SSDs and handle automatically
                has_local_ssd = any(
                    disk.get('type') == 'SCRATCH'
                    for disk in self.compute.instances().get(
                        project=self.project, zone=self.zone, instance=self.vm_name
                    ).execute().get('disks', [])
                )
                result = stop_vm.execute(
                    vm_name=self.vm_name,
                    timeout=self.config.vm_stop_timeout,
                    discard_local_ssd=has_local_ssd,
                    tracking_label=self._ua('vm-stop')
                )
                if self._resumed_context and self.original_status and result.rollback_data:
                    result.rollback_data['original_status'] = self.original_status
                self.state_tracker.add_operation("Stop VM", result.success, result.message, result.rollback_data, step_number=1)
                if not result.success:
                    self._finish_progress(False, error=result.error)
                    self._rollback()
                    return False
                # Update checkpoint
                self.checkpoint_manager.update_checkpoint(
                    step=1, operation_name="Stop VM",
                    rollback_data=result.rollback_data,
                    context_updates=self._get_checkpoint_context()
                )
            else:
                self._log_debug("Skipping Step 1 (Stop VM) - already completed")

            # Step 2: Detach rescue disk
            if not self._should_skip_step(2):
                self._update_progress("Restoring affected disk")
                # Idempotency check: skip if rescue disk already detached
                if not self._is_disk_attached(self.rescue_disk_name):
                    self._log_debug("Skipping Step 2 (Detach Rescue Disk) - disk already detached")
                    self.checkpoint_manager.update_checkpoint(
                        step=2, operation_name="Detach Rescue Disk",
                        rollback_data={
                            'vm_name': self.vm_name,
                            'disk_info': rescue_mode_disk_info(
                                self.rescue_disk_name, self.rescue_device_name,
                                True, self.project, self.zone)
                        }
                    )
                else:
                    self._log_debug("Detaching rescue disk...")
                    result = detach_rescue.execute(
                        vm_name=self.vm_name,
                        device_name=self.rescue_device_name,
                        tracking_label=self._ua('disk-detach-rescue')
                    )
                    self.state_tracker.add_operation("Detach Rescue Disk", result.success, result.message, result.rollback_data, step_number=2)
                    if not result.success:
                        self._finish_progress(False, error=result.error)
                        self._rollback()
                        return False
                    # Update checkpoint
                    self.checkpoint_manager.update_checkpoint(
                        step=2, operation_name="Detach Rescue Disk",
                        rollback_data=result.rollback_data
                    )
            else:
                self._log_debug("Skipping Step 2 (Detach Rescue Disk) - already completed")

            # Step 3: Detach original disk
            if not self._should_skip_step(3):
                # Idempotency check: skip if original disk already detached
                if not self._is_disk_attached(self.original_disk_name):
                    self._log_debug("Skipping Step 3 (Detach Original Disk) - disk already detached")
                    self.checkpoint_manager.update_checkpoint(
                        step=3, operation_name="Detach Original Disk",
                        rollback_data={
                            'vm_name': self.vm_name,
                            'disk_info': rescue_mode_disk_info(
                                self.original_disk_name, self.original_device_name,
                                False, self.project, self.zone)
                        }
                    )
                else:
                    self._log_debug("Detaching original boot disk...")
                    result = detach_original.execute(
                        vm_name=self.vm_name,
                        device_name=self.original_device_name,
                        tracking_label=self._ua('disk-detach-orig')
                    )
                    self.state_tracker.add_operation("Detach Original Disk", result.success, result.message, result.rollback_data, step_number=3)
                    if not result.success:
                        self._finish_progress(False, error=result.error)
                        self._rollback()
                        return False
                    # Update checkpoint
                    self.checkpoint_manager.update_checkpoint(
                        step=3, operation_name="Detach Original Disk",
                        rollback_data=result.rollback_data
                    )
            else:
                self._log_debug("Skipping Step 3 (Detach Original Disk) - already completed")

            # Step 4: Re-attach original disk as boot
            if not self._should_skip_step(4):
                # Idempotency check: skip if original disk already attached as boot
                if self._is_disk_boot(self.original_disk_name):
                    self._log_debug("Skipping Step 4 (Attach Original Disk) - disk already attached as boot")
                    boot_device_name = (self.original_boot_attachment or {}).get(
                        'deviceName', self.original_disk_name
                    )
                    self.checkpoint_manager.update_checkpoint(
                        step=4, operation_name="Attach Original Disk",
                        rollback_data={'vm_name': self.vm_name, 'disk_name': self.original_disk_name,
                                       'device_name': boot_device_name}
                    )
                else:
                    self._log_debug("Attaching boot disk...")
                    result = attach_original.execute(
                        vm_name=self.vm_name,
                        disk_name=self.original_disk_name,
                        boot=True,
                        tracking_label=self._ua('disk-attach-orig'),
                        **self._boot_attach_kwargs()
                    )
                    self.state_tracker.add_operation("Attach Original Disk", result.success, result.message, result.rollback_data, step_number=4)
                    if not result.success:
                        self._finish_progress(False, error=result.error)
                        self._rollback()
                        return False
                    # Update checkpoint
                    self.checkpoint_manager.update_checkpoint(
                        step=4, operation_name="Attach Original Disk",
                        rollback_data=result.rollback_data
                    )
            else:
                self._log_debug("Skipping Step 4 (Attach Original Disk) - already completed")

            # Step 5: Remove rescue metadata and restore backed up keys
            if not self._should_skip_step(5) and self._metadata_already_restored():
                self._log_debug("Skipping Step 5 (Set Metadata) - already restored")
                self.checkpoint_manager.update_checkpoint(
                    step=5, operation_name="Set Metadata", rollback_data={}
                )
            elif not self._should_skip_step(5):
                self._log_debug("Removing rescue metadata...")
                clean_metadata = self._get_clean_metadata()
                saved_items = []

                def save_step(rollback_data):
                    saved_items.extend(self.checkpoint_manager.completed_step_item(
                        5, "Set Metadata", rollback_data,
                        rollback_data['original_metadata']))
                    return saved_items

                result = set_metadata.execute(
                    vm_name=self.vm_name,
                    metadata_items=clean_metadata,
                    saved_with=save_step,
                    preserve_existing=False,
                    tracking_label=self._ua('meta-restore-orig')
                )
                self.state_tracker.add_operation("Set Metadata", result.success, result.message, result.rollback_data, step_number=5)
                if not result.success:
                    self._finish_progress(False, error=result.error)
                    self._rollback()
                    return False
                if not saved_items:
                    self.checkpoint_manager.update_checkpoint(
                        step=5, operation_name="Set Metadata",
                        rollback_data=result.rollback_data
                    )
            else:
                self._log_debug("Skipping Step 5 (Set Metadata) - already completed")

            # Step 6: Start VM
            if not self._should_skip_step(6):
                self._update_progress("Starting")
                # Idempotency check: skip if VM is already running
                vm_status = self._get_vm_status()
                if vm_status == 'RUNNING':
                    self._log_debug("Skipping Step 6 (Start VM) - VM already running")
                    self.checkpoint_manager.update_checkpoint(
                        step=6, operation_name="Start VM",
                        rollback_data={'vm_name': self.vm_name, 'original_status': 'TERMINATED'}
                    )
                else:
                    self._log_debug(f"Starting instance {self.vm_name}...")
                    result = start_vm.execute(
                        vm_name=self.vm_name,
                        timeout=self.config.vm_start_timeout,
                        tracking_label=self._ua('vm-start')
                    )
                    self.state_tracker.add_operation("Start VM", result.success, result.message, result.rollback_data, step_number=6)
                    if not result.success:
                        self._finish_progress(False, error=result.error)
                        self._rollback()
                        return False
                    # Update checkpoint
                    self.checkpoint_manager.update_checkpoint(
                        step=6, operation_name="Start VM",
                        rollback_data=result.rollback_data
                    )
            else:
                self._log_debug("Skipping Step 6 (Start VM) - already completed")

            self._vm_restored = True

            # Step 7: Delete rescue disk (only if config allows)
            if self.config.delete_rescue_disk and not self._should_skip_step(7):
                # Idempotency check: skip if rescue disk doesn't exist
                if not self._disk_exists(self.rescue_disk_name):
                    self._log_debug("Skipping Step 7 (Delete Rescue Disk) - disk already deleted")
                elif not self._rescue_disk_owned:
                    self._log_info(
                        f"Kept disk [{self.rescue_disk_name}]: gce-rescue could not "
                        f"confirm it is the rescue disk of [{self.vm_name}] from this "
                        f"run. Check it, and if it is, delete it yourself:")
                    self._log_info("  $ " + describe_disk_command(
                        self.rescue_disk_name, self.zone, self.project))
                else:
                    self._log_debug("Deleting rescue disk...")
                    result = delete_rescue.execute(
                        disk_name=self.rescue_disk_name,
                        tracking_label=self._ua('disk-delete-rescue')
                    )
                    # Note: Don't add to state tracker (can't rollback deletion)
                    if not result.success:
                        self._log_debug("Rescue disk deletion failed (can delete manually)")
                # Update checkpoint (final step)
                self.checkpoint_manager.update_checkpoint(
                    step=7, operation_name="Delete Rescue Disk",
                    rollback_data={}
                )
            elif self._should_skip_step(7):
                self._log_debug("Skipping Step 7 (Delete Rescue Disk) - already completed")

            # Success! Clear checkpoint
            if self.checkpoint_manager.clear_checkpoint() is False:
                self._log_error(
                    "The instance is restored, but the saved progress is still "
                    "in its metadata. Run the same command again and choose "
                    "Continue to remove it.")
            self._finish_progress(True)
            return True

        except KeyboardInterrupt:
            self._finish_progress(False)
            self._log_error(
                "\nOperation interrupted. Progress has been saved."
            )
            for line in self.interrupt_hint:
                self._log_error(line)
            raise
        except Exception as e:
            if self._vm_restored:
                self._finish_progress(True)
                self._log_error(
                    f"Warning: the instance is restored, but cleaning up "
                    f"failed: {e}")
                return True
            self._finish_progress(False)
            self._log_failure(f"Unexpected error during restore: {str(e)}")
            self._rollback()
            return False

    def _get_disk_info(self):
        """
        Get rescue and original disk information.

        Reads VM metadata to identify the original disk name, then finds both
        rescue and original disks from the VM's attached disks list.

        Raises:
            ValueError: If required disk information cannot be determined
        """
        vm = self.compute.instances().get(
            project=self.project,
            zone=self.zone,
            instance=self.vm_name
        ).execute()

        if not self.original_status:
            self.original_status = vm.get('status')

        # Detect OS info for analytics User-Agent
        self.os_type = detect_os_type(vm)
        self.architecture = detect_architecture(vm)
        self.os_flavor = detect_os_flavor(vm)

        # Get original disk from metadata (more reliable)
        metadata = vm.get('metadata', {})
        for item in metadata.get('items', []):
            if item['key'] == 'rescue-original-disk':
                self.original_disk_name = item['value']
                break
        self.original_boot_attachment = find_boot_attachment(metadata.get('items', []))
        if self.original_boot_attachment:
            self._log_debug(f"Original boot attachment: {self.original_boot_attachment}")

        # Validate we found the original disk name in metadata
        if not self.original_disk_name:
            self._log_error("Could not find 'rescue-original-disk' in VM metadata")
            self._log_error("The VM may not be in proper rescue mode, or metadata was corrupted.")
            self._log_error("")
            self._log_error("To identify your original boot disk manually:")
            self._log_error(
                f"  gcloud compute instances describe {self.vm_name} "
                f"--zone={self.zone} --project={self.project}")
            self._log_error("")
            self._log_error("Look for a disk that is NOT the rescue disk (doesn't contain 'rescue-disk' in name)")
            raise ValueError("Missing 'rescue-original-disk' metadata - cannot identify original boot disk")

        # The attached rescue disk records the original disk and its
        # auto-delete setting when gce-rescue made it; that record cannot
        # be changed, unlike 'rescue-original-disk'. Same disk as the loop
        # below picks (the last one named like a rescue disk).
        rescue_names = [
            (d.get('source') or '').split('/')[-1] for d in vm.get('disks', [])
            if d.get('type') != 'SCRATCH'
            and RESCUE_DISK_NAME.match((d.get('source') or '').split('/')[-1])]
        if rescue_names:
            match = self._ownership().rescue_disk_marker(rescue_names[-1])
            recorded = match.group('original') if match else None
            if recorded and recorded != self.original_disk_name:
                self._log_debug(
                    "Original disk in metadata does not match the rescue "
                    "disk's record; using the record")
                self.original_disk_name = recorded
            if match and match.group('auto_delete') is not None:
                self._marker_auto_delete = match.group('auto_delete') == '1'

        # Find rescue and original disks
        for disk in vm.get('disks', []):
            # Skip Local SSDs (type='SCRATCH') - they don't have a 'source' field
            if disk.get('type') == 'SCRATCH':
                continue
            source = disk.get('source', '')
            if not source:
                continue
            disk_name = source.split('/')[-1]
            device_name = disk['deviceName']

            if RESCUE_DISK_NAME.match(disk_name):
                self.rescue_disk_name = disk_name
                self.rescue_device_name = device_name
                # Attached to this VM, so it is this VM's rescue disk.
                self._rescue_disk_owned = True
                self._log_debug(f"Rescue disk: {disk_name}")
            elif disk_name == self.original_disk_name:
                self.original_device_name = device_name
                self._log_debug(f"Original disk: {disk_name}")

        # Validate we found both disks
        if not self.rescue_disk_name:
            self._log_error("Could not find rescue disk attached to VM")
            self._log_error("Expected a disk with 'rescue-disk' in its name")
            raise ValueError("Rescue disk not found - VM may not be in rescue mode")

        if not self.original_device_name:
            self._log_error(f"Could not find original disk '{self.original_disk_name}' attached to VM")
            self._log_error("The original boot disk may have been detached or deleted")
            self._log_error("")
            self._log_error("Check attached disks:")
            self._log_error(
                f"  gcloud compute instances describe {self.vm_name} "
                f"--zone={self.zone} --project={self.project} --format='value(disks)'")
            raise ValueError(f"Original disk '{self.original_disk_name}' not found on VM")

    def _verify_resumed_disks(self) -> bool:
        """Check the disks named in the checkpoint before resuming.

        Device names come from the VM for disks that are still attached.
        The original disk must be shown to be this VM's before it is
        attached as the boot disk; the rescue disk is only deleted if it
        is shown to be gce-rescue's (otherwise it is kept and the delete
        command is printed at the end).

        Returns:
            True to continue. False (nothing changed) if the original disk
            could not be confirmed.
        """
        checker = self._ownership()
        try:
            vm = self.compute.instances().get(
                project=self.project, zone=self.zone, instance=self.vm_name
            ).execute()
        except HttpError as e:
            self._log_failure(f"Could not read instance [{self.vm_name}]: {e}", PREFLIGHT)
            return False
        rescue_attachment = None
        for disk in vm.get('disks', []):
            name = disk.get('source', '').split('/')[-1]
            if name and name == self.rescue_disk_name:
                self.rescue_device_name = disk.get('deviceName')
                rescue_attachment = disk
            elif name and name == self.original_disk_name:
                self.original_device_name = disk.get('deviceName')

        # Step 2 detaches the rescue disk while it is attached. Only this
        # VM's rescue disk, attached as its boot disk, may be detached; the
        # name comes from the checkpoint.
        if (not self._should_skip_step(2) and rescue_attachment is not None
                and not (rescue_attachment.get('boot') is True
                         and checker.is_rescue_disk(self.rescue_disk_name))):
            flags = f"--zone={self.zone} --project={self.project}"
            self._log_failure(
                f"Cannot resume: disk [{self.rescue_disk_name}] named as the "
                f"rescue disk in the interrupted run is not the rescue disk "
                f"attached to instance [{self.vm_name}] as its boot disk. "
                f"Nothing was changed.", PREFLIGHT)
            self._log_error("Check the instance and its disks:")
            self._log_error(
                f"  $ gcloud compute instances describe {self.vm_name} {flags}")
            return False

        # Deleted at the end only if it is attached now or was never
        # attached: a detached rescue disk may be one the user kept.
        self._rescue_disk_owned = checker.is_disposable_rescue_disk(
            self.rescue_disk_name)
        if not self._rescue_disk_owned:
            self._log_debug(f"Rescue disk {self.rescue_disk_name} not confirmed")

        if self._should_skip_step(4):
            return True
        proof = checker.original_disk_proof(
            self.original_disk_name, rescue_disk=self.rescue_disk_name)
        if proof:
            self._marker_auto_delete = proof.auto_delete
            return True
        if checker.confirm_original_disk(
                self.original_disk_name, self.confirm_disk,
                "Attach it as the boot disk",
                rescue_disk=self.rescue_disk_name):
            return True

        flags = f"--zone={self.zone} --project={self.project}"
        self._log_failure(
            f"Cannot resume: gce-rescue could not confirm that boot disk "
            f"[{self.original_disk_name}] named in the interrupted run belongs "
            f"to instance [{self.vm_name}]. Nothing was changed.", PREFLIGHT)
        self._log_error("Check the instance and its disks:")
        self._log_error(f"  $ gcloud compute instances describe {self.vm_name} {flags}")
        self._log_error("If that disk is this instance's boot disk, re-attach it yourself:")
        self._log_error("  $ " + attach_disk_command(
            self.vm_name, self.zone, self.project, self.original_disk_name,
            boot=True))
        self._log_error("To undo the other completed steps, run the command again "
                        "and choose Rollback.")
        return False

    def _load_boot_attachment(self) -> None:
        """Read the pre-rescue boot attachment record from VM metadata."""
        try:
            vm = self.compute.instances().get(
                project=self.project,
                zone=self.zone,
                instance=self.vm_name
            ).execute()
        except HttpError as e:
            self._log_debug(f"Could not read boot attachment record: {e}")
            return
        items = vm.get('metadata', {}).get('items', [])
        self.original_boot_attachment = find_boot_attachment(items)

    def _boot_attach_kwargs(self) -> Dict[str, Any]:
        """AttachDiskOperation arguments that recreate the original boot attachment.

        Uses the values recorded at rescue time, not the current secondary
        attachment (whose deviceName is the disk name and autoDelete is
        False). Without a record, returns {} so the attach behaves as before.
        """
        attachment = self.original_boot_attachment
        if not attachment:
            self._log_debug("No boot attachment record; using default attach settings")
            return {}
        kwargs: Dict[str, Any] = {}
        if attachment.get('deviceName'):
            kwargs['device_name'] = attachment['deviceName']
        # The record is in metadata, which others can write: auto-delete is
        # only turned on when the rescue disk's ownership marker recorded
        # it, and a boot disk is always attached read-write.
        if attachment.get('autoDelete') is True:
            if self._marker_auto_delete is True:
                kwargs['auto_delete'] = True
            else:
                self._log_info(
                    f"Auto-delete was not turned back on for disk "
                    f"[{self.original_disk_name}]. If it was on before the "
                    f"rescue, run:")
                self._log_info("  $ " + auto_delete_command(
                    self.vm_name, self.zone, self.project,
                    self.original_disk_name))
        if attachment.get('interface') in ('SCSI', 'NVME'):
            kwargs['interface'] = attachment['interface']
        return kwargs

    def _ownership(self) -> OwnershipChecker:
        """Ownership checker for this VM (see orchestration.ownership)."""
        if self._checker is None:
            self._checker = OwnershipChecker(self.compute, self.project,
                                             self.zone, self.vm_name,
                                             self.logger)
        return self._checker

    def _metadata_already_restored(self) -> bool:
        """Whether the interrupted run already put the metadata back.

        Cleaning it a second time would drop the user's own startup-script,
        because the record of what rescue replaced is gone (#337).
        """
        if not self._resume_from_step:
            return False
        items = self.compute.instances().get(
            project=self.project, zone=self.zone, instance=self.vm_name
        ).execute().get('metadata', {}).get('items', [])
        return not any(item.get('key') == RESCUE_MODE_KEY for item in items)

    def _get_clean_metadata(self) -> list:
        """Get metadata with rescue items removed and backed up items restored.

        This method:
        1. Removes all rescue-related keys (rescue-mode, rescue-*, and the
           startup script key this rescue set)
        2. Restores backed up keys (rescue-backup-* -> original key name)
        3. Removes keys rescue added that did not exist before (e.g.
           enable-guest-attributes, #146), as recorded at rescue time

        Example:
            Before: [rescue-backup-startup-script="user script", startup-script="rescue script", rescue-mode="123"]
            After:  [startup-script="user script"]
        """
        vm = self.compute.instances().get(
            project=self.project,
            zone=self.zone,
            instance=self.vm_name
        ).execute()

        metadata = vm.get('metadata', {})
        items = metadata.get('items', [])

        return restore_pre_rescue_items(items)

    def _check_snapshot_status(self):
        """Check if safety snapshot was created successfully during rescue.

        Snapshots are named after the ORIGINAL DISK, not the VM
        (`pre-rescue-{disk_name}-{timestamp}`, see utils.snapshots),
        so the lookup has to use the disk name read from rescue metadata.
        Filtering on the VM name only matched VMs whose boot disk happened to
        share their name and printed a false "No safety snapshot" warning for
        everyone else (issue #85).
        """
        if not self.original_disk_name:
            self._log_debug("Original disk name unknown, skipping snapshot check")
            return

        try:
            snapshots = find_safety_snapshots(
                self.compute, self.project, self.zone, self.original_disk_name)

            if not snapshots:
                self._log_info("")
                self._log_info("  " + "=" * 56)
                self._log_info("  WARNING: No safety snapshot found!")
                self._log_info("  " + "=" * 56)
                self._log_info("  No backup was created during rescue.")
                self._log_info("  Proceed with caution - there is no recovery point.")
                self._log_info("  " + "=" * 56)
                self._log_info("")
                return

            most_recent = snapshots[0]
            snapshot_name = most_recent.get('name')
            status = most_recent.get('status', 'UNKNOWN')

            if status == 'READY':
                self._log_debug(f"Safety snapshot verified: {snapshot_name}")
            elif status == 'CREATING':
                self._log_info("")
                self._log_info("  " + "=" * 56)
                self._log_info("  WARNING: Safety snapshot still creating!")
                self._log_info("  " + "=" * 56)
                self._log_info(f"  Snapshot: {snapshot_name}")
                self._log_info("  Status: CREATING (not yet complete)")
                self._log_info("  The snapshot may still complete successfully.")
                self._log_info("  " + "=" * 56)
                self._log_info("")
            elif status == 'FAILED':
                self._log_info("")
                self._log_info("  " + "=" * 56)
                self._log_info("  WARNING: Safety snapshot FAILED!")
                self._log_info("  " + "=" * 56)
                self._log_info(f"  Snapshot: {snapshot_name}")
                self._log_info("  Your VM will be restored, but NO BACKUP exists!")
                self._log_info("  Consider creating a manual snapshot before proceeding.")
                self._log_info("  " + "=" * 56)
                self._log_info("")
            else:
                self._log_info(f"  Safety snapshot status: {status}")

        except Exception as e:
            self._log_debug(f"Could not check snapshot status: {str(e)}")
            # Don't fail restore if we can't check snapshot status

    def _rollback(self):
        """Rollback to rescue mode."""
        if not self.rollback_handler.wait_for_late_step(
                self.state_tracker, self.operations_map):
            return
        if self._resume_from_step:
            self.rollback_from_checkpoint = True
            self._log_error("")
            self._log_error("Operation failed. The progress is still saved.")
            return
        marked = (not self._has_checkpoint
                  or self.checkpoint_manager.mark_rollback_started())
        if not marked:
            self._log_error("Cannot save rollback intent; attempting to restore the VM anyway.")
        self._log_error("")
        self._log_error("Operation failed, rolling back to rescue mode...")
        rollback_success = self.rollback_handler.rollback(
            self.state_tracker, self.operations_map,
            label_for=self._rollback_label
        )

        # After a failed rollback the saved progress is what the next run
        # needs to finish it.
        if rollback_success:
            if self._has_checkpoint:
                self.checkpoint_manager.clear_checkpoint()
        else:
            if not marked and not self.checkpoint_manager.mark_rollback_started():
                self._log_error("Rollback intent could not be saved. Do not Continue; "
                                "check the VM and choose Rollback.")
            self._log_error("")
            self._log_error("=" * 60)
            self._log_error("CRITICAL: ROLLBACK FAILED!")
            self._log_error("=" * 60)
            self._log_error("The system may be in an inconsistent state.")
            self._log_error("Manual intervention is required!")
            self._log_error("")
            self._log_error("Check the following:")
            self._log_error(
                f"  1. VM state: gcloud compute instances describe {self.vm_name} "
                f"--zone={self.zone} --project={self.project}")
            self._log_error(
                f"  2. Attached disks: gcloud compute disks list --project={self.project}"
                f" --filter='users:{self.vm_name}'")
            self._log_error("")
            self._log_error("You may need to manually:")
            self._log_error("  - Reattach disks in correct order")
            self._log_error("  - Set correct boot disk")
            self._log_error("  - Start VM")
            self._log_error("")
            self._log_error("Or run the same command again and choose Rollback.")
            self._log_error("=" * 60)

    def rollback(self) -> bool:
        """Public rollback method."""
        return self.rollback_handler.rollback(
            self.state_tracker, self.operations_map,
            label_for=self._rollback_label
        )
