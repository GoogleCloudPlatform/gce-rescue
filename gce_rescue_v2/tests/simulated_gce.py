"""In-memory Compute Engine with one VM, for running the real commands.

Only the HTTP transport, the credentials, the clock and the keyboard are
replaced. The commands, the orchestrators and the Google API client run
unchanged, so a test sees the same requests, errors and saved progress as a
real run:

    gce = SimulatedGCE()
    with gce.active():
        assert gce.run('rescue', '--quiet') == 0
        assert gce.run('restore', '--quiet') == 0
    assert gce.vm_state() == before

The model changes state only when an operation finishes, as Compute Engine
does, and refuses what Compute Engine refuses (a second boot disk, deleting
an attached disk, an outdated metadata fingerprint, a missing permission).

Faults are injected per request that changes something, by call name (see
SimulatedGCE.calls, e.g. 'stop', 'attach rescue-disk', 'setMetadata') or by
position within the command (1 is its first request):

    gce.interrupt('detach boot-disk')            # Ctrl+C, request accepted
    gce.interrupt('detach boot-disk', sent=False)  # Ctrl+C before the request
    gce.fail('start')                            # the operation ends in error
    gce.outage(after='delete rescue-disk')       # the VM cannot be read
    gce.denied.add('compute.disks.use')          # the permission is missing
    gce.snapshot_status = 'FAILED'               # how new snapshots end
"""

import contextlib
import copy
import functools
import io
import json
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Union
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import google.auth.credentials
import googleapiclient.http
import httplib2
from googleapiclient import discovery, discovery_cache

PROJECT = 'test-project'
ZONE = 'us-central1-a'
VM = 'vm-1'
BOOT_DISK = 'boot-disk'

_ROOT = 'https://www.googleapis.com/compute/v1/'
_ZONE_URL = f'{_ROOT}projects/{PROJECT}/zones/{ZONE}'
_RESCUE_DISK_RE = re.compile(r'^rescue-disk-\d+$')

# Seconds an operation runs before it takes effect.
_DURATION = {'stop': 12, 'start': 8}
_DEFAULT_DURATION = 3

# The only image without UEFI_COMPATIBLE.
BIOS_IMAGE = 'bios-image'

_MACHINE_TYPES = [
    {'name': 'e2-small', 'memoryMb': 2048, 'guestCpus': 2},
    {'name': 'e2-medium', 'memoryMb': 4096, 'guestCpus': 2},
    {'name': 'e2-standard-2', 'memoryMb': 8192, 'guestCpus': 2},
]


# The API methods the model answers. The client offers nothing else, so a new
# call in the code fails here until the model supports it.
_METHODS = {
    'instances': ('get', 'stop', 'start', 'attachDisk', 'detachDisk',
                  'setMetadata', 'setMachineType', 'getSerialPortOutput',
                  'getGuestAttributes', 'testIamPermissions',
                  'listReferrers'),
    'disks': ('get', 'insert', 'delete', 'createSnapshot',
              'testIamPermissions'),
    'snapshots': ('get', 'list', 'delete'),
    'images': ('get', 'getFromFamily'),
    'projects': ('get', 'getEffectiveOrgPolicy'),
    'machineTypes': ('get', 'list'),
    'zoneOperations': ('get',),
}


@functools.lru_cache
def _api_description(service: str, version: str) -> Dict[str, Any]:
    """The API description shipped with the client, cut down to _METHODS.

    Building the complete client takes most of the time of a test.
    """
    document = json.loads(
        discovery_cache.get_static_doc(service, version))
    document['resources'] = {
        name: {'methods': {m: d for m, d in resource['methods'].items()
                           if m in _METHODS[name]}}
        for name, resource in document['resources'].items()
        if name in _METHODS and 'methods' in resource}
    # The client only needs to know which responses have pages; the rest of
    # the types is documentation.
    document['schemas'] = {
        name: {'id': name, 'type': 'object', 'properties': {
            key: value for key, value in schema.get('properties', {}).items()
            if key == 'nextPageToken'}}
        for name, schema in document['schemas'].items()}
    return document


def _build_client(service, version, credentials=None, requestBuilder=None,
                  **_):
    client = discovery.build_from_document(
        _api_description(service, version), credentials=credentials,
        requestBuilder=requestBuilder or googleapiclient.http.HttpRequest)
    for name in _METHODS:
        if hasattr(client, name):  # keep each resource, not one per use
            setattr(client, name, functools.lru_cache(getattr(client, name)))
    return client


def _guest_os_features(uefi: bool) -> List[Dict[str, str]]:
    return [{'type': 'VIRTIO_SCSI_MULTIQUEUE'}] + (
        [{'type': 'UEFI_COMPATIBLE'}] if uefi else [])


class ApiError(Exception):
    """An error response of the API."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class _Tee(io.StringIO):
    """Keeps what is written to it, and copies it to another stream."""

    def __init__(self, copy_to: io.StringIO):
        super().__init__()
        self._copy_to = copy_to

    def write(self, text: str) -> int:
        self._copy_to.write(text)
        return super().write(text)


class _Fault:
    def __init__(self, kind: str, call: Union[str, int], times: Optional[int],
                 message: str = '', seconds: float = 0):
        self.kind = kind
        self.call = call
        self.times = times
        self.message = message
        self.seconds = seconds


class SimulatedGCE:
    """One VM with its disks, snapshots, metadata and operations."""

    def __init__(self, metadata: Optional[Dict[str, str]] = None,
                 machine_type: str = 'e2-small', boot_disk: str = BOOT_DISK,
                 data_disk: Optional[str] = None):
        self.boot_disk = boot_disk
        self.now = float(int(time.time()))
        self.denied = set()
        self.needed = set()
        self.calls: List[str] = []
        self.output = ''
        # Code page of the file or console that the commands print to. None
        # stands for one that can show every character.
        self.encoding: Optional[str] = None
        self.answers: Dict[str, str] = {}
        self.questions: List[str] = []
        # Press Enter when asked to confirm a disk, instead of its name.
        self.decline_disks = False
        # Console text of a fault on the boot disk, printed on every boot
        # until a repair script has run against the disk.
        self.console_fault = ''
        # What the repair script reports once it has run.
        self.fix_line = '[FIXED] fstab: entry'
        # What the startup script of the rescue VM prints, if not its normal
        # end. Without GCE-RESCUE-COMPLETE it does not finish.
        self.startup_output: Optional[str] = None
        self.serial = ''
        self._console_later: List[tuple] = []
        # Firmware of the VM; a new boot disk must have the same setting. None
        # accepts every disk. set_firmware() also lists it on the boot disk.
        self.uefi: Optional[bool] = None
        self.snapshots: Dict[str, Dict[str, Any]] = {}
        self.snapshot_status = 'READY'
        # Seconds the VM keeps stopping after a start that failed.
        self.stopping_after_failed_start = 0
        # Instance groups the VM is in, e.g. 'zones/us-central1-a/web'.
        self.groups: List[str] = []
        self._faults: List[_Fault] = []
        self._operations: Dict[str, Dict[str, Any]] = {}
        self._request_ids: Dict[str, str] = {}
        self._script_done = False
        self._unsupported: Optional[str] = None
        self._outage: Optional[Dict[str, Any]] = None
        self.disks = {boot_disk: {
            'name': boot_disk, 'id': '1001', 'sizeGb': '10', 'status': 'READY',
            'selfLink': f'{_ZONE_URL}/disks/{boot_disk}',
        }}
        self.vm = {
            'name': VM, 'id': '7001', 'status': 'RUNNING',
            'selfLink': f'{_ZONE_URL}/instances/{VM}',
            'machineType': f'{_ZONE_URL}/machineTypes/{machine_type}',
            'networkInterfaces': [{'networkIP': '10.0.0.2'}],
            'disks': [{
                'type': 'PERSISTENT', 'mode': 'READ_WRITE', 'boot': True,
                'source': f'{_ZONE_URL}/disks/{boot_disk}',
                'deviceName': 'persistent-disk-0', 'autoDelete': True,
                'interface': 'SCSI', 'architecture': 'X86_64',
                'licenses': [f'{_ROOT}projects/debian-cloud/global/licenses/'
                             'debian-12-bookworm'],
            }],
            'metadata': {'fingerprint': 'fp-0', 'items': [
                {'key': k, 'value': v} for k, v in (metadata or {}).items()]},
        }

        if data_disk:
            self.disks[data_disk] = {
                'name': data_disk, 'id': '1002', 'sizeGb': '50',
                'status': 'READY', 'selfLink': f'{_ZONE_URL}/disks/{data_disk}'}
            self.vm['disks'].append({
                'type': 'PERSISTENT', 'mode': 'READ_WRITE', 'boot': False,
                'source': f'{_ZONE_URL}/disks/{data_disk}',
                'deviceName': data_disk, 'autoDelete': False,
                'interface': 'SCSI', 'architecture': 'X86_64'})

    # --- test interface ----------------------------------------------------

    @contextlib.contextmanager
    def active(self):
        """Route the API client, credentials, clock and prompts to this VM."""
        real_sleep = time.sleep

        def sleep(seconds):
            if threading.current_thread() is threading.main_thread():
                self.now += seconds
            else:
                real_sleep(0.005)  # progress spinner

        credentials = google.auth.credentials.AnonymousCredentials()
        with mock.patch.object(httplib2.Http, 'request', self._http_request), \
                mock.patch('googleapiclient.discovery.build', _build_client), \
                mock.patch('google.auth.default',
                           return_value=(credentials, PROJECT)), \
                mock.patch('time.sleep', sleep), \
                mock.patch('time.time', lambda: self.now), \
                mock.patch('builtins.input', self._input), \
                mock.patch('gce_rescue_v2.cli.VersionChecker'):
            yield self

    def run(self, command: str, *flags: str, choice: str = '1',
            finish: str = 'y') -> int:
        """Run a gce-rescue command and return its exit code.

        What it printed is in `output` (`stdout` has the standard output
        alone), the requests it made in `calls` and the questions it asked in
        `questions`.

        Args:
            command: 'rescue', 'restore', 'repair' or 'diagnose'.
            flags: Extra command line flags.
            choice: Answer when saved progress is found: '1' continue,
                '2' roll back, '3' abort.
            finish: Answer to finishing an interrupted machine type change.
        """
        from gce_rescue_v2.cli import main

        self.answers = {'Enter your choice': choice,
                        'Type the disk name': self.boot_disk,
                        'continue (y/N)': 'y',
                        'Finish the change': finish}
        self.calls = []
        self.questions = []
        argv = ['gce-rescue', command, VM, f'--zone={ZONE}',
                f'--project={PROJECT}', *flags]
        output = (io.TextIOWrapper(io.BytesIO(), encoding=self.encoding)
                  if self.encoding else io.StringIO())
        stdout = _Tee(output)
        try:
            with mock.patch.object(sys, 'argv', argv), \
                    contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(output):
                code = main()
        finally:
            output.seek(0)
            self.output = output.read()
            self.stdout = stdout.getvalue()
            print(self.output)  # shown by pytest when the test fails
            if self._unsupported:
                # Raised here because the commands handle most exceptions.
                raise NotImplementedError(self._unsupported)
            missing = re.search(r"'Resource' object has no attribute .*",
                                self.output)
            if missing:
                raise NotImplementedError(f'{missing.group()} (see _METHODS)')
        self.finish_operations()
        return code

    def finish_operations(self):
        """Let everything finish that still runs at Compute Engine."""
        self.now = max([self.now + 60] + [
            operation['done_at'] for operation in self._operations.values()])
        self._settle()

    def set_firmware(self, uefi: bool, listed: bool = True):
        """Let the VM boot with UEFI or BIOS.

        Args:
            uefi: Whether the VM boots with UEFI.
            listed: Whether the boot disk lists its guest OS features. Those
                of older images do not.
        """
        self.uefi = uefi
        if listed:
            self.vm['disks'][0]['guestOsFeatures'] = _guest_os_features(uefi)

    def add_local_ssd(self):
        """Attach a Local SSD. It has no disk resource."""
        self.vm['disks'].append({
            'type': 'SCRATCH', 'mode': 'READ_WRITE', 'boot': False,
            'deviceName': 'local-ssd-0', 'autoDelete': True,
            'interface': 'NVME'})

    def operation_error(self, operation: Dict[str, Any]) -> Optional[str]:
        """The error of a finished operation, None if it succeeded."""
        return self._operations[operation['name']]['error']

    def print_later(self, seconds: float, text: str):
        """Let the VM print text to its console after some time."""
        self._console_later.append((self.now + seconds, text))

    def reboot(self):
        """Boot again, e.g. to print a console_fault that was just set."""
        self._boot()

    def interrupt(self, call: Union[str, int], sent: bool = True):
        """Press Ctrl+C at the first matching request."""
        self._faults.append(_Fault('sent' if sent else 'unsent', call, 1))

    def fail(self, call: Union[str, int], times: Optional[int] = 1,
             message: str = 'ZONE_RESOURCE_POOL_EXHAUSTED'):
        """End matching operations in an error (times=None: every one)."""
        self._faults.append(_Fault('fail', call, times, message))

    def delay(self, call: str, seconds: float, message: str = ''):
        """Let the first matching operation end after this time only.

        Args:
            call: The request that starts it.
            seconds: How long it runs. The commands wait 300 seconds.
            message: The error it ends in, if any.
        """
        self._faults.append(_Fault('late', call, 1, message, seconds))

    def clear_faults(self):
        """Forget the faults that have not happened yet."""
        self._faults.clear()

    def outage(self, after: str, reads: int = 0):
        """Make the VM unreadable for a minute, once a request was made.

        Args:
            after: The request after which it starts.
            reads: Number of reads that still work before it starts.
        """
        self._outage = {'after': after, 'reads': reads, 'armed': False,
                        'until': None}

    def metadata(self) -> Dict[str, str]:
        return {i['key']: i['value'] for i in self.vm['metadata']['items']}

    def attached(self) -> List[tuple]:
        """The attached disks as (name, is boot disk), boot disk first."""
        return sorted(((d['source'].split('/')[-1], bool(d.get('boot')))
                       for d in self.vm['disks'] if 'source' in d),
                      key=lambda d: not d[1])

    def rescue_disks(self) -> List[str]:
        return [name for name in self.disks if _RESCUE_DISK_RE.match(name)]

    def vm_state(self) -> Dict[str, Any]:
        """Everything a user can notice about the VM and its disks."""
        return copy.deepcopy({
            'status': self.vm['status'],
            'machineType': self.vm['machineType'].split('/')[-1],
            'disks': sorted(
                ({k: d.get(k) for k in ('source', 'deviceName', 'boot',
                                        'autoDelete', 'mode', 'interface')}
                 for d in self.vm['disks']),
                key=lambda d: d['source'] or ''),
            'metadata': self.metadata(),
            'existing disks': sorted(self.disks),
        })

    def in_rescue_mode(self) -> bool:
        """The rescue disk boots and the original disk is attached to it."""
        attached = self.attached()
        return (self.vm['status'] == 'RUNNING' and len(attached) > 1
                and bool(_RESCUE_DISK_RE.match(attached[0][0]))
                and attached[0][1] and (self.boot_disk, False) in attached
                and 'rescue-mode' in self.metadata())

    # --- keyboard and transport --------------------------------------------

    def _input(self, prompt: str = '') -> str:
        for text, answer in self.answers.items():
            if text in prompt:
                self.questions.append(text)
                if self.decline_disks and text == 'Type the disk name':
                    return ''
                return answer
        self._unsupported = f'question {prompt!r}'
        raise EOFError

    def _http_request(self, uri, method='GET', body=None, headers=None, **_):
        self._settle()
        try:
            status, content = 200, self._route(uri, method, body)
        except ApiError as exc:
            status = exc.status
            content = {'error': {'code': status, 'message': str(exc),
                                 'errors': [{'message': str(exc)}]}}
        response = httplib2.Response(
            {'status': status, 'content-type': 'application/json'})
        return response, json.dumps(content).encode()

    def _route(self, uri: str, method: str, body) -> Dict[str, Any]:
        url = urlsplit(uri)
        if url.netloc.startswith('cloudresourcemanager'):
            return {}  # no organization policy
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        payload = json.loads(body) if body else {}
        path = url.path.split('/compute/v1/', 1)[1].split('/')
        for prefix in (['projects', PROJECT, 'zones', ZONE],
                       ['projects', '*', 'global'], ['projects', PROJECT]):
            if len(path) >= len(prefix) and all(
                    p in ('*', actual) for p, actual in zip(prefix, path)):
                path = path[len(prefix):]
                break
        else:
            raise ApiError(404, f'{url.path} was not found')

        if path[:2] == ['images', 'family']:
            path = ['images', path[2]]
        resource = path[0] if path else 'project'
        name = path[1] if len(path) > 1 else None
        verb = path[2] if len(path) > 2 else {
            'GET': 'get' if name or not path else 'list',
            'POST': 'insert', 'DELETE': 'delete'}[method]
        handler = getattr(self, f'_{resource}_{verb}', None)
        if handler is None:
            self._unsupported = f'{method} {url.path}'
            raise ApiError(404, 'Not found')
        return handler(name, query, payload)

    # --- operations --------------------------------------------------------

    def _need(self, *permissions: str):
        self.needed.update(permissions)
        for permission in permissions:
            if permission in self.denied:
                raise ApiError(403, f"Required '{permission}' permission")

    def _operation(self, call: str, query: Dict[str, str],
                   effect: Callable[[], None],
                   accepted: Optional[Callable[[], None]] = None
                   ) -> Dict[str, Any]:
        """Accept a request that changes something."""
        request_id = query.get('requestId')
        if request_id in self._request_ids:
            return self._operations_get(self._request_ids[request_id], {}, {})
        self.calls.append(call)
        position = len(self.calls)
        fault = next((f for f in self._faults if f.times != 0 and (
            f.call == position if isinstance(f.call, int)
            else call.startswith(f.call))), None)
        if fault and fault.times:
            fault.times -= 1
        kind = fault.kind if fault else None
        if kind == 'unsent':
            raise KeyboardInterrupt
        name = f'operation-{len(self._operations) + 1}'
        error = fault.message if kind in ('fail', 'late') else None
        self._operations[name] = {
            'call': call,
            'done_at': self.now + (
                fault.seconds if kind == 'late'
                else _DURATION.get(call, _DEFAULT_DURATION)),
            'effect': None if error else effect,
            'error': error,
            'status': 'RUNNING',
        }
        if request_id:
            self._request_ids[request_id] = name
        if accepted:
            accepted()
        if self._outage and call.startswith(self._outage['after']):
            self._outage['armed'] = True
        if kind == 'sent':
            raise KeyboardInterrupt
        return self._operations_get(name, {}, {})

    def _settle(self):
        """Finish the operations whose time has come."""
        for operation in list(self._operations.values()):
            if operation['status'] == 'RUNNING' and self.now >= operation['done_at']:
                operation['status'] = 'DONE'
                try:
                    if operation['effect']:
                        operation['effect']()
                except ApiError as exc:
                    operation['error'] = str(exc)
                if operation['error'] and self.vm['status'] == 'STOPPING':
                    self.vm['status'] = 'RUNNING'
                if (operation['error'] and operation.get('call') == 'start'
                        and self.stopping_after_failed_start):
                    self.vm['status'] = 'STOPPING'
                    self._operations[f'{operation["call"]}-{self.now}'] = {
                        'done_at': self.now + self.stopping_after_failed_start,
                        'effect': lambda: self.vm.update(status='TERMINATED'),
                        'error': None, 'status': 'RUNNING'}
        self._run_startup_script()

    def _operations_get(self, name, query, payload):
        operation = self._operations[name]
        result = {'name': name, 'status': operation['status']}
        if operation['status'] == 'DONE' and operation['error']:
            result['error'] = {'errors': [{'message': operation['error']}]}
        return result

    # --- guest -------------------------------------------------------------

    def _boot(self):
        self.vm['status'] = 'RUNNING'
        self._script_done = False
        self.serial += '[    0.000000] Linux version 6.1.0-18-cloud-amd64 (x)\n'
        if self.attached()[0] == (self.boot_disk, True) and self.console_fault:
            self.serial += self.console_fault
        else:
            self.serial += (
                '[    9.000000] systemd[1]: Startup finished in 9.0s.\n'
                'vm-1 login: \n')

    def _run_startup_script(self):
        """The rescue OS mounts the original disk once it is attached."""
        if self._script_done or not self.in_rescue_mode():
            return
        metadata = self.metadata()
        script = (metadata.get('startup-script', '')
                  + metadata.get('windows-startup-script-ps1', ''))
        if 'GCE-RESCUE-COMPLETE' not in script:
            return
        self._script_done = True
        if self.startup_output is not None:
            self.serial += self.startup_output
            return
        if self.console_fault and 'GCE-REPAIR-RESULT' in script:
            self.console_fault = ''
            self.serial += (f'GCE-REPAIR-LINE:{self.fix_line}\n'
                            'GCE-REPAIR-RESULT:SUCCESS:1\n')
        if '=== Repair fixes completed ===' in script:
            self.serial += '=== Repair fixes completed ===\n'
        self.serial += 'GCE-RESCUE-COMPLETE\n'

    # --- project -----------------------------------------------------------

    def _project_get(self, name, query, payload):
        return {'name': PROJECT}

    def _images_get(self, name, query, payload):
        return {'name': name, 'diskSizeGb': '10',
                'guestOsFeatures': _guest_os_features(name != BIOS_IMAGE)}

    def _machineTypes_list(self, name, query, payload):
        self._need('compute.machineTypes.list')
        return {'items': _MACHINE_TYPES}

    def _machineTypes_get(self, name, query, payload):
        self._need('compute.machineTypes.get')
        custom = re.fullmatch(r'(?:[a-z0-9]+-)?custom-(\d+)-(\d+)', name)
        if custom:  # not in the list
            return {'name': name, 'guestCpus': int(custom.group(1)),
                    'memoryMb': int(custom.group(2))}
        for machine_type in _MACHINE_TYPES:
            if machine_type['name'] == name:
                return machine_type
        raise ApiError(404, f"The resource 'machineTypes/{name}' was not found")

    # --- snapshots ---------------------------------------------------------

    def _snapshots_get(self, name, query, payload):
        self._need('compute.snapshots.get')
        if name not in self.snapshots:
            raise ApiError(404, f"The resource '{name}' was not found")
        return self.snapshots[name]

    def _snapshots_list(self, name, query, payload):
        self._need('compute.snapshots.list')
        prefix = re.fullmatch(r'name:([a-z0-9-]+)\*', query.get('filter', ''))
        if not prefix:
            self._unsupported = f"snapshot filter {query.get('filter')!r}"
            raise ApiError(400, 'Invalid filter')
        return {'items': [snapshot for name, snapshot in self.snapshots.items()
                          if name.startswith(prefix.group(1))]}

    def _snapshots_delete(self, name, query, payload):
        self._need('compute.snapshots.delete')
        self._snapshots_get(name, query, payload)
        return self._operation(f'delete {name}', query,
                               lambda: self.snapshots.pop(name, None))

    # --- disks -------------------------------------------------------------

    def _disk(self, name: str) -> Dict[str, Any]:
        if name not in self.disks:
            raise ApiError(404, f"The resource 'disks/{name}' was not found")
        return self.disks[name]

    def _users(self, name: str) -> List[str]:
        return [self.vm['selfLink'] for d in self.vm['disks']
                if d.get('source', '').endswith(f'/disks/{name}')]

    def _disks_get(self, name, query, payload):
        self._need('compute.disks.get')
        return dict(self._disk(name), users=self._users(name))

    def _disks_testIamPermissions(self, name, query, payload):
        self._disk(name)
        return self._test_permissions(payload)

    def _disks_insert(self, _, query, payload):
        self._need('compute.disks.create')
        name = payload['name']
        if name in self.disks:
            raise ApiError(409, f"The resource 'disks/{name}' already exists")

        def effect():
            self.disks[name] = {
                'name': name, 'id': str(1001 + len(self._operations)),
                'sizeGb': str(payload.get('sizeGb', 10)), 'status': 'READY',
                'description': payload.get('description', ''),
                'sourceImage': payload.get('sourceImage', ''),
                'selfLink': f'{_ZONE_URL}/disks/{name}',
            }
        return self._operation(f'insert {name}', query, effect)

    def _disks_delete(self, name, query, payload):
        self._need('compute.disks.delete')
        self._disk(name)
        if self._users(name):
            raise ApiError(400, f"The disk resource '{name}' is already being used")
        return self._operation(f'delete {name}', query,
                               lambda: self.disks.pop(name, None))

    def _disks_createSnapshot(self, name, query, payload):
        self._need('compute.disks.createSnapshot', 'compute.snapshots.create')
        disk = self._disk(name)
        if len(payload['name']) > 63:
            raise ApiError(400, "Invalid value for field 'resource.name'")

        def effect():
            self.snapshots[payload['name']] = {
                'name': payload['name'], 'status': self.snapshot_status,
                'description': payload.get('description', ''),
                'sourceDisk': disk['selfLink'], 'sourceDiskId': disk['id'],
            }
        return self._operation(f'snapshot {name}', query, effect)

    # --- instance ----------------------------------------------------------

    def _need_status(self, *allowed: str):
        if self.vm['status'] not in allowed:
            raise ApiError(400, f"The instance is {self.vm['status']}, "
                                f"expected {' or '.join(allowed)}")

    def _test_permissions(self, payload):
        return {'permissions': [p for p in payload.get('permissions', [])
                                if p not in self.denied]}

    def _instances_testIamPermissions(self, name, query, payload):
        return self._test_permissions(payload)

    def _instances_get(self, name, query, payload):
        self._need('compute.instances.get')
        if name != VM:
            raise ApiError(404, f"The resource 'instances/{name}' was not found")
        outage = self._outage
        if outage and outage['armed']:
            if outage['reads'] > 0:
                outage['reads'] -= 1
            elif outage['until'] is None:
                outage['until'] = self.now + 60
            if outage['until'] and self.now < outage['until']:
                raise ApiError(503, 'The service is currently unavailable')
        return self.vm

    def _instances_referrers(self, name, query, payload):
        self._need('compute.instances.listReferrers')
        # One per page, so that a caller has to read all of them.
        page = int(query.get('pageToken', 0))
        result = {'items': []}
        for group in self.groups[page:page + 1]:
            scope, location, group_name = group.split('/')
            result['items'].append({
                'target': self.vm['selfLink'], 'referenceType': 'MEMBER_OF',
                'referrer': f'{_ROOT}projects/{PROJECT}/{scope}/{location}/'
                            f'instanceGroups/{group_name}'})
        if page + 1 < len(self.groups):
            result['nextPageToken'] = str(page + 1)
        return result

    def _instances_serialPort(self, name, query, payload):
        while self._console_later and self._console_later[0][0] <= self.now:
            self.serial += self._console_later.pop(0)[1]
        self._need('compute.instances.getSerialPortOutput')
        return {'contents': self.serial if query.get('port', '1') == '1' else ''}

    def _instances_getGuestAttributes(self, name, query, payload):
        raise ApiError(404, 'The guest attribute was not found')

    def _instances_stop(self, name, query, payload):
        self._need('compute.instances.stop')
        if (any(d['type'] == 'SCRATCH' for d in self.vm['disks'])
                and 'discardLocalSsd' not in query):
            raise ApiError(400, 'VM has a Local SSD attached but an undefined '
                                'value for `discard-local-ssd`.')

        def accepted():
            if self.vm['status'] != 'TERMINATED':
                self.vm['status'] = 'STOPPING'
        return self._operation(
            'stop', query, lambda: self.vm.update(status='TERMINATED'),
            accepted=accepted)

    def _instances_start(self, name, query, payload):
        self._need('compute.instances.start')
        self._need_status('TERMINATED', 'RUNNING')

        def effect():
            if not any(d.get('boot') for d in self.vm['disks']):
                raise ApiError(400, 'The instance has no boot disk')
            self._boot()
        return self._operation('start', query, effect)

    def _instances_setMachineType(self, name, query, payload):
        self._need('compute.instances.setMachineType')
        self._need_status('TERMINATED')
        machine_type = payload['machineType'].split('/')[-1]
        return self._operation('setMachineType', query, lambda: self.vm.update(
            machineType=f'{_ZONE_URL}/machineTypes/{machine_type}'))

    def _instances_setMetadata(self, name, query, payload):
        self._need('compute.instances.setMetadata')
        if payload.get('fingerprint') != self.vm['metadata']['fingerprint']:
            raise ApiError(412, 'Supplied fingerprint does not match current '
                                'metadata fingerprint.')

        def effect():
            self.vm['metadata'] = {
                'fingerprint': f'fp-{len(self._operations)}',
                'items': copy.deepcopy(payload.get('items', []))}
        return self._operation('setMetadata', query, effect)

    def _instances_attachDisk(self, name, query, payload):
        self._need('compute.instances.attachDisk', 'compute.disks.use')
        disk = payload['source'].split('/')[-1]
        self._disk(disk)
        if self._users(disk):
            raise ApiError(400, f"The disk resource '{disk}' is already being used")
        device = payload.get('deviceName') or disk
        if any(d['deviceName'] == device for d in self.vm['disks']):
            raise ApiError(400, f"The device name '{device}' is already in use")
        if payload.get('boot'):
            self._need_status('TERMINATED')
            if any(d.get('boot') for d in self.vm['disks']):
                raise ApiError(400, 'The instance already has a boot disk')
            image = self.disks[disk].get('sourceImage')
            if (image and self.uefi is not None
                    and self.uefi != (not image.endswith(f'/{BIOS_IMAGE}'))):
                raise ApiError(400, 'UEFI setting must be the same for the '
                                    'instance and the boot disk.')

        def effect():
            attachment = {
                'type': 'PERSISTENT', 'mode': payload.get('mode', 'READ_WRITE'),
                'source': f'{_ZONE_URL}/disks/{disk}', 'deviceName': device,
                'boot': bool(payload.get('boot')),
                'autoDelete': bool(payload.get('autoDelete')),
                'interface': payload.get('interface', 'SCSI'),
                'architecture': 'X86_64', 'licenses': [],
            }
            self.vm['disks'].append(attachment)
            self.disks[disk]['lastAttachTimestamp'] = str(self.now)
        return self._operation(f'attach {disk}', query, effect)

    def _instances_detachDisk(self, name, query, payload):
        self._need('compute.instances.detachDisk')
        device = query['deviceName']
        found = [d for d in self.vm['disks'] if d['deviceName'] == device]
        if not found:
            raise ApiError(400, f"No attached disk found with device name '{device}'")
        if found[0].get('boot'):
            self._need_status('TERMINATED')
        disk = found[0]['source'].split('/')[-1]

        def effect():
            self.vm['disks'] = [d for d in self.vm['disks']
                                if d['deviceName'] != device]
        return self._operation(f'detach {disk}', query, effect)
