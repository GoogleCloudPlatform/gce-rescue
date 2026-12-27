"""
GCE Rescue - VM State Validator

Validates that the VM exists and is in a valid state for rescue operations.
"""

from googleapiclient.errors import HttpError

from .base import BaseValidator, ValidationResult
from ..utils.os_detection import is_confidential_vm, get_confidential_type


class VMStateValidator(BaseValidator):
    """
    Validates that VM exists and is in a valid state.

    This checks:
    1. VM exists in the specified zone
    2. VM is in a valid state (RUNNING or TERMINATED)
    3. VM has a boot disk
    4. VM is not already in rescue mode

    Valid states for rescue:
    - RUNNING: VM is running normally
    - TERMINATED: VM is stopped

    Invalid states:
    - STOPPING: VM is in transition
    - STARTING: VM is in transition
    - SUSPENDED: VM is suspended
    - PROVISIONING: VM is being created

    Example:
        validator = VMStateValidator(compute, project, zone, 'my-vm')
        result = validator.validate()

        if not result.passed:
            print(f"VM state: {result.details['current_state']}")
            print(f"Required: {result.details['valid_states']}")
    """

    # Valid states for rescue operation
    VALID_STATES = ['RUNNING', 'TERMINATED']

    @property
    def name(self) -> str:
        """Display name for this validator."""
        return "VM State"

    def validate(self) -> ValidationResult:
        """
        Check if VM exists and is in valid state.

        Returns:
            ValidationResult with pass/fail
        """

        # VM name is required
        if not self.vm_name:
            return ValidationResult(
                validator_name=self.name,
                passed=False,
                message="VM name required",
                details={"error": "vm_name not provided"}
            )

        try:
            # Use tracked client if tracking_label provided
            compute = self._create_tracked_client(self.tracking_label) if self.tracking_label else self.compute
            # Try to get VM
            vm = compute.instances().get(
                project=self.project,
                zone=self.zone,
                instance=self.vm_name
            ).execute()

            # Check VM state
            current_state = vm['status']

            # Check if already in rescue mode
            metadata = vm.get('metadata', {})
            metadata_items = metadata.get('items', [])
            in_rescue_mode = any(
                item.get('key') == 'rescue-mode'
                for item in metadata_items
            )

            if in_rescue_mode:
                return ValidationResult(
                    validator_name=self.name,
                    passed=False,
                    message="VM is already in rescue mode",
                    details={
                        "current_state": current_state,
                        "fix": f"Use 'restore' command to exit rescue mode first"
                    }
                )

            # Check if state is valid
            if current_state not in self.VALID_STATES:
                return ValidationResult(
                    validator_name=self.name,
                    passed=False,
                    message=f"VM is in invalid state: {current_state}",
                    details={
                        "current_state": current_state,
                        "valid_states": self.VALID_STATES,
                        "fix": "Wait for VM to reach RUNNING or TERMINATED state"
                    }
                )

            # Check boot disk and detect Local SSDs
            boot_disk = None
            local_ssds = []
            for disk in vm.get('disks', []):
                if disk.get('boot') and boot_disk is None:
                    # Take the first boot disk (if multiple exist)
                    boot_disk = disk['source'].split('/')[-1]
                # Local SSDs have type='SCRATCH'
                if disk.get('type') == 'SCRATCH':
                    local_ssds.append(disk.get('deviceName', 'unknown'))

            if not boot_disk:
                return ValidationResult(
                    validator_name=self.name,
                    passed=False,
                    message="VM has no boot disk",
                    details={"error": "No boot disk found"}
                )

            # Check for Confidential VM (not supported)
            if is_confidential_vm(vm):
                conf_type = get_confidential_type(vm) or 'SEV'
                return ValidationResult(
                    validator_name=self.name,
                    passed=False,
                    message=f"Confidential VMs ({conf_type}) are not supported",
                    details={
                        "vm_name": self.vm_name,
                        "confidential_type": conf_type,
                        "reason": (
                            "Confidential VMs use memory encryption that prevents "
                            "external access to disk contents from a rescue environment."
                        ),
                        "fix": (
                            "Alternatives for Confidential VMs:\n"
                            f"  1. Use serial console: gcloud compute instances "
                            f"get-serial-port-output {self.vm_name} --zone={self.zone}"
                            f" --project={self.project}\n"
                            "  2. Create a snapshot and new VM for data recovery\n"
                            "  3. Contact Google Cloud Support for assistance"
                        )
                    }
                )

            # Note: Shielded VMs with Secure Boot are supported.
            # GCP's debian-cloud images are signed with Google's UEFI keys
            # and boot fine with Secure Boot enabled.

            # Build result details
            details = {
                "vm_name": self.vm_name,
                "current_state": current_state,
                "boot_disk": boot_disk,
                "zone": self.zone,
                "project": self.project
            }

            # Add Local SSD warning if present
            if local_ssds:
                details["local_ssds"] = local_ssds
                details["has_local_ssd"] = True
                details["local_ssd_warning"] = (
                    f"VM has {len(local_ssds)} Local SSD(s) attached. "
                    "Local SSD data will be LOST when the VM is stopped. "
                    "Use --force flag to proceed."
                )

            # All good!
            return ValidationResult(
                validator_name=self.name,
                passed=True,
                message=f"VM exists and is {current_state}",
                details=details
            )

        except HttpError as e:
            if e.resp.status == 404:
                # VM not found
                return ValidationResult(
                    validator_name=self.name,
                    passed=False,
                    message=f"VM '{self.vm_name}' not found in zone '{self.zone}'",
                    details={
                        "vm_name": self.vm_name,
                        "zone": self.zone,
                        "project": self.project,
                        "fix": (
                            f"Verify the instance name and zone are correct.\n"
                            f"      List instances: gcloud compute instances list"
                            f" --zone={self.zone} --project={self.project}"
                        )
                    }
                )
            elif e.resp.status == 403:
                error_str = str(e)
                if ('insufficient authentication scopes' in error_str.lower()
                        or 'insufficientPermissions' in error_str):
                    return ValidationResult(
                        validator_name=self.name,
                        passed=False,
                        message="Insufficient authentication scopes",
                        details={
                            "fix": (
                                "gce-rescue cannot access Compute Engine APIs "
                                "with your current credentials.\n"
                                "      Run: gcloud auth application-default login"
                            ),
                        }
                    )
                else:
                    return ValidationResult(
                        validator_name=self.name,
                        passed=False,
                        message="Permission denied",
                        details={
                            "fix": (
                                "Your account may be missing required IAM roles.\n"
                                "      Required: roles/compute.instanceAdmin.v1"
                            )
                        }
                    )
            else:
                # Some other API error
                return ValidationResult(
                    validator_name=self.name,
                    passed=False,
                    message=f"Failed to get VM info: {str(e)}",
                    details={"error": str(e)}
                )

        except Exception as e:
            # Unexpected error
            return ValidationResult(
                validator_name=self.name,
                passed=False,
                message=f"Unexpected error checking VM: {str(e)}",
                details={"error": str(e)}
            )


class VMRestoreStateValidator(BaseValidator):
    """
    Validates that VM is in rescue mode and ready for restore.

    This checks:
    1. VM exists
    2. VM is in rescue mode (has rescue-mode metadata)
    3. VM has both rescue disk and original disk

    Example:
        validator = VMRestoreStateValidator(compute, project, zone, 'my-vm')
        result = validator.validate()
    """

    @property
    def name(self) -> str:
        """Display name for this validator."""
        return "VM Restore State"

    def validate(self) -> ValidationResult:
        """
        Check if VM is in rescue mode and ready for restore.

        Returns:
            ValidationResult with pass/fail
        """

        # Import here because orchestration imports the validators.
        from ..orchestration.ownership import RESCUE_DISK_NAME

        # VM name is required
        if not self.vm_name:
            return ValidationResult(
                validator_name=self.name,
                passed=False,
                message="VM name required",
                details={"error": "vm_name not provided"}
            )

        try:
            # Use tracked client if tracking_label provided
            compute = self._create_tracked_client(self.tracking_label) if self.tracking_label else self.compute
            # Get VM
            vm = compute.instances().get(
                project=self.project,
                zone=self.zone,
                instance=self.vm_name
            ).execute()

            # Check if in rescue mode
            metadata = vm.get('metadata', {})
            metadata_items = metadata.get('items', [])
            in_rescue_mode = any(
                item.get('key') == 'rescue-mode'
                for item in metadata_items
            )

            if not in_rescue_mode:
                return ValidationResult(
                    validator_name=self.name,
                    passed=False,
                    message="VM is not in rescue mode",
                    details={
                        "fix": "Use 'rescue' command first to enter rescue mode"
                    }
                )

            # Check disks
            disks = vm.get('disks', [])
            rescue_disk = None
            original_disk = None
            # Recorded by rescue. Without it, any second disk is accepted.
            recorded_disk = next(
                (item.get('value') for item in metadata_items
                 if item.get('key') == 'rescue-original-disk'), None)

            for disk in disks:
                # Skip Local SSDs (type='SCRATCH') - they don't have a 'source' field
                if disk.get('type') == 'SCRATCH':
                    continue
                # Get disk name from source URL
                source = disk.get('source', '')
                if not source:
                    continue
                disk_name = source.split('/')[-1]
                if RESCUE_DISK_NAME.match(disk_name):
                    rescue_disk = disk_name
                elif not disk.get('boot') and disk_name == (recorded_disk or disk_name):
                    original_disk = disk_name

            if not rescue_disk:
                return ValidationResult(
                    validator_name=self.name,
                    passed=False,
                    message="Rescue disk not found",
                    details={"error": "Cannot find rescue disk"}
                )

            if not original_disk:
                return ValidationResult(
                    validator_name=self.name,
                    passed=False,
                    message="Original disk not found",
                    details={"error": "Cannot find original disk"
                             + (f" [{recorded_disk}]" if recorded_disk else "")}
                )

            # All good!
            return ValidationResult(
                validator_name=self.name,
                passed=True,
                message="VM is in rescue mode and ready for restore",
                details={
                    "rescue_disk": rescue_disk,
                    "original_disk": original_disk
                }
            )

        except HttpError as e:
            if e.resp.status == 404:
                return ValidationResult(
                    validator_name=self.name,
                    passed=False,
                    message=f"VM '{self.vm_name}' not found in zone '{self.zone}'",
                    details={
                        "fix": (
                            f"Verify the instance name and zone are correct.\n"
                            f"      List instances: gcloud compute instances list"
                            f" --zone={self.zone} --project={self.project}"
                        )
                    }
                )
            elif e.resp.status == 403:
                error_str = str(e)
                if ('insufficient authentication scopes' in error_str.lower()
                        or 'insufficientPermissions' in error_str):
                    return ValidationResult(
                        validator_name=self.name,
                        passed=False,
                        message="Insufficient authentication scopes",
                        details={
                            "fix": (
                                "gce-rescue cannot access Compute Engine APIs "
                                "with your current credentials.\n"
                                "      Run: gcloud auth application-default login"
                            ),
                        }
                    )
                else:
                    return ValidationResult(
                        validator_name=self.name,
                        passed=False,
                        message="Permission denied",
                        details={
                            "fix": (
                                "Your account may be missing required IAM roles.\n"
                                "      Required: roles/compute.instanceAdmin.v1"
                            )
                        }
                    )
            else:
                return ValidationResult(
                    validator_name=self.name,
                    passed=False,
                    message=f"Failed to get VM info: {str(e)}",
                    details={"error": str(e)}
                )

        except Exception as e:
            return ValidationResult(
                validator_name=self.name,
                passed=False,
                message=f"Unexpected error: {str(e)}",
                details={"error": str(e)}
            )
