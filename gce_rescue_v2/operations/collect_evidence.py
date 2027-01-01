"""Save what is known about a VM that does not boot in one zip file.

The file is meant for a person who looks into a failure that no diagnose
pattern matches, for example in a support case. This operation only reads from
the Compute API and does not modify the VM.
"""

import io
import json
import os
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from ..core.config import VERSION
from .base import BaseOperation, OperationResult, extract_error_message

SERIAL_PORTS = (1, 2, 3, 4)

# The fields of a disk that describe the layout.
_ATTACHED_DISK_FIELDS = (
    'deviceName', 'index', 'boot', 'type', 'mode', 'interface', 'autoDelete',
    'source',
)
_DISK_FIELDS = (
    'name', 'status', 'sizeGb', 'type', 'architecture', 'physicalBlockSizeBytes',
    'sourceImage', 'sourceSnapshot', 'sourceDisk', 'licenses',
    'guestOsFeatures', 'replicaZones',
)

_README = """\
GCE Rescue evidence bundle

VM:      {vm_name}
Zone:    {zone}
Project: {project}
Created: {created}

REVIEW THIS BUNDLE BEFORE YOU SHARE IT.
The serial port output and the journal are saved as they are. They can contain
passwords, keys or other private data that a program on the VM printed.
instance.json can contain IP addresses and service account emails.
Of the VM metadata, only the keys are saved, not the values.

Contents:
{contents}
"""


def describe_instance(vm: Dict[str, Any]) -> Dict[str, Any]:
    """Return the instance description without the metadata values.

    Metadata can contain secrets, so only its keys are kept.
    """
    description = {key: value for key, value in vm.items()
                   if key not in ('metadata', 'partnerMetadata')}
    items = (vm.get('metadata') or {}).get('items') or []
    description['metadataKeys'] = sorted(item.get('key', '') for item in items)
    if vm.get('partnerMetadata'):
        description['partnerMetadataKeys'] = sorted(vm['partnerMetadata'])
    return description


class CollectEvidenceOperation(BaseOperation):
    """Save the evidence of a boot failure in a zip file."""

    @property
    def name(self) -> str:
        """Display name for this operation."""
        return "Collect Evidence"

    def execute(self, vm_name: str, output_dir: str = '.',
                journal: Optional[str] = None,
                journal_skipped_reason: str = 'not collected',
                tracking_label: Optional[str] = None) -> OperationResult:
        """Collect the evidence and write the bundle.

        An item that cannot be read does not stop the others. The manifest of
        the bundle has the status of every item.

        Args:
            vm_name: Name of the VM.
            output_dir: Directory for the bundle.
            journal: Last lines of the guest journal, or None without them.
            journal_skipped_reason: Why there is no journal. The bundle shows it.
            tracking_label: Optional tracking User-Agent string.

        Returns:
            OperationResult with the `path` of the bundle and the status of
            its `items` in `details`. It fails when nothing could be read from
            the VM or the file could not be written.
        """
        self._log_debug(f"Executing {self.name}: {vm_name}")
        files: Dict[str, str] = {}
        items: Dict[str, Dict[str, str]] = {}

        try:
            compute = (self._create_tracked_client(tracking_label)
                       if tracking_label else self.compute)
        except Exception as e:
            return self._failed(extract_error_message(e))

        def collect(item: str, filename: str, read: Callable[[], str]):
            try:
                text = read()
            except Exception as e:
                reason = extract_error_message(e)
                self._log_debug(f"Could not read {item}: {reason}")
                items[item] = {'status': 'failed', 'reason': reason}
                return
            if text:
                files[filename] = text
                items[item] = {'status': 'saved', 'file': filename}
            else:
                items[item] = {'status': 'empty'}

        for port in SERIAL_PORTS:
            collect(f'serialPort{port}', f'serial-port-{port}.txt',
                    lambda: self._read_serial_port(compute, vm_name, port))

        vm: Dict[str, Any] = {}

        def read_instance() -> str:
            vm.update(compute.instances().get(
                project=self.project, zone=self.zone, instance=vm_name
            ).execute())
            return _to_json(describe_instance(vm))

        collect('instance', 'instance.json', read_instance)
        if vm:
            disks = [self._describe_disk(compute, disk)
                     for disk in vm.get('disks', [])]
            collect('disks', 'disks.json', lambda: _to_json(disks))
            unread = sum('error' in disk for disk in disks)
            if unread:
                items['disks'].update(
                    status='partial',
                    reason=f'{unread} of {len(disks)} disks could not be read')
        else:
            items['disks'] = {'status': 'failed',
                              'reason': 'the instance could not be read'}

        if not files:
            return self._failed(items['instance'].get('reason', 'no data'),
                                items)

        if journal is None:
            items['journal'] = {'status': 'skipped',
                                'reason': journal_skipped_reason}
        else:
            collect('journal', 'journal.txt', lambda: journal)

        created = datetime.now(timezone.utc)
        path = Path(output_dir) / (
            f"gce-rescue-evidence-{vm_name}-{created:%Y%m%d-%H%M%S}.zip")
        try:
            _write_private(path, self._build_zip(vm_name, created, files, items))
        except OSError as e:
            return self._failed(f"could not write {path}: {e.strerror or e}",
                                items)

        self._log_debug(f"Evidence saved to {path}")
        return OperationResult(
            operation_name=self.name,
            success=True,
            message=f"Evidence saved to {path}",
            details={'path': str(path), 'items': items}
        )

    def rollback(self, rollback_data: dict,
                 tracking_label: Optional[str] = None) -> bool:
        """No-op: nothing on the VM was changed, and the bundle is kept."""
        return True

    def _failed(self, reason: str,
                items: Optional[Dict[str, Dict[str, str]]] = None
                ) -> OperationResult:
        message = f"Failed to collect evidence: {reason}"
        self._log_debug(message)
        return OperationResult(
            operation_name=self.name, success=False, message=message,
            error=message, details={'items': items or {}}
        )

    def _read_serial_port(self, compute, vm_name: str, port: int) -> str:
        return compute.instances().getSerialPortOutput(
            project=self.project, zone=self.zone, instance=vm_name, port=port
        ).execute().get('contents', '')

    def _describe_disk(self, compute, attached: Dict[str, Any]) -> Dict[str, Any]:
        """Describe an attached disk. Partitions are only visible in the guest."""
        layout = _pick(attached, _ATTACHED_DISK_FIELDS)
        source = attached.get('source')
        if not source:  # a Local SSD is not a disk resource
            layout['sizeGb'] = attached.get('diskSizeGb')
            return layout
        disk_name = source.split('/')[-1]
        try:
            if '/regions/' in source:
                region = source.split('/regions/')[1].split('/')[0]
                request = compute.regionDisks().get(
                    project=self.project, region=region, disk=disk_name)
            else:
                request = compute.disks().get(
                    project=self.project, zone=self.zone, disk=disk_name)
            layout['disk'] = _pick(request.execute(), _DISK_FIELDS)
        except Exception as e:
            layout['error'] = extract_error_message(e)
        return layout

    def _build_zip(self, vm_name: str, created: datetime,
                   files: Dict[str, str],
                   items: Dict[str, Dict[str, str]]) -> bytes:
        timestamp = created.isoformat(timespec='seconds')
        contents = '\n'.join(
            f"- {item}: {state.get('file') or state['status']}"
            + (f" ({state['reason']})" if 'reason' in state else '')
            for item, state in items.items()
        )
        readme = _README.format(
            vm_name=vm_name, zone=self.zone, project=self.project,
            created=timestamp, contents=contents)
        manifest = _to_json({
            'gceRescueVersion': VERSION,
            'created': timestamp,
            'project': self.project,
            'zone': self.zone,
            'instance': vm_name,
            'items': items,
        })
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as bundle:
            for filename, text in {'README.txt': readme,
                                   'manifest.json': manifest, **files}.items():
                bundle.writestr(filename,
                                text.encode('utf-8', 'backslashreplace'))
        return buffer.getvalue()


def _pick(source: Dict[str, Any], fields) -> Dict[str, Any]:
    return {field: source[field] for field in fields if field in source}


def _to_json(value: Any) -> str:
    return json.dumps(value, indent=2) + '\n'


def _write_private(path: Path, data: bytes):
    """Write a new file that only the current user can read."""
    def opener(name, flags):
        return os.open(name, flags, 0o600)

    try:
        with open(path, 'xb', opener=opener) as f:
            f.write(data)
    except FileExistsError:
        raise
    except OSError:
        path.unlink(missing_ok=True)  # do not leave half a bundle
        raise
