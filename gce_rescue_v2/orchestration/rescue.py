"""
GCE Rescue - Rescue Orchestrator

Coordinates the rescue workflow:
1. Validates (credentials, permissions, VM state)
2. Detects OS type (Linux or Windows)
3. Executes operations in sequence
4. Tracks state
5. Rolls back on failure
"""

import secrets
import time
import uuid
from typing import List, Optional

from ..core.config import RescueConfig, OS_TYPE_WINDOWS, OS_TYPE_LINUX, build_user_agent
from .compose import (
    FIXES_ENDED_MARKER, REPAIR_RESULT_MARKER, compose_startup_script,
    compose_startup_script_windows, strip_shebang,
)
from ..utils.command_result import PREFLIGHT, current_result
from ..utils.os_detection import (
    detect_os_type, get_os_display_name, detect_architecture, ARCH_ARM64,
    get_rescue_disk_type, detect_os_flavor, detect_boot_mode
)
from ..utils.safe_text import safe_text
from ..validators import (
    ValidationRunner,
    CredentialsValidator,
    IAMPermissionsValidator,
    VMStateValidator
)
from ..operations import (
    StopVMOperation,
    CreateDiskOperation,
    DetachDiskOperation,
    AttachDiskOperation,
    SetMetadataOperation,
    StartVMOperation,
    CreateSnapshotOperation,
    VerifyStartupOperation,
    ResizeDiskOperation
)
from ..operations.set_metadata import (
    RESCUE_BOOT_ATTACHMENT_KEY,
    WINDOWS_KEYS_KEY,
    capture_boot_attachment,
    encode_boot_attachment,
)
from .state import StateTracker
from .rollback import RollbackHandler
from .checkpoint import CheckpointManager, CheckpointData, boot_disk_info
from .ownership import (
    RESCUE_DISK_NAME, OwnershipChecker, attach_disk_command,
    rescue_disk_description, snapshot_description,
)

# User-Agent step of each rescue operation (the tracking_label passed to its
# execute()), keyed by its operations_map name. Rollback calls are tagged
# step/rollback-<step>.
RESCUE_ROLLBACK_STEPS = {
    "Stop VM": 'vm-stop',
    "Detach Boot Disk": 'disk-detach-orig',
    "Create Snapshot": 'disk-snapshot',
    "Create Rescue Disk": 'disk-create-rescue',
    "Attach Rescue Disk": 'disk-attach-rescue',
    "Set Metadata": 'meta-set-rescue-keys',
    "Start VM": 'vm-start',
    "Attach Original Disk": 'disk-attach-orig',
}


class RescueOrchestrator:
    """
    Orchestrates the rescue workflow.

    This coordinates all the steps:
    1. Pre-flight validation
    2. Stop VM
    3. Create rescue disk
    4. Detach boot disk
    5. Attach rescue disk as boot
    6. Set rescue metadata
    7. Start VM in rescue mode
    8. Re-attach original disk as secondary

    If anything fails, automatically rolls back to original state.

    Example:
        orchestrator = RescueOrchestrator(
            compute=compute,
            project=project,
            zone=zone,
            vm_name='my-vm',
            config=config,
            logger=logger
        )

        # Validate
        if not orchestrator.validate():
            return False

        # Execute
        if not orchestrator.execute():
            return False
    """

    def __init__(self, compute, project: str, zone: str, vm_name: str,
                 config: RescueConfig = None, logger=None, log_file: str = None,
                 startup_script_override: str = None, suppress_progress: bool = False,
                 progress_callback=None, session_id: str = None, mode: str = None,
                 fix_label: Optional[str] = None,
                 interrupt_hint: Optional[List[str]] = None):
        """
        Initialize rescue orchestrator.

        Args:
            compute: GCP compute client
            project: GCP project ID
            zone: GCP zone
            vm_name: Name of VM to rescue
            config: Optional rescue configuration
            logger: Optional logger
            log_file: Log file path of this session
            startup_script_override: Custom startup script (replaces default)
            suppress_progress: Suppress progress spinner (for embedding in repair)
            progress_callback: Optional callback(phase_label) invoked on each step
            session_id: Analytics session UUID (12-char hex)
            mode: Execution mode ('interactive' or 'auto')
            fix_label: Fix set of the repair run this rescue belongs to
                (fix/ in the User-Agent); None outside repair.
            interrupt_hint: Lines printed after Ctrl+C, saying how to go on.
                Set by repair, whose own run cannot resume this one.
        """
        self.compute = compute
        self.project = project
        self.zone = zone
        self.vm_name = vm_name
        self.config = config or RescueConfig()
        self.logger = logger
        self.log_file = log_file
        self._startup_script_override = startup_script_override
        # Per-session completion token for the guest-attribute signal. Guest
        # attributes persist across stop/start/restore and cannot be cleared
        # from outside the VM, so a bare COMPLETE left by a PREVIOUS rescue
        # of this VM would make verification succeed instantly - before this
        # session's startup script (and any embedded fixes) ran. The startup
        # script writes this token; verification only accepts this token.
        self._completion_token = f"COMPLETE-{uuid.uuid4().hex[:12]}"
        self._suppress_progress = suppress_progress
        self._progress_callback = progress_callback
        self.session_id = session_id
        self.mode = mode
        self.fix_label = fix_label
        self.interrupt_hint = interrupt_hint or [
            "Run the same command again to resume or rollback."
        ]

        # State tracking
        self.state_tracker = StateTracker()
        self.rollback_handler = RollbackHandler(logger)
        self.operations_map = {}

        # Store original disk info
        self.original_disk_name = None
        self.original_device_name = None
        # Original boot attachment (deviceName, autoDelete, mode, interface),
        # saved to metadata so restore can re-attach the disk unchanged (#170)
        self.original_boot_attachment = None

        # OS and architecture detection (will be set during execution)
        self.os_type = None
        self.architecture = None
        self.os_flavor = None
        # Firmware of the ORIGINAL boot disk (uefi/bios/unknown), read from
        # the instance before the disk swap; exported to --fix-script runs.
        self.boot_mode = None
        self.vm_info = None
        self.original_disk_size_gb = None

        # Windows rescue credentials (generated for RDP access)

        # Verification status (set after startup verification)
        self.verification_succeeded = None
        self.verification_result = None  # Full OperationResult (timeout details, etc.)
        # Why the affected disk could not be mounted, None if it was mounted
        # or if that is not known (timeout)
        self.mount_error = None
        # How the custom fix script ended: 'completed', 'failed' (the reason
        # is in fix_script_error) or 'unknown'. None if it did not run or
        # may still be running.
        self.fix_script_status = None
        self.fix_script_error = None

        # Snapshot name (None if there is no usable snapshot)
        self.snapshot_name = None
        # Shown to the user when there is no snapshot, or none that is ready
        self.snapshot_warning = None

        # Rescue disk name (set during execution)
        self.rescue_disk_name = None

        # Progress tracking for spinner with phases
        import threading
        self._spinner_thread = None
        self._spinner_stop = False
        self._is_debug_mode = False
        self._progress_started = False
        self._progress_phases = []
        self._progress_lock = threading.Lock()
        self._total_steps = 5  # Stopping, Snapshotting, Creating rescue disk, Starting, Attaching

        # Checkpoint manager for resumable operations
        self.checkpoint_manager = CheckpointManager(
            compute, project, zone, vm_name, logger
        )

        # Resume state (set when resuming from checkpoint)
        self._resume_from_step = 0  # 0 = fresh start, >0 = resume from this step
        self._resumed_context = None  # Context from checkpoint
        # VM status before the rescue; a resumed run finds the VM stopped.
        self.original_status = None
        # Resumed run that finds the boot disk detached, but not saved.
        self._boot_disk_already_detached = False
        # A resumed run failed: undo it from the saved progress, which also
        # has the steps of the runs before it.
        self.rollback_from_checkpoint = False
        # Asks the operator about a disk named in the checkpoint that
        # cannot be shown to be this VM's (set by the CLI when resuming
        # interactively). None: such a resume stops instead.
        self.confirm_disk = None
        self._original_unproven = False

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
            # Step 1: Stopping, Step 3: Snapshotting, Step 4: Creating rescue disk,
            # Step 7: Starting, Step 9: Attaching affected disk
            step_to_phase = {
                1: "Stopping",
                3: "Snapshotting",
                4: "Creating rescue disk",
                7: "Starting",
                9: "Attaching affected disk"
            }
            for step in sorted(step_to_phase.keys()):
                if step <= self._resume_from_step:
                    self._progress_phases.append(step_to_phase[step])

        if not self._is_debug_mode:
            # Print header line
            sys.stdout.write(f"Rescuing instance [{self.vm_name}]:\n")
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
            self.logger.debug(f"[Rescue] {message}", stacklevel=2)

    def _log_error(self, message: str):
        """Log error message."""
        if self.logger:
            self.logger.error(message)

    def _log_failure(self, message: str, step: Optional[str] = None):
        """Log the reason why the command fails, and keep it for the result."""
        self._log_error(message)
        current_result().record_error(message, step)

    def _create_tracked_compute(self, user_agent: str):
        """Wrap self.compute with a custom User-Agent header for analytics.

        Mirrors BaseOperation._create_tracked_client; kept here so the
        orchestrator can tag its own (non-operation) API calls.
        """
        try:
            from googleapiclient import discovery
            import google_auth_httplib2
            import httplib2
            from ..core.auth import RetryingHttpRequest

            if not isinstance(getattr(self.compute, '_http', None),
                              google_auth_httplib2.AuthorizedHttp):
                return self.compute  # likely a test mock — no wrapping

            credentials = self.compute._http.credentials

            def _request_builder(http, *args, **kwargs):
                headers = kwargs.setdefault('headers', {})
                headers['user-agent'] = user_agent
                auth_http = google_auth_httplib2.AuthorizedHttp(
                    credentials, http=httplib2.Http()
                )
                return RetryingHttpRequest(auth_http, *args, **kwargs)

            return discovery.build(
                'compute', 'v1', credentials=credentials,
                cache_discovery=False, requestBuilder=_request_builder
            )
        except Exception:
            return self.compute

    def _rollback_label(self, operation_name: str) -> str:
        """User-Agent for rolling back one operation of this rescue.

        Same fields as the forward call, with step/rollback-<step>, so a
        session's rollback shows up in usage tracking.
        """
        step = RESCUE_ROLLBACK_STEPS.get(
            operation_name, operation_name.lower().replace(' ', '-')
        )
        return self._ua(f'rollback-{step}')

    def _ua(self, step: str) -> str:
        """Build User-Agent string for the given step."""
        return build_user_agent(
            session_id=self.session_id, command='rescue',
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
            self.original_disk_name = self._resumed_context.get('original_disk_name')
            self.original_device_name = self._resumed_context.get('original_device_name')
            self.original_boot_attachment = self._resumed_context.get('original_boot_attachment')
            self.rescue_disk_name = self._resumed_context.get('rescue_disk_name')
            self.os_type = self._resumed_context.get('os_type')
            self.architecture = self._resumed_context.get('architecture')
            self.original_status = self._resumed_context.get('original_status')
            self.original_disk_size_gb = self._resumed_context.get(
                'original_disk_size_gb',
                self._resumed_context.get('previous_size_gb')
            )
            # If saving the snapshot step failed, it was saved with the next
            # one, but its name is not in the context.
            for op in checkpoint.completed_operations:
                if op.name == "Create Snapshot":
                    self._resumed_context.setdefault(
                        'snapshot_name', op.rollback_data.get('snapshot_name'))

        self._log_debug(f"Resume state set: continuing from step {self._resume_from_step + 1}")

    def _should_skip_step(self, step: int) -> bool:
        """Check if a step should be skipped (already completed in previous session)."""
        return step <= self._resume_from_step

    def _is_disk_attached(self, disk_name: str) -> bool:
        """Check if a disk is already attached to the VM."""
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

    @staticmethod
    def fetch_custom_image(compute, image_url: str) -> dict:
        """Look up a custom rescue image and return its full metadata dict.

        Accepts two URL forms:
            projects/PROJECT/global/images/IMAGE
            projects/PROJECT/global/images/family/FAMILY

        Returns:
            The image resource dict (includes diskSizeGb, guestOsFeatures,
            licenses, architecture, etc.).

        Raises:
            ValueError: If the URL cannot be parsed into a known form.
            HttpError: If the API call fails (image not found, no permission, etc.).
        """
        _format_error = (
            f"Unrecognized rescue image URL format: {image_url}\n"
            "Expected:\n"
            "  projects/PROJECT/global/images/IMAGE\n"
            "  projects/PROJECT/global/images/family/FAMILY"
        )

        parts = image_url.split('/')
        # Just enough validation to know which API endpoint to call
        try:
            if parts[0] != 'projects' or parts[2] != 'global' or parts[3] != 'images':
                raise ValueError(_format_error)
        except IndexError:
            raise ValueError(_format_error)

        project = parts[1]

        if len(parts) == 6 and parts[4] == 'family':
            return compute.images().getFromFamily(
                project=project, family=parts[5]
            ).execute()
        elif len(parts) == 5:
            return compute.images().get(
                project=project, image=parts[4]
            ).execute()
        else:
            raise ValueError(_format_error)

    @staticmethod
    def get_custom_image_disk_size(compute, image_url: str) -> int:
        """Look up minimum disk size required by a custom rescue image.

        Thin wrapper over fetch_custom_image for callers that only need size.
        """
        return int(
            RescueOrchestrator.fetch_custom_image(compute, image_url)
            .get('diskSizeGb', 0)
        )

    @staticmethod
    def get_custom_image_os(image: dict) -> str:
        """Return 'windows' or 'linux' for an image resource dict.

        Detection (most reliable first):
            - guestOsFeatures contains type='WINDOWS' -> windows
            - licenses contains 'windows-' substring -> windows
            - otherwise -> linux
        """
        features = image.get('guestOsFeatures') or []
        if any((f.get('type') or '') == 'WINDOWS' for f in features):
            return OS_TYPE_WINDOWS
        licenses = image.get('licenses') or []
        if any('windows' in (lic or '').lower() for lic in licenses):
            return OS_TYPE_WINDOWS
        return OS_TYPE_LINUX

    @staticmethod
    def get_custom_image_architecture(image: dict) -> str:
        """Return 'x86_64' or 'arm64' for an image resource dict.

        Reads the explicit `architecture` field (GCP populates this for
        ARM64 images). Defaults to x86_64 when unset/unknown.
        """
        arch = (image.get('architecture') or '').upper()
        if arch == 'ARM64':
            return 'arm64'
        return 'x86_64'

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
        ctx = {
            'vm_name': self.vm_name,
            'zone': self.zone,
            'original_disk_name': self.original_disk_name,
            'original_device_name': self.original_device_name,
            'rescue_disk_name': self.rescue_disk_name,
            'os_type': self.os_type,
            'architecture': self.architecture,
        }
        if self.original_status:
            ctx['original_status'] = self.original_status
        if self.original_disk_size_gb is not None:
            ctx['original_disk_size_gb'] = self.original_disk_size_gb
        if self.original_boot_attachment:
            ctx['original_boot_attachment'] = self.original_boot_attachment
        return ctx

    def validate(self) -> bool:
        """
        Run pre-flight validation.

        Checks:
        - Credentials
        - IAM permissions
        - VM state
        - Local SSD warning (requires --force)

        Returns:
            True if all validations passed
        """

        self._log_debug("Creating validation runner")

        # Validate a custom fix script's pre-mount markers BEFORE any VM
        # mutation: composition happens at step 6 (VM already stopped, disks
        # swapped), and a malformed block failing there strands the VM in a
        # half-rescued state for a purely textual error.
        if self.config.fix_script:
            from .compose import extract_premount_blocks
            try:
                extract_premount_blocks(strip_shebang(self.config.fix_script))
            except ValueError as e:
                self._log_failure(f"Invalid --fix-script: {e}", PREFLIGHT)
                return False

        runner = ValidationRunner()

        # Add validators with tracking labels
        runner.add(CredentialsValidator(self.compute, self.project, self.zone))
        runner.add(IAMPermissionsValidator(self.compute, self.project, self.zone, self.vm_name, tracking_label=self._ua('val-iam'), check_resize=bool(self.config.resize_disk_gb)))
        vm_validator = VMStateValidator(self.compute, self.project, self.zone, self.vm_name, tracking_label=self._ua('val-vm-state'))
        runner.add(vm_validator)

        # Run validations
        results = runner.run_all(self.logger)

        if not results.all_passed():
            results.print_failures()
            return False

        # Check for Local SSDs (after validation passes)
        # Store in instance for CLI to access during confirmation
        vm_result = results.get_result("VM State")
        if vm_result and vm_result.details.get("has_local_ssd"):
            self.has_local_ssd = True
            self.local_ssds = vm_result.details.get("local_ssds", [])
        else:
            self.has_local_ssd = False
            self.local_ssds = []

        self._log_debug("All validations passed")
        return True

    def execute(self) -> bool:
        """
        Execute the rescue workflow.

        Returns:
            True if the VM is in rescue mode, False if failed. mount_error
            and fix_script_status say what happened inside the rescue VM.
        """

        self._log_debug(f"Rescuing instance '{self.vm_name}'...")
        self._log_debug(f"Config: {self.config}")

        # Total internal steps for checkpoint tracking
        total_checkpoint_steps = 9  # Stop, Detach, Snapshot, CreateDisk, AttachRescue, SetMeta, Start, AttachOrig, Verify

        try:
            # Get original disk info from the VM unless it was already
            # detached in the interrupted run. The checkpoint copy is only
            # used when the VM can no longer tell us.
            if (not self._resume_from_step or not self.original_disk_name
                    or not self._should_skip_step(2)):
                self._get_original_disk_info()

            # Names from a checkpoint must be shown to belong to this VM
            # before anything is attached (see orchestration.ownership).
            # Before the progress display starts: this may ask the operator.
            if self._resume_from_step and not self._verify_resumed_disks():
                return False

            # Initialize progress display
            self._init_progress()

            # Generate rescue disk name if not resuming
            new_rescue_disk = not self._resume_from_step or not self.rescue_disk_name
            if new_rescue_disk:
                # The random digits keep rescues that start in the same second
                # apart. Only digits: see RESCUE_DISK_NAME in ownership.
                rescue_disk_name = (f"rescue-disk-{int(time.time())}"
                                    f"{secrets.randbelow(10**6):06d}")
                self.rescue_disk_name = rescue_disk_name
            else:
                rescue_disk_name = self.rescue_disk_name
            self._log_debug(f"Rescue disk name: {rescue_disk_name}")

            # Create initial checkpoint if not resuming
            if not self._resume_from_step:
                self.checkpoint_manager.create_checkpoint(
                    operation_type='rescue',
                    total_steps=total_checkpoint_steps,
                    context=self._get_checkpoint_context()
                )

            # Create operations (in execution order)
            stop_vm = StopVMOperation(self.compute, self.project, self.zone, self.logger)
            detach_boot = DetachDiskOperation(self.compute, self.project, self.zone, self.logger)
            create_snapshot = CreateSnapshotOperation(self.compute, self.project, self.zone, self.logger)
            create_disk = CreateDiskOperation(self.compute, self.project, self.zone, self.logger)
            attach_rescue = AttachDiskOperation(self.compute, self.project, self.zone, self.logger)
            set_metadata = SetMetadataOperation(self.compute, self.project, self.zone, self.logger)
            start_vm = StartVMOperation(self.compute, self.project, self.zone, self.logger)
            attach_original = AttachDiskOperation(self.compute, self.project, self.zone, self.logger)

            # Build operations map for rollback (in execution order)
            self.operations_map = {
                "Stop VM": stop_vm,
                "Detach Boot Disk": detach_boot,
                "Create Snapshot": create_snapshot,
                "Create Rescue Disk": create_disk,
                "Attach Rescue Disk": attach_rescue,
                "Set Metadata": set_metadata,
                "Start VM": start_vm,
                "Attach Original Disk": attach_original
            }

            # Step 1: Stop VM
            if not self._should_skip_step(1):
                self._update_progress("Stopping")
                self._log_debug(f"Stopping instance {self.vm_name}...")
                result = stop_vm.execute(
                    vm_name=self.vm_name,
                    timeout=self.config.vm_stop_timeout,
                    discard_local_ssd=self.config.force,
                    tracking_label=self._ua('vm-stop')
                )
                if self._resumed_context and self.original_status and result.rollback_data:
                    result.rollback_data['original_status'] = self.original_status
                self.state_tracker.add_operation("Stop VM", result.success, result.message, result.rollback_data, step_number=1)
                if not result.success:
                    self._finish_progress(False, error=result.error)
                    self._rollback()
                    return False
                # Update checkpoint after successful step
                self.checkpoint_manager.update_checkpoint(
                    step=1, operation_name="Stop VM",
                    rollback_data=result.rollback_data,
                    context_updates=self._get_checkpoint_context()
                )
            else:
                self._log_debug("Skipping Step 1 (Stop VM) - already completed")

            # Step 2: Detach boot disk
            if self._boot_disk_already_detached:
                self._log_debug("Skipping Step 2 (Detach Boot Disk) - disk already detached")
                self.checkpoint_manager.update_checkpoint(
                    step=2, operation_name="Detach Boot Disk",
                    rollback_data={
                        'vm_name': self.vm_name,
                        'disk_info': boot_disk_info(
                            self._get_checkpoint_context(), self.project,
                            self.zone)
                    }
                )
            elif not self._should_skip_step(2):
                self._log_debug("Detaching boot disk...")
                result = detach_boot.execute(
                    vm_name=self.vm_name,
                    device_name=self.original_device_name,
                    tracking_label=self._ua('disk-detach-orig')
                )
                self.state_tracker.add_operation("Detach Boot Disk", result.success, result.message, result.rollback_data, step_number=2)
                if not result.success:
                    self._finish_progress(False, error=result.error)
                    self._rollback()
                    return False
                # Update checkpoint
                self.checkpoint_manager.update_checkpoint(
                    step=2, operation_name="Detach Boot Disk",
                    rollback_data=result.rollback_data
                )
            else:
                self._log_debug("Skipping Step 2 (Detach Boot Disk) - already completed")

            # Step 3: Create safety snapshot
            pending_snapshot_name = None
            if self.config.create_snapshot and not self._should_skip_step(3):
                self._update_progress("Snapshotting")
                self._log_debug("Creating snapshot...")
                result = create_snapshot.execute(
                    disk_name=self.original_disk_name,
                    snapshot_name=None,
                    description=snapshot_description(
                        self.vm_name,
                        None if self._original_unproven
                        else self._instance_id(),
                        self._original_auto_delete()),
                    timeout=self.config.snapshot_timeout,
                    wait=not self.config.async_snapshot,
                    tracking_label=self._ua('disk-snapshot')
                )
                self.state_tracker.add_operation("Create Snapshot", result.success, result.message, result.rollback_data, step_number=3)

                if not result.success:
                    self._no_snapshot(result.message)
                    if self.config.require_snapshot:
                        self._finish_progress(False, error=result.error)
                        self._rollback()
                        return False
                else:
                    pending_snapshot_name = result.rollback_data.get('snapshot_name')
                    self.snapshot_name = pending_snapshot_name  # Store for output
                    # Update checkpoint
                    self.checkpoint_manager.update_checkpoint(
                        step=3, operation_name="Create Snapshot",
                        rollback_data=result.rollback_data,
                        context_updates={'snapshot_name': pending_snapshot_name}
                    )
            elif self._should_skip_step(3):
                self._log_debug("Skipping Step 3 (Create Snapshot) - already completed")
                # Restore snapshot name from context if resuming
                if self._resumed_context:
                    pending_snapshot_name = self._resumed_context.get('snapshot_name')
                    self.snapshot_name = pending_snapshot_name
                    if self.config.create_snapshot and not self.snapshot_name:
                        self._no_snapshot(
                            "The interrupted run did not create one")

            # Step 4: Create rescue disk
            if not self._should_skip_step(4):
                self._update_progress("Creating rescue disk")
                # Idempotency check: skip if rescue disk already exists. Only
                # when resuming: a disk this run did not create is never used
                # (creating it then fails, and the rescue rolls back).
                if not new_rescue_disk and self._disk_exists(rescue_disk_name):
                    self._log_debug("Skipping Step 4 (Create Rescue Disk) - disk already exists")
                    # Update checkpoint to record this step as done
                    self.checkpoint_manager.update_checkpoint(
                        step=4, operation_name="Create Rescue Disk",
                        rollback_data={'disk_name': rescue_disk_name},
                        context_updates={'rescue_disk_name': rescue_disk_name}
                    )
                else:
                    if self.config.custom_rescue_image:
                        # User-supplied image URL (overrides OS/arch auto-selection)
                        source_image = self.config.custom_rescue_image
                        # Prefer CLI-pre-resolved size; fall back to lookup if absent
                        # (defensive for direct API users who skipped the CLI pre-flight).
                        if self.config.custom_rescue_image_size_gb is not None:
                            image_required_gb = self.config.custom_rescue_image_size_gb
                        else:
                            # Direct-API path: tag lookup so analytics can
                            # distinguish from CLI-driven preflight.
                            tracked = self._create_tracked_compute(
                                self._ua('image-lookup-custom')
                            )
                            try:
                                image_required_gb = self.get_custom_image_disk_size(
                                    tracked, source_image
                                )
                            except ValueError as e:
                                self._log_failure(str(e), "Create Rescue Disk")
                                self._finish_progress(False)
                                self._rollback()
                                return False
                            except Exception as e:
                                self._log_failure(f"Failed to inspect custom rescue image: {e}",
                                                  "Create Rescue Disk")
                                self._finish_progress(False)
                                self._rollback()
                                return False
                        rescue_disk_size = max(image_required_gb, self.config.rescue_disk_size_gb)
                        self._log_debug(
                            f"Creating rescue disk ({rescue_disk_size}GB, custom image: {source_image}, "
                            f"image requires {image_required_gb}GB)..."
                        )
                    elif self.os_type == OS_TYPE_WINDOWS:
                        rescue_image_project = self.config.windows_rescue_image_project
                        rescue_image_family = self._select_windows_rescue_family()
                        rescue_disk_size = self.config.windows_rescue_disk_size_gb
                        source_image = f'projects/{rescue_image_project}/global/images/family/{rescue_image_family}'
                        self._log_debug(f"Creating rescue disk ({rescue_disk_size}GB, {rescue_image_family})...")
                    elif self.architecture == ARCH_ARM64:
                        # ARM64 Linux (T2A instances)
                        rescue_image_project = self.config.arm64_rescue_image_project
                        rescue_image_family = self.config.arm64_rescue_image_family
                        rescue_disk_size = self.config.rescue_disk_size_gb
                        source_image = f'projects/{rescue_image_project}/global/images/family/{rescue_image_family}'
                        self._log_debug(f"Creating rescue disk ({rescue_disk_size}GB, {rescue_image_family})...")
                    else:
                        # x86_64 Linux (default)
                        rescue_image_project = self.config.rescue_image_project
                        rescue_image_family = self.config.rescue_image_family
                        rescue_disk_size = self.config.rescue_disk_size_gb
                        source_image = f'projects/{rescue_image_project}/global/images/family/{rescue_image_family}'
                        self._log_debug(f"Creating rescue disk ({rescue_disk_size}GB, {rescue_image_family})...")

                    result = create_disk.execute(
                        disk_name=rescue_disk_name,
                        size_gb=rescue_disk_size,
                        disk_type=self.config.rescue_disk_type,
                        source_image=source_image,
                        timeout=self.config.disk_create_timeout,
                        tracking_label=self._ua('disk-create-rescue'),
                        description=rescue_disk_description(
                            self._instance_id(),
                            None if self._original_unproven
                            else self.original_disk_name,
                            self._original_auto_delete())
                    )
                    self.state_tracker.add_operation("Create Rescue Disk", result.success, result.message, result.rollback_data, step_number=4)
                    if not result.success:
                        self._finish_progress(False, error=result.error)
                        self._rollback()
                        return False
                    # Update checkpoint
                    self.checkpoint_manager.update_checkpoint(
                        step=4, operation_name="Create Rescue Disk",
                        rollback_data=result.rollback_data,
                        context_updates={'rescue_disk_name': rescue_disk_name}
                    )
            else:
                self._log_debug("Skipping Step 4 (Create Rescue Disk) - already completed")

            # Step 5: Attach rescue disk as boot
            if not self._should_skip_step(5):
                # Idempotency check: skip if rescue disk already attached
                if self._is_disk_attached(rescue_disk_name):
                    self._log_debug("Skipping Step 5 (Attach Rescue Disk) - disk already attached")
                    # Update checkpoint to record this step as done
                    self.checkpoint_manager.update_checkpoint(
                        step=5, operation_name="Attach Rescue Disk",
                        rollback_data={'vm_name': self.vm_name, 'disk_name': rescue_disk_name,
                                       'device_name': rescue_disk_name}
                    )
                else:
                    self._log_debug("Attaching rescue disk as boot...")
                    result = attach_rescue.execute(
                        vm_name=self.vm_name,
                        disk_name=rescue_disk_name,
                        boot=True,
                        tracking_label=self._ua('disk-attach-rescue')
                    )
                    self.state_tracker.add_operation("Attach Rescue Disk", result.success, result.message, result.rollback_data, step_number=5)
                    if not result.success:
                        self._finish_progress(False, error=result.error)
                        self._rollback()
                        return False
                    # Update checkpoint
                    self.checkpoint_manager.update_checkpoint(
                        step=5, operation_name="Attach Rescue Disk",
                        rollback_data=result.rollback_data
                    )
            else:
                self._log_debug("Skipping Step 5 (Attach Rescue Disk) - already completed")

            # Step 6: Set rescue metadata
            if not self._should_skip_step(6):
                self._log_debug("Setting rescue metadata...")
                startup_script = self._generate_startup_script()
                # Session-scope the guest-attribute completion signal. Done
                # here (not in _generate_startup_script) so it also covers
                # startup_script_override payloads composed by the repair
                # orchestrator, which pass the placeholder through.
                startup_script = startup_script.replace(
                    'SESSION_ID_PLACEHOLDER', self._completion_token
                )

                if self.os_type == OS_TYPE_WINDOWS:
                    script_key = 'windows-startup-script-ps1'
                else:
                    script_key = 'startup-script'

                metadata_items = [
                    {'key': script_key, 'value': startup_script},
                    {'key': 'rescue-mode', 'value': str(int(time.time()))},
                    {'key': 'rescue-original-disk', 'value': self.original_disk_name},
                    {'key': 'rescue-os-type', 'value': self.os_type},
                    # Let the guest write a guest attribute on completion, which
                    # the orchestrator polls as a reliable alternative to the
                    # serial-console marker (serial can drop the script's final
                    # output burst before the process exits). SetMetadata
                    # records the key's pre-rescue state (value or absence)
                    # so restore can put it back exactly (#146).
                    {'key': 'enable-guest-attributes', 'value': 'TRUE'},
                ]
                if self.original_boot_attachment:
                    metadata_items.append({
                        'key': RESCUE_BOOT_ATTACHMENT_KEY,
                        'value': encode_boot_attachment(self.original_boot_attachment),
                    })
                saved_items = []

                def save_step(rollback_data):
                    saved_items.extend(self.checkpoint_manager.completed_step_item(
                        6, "Set Metadata", rollback_data,
                        rollback_data['original_metadata']))
                    return saved_items

                result = set_metadata.execute(
                    vm_name=self.vm_name,
                    metadata_items=metadata_items,
                    saved_with=save_step,
                    tracking_label=self._ua('meta-set-rescue-keys'),
                    # RDP access adds a rescue_admin key; restore must
                    # put windows-keys back as it was before rescue.
                    record_keys=([WINDOWS_KEYS_KEY]
                                 if self.os_type == OS_TYPE_WINDOWS else ())
                )
                self.state_tracker.add_operation("Set Metadata", result.success, result.message, result.rollback_data, step_number=6)
                if not result.success:
                    self._finish_progress(False, error=result.error)
                    self._rollback()
                    return False
                if not saved_items:
                    self.checkpoint_manager.update_checkpoint(
                        step=6, operation_name="Set Metadata",
                        rollback_data=result.rollback_data
                    )
            else:
                self._log_debug("Skipping Step 6 (Set Metadata) - already completed")

            # Step 7: Start VM in rescue mode
            if not self._should_skip_step(7):
                self._update_progress("Starting")
                # Idempotency check: skip if VM is already running
                vm_status = self._get_vm_status()
                if vm_status == 'RUNNING':
                    self._log_debug("Skipping Step 7 (Start VM) - VM already running")
                    # Update checkpoint to record this step as done
                    self.checkpoint_manager.update_checkpoint(
                        step=7, operation_name="Start VM",
                        rollback_data={'vm_name': self.vm_name, 'original_status': 'TERMINATED'}
                    )
                else:
                    self._log_debug(f"Starting instance {self.vm_name}...")
                    result = start_vm.execute(
                        vm_name=self.vm_name,
                        timeout=self.config.vm_start_timeout,
                        tracking_label=self._ua('vm-start')
                    )
                    self.state_tracker.add_operation("Start VM", result.success, result.message, result.rollback_data, step_number=7)
                    if not result.success:
                        self._finish_progress(False, error=result.error)
                        self._rollback()
                        return False
                    # Update checkpoint
                    self.checkpoint_manager.update_checkpoint(
                        step=7, operation_name="Start VM",
                        rollback_data=result.rollback_data
                    )
            else:
                self._log_debug("Skipping Step 7 (Start VM) - already completed")

            # Wait for snapshot completion (if async mode) - not a numbered step
            if pending_snapshot_name and self.config.async_snapshot:
                self._log_debug("Waiting for async snapshot to complete...")
                result = create_snapshot.wait_until_ready(
                    pending_snapshot_name, self.original_disk_name,
                    self.config.snapshot_timeout
                )
                if not result.success:
                    if result.details['timed_out']:
                        self.snapshot_warning = result.message
                    else:
                        self._no_snapshot(result.message)
                    if self.config.require_snapshot:
                        current_result().record_error(result.message, "Create Snapshot")
                        self._finish_progress(False, error=result.error)
                        self._rollback()
                        return False

            # Resize original boot disk if requested (e.g. disk_full repair)
            # Runs after the safety snapshot is ready and before attaching the
            # original disk as secondary to the rescue VM, so the rescue VM
            # immediately sees the expanded block device capacity.
            if (getattr(self.config, 'resize_disk_gb', None)
                    and self.config.resize_disk_gb > 0
                    and not self._should_skip_step(8)):
                self._log_debug(
                    f"Resizing original boot disk {self.original_disk_name} "
                    f"(+{self.config.resize_disk_gb}GB)..."
                )
                resize_disk = ResizeDiskOperation(
                    self.compute, self.project, self.zone, self.logger
                )
                resize_res = resize_disk.execute(
                    disk_name=self.original_disk_name,
                    add_gb=self.config.resize_disk_gb,
                    expected_previous_size_gb=self.original_disk_size_gb,
                    vm_name=self.vm_name,
                    timeout=self.config.operation_timeout,
                    tracking_label=self._ua('disk-resize-orig')
                )
                if not resize_res.success:
                    current_result().record_error(resize_res.message, "Resize Disk")
                    self._finish_progress(False, error=resize_res.error)
                    self._rollback()
                    return False
                if resize_res.rollback_data:
                    self.original_disk_size_gb = resize_res.rollback_data.get(
                        'previous_size_gb', self.original_disk_size_gb
                    )

            # Step 8: Re-attach original disk as secondary
            if not self._should_skip_step(8):
                # Idempotency check: skip if original disk already attached
                if self._is_disk_attached(self.original_disk_name):
                    self._log_debug("Skipping Step 8 (Attach Original Disk) - disk already attached")
                    # Update checkpoint to record this step as done
                    self.checkpoint_manager.update_checkpoint(
                        step=8, operation_name="Attach Original Disk",
                        rollback_data={'vm_name': self.vm_name, 'disk_name': self.original_disk_name,
                                       'device_name': self.original_disk_name}
                    )
                else:
                    self._log_debug("Attaching original boot disk as secondary...")
                    time.sleep(5)  # Brief wait for VM stability
                    result = attach_original.execute(
                        vm_name=self.vm_name,
                        disk_name=self.original_disk_name,
                        boot=False,
                        tracking_label=self._ua('disk-attach-orig')
                    )
                    self.state_tracker.add_operation("Attach Original Disk", result.success, result.message, result.rollback_data, step_number=8)
                    if not result.success:
                        self._finish_progress(False, error=result.error)
                        self._rollback()
                        return False
                    # Update checkpoint
                    self.checkpoint_manager.update_checkpoint(
                        step=8, operation_name="Attach Original Disk",
                        rollback_data=result.rollback_data
                    )
            else:
                self._log_debug("Skipping Step 8 (Attach Original Disk) - already completed")

            # Step 9: Verify startup script completion (disk mounting)
            if not self._should_skip_step(9):
                self._update_progress("Attaching affected disk")
                self._log_debug("Verifying startup script...")
                verify_startup = VerifyStartupOperation(self.compute, self.project, self.zone, self.logger)
                # expected_completion_value: only THIS session's token counts
                # (stale guest attributes from previous rescues must not).
                # If a resumed session re-runs step 9 with a fresh token, the
                # serial-marker fallback still verifies completion.
                result = verify_startup.execute(
                    vm_name=self.vm_name,
                    timeout=self.config.effective_verification_timeout(self.os_type),
                    tracking_label=self._ua('vm-verify-startup'),
                    expected_completion_value=self._completion_token
                )
                self.verification_succeeded = result.success
                self.verification_result = result
                self.mount_error = (result.details or {}).get('console_error')
                if self.config.fix_script and result.success:
                    self._read_fix_script_result()
                # The VM is in rescue mode, so don't roll back - continue
                # Update checkpoint (final step)
                self.checkpoint_manager.update_checkpoint(
                    step=9, operation_name="Verify Startup",
                    rollback_data={}
                )
            else:
                self._log_debug("Skipping Step 9 (Verify Startup) - already completed")
                self.verification_succeeded = True  # Assume success if resuming past this step

            # Success! Clear checkpoint
            self.checkpoint_manager.clear_checkpoint()
            self._finish_progress(not self.mount_error)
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
            self._finish_progress(False)
            self._log_failure(f"Unexpected error during rescue: {str(e)}")
            self._rollback()
            return False

    def _read_fix_script_result(self):
        """Look on the serial console how the custom fix script ended.

        The completion signal only says that it ended, and can arrive before
        the last lines of the console do. Nothing on the console is from an
        earlier rescue: it is wiped when the VM is stopped.
        """
        self.fix_script_status = 'unknown'
        compute = self._create_tracked_compute(self._ua('vm-verify-startup'))
        failed_marker = f'{REPAIR_RESULT_MARKER}FAILED:'
        for delay in (0, 5, 5):
            time.sleep(delay)
            try:
                console = compute.instances().getSerialPortOutput(
                    project=self.project, zone=self.zone,
                    instance=self.vm_name
                ).execute().get('contents', '')
            except Exception as e:
                self._log_debug(f"Could not read the serial console: {e}")
                continue
            errors = [line.partition(failed_marker)[2].strip()
                      for line in console.splitlines()
                      if failed_marker in line]
            if errors:
                self.fix_script_status = 'failed'
                self.fix_script_error = safe_text('; '.join(errors))
                return
            if FIXES_ENDED_MARKER in console:
                self.fix_script_status = 'completed'
                return

    def _verify_resumed_disks(self) -> bool:
        """Check the disks named in the checkpoint before resuming.

        Returns:
            True if every disk the remaining steps would attach belongs to
            this VM. Otherwise explains what was found and returns False;
            nothing has been changed at that point.
        """
        checker = OwnershipChecker(self.compute, self.project, self.zone,
                                   self.vm_name, self.logger)
        context = self._resumed_context or {}
        flags = f"--zone={self.zone} --project={self.project}"
        problems = []
        commands = []

        name = self.rescue_disk_name
        if name and (not RESCUE_DISK_NAME.match(name)
                     or (self._disk_exists(name)
                         and not checker.is_rescue_disk(name))):
            problems.append(f"rescue disk [{name}]")

        # The boot disk is detached, so only the checkpoint names it.
        detached = self._should_skip_step(2) or self._boot_disk_already_detached
        if detached and not checker.is_original_disk(
                self.original_disk_name, rescue_disk=self.rescue_disk_name):
            if checker.confirm_original_disk(
                    self.original_disk_name, self.confirm_disk,
                    "Continue the rescue with it",
                    rescue_disk=self.rescue_disk_name,
                    snapshot=context.get('snapshot_name')):
                # Only the operator vouches for it: keep it out of the
                # ownership markers, which later runs treat as proof.
                self._original_unproven = True
            else:
                problems.append(f"boot disk [{self.original_disk_name}]")
                commands.append(attach_disk_command(
                    self.vm_name, self.zone, self.project,
                    self.original_disk_name, boot=True))

        if not problems:
            return True
        self._log_failure(
            f"Cannot resume: gce-rescue could not confirm that the "
            f"{' and the '.join(problems)} named in the interrupted run "
            f"belong to instance [{self.vm_name}]. Nothing was changed.", PREFLIGHT)
        self._log_error("Check the instance and its disks:")
        self._log_error(f"  $ gcloud compute instances describe {self.vm_name} {flags}")
        for command in commands:
            self._log_error("If that disk is this instance's boot disk, re-attach it yourself:")
            self._log_error(f"  $ {command}")
        self._log_error("To undo the other completed steps, run the command again "
                        "and choose Rollback.")
        return False

    def _original_auto_delete(self) -> Optional[bool]:
        """Auto-delete of the boot disk before rescue, if read in this run.

        Recorded in the ownership marker so that restore never has to take
        it from metadata. Unknown (None) when the boot disk was already
        detached before this run, since the checkpoint copy is metadata.
        """
        if self._resume_from_step and (self._should_skip_step(2)
                                       or self._boot_disk_already_detached):
            return None
        value = (self.original_boot_attachment or {}).get('autoDelete')
        return value if isinstance(value, bool) else None

    def _instance_id(self) -> Optional[str]:
        """Instance ID of the VM, for the ownership marker on new resources."""
        vm_info = getattr(self, 'vm_info', None) or {}
        if not vm_info.get('id'):
            try:
                vm_info = self.compute.instances().get(
                    project=self.project, zone=self.zone,
                    instance=self.vm_name).execute()
            except Exception as e:  # pylint: disable=broad-except
                self._log_debug(f"Could not read instance ID: {e}")
                return None
        value = vm_info.get('id') if isinstance(vm_info, dict) else None
        return str(value) if value else None

    def _get_original_disk_info(self):
        """Get original boot disk information and detect OS type."""
        self.vm_info = self.compute.instances().get(
            project=self.project,
            zone=self.zone,
            instance=self.vm_name
        ).execute()

        # Detect OS type and architecture
        self.os_type = detect_os_type(self.vm_info)
        self.architecture = detect_architecture(self.vm_info)
        self.os_flavor = detect_os_flavor(self.vm_info)
        self.boot_mode = detect_boot_mode(self.vm_info)
        self._log_debug(f"Detected OS: {get_os_display_name(self.os_type)}, Architecture: {self.architecture}")

        if not self.original_status:
            self.original_status = self.vm_info.get('status')
        self._boot_disk_already_detached = bool(
            self._resume_from_step and self.original_disk_name
            and not any(d.get('boot') for d in self.vm_info.get('disks', [])))

        # Auto-detect rescue disk type based on machine family
        detected_disk_type = get_rescue_disk_type(self.vm_info, self.config.rescue_disk_type)
        if detected_disk_type != self.config.rescue_disk_type:
            self._log_debug(f"Machine type requires {detected_disk_type} (overriding {self.config.rescue_disk_type})")
            self.config.rescue_disk_type = detected_disk_type

        for disk in self.vm_info.get('disks', []):
            if disk.get('boot'):
                self.original_disk_name = disk['source'].split('/')[-1]
                self.original_device_name = disk['deviceName']
                self.original_boot_attachment = capture_boot_attachment(disk)
                if disk.get('diskSizeGb') is not None:
                    try:
                        self.original_disk_size_gb = int(disk['diskSizeGb'])
                    except (TypeError, ValueError):
                        pass
                self._log_debug(f"Original disk: {self.original_disk_name}")
                break

        if (self.original_disk_size_gb is None
                and self.original_disk_name
                and getattr(self.config, 'resize_disk_gb', None)):
            try:
                disk_resource = self.compute.disks().get(
                    project=self.project,
                    zone=self.zone,
                    disk=self.original_disk_name
                ).execute()
                if isinstance(disk_resource, dict) and disk_resource.get('sizeGb') is not None:
                    self.original_disk_size_gb = int(disk_resource['sizeGb'])
            except Exception:
                pass

    @staticmethod
    def _alternate_windows_family(family: str) -> str:
        """The collision-free counterpart of a Windows image family."""
        return 'windows-2022' if '2019' in family else 'windows-2019'

    def _select_windows_rescue_family(self) -> str:
        """Pick a rescue image family that cannot GUID-collide with the target.

        Disks built from the same GCE image family share a GPT disk GUID.
        Onlining the target disk next to a same-GUID rescue disk makes Windows
        regenerate the target's GUID, which invalidates its BCD and leaves the
        VM unbootable after restore (issue #126). Rebuilding the BCD afterwards
        is unsafe on BitLocker disks and drops custom entries, so PREVENT the
        collision instead: when the target derives from the configured rescue
        family, rescue with a different family. Best effort — custom images
        without family metadata fall back to the configured default, where the
        mount script's GUID-change warning is the tripwire.
        """
        configured = self.config.windows_rescue_image_family
        if not self.original_disk_name:
            return configured
        try:
            tracked = self._create_tracked_compute(self._ua('image-lookup-target'))
            disk = tracked.disks().get(
                project=self.project, zone=self.zone,
                disk=self.original_disk_name
            ).execute()
            source_image = disk.get('sourceImage', '')
            if '/global/images/' not in source_image:
                return configured
            parts = source_image.split('/')
            img_project = parts[parts.index('projects') + 1]
            img_name = parts[-1]
            image = tracked.images().get(
                project=img_project, image=img_name
            ).execute()
            target_family = image.get('family', '')
            if not target_family or target_family != configured:
                return configured
            alternate = self._alternate_windows_family(configured)
            self._log_info(
                f"Using {alternate} rescue image: the target disk derives from "
                f"{target_family}, and same-family rescue disks share a GPT "
                f"disk GUID (issue #126)."
            )
            return alternate
        except Exception as e:
            self._log_debug(f"Target image family lookup failed: {e}")
            return configured

    def _generate_startup_script(self) -> str:
        """Generate startup script for rescue mode based on OS type."""
        import re
        from pathlib import Path

        # Use override if provided (e.g., repair command injects fix scripts)
        if self._startup_script_override:
            return self._startup_script_override

        # Validate disk name to prevent injection (defense in depth)
        # GCP disk names must match: [a-z]([-a-z0-9]*[a-z0-9])?
        if not re.match(r'^[a-z]([-a-z0-9]*[a-z0-9])?$', self.original_disk_name):
            self._log_error(f"Invalid disk name format: {self.original_disk_name}")
            raise ValueError(f"Disk name contains invalid characters: {self.original_disk_name}")

        # Select script based on OS type
        if self.os_type == OS_TYPE_WINDOWS:
            script_file = Path(__file__).parent.parent / 'startup_scripts' / 'rescue_mount_windows.ps1'
            fallback_script = self._get_windows_fallback_script()
        else:
            script_file = Path(__file__).parent.parent / 'startup_scripts' / 'rescue_mount.sh'
            fallback_script = self._get_linux_fallback_script()

        if script_file.exists():
            with open(script_file, 'r', encoding='utf-8') as f:
                script = f.read()
                # Replace disk name placeholder
                script = script.replace('DISK_NAME_PLACEHOLDER', self.original_disk_name)
                # Combine with the custom fix script (--fix-script) so the
                # fix runs after the mount part, and verification only
                # succeeds after the fix has run.
                if self.config.fix_script:
                    if self.os_type == OS_TYPE_WINDOWS:
                        # PowerShell: insert before the completion marker
                        script = compose_startup_script_windows(
                            script, [self.config.fix_script]
                        )
                    else:
                        # Bash: append with the marker relocated to the end.
                        # Custom fixes get the same OS_FLAVOR / BOOT_MODE
                        # context as the built-in repair scripts.
                        script = compose_startup_script(
                            script, [strip_shebang(self.config.fix_script)],
                            repair_targets=None,
                            os_flavor=self.os_flavor or 'unknown',
                            boot_mode=self.boot_mode or 'unknown',
                            custom=True,
                        )
                return script

        # Fallback: inline script if template not found
        self._log_error("Warning: Startup script template not found, using fallback")
        return fallback_script

    def _get_windows_fallback_script(self) -> str:
        """Generate fallback PowerShell script for Windows rescue mode."""
        return f'''# GCE Rescue Mode - Windows Fallback Script
$ErrorActionPreference = "Continue"
$diskName = "{self.original_disk_name}"
$logFile = "C:\\gce-rescue.log"

function Write-Log {{
    param([string]$Message)
    $timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    $logMessage = "[$timestamp] $Message"
    Write-Host $logMessage
    Add-Content -Path $logFile -Value $logMessage
}}

Write-Log "=== GCE Rescue Mode - Windows ==="
Write-Log "Affected disk: $diskName"

# Wait for disk
$maxAttempts = 60
$attempt = 0
$diskFound = $false

while ($attempt -lt $maxAttempts) {{
    $attempt++
    $disks = Get-Disk | Where-Object {{ $_.Number -ne 0 }}
    if ($disks) {{
        Write-Log "Found $($disks.Count) additional disk(s)"
        $diskFound = $true
        break
    }}
    Write-Log "Waiting for disk... attempt $attempt/$maxAttempts"
    Start-Sleep -Seconds 5
}}

if (-not $diskFound) {{
    Write-Log "ERROR: Affected disk not found"
    exit 1
}}

# Process disks
foreach ($disk in $disks) {{
    Write-Log "Processing Disk $($disk.Number)"
    try {{
        if ($disk.OperationalStatus -eq 'Offline') {{
            Set-Disk -Number $disk.Number -IsOffline $false
        }}
        if ($disk.IsReadOnly) {{
            Set-Disk -Number $disk.Number -IsReadOnly $false
        }}
        $partitions = Get-Partition -DiskNumber $disk.Number | Where-Object {{ $_.Type -ne 'Reserved' -and $_.Size -gt 1GB }}
        foreach ($partition in $partitions) {{
            if (-not $partition.DriveLetter) {{
                $usedLetters = (Get-Partition | Where-Object {{ $_.DriveLetter }}).DriveLetter
                foreach ($letter in 'D', 'E', 'F', 'G', 'H') {{
                    if ($letter -notin $usedLetters) {{
                        Set-Partition -DiskNumber $disk.Number -PartitionNumber $partition.PartitionNumber -NewDriveLetter $letter
                        Write-Log "Mounted partition at $letter`:"
                        break
                    }}
                }}
            }}
        }}
    }} catch {{
        Write-Log "ERROR: $_"
    }}
}}

Write-Log "=== GCE Rescue Ready ==="
'''

    def _get_linux_fallback_script(self) -> str:
        """Generate fallback Bash script for Linux rescue mode."""
        return f"""#!/bin/bash
# GCE Rescue Mode - Fallback Script
LOGFILE="/var/log/gce-rescue.log"

log() {{
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOGFILE"
}}

log "=== GCE Rescue Auto-Mount Started ==="

# Change hostname
hostname $(hostname)-rescue
log "Hostname changed to: $(hostname)"

# Mount disk
disk={self.original_disk_name}
mkdir -p /mnt/sysroot

attempt=0
while [ ! -e /dev/disk/by-id/google-${{disk}} ]; do
    attempt=$((attempt + 1))
    log "Waiting for disk... attempt $attempt"
    sleep 5
    [ $attempt -gt 60 ] && log "ERROR: Disk not found" && exit 1
done

log "Disk found, mounting..."
disk_p=""
probe_dir=$(mktemp -d)

while read -r line; do
    name=$(echo "$line" | awk '{{print $1}}')
    fstype=$(echo "$line" | awk '{{print $2}}')
    opts=ro
    [ "$fstype" = "xfs" ] && opts=ro,nouuid
    mount -o "$opts" "/dev/$name" "$probe_dir" 2>/dev/null || mount -o "$opts,norecovery" "/dev/$name" "$probe_dir" 2>/dev/null || continue
    if [ -d "$probe_dir/etc" ] && [ -d "$probe_dir/usr" ]; then
        disk_p="$line"
    fi
    umount "$probe_dir"
    if [ -n "$disk_p" ]; then
        break
    fi
done < <(lsblk -rf /dev/disk/by-id/google-${{disk}} | grep -Ei 'ext[34]|xfs')

rmdir "$probe_dir"

if [ -n "$disk_p" ]; then
    mount /dev/${{disk_p%% *}} /mnt/sysroot && log "SUCCESS: Mounted" || log "ERROR: Mount failed"

    # Mount for chroot
    [ -d /mnt/sysroot/proc ] && mount -t proc proc /mnt/sysroot/proc
    [ -d /mnt/sysroot/sys ] && mount -t sysfs sys /mnt/sysroot/sys
    [ -d /mnt/sysroot/dev ] && mount -o bind /dev /mnt/sysroot/dev

    log "=== Mount Complete ==="
else
    log "ERROR: No supported filesystem found!"
    log "No partition has /etc and /usr. The root may be on LVM, which is not supported."
    exit 1
fi
"""

    def _no_snapshot(self, reason: str) -> None:
        """Remember, for the user, that this rescue has no backup."""
        self.snapshot_name = None
        self.snapshot_warning = f"No usable backup snapshot. {reason}"

    def _rollback(self):
        """Rollback all operations."""
        if not self.rollback_handler.wait_for_late_step(
                self.state_tracker, self.operations_map):
            return
        if self._resume_from_step:
            self.rollback_from_checkpoint = True
            self._log_error("")
            self._log_error("Operation failed. The progress is still saved.")
            return
        marked = self.checkpoint_manager.mark_rollback_started()
        if not marked:
            self._log_error("Cannot save rollback intent; attempting to restore the VM anyway.")
        self._log_error("")
        self._log_error("Operation failed, rolling back...")
        rollback_success = self.rollback_handler.rollback(
            self.state_tracker, self.operations_map,
            label_for=self._rollback_label
        )
        if "Create Snapshot" not in self.rollback_handler.failed_rollbacks:
            self.snapshot_name = None  # deleted by the rollback

        # After a failed rollback the saved progress is what the next run
        # needs to finish it.
        if rollback_success:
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
            self._log_error(
                f"  3. Rescue disk: gcloud compute disks list --project={self.project}"
                f" --filter='name~rescue-disk'")
            self._log_error("")
            self._log_error("You may need to manually:")
            self._log_error("  - Detach/attach disks")
            self._log_error("  - Delete rescue disk")
            self._log_error("  - Start/stop VM")
            self._log_error("")
            self._log_error("Or run the same command again and choose Rollback.")
            self._log_error("=" * 60)

    def rollback(self) -> bool:
        """Public rollback method."""
        return self.rollback_handler.rollback(
            self.state_tracker, self.operations_map,
            label_for=self._rollback_label
        )
