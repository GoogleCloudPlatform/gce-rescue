"""Tests for CollectEvidenceOperation."""

import errno
import json
import os
import re
import stat
import zipfile
from unittest.mock import Mock, patch

import pytest

from gce_rescue_v2.operations import CollectEvidenceOperation
from gce_rescue_v2.operations import collect_evidence

PROJECT = 'test-project'
ZONE = 'us-central1-a'
VM = 'test-vm'
SECRET = 'hunter2-do-not-leak'
ROOT = f'https://www.googleapis.com/compute/v1/projects/{PROJECT}'


def _request(result):
    """An API request that returns `result`, or raises it."""
    request = Mock()
    if isinstance(result, Exception):
        request.execute.side_effect = result
    else:
        request.execute.return_value = result
    return request


class FakeCompute:
    """The read calls of the Compute API that the operation makes."""

    def __init__(self):
        self.serial = {1: 'Kernel panic\n', 2: '', 3: '', 4: 'port four\n'}
        self.vm = {
            'name': VM,
            'status': 'RUNNING',
            'machineType': f'{ROOT}/zones/{ZONE}/machineTypes/e2-small',
            'metadata': {
                'fingerprint': 'abc',
                'items': [{'key': 'startup-script', 'value': f'echo {SECRET}'},
                          {'key': 'db-password', 'value': SECRET}],
            },
            'partnerMetadata': {
                'partner.example.com': {'entries': {'token': SECRET}}},
            'disks': [{'deviceName': 'boot', 'index': 0, 'boot': True,
                       'type': 'PERSISTENT', 'mode': 'READ_WRITE',
                       'source': f'{ROOT}/zones/{ZONE}/disks/boot-disk'}],
        }
        self.disk = {'name': 'boot-disk', 'sizeGb': '10', 'status': 'READY',
                     'sourceImage': 'debian-12', 'labelFingerprint': 'x'}
        self.region_disk = {'name': 'data-disk', 'sizeGb': '200'}
        self.calls = []

    def instances(self):
        return self

    def getSerialPortOutput(self, project, zone, instance, port):
        assert (project, zone, instance) == (PROJECT, ZONE, VM)
        output = self.serial[port]
        return _request(output if isinstance(output, Exception)
                        else {'contents': output})

    def get(self, project, zone, instance):
        assert (project, zone, instance) == (PROJECT, ZONE, VM)
        return _request(self.vm)

    def disks(self):
        return Mock(get=self._get_disk)

    def _get_disk(self, project, zone, disk):
        self.calls.append(('disks', zone, disk))
        return _request(self.disk)

    def regionDisks(self):
        return Mock(get=self._get_region_disk)

    def _get_region_disk(self, project, region, disk):
        self.calls.append(('regionDisks', region, disk))
        return _request(self.region_disk)


@pytest.fixture
def compute():
    return FakeCompute()


@pytest.fixture
def run(compute, tmp_path):
    def _run(**kwargs):
        operation = CollectEvidenceOperation(compute, PROJECT, ZONE, Mock())
        return operation.execute(
            vm_name=VM, **{'output_dir': str(tmp_path), **kwargs})
    return _run


def _read(result):
    """The files of the bundle, by name."""
    assert result.success, result.message
    with zipfile.ZipFile(result.details['path']) as bundle:
        assert bundle.testzip() is None
        return {name: bundle.read(name).decode('utf-8')
                for name in bundle.namelist()}


def _items(files):
    return json.loads(files['manifest.json'])['items']


def test_bundle_has_the_evidence(run, tmp_path):
    result = run()
    files = _read(result)

    assert set(files) == {
        'README.txt', 'manifest.json', 'serial-port-1.txt',
        'serial-port-4.txt', 'instance.json', 'disks.json'}
    assert files['serial-port-1.txt'] == 'Kernel panic\n'
    assert files['serial-port-4.txt'] == 'port four\n'
    assert json.loads(files['instance.json'])['status'] == 'RUNNING'
    [bundle] = tmp_path.iterdir()
    assert str(bundle) == result.details['path']
    assert re.fullmatch(r'gce-rescue-evidence-test-vm-\d{8}-\d{6}\.zip',
                        bundle.name)


def test_manifest_has_the_status_of_every_item(run):
    result = run()
    files = _read(result)
    manifest = json.loads(files['manifest.json'])

    assert (manifest['project'], manifest['zone'], manifest['instance']) == (
        PROJECT, ZONE, VM)
    assert {item: state['status'] for item, state in manifest['items'].items()
            } == {'serialPort1': 'saved', 'serialPort2': 'empty',
                  'serialPort3': 'empty', 'serialPort4': 'saved',
                  'instance': 'saved', 'disks': 'saved', 'journal': 'skipped'}
    assert result.details['items'] == manifest['items']


def test_metadata_values_are_not_in_the_bundle(run):
    files = _read(run())

    for name, text in files.items():
        assert SECRET not in text, name
    instance = json.loads(files['instance.json'])
    assert instance['metadataKeys'] == ['db-password', 'startup-script']
    assert instance['partnerMetadataKeys'] == ['partner.example.com']
    assert 'metadata' not in instance
    assert 'partnerMetadata' not in instance


@pytest.mark.parametrize('metadata', [None, {}, {'fingerprint': 'abc'}])
def test_vm_without_metadata(compute, run, metadata):
    compute.vm['metadata'] = metadata
    assert json.loads(_read(run())['instance.json'])['metadataKeys'] == []


def test_readme_warns_before_sharing(run):
    readme = _read(run())['README.txt']
    assert 'REVIEW THIS BUNDLE BEFORE YOU SHARE IT' in readme
    assert 'IP addresses and service account emails' in readme
    assert VM in readme


def test_journal_is_saved(run):
    files = _read(run(journal='last line\n'))
    assert files['journal.txt'] == 'last line\n'
    assert _items(files)['journal'] == {'status': 'saved',
                                        'file': 'journal.txt'}


def test_bundle_says_why_the_journal_is_missing(run):
    reason = '--quiet does not enter rescue mode'
    files = _read(run(journal_skipped_reason=reason))
    assert 'journal.txt' not in files
    assert _items(files)['journal'] == {'status': 'skipped', 'reason': reason}
    assert reason in files['README.txt']


def test_serial_port_that_fails_does_not_stop_the_others(compute, run):
    compute.serial[1] = Exception('port 1 is broken')
    files = _read(run())
    assert 'serial-port-1.txt' not in files
    assert 'serial-port-4.txt' in files
    assert _items(files)['serialPort1'] == {'status': 'failed',
                                            'reason': 'port 1 is broken'}


def test_serial_output_is_saved_without_the_instance(compute, run):
    compute.vm = Exception('permission denied')
    files = _read(run())
    assert 'serial-port-1.txt' in files
    assert _items(files)['instance'] == {'status': 'failed',
                                         'reason': 'permission denied'}
    assert _items(files)['disks']['status'] == 'failed'


def test_no_bundle_when_nothing_can_be_read(compute, run, tmp_path):
    compute.vm = Exception('not found')
    compute.serial = dict.fromkeys(range(1, 5), Exception('not found'))
    result = run(journal='text')
    assert result.success is False
    assert 'not found' in result.error
    assert list(tmp_path.iterdir()) == []


def test_zonal_disk_layout(compute, run):
    [disk] = json.loads(_read(run())['disks.json'])
    assert disk['boot'] is True
    assert disk['disk'] == {'name': 'boot-disk', 'sizeGb': '10',
                            'status': 'READY', 'sourceImage': 'debian-12'}
    assert compute.calls == [('disks', ZONE, 'boot-disk')]


def test_regional_disk_is_read_from_its_region(compute, run):
    compute.vm['disks'] = [
        {'source': f'{ROOT}/regions/us-central1/disks/data-disk'}]
    [disk] = json.loads(_read(run())['disks.json'])
    assert disk['disk']['sizeGb'] == '200'
    assert compute.calls == [('regionDisks', 'us-central1', 'data-disk')]


def test_local_ssd_has_no_disk_resource(compute, run):
    compute.vm['disks'] = [{'type': 'SCRATCH', 'diskSizeGb': '375'}]
    [disk] = json.loads(_read(run())['disks.json'])
    assert disk == {'type': 'SCRATCH', 'sizeGb': '375'}
    assert compute.calls == []


def test_disk_that_cannot_be_read_keeps_its_attachment(compute, run):
    compute.disk = Exception('permission denied')
    compute.vm['disks'].append({'type': 'SCRATCH', 'diskSizeGb': '375'})
    files = _read(run())
    disk = json.loads(files['disks.json'])[0]
    assert disk['deviceName'] == 'boot'
    assert disk['error'] == 'permission denied'
    reason = '1 of 2 disks could not be read'
    assert _items(files)['disks'] == {
        'status': 'partial', 'file': 'disks.json', 'reason': reason}
    assert reason in files['README.txt']


def test_console_text_that_is_not_valid_unicode(compute, run):
    compute.serial[1] = 'caf\u00e9 \x1b[31m \ud800'
    assert _read(run())['serial-port-1.txt'] == 'caf\u00e9 \x1b[31m \\ud800'


def test_missing_output_directory_is_reported(run, tmp_path):
    result = run(output_dir=str(tmp_path / 'missing'))
    assert result.success is False
    assert 'could not write' in result.error


def test_existing_file_is_not_overwritten(tmp_path):
    path = tmp_path / 'bundle.zip'
    path.write_bytes(b'mine')
    with pytest.raises(FileExistsError):
        collect_evidence._write_private(path, b'new')
    assert path.read_bytes() == b'mine'


def test_half_written_file_is_removed(tmp_path):
    path = tmp_path / 'bundle.zip'
    real_open = open

    def full_disk(*args, **kwargs):
        file = real_open(*args, **kwargs)
        wrapper = Mock()
        wrapper.write.side_effect = OSError(errno.ENOSPC, 'No space left')
        context = Mock()
        context.__enter__ = Mock(return_value=wrapper)
        context.__exit__ = Mock(side_effect=lambda *_: file.close())
        return context

    with patch.object(collect_evidence, 'open', full_disk, create=True):
        with pytest.raises(OSError, match='No space left'):
            collect_evidence._write_private(path, b'data')
    assert not path.exists()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file modes')
def test_only_the_user_can_read_the_bundle(run):
    mode = os.stat(run().details['path']).st_mode
    assert stat.S_IMODE(mode) == 0o600


def test_tracking_label_is_used_for_the_api_calls(compute, tmp_path):
    operation = CollectEvidenceOperation(Mock(), PROJECT, ZONE)
    with patch.object(operation, '_create_tracked_client',
                      return_value=compute) as tracked:
        result = operation.execute(vm_name=VM, output_dir=str(tmp_path),
                                   tracking_label='label')
    assert result.success
    tracked.assert_called_once_with('label')
    operation.compute.instances.assert_not_called()


def test_rollback_keeps_the_bundle(compute, run):
    result = run()
    operation = CollectEvidenceOperation(compute, PROJECT, ZONE)
    assert operation.rollback({}) is True
    assert os.path.exists(result.details['path'])
