"""Rescue command handler."""

import argparse
import sys
import time
import uuid
from datetime import datetime
from ..core.config import RescueConfig, OS_TYPE_WINDOWS, build_user_agent
from ..core.error_messages import get_error_suggestion
from ..utils.command_result import current_result
from ..utils.colors import warning_prefix, note_prefix, clear_lines
from ..utils.logger import setup_logging
from ..utils.snapshots import safety_snapshot_prefix
from ..orchestration.checkpoint import CheckpointManager
from ..orchestration import RescueOrchestrator
from ..orchestration.vm_progress import has_local_ssd as vm_has_local_ssd
from .output import OutputFormatter, print_error
from . import preflight
from . import checkpoint_ui


def handle_rescue(args: argparse.Namespace) -> int:
    """Handle rescue command."""
    from ..core.auth import AuthManager

    # Analytics: generate session ID and detect execution mode
    session_id = uuid.uuid4().hex[:12]
    is_auto = (
        args.quiet
        or getattr(args, 'format', 'disable') in ('json', 'yaml', 'value')
        or not sys.stdout.isatty()
    )
    mode = 'auto' if is_auto else 'interactive'

    # Get project from args or gcloud config
    project = args.project or preflight.get_gcloud_config('core/project')

    # Validate project is set
    if not project:
        print_error("No project specified.")
        print("", file=sys.stderr)
        print("Please specify a project using one of these methods:", file=sys.stderr)
        print("  1. --project=PROJECT_ID flag", file=sys.stderr)
        print("  2. gcloud config set project PROJECT_ID", file=sys.stderr)
        print("  3. Set CLOUDSDK_CORE_PROJECT environment variable", file=sys.stderr)
        return 1

    # Get compute client for API calls
    try:
        auth = AuthManager()
        compute, project = auth.get_client(project)
    except Exception as e:
        print_error(f"Authentication failed: {e}", 'Authentication')
        return 1
    current_result().fields['project'] = project

    # Check for an incomplete rescue. Detection also runs in --quiet mode:
    # starting a fresh rescue over a half-finished one fails later on the VM
    # state and can orphan its disks. Quiet runs only report it and exit
    # (never resume or roll back on their own), like repair --quiet (#212).
    checkpoint = None
    resuming = False
    checkpoint_mgr = CheckpointManager(compute, project, args.zone, args.instance_name)
    checkpoint = checkpoint_mgr.detect_incomplete(operation_type='rescue')
    checkpoint_ui._warn_ignored_checkpoint(checkpoint_mgr, args.instance_name)
    if checkpoint and args.quiet:
        checkpoint_ui._print_quiet_checkpoint_block(
            checkpoint, 'rescue', args.instance_name, args.zone, project,
        )
        return 1

    if checkpoint:
        vm_info, problem = checkpoint_ui._check_saved_progress(
            compute, project, args.zone, args.instance_name, checkpoint)
        action = checkpoint_ui._prompt_incomplete_operation(
            checkpoint, 'rescue', problem)

        if action == 'abort':
            current_result().record_aborted()
            return 0
        elif action == 'rollback':
            success = checkpoint_ui._handle_checkpoint_rollback(
                compute, project, args.zone, args.instance_name, checkpoint
            )
            return 0 if success else 1
        # action == 'continue': proceed with resume
        # The interrupted run had the user's consent to discard its data.
        has_local_ssd = isinstance(vm_info, dict) and vm_has_local_ssd(vm_info)
        resuming = True

    if not resuming:
        # Validate VM exists and state BEFORE confirmation
        ua = build_user_agent(
            session_id=session_id, command='rescue', mode=mode,
            step='vm-preflight'
        )
        valid, vm_info, error_msg = preflight._validate_vm_exists(
            compute, project, args.zone, args.instance_name,
            user_agent=ua
        )
        if not valid:
            print_error(error_msg)
            return 1

        os_err = preflight.check_fix_script_os(vm_info, args.fix_script)
        if os_err:
            print_error(os_err)
            return 1

        # Local SSD safety gate (shared with repair). In --quiet mode, require
        # --force; the interactive path warns + confirms below.
        local_ssds, ssd_err = preflight.check_local_ssd_quiet_gate(
            vm_info, args.instance_name, args.zone, 'rescue',
            args.quiet, args.force, project,
        )
        has_local_ssd = bool(local_ssds)
        if ssd_err:
            print_error(ssd_err)
            return 1

        # Validate --rescue-image BEFORE confirmation (fast-fail on bad URL,
        # non-existent image, or OS/arch mismatch; no destructive operations
        # performed). Shared helper used by both rescue and repair handlers.
        args.custom_rescue_image_size_gb = None
        if getattr(args, 'rescue_image', None):
            size_gb, err = preflight.validate_custom_rescue_image(
                compute, vm_info, args.rescue_image,
                session_id=session_id, command='rescue', mode=mode,
            )
            if err:
                print_error(err)
                return 1
            args.custom_rescue_image_size_gb = size_gb

        # Pre-flight: is the rescue image's project allowed by org policy?
        # Catches constraints/compute.trustedImageProjects BEFORE stopping the VM
        # (zero downtime). Fails open if the policy can't be read. Issue #122.
        image_project = preflight.resolve_rescue_image_project(
            vm_info, rescue_image_url=getattr(args, 'rescue_image', None)
        )
        policy_err = preflight.check_image_org_policy(
            compute, project, image_project, command='rescue',
            instance_name=args.instance_name, zone=args.zone,
        )
        if policy_err:
            print_error(policy_err)
            return 1

        # Pre-flight: would Compute Engine accept the image for this VM?
        firmware_err = preflight.check_rescue_image_firmware(
            compute, vm_info, project, args.zone, args.instance_name,
            session_id=session_id, command='rescue', mode=mode,
            rescue_image_url=getattr(args, 'rescue_image', None),
        )
        if firmware_err:
            print_error(firmware_err)
            return 1

    # Interactive confirmation (unless --quiet or resuming)
    if not args.quiet and not resuming:
        lines_printed = 0

        print(f"\nYou are about to rescue instance [{args.instance_name}] in zone"
              f" [{args.zone}] project [{project}].")
        lines_printed += 2
        print("")
        lines_printed += 1
        print("The following actions will be performed:")
        lines_printed += 1
        print(f" - Stop instance [{args.instance_name}].")
        lines_printed += 1
        if args.snapshot:
            print(" - Create a backup snapshot of the boot disk.")
        else:
            print(" - Snapshot creation skipped (--no-snapshot).")
        lines_printed += 1
        print(" - Detach the original boot disk.")
        lines_printed += 1
        print(" - Create a rescue disk and attach it as the new boot disk.")
        lines_printed += 1
        print(" - Replace startup-script metadata (original will be backed up).")
        lines_printed += 1
        print(" - Start the VM and attach original disk as secondary for repair.")
        lines_printed += 1
        if getattr(args, 'fix_script', None):
            print(f" - Run the custom fix script [{args.fix_script}] against"
                  f" the mounted disk.")
            lines_printed += 1

        if has_local_ssd:
            print(f" - {warning_prefix()} Data on Local SSDs"
                  f" ({', '.join(local_ssds)}) will be permanently lost.")
            lines_printed += 1

        print("")
        lines_printed += 1
        response = input("Do you want to continue (y/N)? ").strip().lower()
        lines_printed += 1

        if response not in ('y', 'yes'):
            print("\nAborted by user.")
            current_result().record_aborted()
            return 0

        clear_lines(lines_printed)

    # Convert to config
    from . import args_to_rescue_config
    config = args_to_rescue_config(args)

    if has_local_ssd:
        config.force = True

    # Setup logging
    debug = args.verbosity == 'debug'
    # Always a new local file, also when resuming: the checkpoint comes
    # from VM metadata and must not choose a path on this machine.
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_file = f"{args.instance_name}-rescue-{timestamp}.log"
    logger = setup_logging(
        level='DEBUG' if debug else 'INFO',
        log_file=log_file,
        debug=debug
    )

    vm_name = args.instance_name
    zone = args.zone

    if checkpoint:
        logger.debug("=== Session Resumed ===")
    logger.debug(f"GCE Rescue V2 - Rescue")
    logger.debug(f"Log file: {log_file}")
    logger.debug(f"VM: {vm_name}, Zone: {zone}, Project: {project}")

    try:
        # Create orchestrator
        orchestrator = RescueOrchestrator(
            compute=compute, project=project, zone=zone,
            vm_name=vm_name, config=config, logger=logger,
            log_file=log_file, session_id=session_id, mode=mode
        )

        # Set resume state if resuming from checkpoint
        if checkpoint:
            orchestrator.set_resume_state(checkpoint)
            # Resume is interactive: ask about disks that cannot be confirmed.
            orchestrator.confirm_disk = checkpoint_ui._confirm_disk
            logger.debug(f"Resuming from step {checkpoint.current_step + 1}")

        # Validate (skip if resuming)
        if not checkpoint and not orchestrator.validate():
            logger.error("Validation failed. Cannot proceed with rescue.")
            return 1

        # Execute
        if not orchestrator.execute():
            current_result().record_step_failure(orchestrator)
            if checkpoint and orchestrator.rollback_from_checkpoint:
                checkpoint_ui._roll_back_failed_resume(
                    compute, project, zone, vm_name, 'rescue', logger
                )
            logger.error("Rescue failed.")
            return 1

        # The VM is in rescue mode; report what happened in it.
        is_win = orchestrator.os_type == OS_TYPE_WINDOWS
        mounted = orchestrator.verification_succeeded
        mount_error = getattr(orchestrator, 'mount_error', None)
        fix_status = getattr(orchestrator, 'fix_script_status', None)
        rescue_log = ("C:\\gce-rescue.log" if is_win
                      else "/var/log/gce-rescue.log")
        serial_cmd = (f"$ gcloud compute instances get-serial-port-output"
                      f" {vm_name} --zone={zone} --project={project}")

        logger.info("")
        logger.info(f"Rescue mode enabled for instance [{vm_name}].")
        logger.info("")

        mount_path = (
            "D:\\ (or next available drive letter)" if is_win
            else "/mnt/sysroot"
        )
        if mounted:
            logger.info(f"Affected disk mounted at: {mount_path}")
        elif mount_error:
            logger.error(f"The affected disk was not mounted: {mount_error}")
            if config.fix_script:
                logger.info("Custom fix script did not run:"
                            f" {args.fix_script}")
        else:
            logger.info(f"Affected disk expected at: {mount_path}"
                        " (mount not confirmed)")
        if fix_status == 'completed':
            logger.info(f"Custom fix script completed: {args.fix_script}")
        elif fix_status == 'failed':
            logger.error(f"Custom fix script failed: {args.fix_script}"
                         f" ({orchestrator.fix_script_error})")
            logger.info("       Its output is on the serial console:")
            logger.info(f"       {serial_cmd}")
        elif fix_status == 'unknown':
            logger.info(f"{warning_prefix()} Could not confirm the result of"
                        f" the custom fix script: {args.fix_script}")
        snapshot_name = orchestrator.snapshot_name
        snapshot_warning = getattr(orchestrator, 'snapshot_warning', None)
        if snapshot_warning:
            logger.info(f"{warning_prefix()} {snapshot_warning}")
            if snapshot_name:
                logger.info("         Check that it is READY before you"
                            " change the disk:")
                logger.info(f"         $ gcloud compute snapshots describe"
                            f" {snapshot_name} --project={project}"
                            f" --format='value(status)'")
            else:
                # Named like ours, so that `restore` finds it.
                disk_name = orchestrator.original_disk_name
                prefix = safety_snapshot_prefix(disk_name)
                logger.info("         Create one before you change the disk:")
                logger.info(f"         $ gcloud compute snapshots create"
                            f" {prefix}{int(time.time())}"
                            f" --source-disk={disk_name}"
                            f" --source-disk-zone={zone} --project={project}")
        elif snapshot_name:
            logger.info(f"Backup snapshot: {snapshot_name}")
        logger.info("")

        if not mounted and not mount_error:
            wait_time = "1-2 minutes" if is_win else "30 seconds"
            creds_note = ", credentials" if is_win else ""
            # Be explicit when verification actually timed out (vs. an unknown
            # state), including how long we waited so the user can decide whether
            # to extend it with --verification-timeout.
            vr = getattr(orchestrator, 'verification_result', None)
            if vr and vr.details and vr.details.get('timed_out'):
                secs = vr.details.get('timeout_seconds')
                running = "disk mount"
                if config.fix_script:
                    running += " or custom fix script"
                logger.info(f"{note_prefix()} Startup verification timed out after"
                            f" {secs}s; {running} may still be in progress.")
            else:
                logger.info(f"{note_prefix()} Disk mount is still in progress.")
            logger.info(f"      Wait ~{wait_time} before connecting."
                        f" If disk is not available, check:")
            logger.info(f"      - Rescue log: {rescue_log}")
            logger.info(f"      - Serial console (mount status{creds_note}):")
            logger.info(f"        {serial_cmd}")
            logger.info("")

        logger.info("Next Steps:")

        if is_win:
            vm = compute.instances().get(
                project=project, zone=zone, instance=vm_name
            ).execute()
            external_ip = None
            internal_ip = None
            for iface in vm.get('networkInterfaces', []):
                if not internal_ip:
                    internal_ip = iface.get('networkIP')
                for access in iface.get('accessConfigs', []):
                    if access.get('natIP'):
                        external_ip = access.get('natIP')
                        break

            logger.info("1. Connect via RDP:")
            if external_ip:
                logger.info(f"   IP: {external_ip}")
            else:
                logger.info(f"   IP: {internal_ip} (internal - use IAP tunnel)")
                logger.info(f"   Tunnel: gcloud compute start-iap-tunnel {vm_name}"
                            f" 3389 --local-host-port=localhost:3389"
                            f" --zone={zone} --project={project}")
            logger.info("   User: rescue_admin")
            # The guest agent creates the account and returns its password
            # encrypted to this command, so it never passes through metadata,
            # serial output or this log.
            logger.info("   Password: run this, then sign in with the password it shows:")
            logger.info(f"   $ gcloud compute reset-windows-password {vm_name}"
                        f" --user=rescue_admin --zone={zone} --project={project}")
            logger.info("")
            if mount_error:
                logger.info("2. Check why the disk was not mounted, e.g. with"
                            f" Get-Disk (rescue log: {rescue_log}).")
            else:
                logger.info(
                    "2. Fix the issue (affected boot disk partitions"
                    f" {'are' if mounted else 'should be'}"
                    " mounted starting from D:\\ onward).")
            logger.info("")
            logger.info("3. Restore original configuration:")
            logger.info(f"   $ gce-rescue restore {vm_name}"
                        f" --zone={zone} --project={project}")
        else:
            logger.info("1. Connect to the instance:")
            logger.info("   a. Using gcloud CLI (add --tunnel-through-iap if needed):")
            logger.info(f"      $ gcloud compute ssh {vm_name}"
                        f" --zone={zone} --project={project}")
            logger.info("   OR")
            logger.info("   b. Using Google Cloud Console:")
            logger.info(f"      https://ssh.cloud.google.com/v2/ssh/projects/{project}"
                        f"/zones/{zone}/instances/{vm_name}"
                        f"?authuser=0&hl=en_US&useAdminProxy=true")
            logger.info("")
            if mount_error:
                logger.info("2. Check why the disk was not mounted, e.g. with"
                            f" lsblk -f (rescue log: {rescue_log}).")
            else:
                logger.info("2. Fix the issue (affected boot disk"
                            f" {'is' if mounted else 'should be'}"
                            " mounted at /mnt/sysroot).")
            logger.info("")
            logger.info("3. Restore original configuration:")
            logger.info(f"   $ gce-rescue restore {vm_name}"
                        f" --zone={zone} --project={project}")

        logger.info("")

        # The VM is in rescue mode, also when the disk or the fix script failed.
        result = current_result()
        result.status = 'RESCUE_MODE'
        success = not mount_error and fix_status != 'failed'
        if not success:
            result.record_not_done('RESCUE_MODE')
        if mount_error:
            result.record_error(
                f"The affected disk was not mounted: {mount_error}",
                'Verify Startup')
        elif fix_status == 'failed':
            result.record_error(
                f"Custom fix script failed: {orchestrator.fix_script_error}",
                'Custom Fix Script')

        if args.format == 'table':
            print(OutputFormatter.format_output(
                result.document('rescue', vm_name, zone, project, 0),
                args.format))

        # json and yaml are printed by main(), also when the command fails
        result.fields['mountStatus'] = ('mounted' if mounted else
                                        'failed' if mount_error else
                                        'unconfirmed')

        return 0 if success else 1

    except Exception as e:
        error_msg = str(e)
        current_result().record_error(error_msg)
        suggestion = get_error_suggestion(error_msg)
        if suggestion:
            logger.error(suggestion.format(
                vm_name=vm_name, zone=zone, project=project
            ))
        else:
            logger.error(f"Unexpected error: {error_msg}")
        if debug:
            logger.exception("Full traceback:")
        logger.info("")
        return 1
