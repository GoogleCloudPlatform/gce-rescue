# Copyright 2024 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Error messages with actionable suggestions for GCE Rescue V2.

Provides user-friendly error messages with:
- Clear explanation of what went wrong
- Possible causes
- Actionable steps to resolve
"""

import re
from typing import Optional

from ..utils.colors import error_prefix


class ErrorSuggestion:
    """Container for error message with suggestions."""

    def __init__(self, message: str, causes: list = None, suggestions: list = None,
                 commands: list = None):
        self.message = message
        self.causes = causes or []
        self.suggestions = suggestions or []
        self.commands = commands or []

    def format(self, vm_name: str = None, zone: str = None, project: str = None,
               disk_name: str = None, api_error: str = None) -> str:
        """Format the error with context-specific details.

        The causes are only guesses, so pass the message of the API as
        api_error to show it too.
        """
        lines = [f"{error_prefix()} {self.message}"]
        if api_error:
            lines.append(f"Compute Engine reported: {api_error}")

        if self.causes:
            lines.append("")
            lines.append("Possible causes:")
            for cause in self.causes:
                lines.append(f"  - {cause}")

        if self.suggestions:
            lines.append("")
            lines.append("Suggestions:")
            for suggestion in self.suggestions:
                lines.append(f"  - {suggestion}")

        if self.commands:
            lines.append("")
            lines.append("Helpful commands:")
            for cmd in self.commands:
                # Replace placeholders
                cmd = cmd.replace("{vm_name}", vm_name or "<VM_NAME>")
                cmd = cmd.replace("{zone}", zone or "<ZONE>")
                cmd = cmd.replace("{project}", project or "<PROJECT>")
                cmd = cmd.replace("{disk_name}", disk_name or "<DISK_NAME>")
                lines.append(f"  $ {cmd}")

        return "\n".join(lines)


# =============================================================================
# VM Operations Errors
# =============================================================================

VM_NOT_FOUND = ErrorSuggestion(
    message="VM not found",
    causes=[
        "VM name is misspelled",
        "VM is in a different zone",
        "VM is in a different project",
        "VM was recently deleted",
    ],
    suggestions=[
        "Verify the VM name and zone are correct",
        "Check if you're using the correct project",
    ],
    commands=[
        "gcloud compute instances list --project={project} --filter='name={vm_name}'",
        "gcloud compute instances describe {vm_name} --zone={zone} --project={project}",
    ]
)

VM_STOP_TIMEOUT = ErrorSuggestion(
    message="Timeout waiting for VM to stop",
    causes=[
        "VM has processes that are slow to shut down",
        "VM guest agent is not responding",
        "VM is stuck in a stopping state",
    ],
    suggestions=[
        "Wait a few minutes and try again",
        "Force stop the VM from GCP Console if needed",
        "Check if there are long-running processes in the VM",
    ],
    commands=[
        "gcloud compute instances describe {vm_name} --zone={zone} --project={project} --format='value(status)'",
        "gcloud compute instances stop {vm_name} --zone={zone} --project={project}",
    ]
)

VM_START_TIMEOUT = ErrorSuggestion(
    message="Timeout waiting for VM to start",
    causes=[
        "VM boot disk has issues",
        "VM configuration is invalid",
        "Resource quota exceeded",
        "Zone capacity issues",
    ],
    suggestions=[
        "Check VM serial console output for boot errors",
        "Verify the boot disk is healthy",
        "Check project quotas",
    ],
    commands=[
        "gcloud compute instances describe {vm_name} --zone={zone} --project={project} --format='value(status)'",
        "gcloud compute instances get-serial-port-output {vm_name} --zone={zone} --project={project}",
        "gcloud compute project-info describe --project={project} --format='value(quotas)'",
    ]
)

VM_START_QUOTA_EXCEEDED = ErrorSuggestion(
    message="Failed to start VM: quota exceeded",
    causes=[
        "The region's quota for CPUs, GPUs or IP addresses is used up",
    ],
    suggestions=[
        "Check the region's quotas and request an increase if needed",
        "Or stop VMs in the region that are not needed",
    ],
    commands=[
        "gcloud compute regions list --project={project}",
    ]
)

VM_ALREADY_IN_RESCUE = ErrorSuggestion(
    message="VM is already in rescue mode",
    causes=[
        "A previous rescue operation was not restored",
    ],
    suggestions=[
        "Run restore command to exit rescue mode first",
        "Or use --force to re-rescue (not recommended)",
    ],
    commands=[
        "gce-rescue restore {vm_name} --zone={zone} --project={project}",
    ]
)

VM_NOT_IN_RESCUE = ErrorSuggestion(
    message="VM is not in rescue mode",
    causes=[
        "VM was already restored",
        "VM was never put in rescue mode",
        "Rescue metadata was manually removed",
    ],
    suggestions=[
        "Verify the VM is in rescue mode before restoring",
        "Run rescue command first if needed",
    ],
    commands=[
        "gcloud compute instances describe {vm_name} --zone={zone} --project={project} --format='value(metadata.items)'",
    ]
)

# =============================================================================
# Disk Operations Errors
# =============================================================================

DISK_ATTACH_FAILED = ErrorSuggestion(
    message="Failed to attach disk",
    causes=[
        "Disk is already attached to another VM",
        "Disk is in a different zone than the VM",
        "Maximum number of disks already attached",
        "Disk type incompatible with VM",
    ],
    suggestions=[
        "Verify the disk is not attached to another VM",
        "Ensure disk and VM are in the same zone",
        "Check if VM has reached disk attachment limit (typically 128)",
    ],
    commands=[
        "gcloud compute disks describe {disk_name} --zone={zone} --project={project} --format='value(users)'",
        "gcloud compute instances describe {vm_name} --zone={zone} --project={project} --format='table(disks[].source)'",
    ]
)

DISK_DETACH_FAILED = ErrorSuggestion(
    message="Failed to detach disk",
    causes=[
        "Disk is the only boot disk",
        "Disk is not attached to this VM",
        "VM must be stopped to detach boot disk",
    ],
    suggestions=[
        "Ensure VM is stopped before detaching boot disk",
        "Verify the disk is actually attached to this VM",
    ],
    commands=[
        "gcloud compute instances describe {vm_name} --zone={zone} --project={project} --format='table(disks[].source,disks[].boot)'",
    ]
)

DISK_CREATE_FAILED = ErrorSuggestion(
    message="Failed to create disk",
    causes=[
        "Disk quota exceeded",
        "Disk name already exists",
        "Source image not found",
        "Invalid disk size or type",
    ],
    suggestions=[
        "Check project disk quota",
        "Use a unique disk name",
        "Verify the source image exists",
    ],
    commands=[
        "gcloud compute disks list --project={project} --filter='name~rescue'",
        "gcloud compute project-info describe --project={project} --format='value(quotas)'",
        "gcloud compute images list --project={project} --filter='family=debian-12'",
    ]
)

DISK_NAME_EXISTS = ErrorSuggestion(
    message="Failed to create disk: a disk with this name already exists",
    causes=[
        "Something else created a disk with this name in the zone",
    ],
    suggestions=[
        "Run the command again: every new rescue uses another disk name",
    ],
    commands=[
        "gcloud compute disks describe {disk_name} --zone={zone} --project={project}",
    ]
)

MACHINE_TYPE_CHANGE_FAILED = ErrorSuggestion(
    message="Failed to change the machine type",
    causes=[
        "CPU or memory quota exceeded for the new machine type",
        "Machine type does not exist in this zone",
        "Machine type not compatible with the VM (architecture, GPUs, reservation)",
    ],
    suggestions=[
        "Check the region's CPU quota",
        "Pick another machine type available in the zone with --machine-type",
    ],
    commands=[
        "gcloud compute machine-types list --zones={zone} --project={project}",
        "gcloud compute project-info describe --project={project} --format='value(quotas)'",
    ]
)

TRUSTED_IMAGE_BLOCKED = ErrorSuggestion(
    message="Rescue image blocked by org policy (compute.trustedImageProjects)",
    causes=[
        "This project restricts which image projects may be used"
        " (constraints/compute.trustedImageProjects)",
        "The default rescue image's project (e.g. debian-cloud / windows-cloud)"
        " is not in the allowed list",
    ],
    suggestions=[
        "Specify an approved image with --rescue-image="
        "projects/IMAGE_PROJECT/global/images/IMAGE",
        "An image family also works: .../global/images/family/FAMILY",
        "Ask your organization admin which image projects are permitted",
    ],
    commands=[
        "gce-rescue rescue {vm_name} --zone={zone} --project={project}"
        " --rescue-image=projects/IMAGE_PROJECT/global/images/IMAGE",
    ]
)

RESCUE_IMAGE_FIRMWARE = ErrorSuggestion(
    message="Compute Engine refused the rescue disk: its UEFI setting is not"
            " the one of the VM",
    causes=[
        "The VM boots with BIOS (its boot disk has no UEFI_COMPATIBLE feature),"
        " but the rescue image is a UEFI image, like the default one",
        "Or the VM boots with UEFI, but --rescue-image is a BIOS image",
    ],
    suggestions=[
        "For a BIOS VM, use --rescue-image with an image without the"
        " UEFI_COMPATIBLE guest OS feature; for a UEFI VM, one with it",
        "'gcloud compute images describe IMAGE' lists the guestOsFeatures of"
        " an image",
    ],
    commands=[
        "gce-rescue rescue {vm_name} --zone={zone} --project={project}"
        " --rescue-image=projects/IMAGE_PROJECT/global/images/IMAGE",
    ]
)

DISK_DELETE_FAILED = ErrorSuggestion(
    message="Failed to delete disk",
    causes=[
        "Disk is still attached to a VM",
        "Disk is being used by a snapshot",
        "Permission denied",
    ],
    suggestions=[
        "Detach the disk from all VMs first",
        "Wait for any pending snapshots to complete",
    ],
    commands=[
        "gcloud compute disks describe {disk_name} --zone={zone} --project={project} --format='value(users)'",
    ]
)

DISK_RESIZE_RATE_LIMITED = ErrorSuggestion(
    message="Boot disk cannot be resized right now (GCE rate limit / cooldown)",
    causes=[
        "Hyperdisk capacity can only be increased once every 4 hours",
        "Disk was already resized recently",
    ],
    suggestions=[
        "Use 'gce-rescue rescue' to mount the boot disk and free space or expand the partition/filesystem manually without resizing",
        "Or wait for the disk resize cooldown window to expire and re-run 'gce-rescue repair'",
    ],
    commands=[
        "gce-rescue rescue {vm_name} --zone={zone} --project={project}",
        "gcloud compute disks describe {disk_name} --zone={zone} --project={project} --format='table(name,sizeGb,type)'",
    ]
)

# =============================================================================
# Snapshot Errors
# =============================================================================

SNAPSHOT_CREATE_FAILED = ErrorSuggestion(
    message="Failed to create snapshot",
    causes=[
        "Snapshot quota exceeded",
        "Snapshot name already exists",
        "Source disk not found",
        "Permission denied",
    ],
    suggestions=[
        "Check project snapshot quota",
        "Delete old snapshots if quota exceeded",
        "Use --no-snapshot to skip snapshot creation",
    ],
    commands=[
        "gcloud compute snapshots list --project={project} --filter='sourceDisk~{disk_name}'",
        "gcloud compute project-info describe --project={project} --format='value(quotas)'",
    ]
)

SNAPSHOT_TIMEOUT = ErrorSuggestion(
    message="Snapshot creation timed out",
    causes=[
        "Large disk takes longer to snapshot",
        "High disk activity during snapshot",
        "GCP service experiencing delays",
    ],
    suggestions=[
        "Snapshot may still be creating in background",
        "Check snapshot status in GCP Console",
        "Use --no-snapshot for faster rescue (riskier)",
    ],
    commands=[
        "gcloud compute snapshots list --project={project} --filter='sourceDisk~{disk_name}'",
        "gcloud compute operations list --project={project} --filter='targetLink~{vm_name}' --limit=5",
    ]
)

# =============================================================================
# Permission Errors
# =============================================================================

PERMISSION_DENIED = ErrorSuggestion(
    message="Permission denied",
    causes=[
        "Insufficient OAuth scopes (re-authenticate to fix)",
        "Missing required IAM roles",
        "Service account doesn't have access",
    ],
    suggestions=[
        "Re-authenticate: gcloud auth application-default login",
        "Required IAM role: roles/compute.instanceAdmin.v1",
    ],
    commands=[
        "gcloud auth application-default login",
        "gcloud projects get-iam-policy {project} --flatten='bindings[].members' --filter='bindings.members:$(gcloud auth list --filter=status:ACTIVE --format=\"value(account)\")' --format='table(bindings.role)'",
    ]
)

INSUFFICIENT_SCOPES = ErrorSuggestion(
    message="Insufficient authentication scopes",
    causes=[
        "gce-rescue cannot access Compute Engine APIs with your current credentials",
        "Application default credentials were created without compute scopes",
    ],
    suggestions=[
        "Re-authenticate to get fresh credentials with correct scopes",
    ],
    commands=[
        "gcloud auth application-default login",
    ]
)

CREDENTIALS_INVALID = ErrorSuggestion(
    message="Invalid or expired credentials",
    causes=[
        "Credentials have expired",
        "Application default credentials not set or expired",
    ],
    suggestions=[
        "Re-authenticate with gcloud",
    ],
    commands=[
        "gcloud auth application-default login",
    ]
)

# =============================================================================
# Metadata Errors
# =============================================================================

METADATA_SET_FAILED = ErrorSuggestion(
    message="Failed to set VM metadata",
    causes=[
        "Metadata size limit exceeded (512KB)",
        "Invalid metadata key format",
        "Concurrent metadata modification",
    ],
    suggestions=[
        "Check total metadata size",
        "Retry the operation",
    ],
    commands=[
        "gcloud compute instances describe {vm_name} --zone={zone} --project={project} --format='value(metadata)'",
    ]
)

# =============================================================================
# Startup Verification Errors
# =============================================================================

STARTUP_VERIFICATION_TIMEOUT = ErrorSuggestion(
    message="Startup script did not complete within timeout period",
    causes=[
        "VM boot is very slow (Windows can take 5-10 minutes)",
        "Startup script crashed or encountered errors",
        "Disk failed to attach or mount",
        "Serial console output is not being captured",
    ],
    suggestions=[
        "Check serial console output for errors",
        "Increase timeout with longer --startup-verification-timeout if needed",
        "Try rescue operation again (VM may be slow on first boot)",
        "Use --skip-startup-verification to bypass (not recommended)",
    ],
    commands=[
        "gcloud compute instances get-serial-port-output {vm_name} --zone={zone} --project={project}",
        "gcloud compute instances describe {vm_name} --zone={zone} --project={project}",
        "Check /var/log/gce-rescue.log (Linux) or C:\\gce-rescue.log (Windows) via SSH/RDP",
    ]
)

# =============================================================================
# Helper function to get error suggestion based on error message
# =============================================================================

def get_error_suggestion(error_msg: str, operation: str = None) -> Optional[ErrorSuggestion]:
    """
    Get appropriate error suggestion based on error message content.

    Args:
        error_msg: The error message string
        operation: Optional operation context (e.g., 'stop_vm', 'attach_disk')

    Returns:
        ErrorSuggestion if a match is found, None otherwise
    """
    error_lower = error_msg.lower()

    # Disk name taken
    if operation == 'create_disk' and 'already exists' in error_lower:
        return DISK_NAME_EXISTS

    # Org-policy image restriction (check before generic permission/403 errors,
    # which a trustedImageProjects violation can otherwise be mistaken for).
    if 'trustedimageprojects' in error_lower or 'trusted image' in error_lower:
        return TRUSTED_IMAGE_BLOCKED

    # Rescue image with another firmware setting than the VM
    if 'uefi setting must be the same' in error_lower:
        return RESCUE_IMAGE_FIRMWARE

    # Insufficient OAuth scopes (check before generic permission errors)
    if 'insufficient authentication scopes' in error_lower or 'insufficientpermissions' in error_lower:
        return INSUFFICIENT_SCOPES

    # Permission errors
    if 'permission' in error_lower or 'forbidden' in error_lower or re.search(r'\b403\b', error_lower):
        return PERMISSION_DENIED

    # Authentication errors
    if 'credential' in error_lower or 'token' in error_lower:
        return CREDENTIALS_INVALID

    # Machine type change: quota or unknown/incompatible type (check before
    # the generic not-found and quota checks, which describe VMs and disks)
    if operation == 'set_machine_type' and (
            'quota' in error_lower or 'machinetype' in error_lower):
        return MACHINE_TYPE_CHANGE_FAILED

    # A VM that cannot start for lack of quota (check before the generic
    # quota check, which describes disks)
    if operation == 'start_vm' and 'quota' in error_lower:
        return VM_START_QUOTA_EXCEEDED

    # Disk resize cooldown / rate limit (check before generic 'limit' quota check)
    if 'cannot be resized' in error_lower or 'rate limit' in error_lower:
        return DISK_RESIZE_RATE_LIMITED

    # Not found errors
    if 'not found' in error_lower or re.search(r'\b404\b', error_lower):
        if operation and 'disk' in operation:
            return DISK_CREATE_FAILED
        return VM_NOT_FOUND

    # Timeout errors
    if 'timeout' in error_lower:
        if operation == 'stop_vm':
            return VM_STOP_TIMEOUT
        elif operation == 'start_vm':
            return VM_START_TIMEOUT
        elif operation == 'snapshot':
            return SNAPSHOT_TIMEOUT

    # Already exists
    if 'already exists' in error_lower or 'already attached' in error_lower:
        if 'disk' in error_lower:
            return DISK_ATTACH_FAILED

    # Quota errors
    if 'quota' in error_lower or 'limit' in error_lower:
        if 'snapshot' in error_lower:
            return SNAPSHOT_CREATE_FAILED
        return DISK_CREATE_FAILED

    # Rescue mode errors
    if 'rescue-mode' in error_lower or 'rescue mode' in error_lower:
        if 'already' in error_lower:
            return VM_ALREADY_IN_RESCUE
        return VM_NOT_IN_RESCUE

    return None
