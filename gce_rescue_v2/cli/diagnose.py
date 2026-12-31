"""Diagnose command handler."""

import argparse
import logging
import sys
import uuid
from ..core.config import build_user_agent
from ..utils.command_result import current_result
from ..utils.report_formatter import DiagnosisReportFormatter
from .output import OutputFormatter, _Spinner, print_error
from .preflight import get_gcloud_config, _create_tracked_client


def handle_diagnose(args: argparse.Namespace) -> int:
    """Handle diagnose command."""
    from ..core.auth import AuthManager
    from ..operations import DiagnoseOperation
    from ..validators import (
        ValidationRunner,
        CredentialsValidator,
        DiagnosePermissionsValidator,
    )

    # Analytics: generate session ID and detect execution mode
    session_id = uuid.uuid4().hex[:12]
    is_auto = (
        args.quiet if hasattr(args, 'quiet') else False
    ) or (
        getattr(args, 'format', 'disable') in ('json', 'yaml', 'value')
    ) or not sys.stdout.isatty()
    mode = 'auto' if is_auto else 'interactive'

    # Get project from args or gcloud config
    project = args.project or get_gcloud_config('core/project')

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

    # Setup logging
    debug = args.verbosity == 'debug'
    log_level = logging.DEBUG if debug else logging.WARNING
    logging.basicConfig(
        level=log_level,
        format='%(levelname)s: %(message)s'
    )
    logger = logging.getLogger(__name__)

    # Pre-flight validation: credentials + permissions + VM state
    runner = ValidationRunner()
    runner.add(CredentialsValidator(compute, project, args.zone))
    val_ua = build_user_agent(
        session_id=session_id, command='diagnose', mode=mode,
        step='val-iam'
    )
    runner.add(DiagnosePermissionsValidator(
        compute, project, args.zone, args.instance_name,
        tracking_label=val_ua
    ))

    spinner = _Spinner("Checking VM state")
    if not debug:
        spinner.start()
    results = runner.run_all(logger)

    # Also fetch VM info for state/rescue/OS checks under the same spinner
    vm = None
    try:
        vm_ua = build_user_agent(
            session_id=session_id, command='diagnose', mode=mode,
            step='vm-state'
        )
        tracked = _create_tracked_client(compute, vm_ua)
        vm = tracked.instances().get(
            project=project, zone=args.zone, instance=args.instance_name
        ).execute()
    except Exception as e:
        logger.debug(f"Could not fetch VM info: {e}")
        # VM existence validated during diagnose execution

    if not debug:
        spinner.stop()

    if not results.all_passed():
        results.print_failures()
        return 1

    # OS info for analytics (populated below if VM info available)
    os_type = None
    arch = None
    flavor = None

    # Pre-flight checks on VM (rescue mode first, then state, then OS)
    if vm:
        # Rescue mode check first -- always suggest restoring
        metadata_items = vm.get('metadata', {}).get('items', [])
        if any(item.get('key') == 'rescue-mode' for item in metadata_items):
            print_error(f"Instance [{args.instance_name}] is in rescue mode.")
            print("", file=sys.stderr)
            print("Serial console shows the rescue environment, not original boot errors.",
                  file=sys.stderr)
            print("Restore the VM first, then run diagnose:", file=sys.stderr)
            print(f"  $ gce-rescue restore {args.instance_name} --zone={args.zone}"
                  f" --project={project}", file=sys.stderr)
            return 1

        # Must be RUNNING (serial console has no logs when terminated)
        vm_status = vm.get('status', 'UNKNOWN')
        if vm_status != 'RUNNING':
            print_error(f"Instance [{args.instance_name}] is {vm_status}.")
            print("", file=sys.stderr)
            print("Diagnose requires serial console output from a running VM.",
                  file=sys.stderr)
            if vm_status == 'TERMINATED':
                print("Start the VM first:", file=sys.stderr)
                print(f"  $ gcloud compute instances start {args.instance_name}"
                      f" --zone={args.zone} --project={project}", file=sys.stderr)
            return 1

        # Detect OS info for analytics and OS-scoped pattern matching.
        # Diagnose is read-only and now ships Windows boot categories, so it
        # runs on Windows as well as Linux -- the engine scopes patterns to
        # the detected OS (issue #124). Windows boot-manager errors surface on
        # serial port 2, which DiagnoseOperation fetches for Windows VMs.
        from ..utils.os_detection import (
            detect_os_type, detect_architecture, detect_os_flavor
        )
        os_type = detect_os_type(vm)
        arch = detect_architecture(vm)
        flavor = detect_os_flavor(vm)

    # Create and execute diagnose operation
    try:
        diagnose_op = DiagnoseOperation(compute, project, args.zone, logger)

        spinner = _Spinner("Analyzing serial console output")
        if not debug:
            spinner.start()
        diag_ua = build_user_agent(
            session_id=session_id, command='diagnose',
            os_type=os_type, arch=arch, flavor=flavor,
            mode=mode, step='diagnose'
        )
        result = diagnose_op.execute(
            args.instance_name, tracking_label=diag_ua, stabilize=True
        )
        if not debug:
            spinner.stop()

        if not result.success:
            # Operation failed (e.g., serial console disabled)
            print_error(result.message, result.operation_name)

            # Print recommendations if available
            if result.rollback_data and result.rollback_data.get('recommendations'):
                print("", file=sys.stderr)
                for rec in result.rollback_data['recommendations']:
                    print(f"  {rec}", file=sys.stderr)

            return 1

        # Operation succeeded - format and print results
        diagnosis = result.rollback_data

        # json and yaml are printed by main(), also when the command fails
        if args.format in ('json', 'yaml'):
            current_result().fields = diagnosis
            return 0
        if args.format == 'table':
            print(OutputFormatter.format_output(diagnosis, args.format))
            return 0

        # Otherwise, print human-readable output
        diagnosis['project'] = project
        formatter = DiagnosisReportFormatter()
        print(formatter.format_report(diagnosis))

        return 0

    except Exception as e:
        logger.error(f"Unexpected error during diagnosis: {e}", exc_info=debug)
        print_error(f"Unexpected error: {e}", 'Diagnose VM')
        return 1
