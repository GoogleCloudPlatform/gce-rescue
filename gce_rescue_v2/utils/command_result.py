"""
Result document of a command, for --format=json and --format=yaml.

The code that knows why a command failed is often far from the code that
prints the document. It records what happened here, and the CLI prints one
document when the command ends, whatever way it ends.
"""

import re
from typing import Any, Dict, Optional

# Step name for errors found before the VM is changed.
PREFLIGHT = 'Pre-flight'

_ANSI_RE = re.compile(r'\033\[[0-9;]*m')


class CommandResult:
    """What one run of a command did."""

    def __init__(self):
        self.status: Optional[str] = None
        self.error: Optional[str] = None
        self.failed_step: Optional[str] = None
        self.not_done = False
        self.fields: Dict[str, Any] = {}  # added to the document

    def record_error(self, message: str, step: Optional[str] = None) -> None:
        """Keep the reason of a failure. The first one is the cause."""
        if self.error is None:
            self.error = _ANSI_RE.sub('', str(message)).strip()
            self.failed_step = step

    def record_step_failure(self, orchestrator: Any) -> None:
        """Keep the failed step of a rescue or restore workflow, if any."""
        tracker = getattr(orchestrator, 'state_tracker', None)
        operations = tracker.operations if tracker else []
        if operations and not operations[-1].success:
            self.record_error(operations[-1].message,
                              operations[-1].operation_name)

    def record_not_done(self, status: str) -> None:
        """The command stopped, or was undone, before its work was done."""
        self.status = status
        self.not_done = True

    def record_aborted(self) -> None:
        """The user answered no, or left a prompt."""
        self.record_not_done('ABORTED')
        self.record_error('Aborted by user.')

    def document(self, command: Optional[str], instance: Optional[str],
                 zone: Optional[str], project: Optional[str],
                 exit_code: int) -> Dict[str, Any]:
        """Build the document that is printed for this run."""
        success = exit_code == 0 and not self.not_done
        if command == 'diagnose' and success:
            # The diagnosis is the document; its status is that of the VM.
            return {**self.fields, 'operation': command, 'success': True}
        document = {
            'instanceName': instance,
            'zone': zone,
            'project': project,
            'status': self.status,
            'operation': command,
        }
        document.update(self.fields)
        document['success'] = success
        if exit_code != 0:
            if not self.not_done:
                document['status'] = 'FAILED'
            document['error'] = self.error or f"{command} failed"
            document['failedStep'] = self.failed_step
        return document


_current = CommandResult()


def start_result() -> CommandResult:
    """Forget the previous run, and return the result of a new one."""
    global _current
    _current = CommandResult()
    return _current


def current_result() -> CommandResult:
    """The result of the running command."""
    return _current
