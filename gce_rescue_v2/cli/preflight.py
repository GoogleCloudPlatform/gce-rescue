"""Pre-flight validation helpers for CLI commands."""

import sys
from pathlib import Path
from typing import Optional


def _create_tracked_client(compute, user_agent: str):
    """Create a compute client with a custom User-Agent header.

    Args:
        compute: Base compute client (used to extract credentials)
        user_agent: Full User-Agent string (from build_user_agent())

    Returns:
        Compute API client with the specified User-Agent header.
    """
    try:
        from googleapiclient import discovery
        import google_auth_httplib2
        import httplib2
        from ..core.auth import RetryingHttpRequest

        # Verify compute client has real credentials (not a test mock)
        if not isinstance(getattr(compute, '_http', None), google_auth_httplib2.AuthorizedHttp):
            return compute

        credentials = compute._http.credentials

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
        return compute


def validate_custom_rescue_image(
    compute, vm_info, image_url, session_id, command, mode,
) -> tuple:
    """Pre-flight validation of --rescue-image (URL, existence, OS, arch).

    Performs a single Compute API call (tagged for analytics) and checks:
        - URL format is parseable
        - Image exists and is accessible (HTTP 403/404 handled cleanly)
        - Image OS family matches VM OS family
        - Image architecture matches VM architecture

    Used by both handle_rescue and handle_repair so the validation logic
    stays consistent across subcommands.

    Args:
        compute: Compute API client (will be wrapped for analytics).
        vm_info: VM resource dict (from _validate_vm_exists).
        image_url: User-supplied --rescue-image value.
        session_id: Session id for analytics tagging.
        command: 'rescue' or 'repair' (analytics).
        mode: 'interactive' or 'auto' (analytics).

    Returns:
        (size_gb, None) on success, (None, error_message) on failure.
    """
    from ..utils.os_detection import detect_os_type, detect_architecture
    from ..orchestration.rescue import RescueOrchestrator
    from ..core.config import build_user_agent
    from googleapiclient.errors import HttpError

    ua = build_user_agent(
        session_id=session_id, command=command, mode=mode,
        step='image-preflight-custom',
    )
    tracked = _create_tracked_client(compute, ua)

    try:
        image_dict = RescueOrchestrator.fetch_custom_image(tracked, image_url)
    except ValueError as e:
        return None, str(e)
    except HttpError as e:
        if e.resp.status == 404:
            return None, f"Rescue image not found: {image_url}"
        elif e.resp.status == 403:
            return None, f"No permission to access rescue image: {image_url}"
        else:
            return None, f"Failed to inspect rescue image ({image_url}): {e}"

    vm_os = detect_os_type(vm_info)
    image_os = RescueOrchestrator.get_custom_image_os(image_dict)
    if image_os != vm_os:
        return None, (
            f"--rescue-image OS mismatch: VM is {vm_os}, "
            f"but image is {image_os}.\n"
            f"      Rescue image OS must match the VM's OS family."
        )

    vm_arch = detect_architecture(vm_info)
    image_arch = RescueOrchestrator.get_custom_image_architecture(image_dict)
    if image_arch != vm_arch:
        return None, (
            f"--rescue-image architecture mismatch: VM is {vm_arch}, "
            f"but image is {image_arch}.\n"
            f"      Rescue image architecture must match the VM's."
        )

    return int(image_dict.get('diskSizeGb', 0)), None


# Default rescue-image projects by OS/arch (mirrors RescueConfig defaults). Used
# to know which image project the org-policy pre-flight must check.
_DEFAULT_IMAGE_PROJECTS = {
    'windows': 'windows-cloud',
    'arm64': 'debian-cloud',
    'linux': 'debian-cloud',
}

TRUSTED_IMAGE_CONSTRAINT = 'constraints/compute.trustedImageProjects'


def check_fix_script_os(vm_info, fix_script: Optional[str]) -> Optional[str]:
    """Pre-flight: is the --fix-script file made for the OS of the VM?

    Only the suffix is checked: .sh is for Linux, .ps1 for Windows, any other
    name is accepted. Used by both handle_rescue and handle_repair.

    Returns:
        An error message, None if the script can be used.
    """
    from ..utils.os_detection import detect_os_type
    script_os = {'.sh': 'linux', '.ps1': 'windows'}.get(
        Path(fix_script or '').suffix.lower())
    vm_os = detect_os_type(vm_info)
    if script_os in (None, vm_os):
        return None
    return (
        f"--fix-script OS mismatch: VM is {vm_os}, but {fix_script} is for"
        f" {script_os}.\n"
        "      Use a bash script (.sh) for Linux and a PowerShell script"
        " (.ps1) for Windows."
    )


def resolve_rescue_image_project(vm_info, rescue_image_url=None) -> str:
    """Return the GCP project the rescue image will come from.

    For --rescue-image, parse the project from the URL. Otherwise pick the
    default image project for the VM's OS/arch (debian-cloud / windows-cloud).
    """
    if rescue_image_url:
        parts = rescue_image_url.split('/')
        if len(parts) >= 2 and parts[0] == 'projects':
            return parts[1]
        return ''  # unparseable; skip the policy check rather than guess
    from ..utils.os_detection import detect_os_type, detect_architecture
    os_type = detect_os_type(vm_info)
    if os_type == 'windows':
        return _DEFAULT_IMAGE_PROJECTS['windows']
    if detect_architecture(vm_info) == 'arm64':
        return _DEFAULT_IMAGE_PROJECTS['arm64']
    return _DEFAULT_IMAGE_PROJECTS['linux']


def _fetch_trusted_image_policy(compute, project) -> Optional[dict]:
    """Fetch the effective compute.trustedImageProjects policy, or None.

    Returns None for test mocks (no real credentials) or any read failure, so
    the caller fails open. Reading the policy needs orgpolicy.policy.get, which
    users and service accounts with viewer-level access generally have.
    """
    import google_auth_httplib2
    http = getattr(compute, '_http', None)
    if not isinstance(http, google_auth_httplib2.AuthorizedHttp):
        return None  # test mock / no real client
    try:
        import google.auth
        from googleapiclient import discovery
        # The compute client is compute-scoped, but the Org Policy API needs
        # broader scope. Fetch ADC (same identity AuthManager uses) with
        # cloud-platform scope just for this read.
        creds, _ = google.auth.default(
            scopes=['https://www.googleapis.com/auth/cloud-platform']
        )
        crm = discovery.build(
            'cloudresourcemanager', 'v1',
            credentials=creds, cache_discovery=False,
        )
        return crm.projects().getEffectiveOrgPolicy(
            resource=f'projects/{project}',
            body={'constraint': TRUSTED_IMAGE_CONSTRAINT},
        ).execute()
    except Exception:
        return None


def check_image_org_policy(compute, project, image_project, command='rescue',
                           instance_name='INSTANCE',
                           zone='ZONE') -> Optional[str]:
    """Pre-flight: is `image_project` allowed by compute.trustedImageProjects?

    Reads the effective org policy (works for users AND service accounts - reading
    is permitted even when setting is not). Returns an actionable error message if
    the image project is blocked, else None (allowed, OR policy unreadable - in
    which case we fail open and let the operation proceed).

    The policy does not restrict images in the VM's own project, so an image
    project equal to `project` is allowed without reading the policy. `zone`
    only fills the --zone flag in the suggested command.

    Catches the #122 case BEFORE any destructive step, so the VM is never stopped.
    """
    if not image_project or image_project == project:
        return None
    resp = _fetch_trusted_image_policy(compute, project)
    if resp is None:
        return None  # unreadable / mock -> fail open

    lp = resp.get('listPolicy', {})
    img = f'projects/{image_project}'
    allowed = lp.get('allowedValues')
    # 'is:projects/X' means the same as 'projects/X'.
    denied = [v.removeprefix('is:') for v in lp.get('deniedValues') or []]
    if allowed is not None:
        # A project in both lists is denied.
        allowed = [v for v in (a.removeprefix('is:') for a in allowed)
                   if v not in denied]

    blocked = False
    if lp.get('allValues') == 'DENY':
        blocked = True
    elif allowed is not None:
        blocked = img not in allowed
    else:
        blocked = img in denied
    # allValues == ALLOW or no list -> nothing blocked

    if not blocked:
        return None

    allowed_hint = (', '.join(allowed) if allowed else '(none)')
    # Build a copy-pasteable example using the first allowed project if known,
    # so the user sees a concrete suggestion rather than a generic placeholder.
    example_project = 'PROJECT'
    if allowed:
        first = allowed[0]
        example_project = first.split('/', 1)[1] if first.startswith('projects/') else first
    return (
        f"Rescue image blocked by org policy (compute.trustedImageProjects).\n"
        f"  Default rescue image project: {image_project}\n"
        f"  Allowed image projects:       {allowed_hint}\n"
        f"\n"
        f"To {command} with an approved image, run:\n"
        f"  $ gce-rescue {command} {instance_name} --zone={zone} "
        f"--project={project} "
        f"--rescue-image=projects/{example_project}/global/images/IMAGE\n"
        f"\n"
        f"  (An image family also works: .../global/images/family/FAMILY)"
    )


def check_rescue_image_firmware(compute, vm_info, project, zone, instance_name,
                                session_id, command, mode,
                                rescue_image_url=None) -> Optional[str]:
    """Pre-flight: does the rescue image have the firmware setting of the VM?

    Compute Engine only accepts a boot disk whose UEFI setting is the one of
    the VM, so a rescue disk from another image is refused after the VM was
    stopped. Checks --rescue-image, or else the default image for the VM's
    OS and architecture.

    Returns:
        An error message if the two differ, else None. Also None when the
        firmware of the VM or of the image is not known: then Compute Engine
        decides, see RESCUE_IMAGE_FIRMWARE in core.error_messages.
    """
    from ..core.config import RescueConfig, build_user_agent
    from ..orchestration.rescue import RescueOrchestrator
    from ..utils.os_detection import (
        BOOT_MODE_UEFI, BOOT_MODE_UNKNOWN, boot_mode_from_features,
        detect_architecture, detect_boot_mode, detect_os_type,
    )

    vm_mode = detect_boot_mode(vm_info)
    if vm_mode == BOOT_MODE_UNKNOWN:
        return None

    image_url = rescue_image_url
    if not image_url:
        config = RescueConfig()
        if detect_os_type(vm_info) == 'windows':
            image = (config.windows_rescue_image_project,
                     config.windows_rescue_image_family)
        elif detect_architecture(vm_info) == 'arm64':
            image = (config.arm64_rescue_image_project,
                     config.arm64_rescue_image_family)
        else:
            image = (config.rescue_image_project, config.rescue_image_family)
        image_url = 'projects/{}/global/images/family/{}'.format(*image)

    tracked = _create_tracked_client(compute, build_user_agent(
        session_id=session_id, command=command, mode=mode,
        step='image-preflight-firmware'))
    try:
        image_mode = boot_mode_from_features(
            RescueOrchestrator.fetch_custom_image(tracked, image_url))
    except Exception:  # pylint: disable=broad-except
        return None  # unreadable -> let the operation proceed

    if image_mode in (vm_mode, BOOT_MODE_UNKNOWN):
        return None

    needed = 'with' if vm_mode == BOOT_MODE_UEFI else 'without'
    return (
        f"Rescue image does not match the firmware of the VM.\n"
        f"  VM boots with:    {vm_mode.upper()}\n"
        f"  Image boots with: {image_mode.upper()} ({image_url})\n"
        f"\n"
        f"Compute Engine would refuse the rescue disk. Nothing was changed.\n"
        f"Use an image {needed} the UEFI_COMPATIBLE guest OS feature:\n"
        f"  $ gce-rescue {command} {instance_name} --zone={zone} "
        f"--project={project} "
        f"--rescue-image=projects/PROJECT/global/images/IMAGE\n"
        f"\n"
        f"To see the features of an image, run:\n"
        f"  $ gcloud compute images describe IMAGE --project=PROJECT "
        f"--format='value(guestOsFeatures[].type)'"
    )


def get_gcloud_config(key: str) -> Optional[str]:
    """
    Read configuration from gcloud config.

    Args:
        key: Config key (e.g., 'core/project', 'compute/zone')

    Returns:
        Config value or None
    """
    try:
        # Try to read from gcloud config
        import subprocess
        import platform

        # On Windows, gcloud is a batch file, need shell=True
        use_shell = platform.system() == 'Windows'
        result = subprocess.run(
            ['gcloud', 'config', 'get-value', key],
            capture_output=True,
            text=True,
            timeout=5,
            shell=use_shell
        )
        value = result.stdout.strip()
        return value if value and value != '(unset)' else None
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        # gcloud not available or error
        return None


def _parse_api_error(e: Exception, vm_name: str, zone: str, project: str = None) -> str:
    """Parse GCP API error and return user-friendly message."""
    error_str = str(e)

    if 'was not found' in error_str or 'notFound' in error_str:
        list_cmd = (f"gcloud compute instances list --project={project}"
                    if project else "gcloud compute instances list")
        lines = [
            f"Instance [{vm_name}] not found.",
            f"  Zone: {zone}",
        ]
        if project:
            lines.append(f"  Project: {project}")
        lines.append("")
        lines.append("To see available instances, run:")
        lines.append(f"  $ {list_cmd}")
        lines.append("")
        return "\n".join(lines)

    if 'Unknown zone' in error_str or (
        "Invalid value for field" in error_str and "'zone'" in error_str
    ):
        lines = [
            f"Invalid zone '{zone}'.",
            "",
            "To see available zones, run:",
            "  $ gcloud compute zones list"
            + (f" --project={project}" if project else ""),
            ""
        ]
        return "\n".join(lines)

    if 'forbidden' in error_str.lower() or 'permission' in error_str.lower() or '403' in error_str:
        # Distinguish between OAuth scope errors and IAM permission errors
        if 'insufficient authentication scopes' in error_str.lower() or 'insufficientPermissions' in error_str:
            lines = [
                "Insufficient authentication scopes.",
                "",
                "gce-rescue cannot access Compute Engine APIs with your current credentials.",
                "Run this to authenticate:",
                "  $ gcloud auth application-default login",
                ""
            ]
        else:
            lines = [
                "Permission denied.",
                "",
                "Your account may be missing required IAM roles.",
                "Required role: roles/compute.instanceAdmin.v1",
                "",
                "To check your roles:",
                f"  $ gcloud projects get-iam-policy {project or 'PROJECT_ID'} \\",
                "      --flatten='bindings[].members' \\",
                "      --filter='bindings.members:YOUR_EMAIL' \\",
                "      --format='table(bindings.role)'",
                "",
                "To grant access:",
                f"  $ gcloud projects add-iam-policy-binding {project or 'PROJECT_ID'} \\",
                "      --member='user:YOUR_EMAIL' \\",
                "      --role='roles/compute.instanceAdmin.v1'",
                ""
            ]
        return "\n".join(lines)

    if 'Invalid value for field' in error_str:
        lines = [
            "Invalid request parameters.",
            "",
            "Verify the following are correct:",
            f"  Instance: {vm_name}",
            f"  Zone: {zone}",
        ]
        if project:
            lines.append(f"  Project: {project}")
        lines.append("")
        return "\n".join(lines)

    # Fallback: return simplified error
    return f"API error: {error_str[:200]}\n"


def _validate_vm_exists(compute, project: str, zone: str, vm_name: str,
                        user_agent: str = None) -> tuple:
    """
    Validate VM exists and is in a valid state for rescue.

    Returns:
        (success: bool, vm_info: dict or None, error_message: str or None)
    """
    try:
        client = _create_tracked_client(compute, user_agent) if user_agent else compute
        vm = client.instances().get(
            project=project,
            zone=zone,
            instance=vm_name
        ).execute()

        # Check if already in rescue mode
        metadata = vm.get('metadata', {}).get('items', [])
        for item in metadata:
            if item.get('key') == 'rescue-mode':
                lines = [
                    f"Instance [{vm_name}] is already in rescue mode.",
                    "",
                    "To exit rescue mode and restore the VM, run:",
                    f"  $ gce-rescue restore {vm_name} --zone={zone} --project={project}",
                    ""
                ]
                return (False, None, "\n".join(lines))

        # Check VM state
        status = vm.get('status', 'UNKNOWN')
        invalid_states = ['STAGING', 'PROVISIONING', 'SUSPENDING', 'SUSPENDED', 'REPAIRING']
        if status in invalid_states:
            lines = [
                f"Instance [{vm_name}] is in state '{status}'.",
                "",
                "The VM must be in RUNNING or TERMINATED state to rescue.",
                "",
                "To check the current VM status, run:",
                f"  $ gcloud compute instances describe {vm_name} --zone={zone}"
                f" --project={project} --format='value(status)'",
                ""
            ]
            return (False, None, "\n".join(lines))

        return (True, vm, None)

    except Exception as e:
        return (False, None, _parse_api_error(e, vm_name, zone, project))


def _check_local_ssds(vm_info: dict) -> list:
    """Check if VM has Local SSDs attached. Returns list of Local SSD names."""
    if not vm_info:
        return []

    local_ssds = []
    for disk in vm_info.get('disks', []):
        if disk.get('type') == 'SCRATCH':
            local_ssds.append(disk.get('deviceName', 'unknown'))
    return local_ssds


def check_local_ssd_quiet_gate(vm_info, instance_name, zone, command,
                               quiet, force, project) -> tuple:
    """Shared Local SSD safety gate for rescue/repair/restore (quiet mode).

    Stopping a VM with Local SSDs permanently destroys their data. In --quiet
    mode there's no prompt, so require --force to opt into the loss explicitly
    (otherwise the stop fails mid-operation with a raw discard-local-ssd API
    error). Used by handle_rescue, handle_repair and handle_restore so the gate
    stays identical across subcommands.

    Args:
        vm_info: VM resource dict (from _validate_vm_exists).
        instance_name, zone, project: for the actionable --force command hint.
        command: 'rescue', 'repair' or 'restore' (used in the hint).
        quiet: whether --quiet was given.
        force: whether --force was given.

    Returns:
        (local_ssds, error_message): error_message is non-None only when the
        caller must abort (quiet + Local SSDs + no --force). local_ssds is the
        detected list (possibly empty) for the caller's interactive handling.
    """
    local_ssds = _check_local_ssds(vm_info)
    if local_ssds and quiet and not force:
        msg = (
            "VM has Local SSDs attached.\n\n"
            f"Local SSDs found: {', '.join(local_ssds)}\n\n"
            "WARNING: Stopping this VM will PERMANENTLY LOSE all data on"
            " Local SSDs!\n\n"
            "To proceed in quiet mode, use --force flag:\n"
            f"  $ gce-rescue {command} {instance_name} --zone={zone}"
            f" --project={project} --quiet --force"
        )
        return local_ssds, msg
    return local_ssds, None


def _validate_vm_for_restore(compute, project: str, zone: str, vm_name: str,
                             user_agent: str = None) -> tuple:
    """
    Validate VM exists and is in rescue mode for restore.

    Returns:
        (success: bool, vm_info: dict or None, error_message: str or None)
    """
    try:
        client = _create_tracked_client(compute, user_agent) if user_agent else compute
        vm = client.instances().get(
            project=project,
            zone=zone,
            instance=vm_name
        ).execute()

        # Check if in rescue mode
        metadata = vm.get('metadata', {}).get('items', [])
        in_rescue_mode = False
        for item in metadata:
            if item.get('key') == 'rescue-mode':
                in_rescue_mode = True
                break

        if not in_rescue_mode:
            lines = [
                f"Instance [{vm_name}] is not in rescue mode.",
                "",
                "To put the VM into rescue mode first, run:",
                f"  $ gce-rescue rescue {vm_name} --zone={zone} --project={project}",
                ""
            ]
            return (False, None, "\n".join(lines))

        return (True, vm, None)

    except Exception as e:
        return (False, None, _parse_api_error(e, vm_name, zone, project))
