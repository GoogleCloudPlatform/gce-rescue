"""repair when the latest boot hangs and no diagnose pattern matches."""

import json
import zipfile
from unittest import mock

import pytest

from gce_rescue_v2.cli import fallback

from .simulated_gce import PROJECT, VM, ZONE, SimulatedGCE

BOOT = '[    0.000000] Linux version 6.1.0-18-cloud-amd64 (x)\n'
BOOTED = '[    9.000000] systemd[1]: Startup finished in 9.0s.\n'
HANGS = 'something that no pattern knows\n'
SECRET = 'hunter2-do-not-leak'
CHECKLIST = 'Common causes to check in the rescue VM'


@pytest.fixture
def gce(tmp_path, monkeypatch):
    """A VM whose latest boot hangs."""
    monkeypatch.chdir(tmp_path)
    simulated = SimulatedGCE(metadata={'db-password': SECRET})
    simulated.serial = BOOT + BOOTED + BOOT + HANGS
    with simulated.active():
        yield simulated


def _bundle(directory):
    """The files of the only bundle in the directory, by name."""
    [path] = directory.glob('gce-rescue-evidence-*.zip')
    with zipfile.ZipFile(path) as bundle:
        return {name: bundle.read(name).decode() for name in bundle.namelist()}


def _journal(files):
    return json.loads(files['manifest.json'])['items']['journal']


def test_quiet_only_saves_the_bundle(gce, tmp_path):
    before = gce.vm_state()
    assert gce.run('repair', '--quiet') == 1

    files = _bundle(tmp_path)
    assert HANGS in files['serial-port-1.txt']
    assert SECRET not in ''.join(files.values())
    assert _journal(files) == {
        'status': 'skipped', 'reason': '--quiet does not enter rescue mode'}
    assert 'Evidence saved to' in gce.output
    assert 'Review it before you share it' in gce.output
    assert f'gce-rescue rescue {VM}' in gce.output
    assert CHECKLIST not in gce.output
    assert gce.questions == []
    assert gce.calls == []
    assert gce.vm_state() == before


def test_rescue_mode_and_checklist(gce, tmp_path):
    assert gce.run('repair') == 1

    assert gce.in_rescue_mode()
    assert gce.questions == ['continue (y/N)']
    # Saved before the VM was stopped, which wipes the console.
    assert HANGS in _bundle(tmp_path)['serial-port-1.txt']
    assert gce.output.index('Evidence saved') < gce.output.index(CHECKLIST)
    assert fallback.JOURNAL_COMMAND in gce.output
    assert fallback.SYSLOG_COMMAND in gce.output
    assert f'gce-rescue restore {VM}' in gce.output


def test_journal_is_not_copied(gce, tmp_path):
    gce.run('repair')
    files = _bundle(tmp_path)
    assert 'journal.txt' not in files
    assert 'private data' in _journal(files)['reason']
    assert 'journalctl' not in gce.metadata().get('startup-script', '')


def test_restore_after_the_fallback(gce):
    before = gce.vm_state()
    gce.run('repair')
    assert gce.run('restore', '--quiet') == 0
    assert gce.vm_state() == before


def test_declined_rescue_keeps_the_bundle(gce, tmp_path):
    before = gce.vm_state()
    assert gce.run('repair', proceed='n') == 1
    assert _bundle(tmp_path)
    assert CHECKLIST not in gce.output
    assert gce.calls == []
    assert gce.vm_state() == before


def test_prompt_without_an_answer(gce, tmp_path):
    with mock.patch('builtins.input', side_effect=EOFError):
        assert gce.run('repair') == 1
    assert _bundle(tmp_path)
    assert 'The VM was not changed' in gce.output
    assert gce.calls == []


def test_no_rescue_when_the_evidence_was_not_saved(gce, tmp_path):
    """Stopping the VM would wipe the only copy of it."""
    with mock.patch('gce_rescue_v2.operations.collect_evidence._write_private',
                    side_effect=OSError(28, 'No space left on device')):
        assert gce.run('repair') == 1
    assert 'No space left on device' in gce.output
    assert 'Evidence saved' not in gce.output
    assert f'gce-rescue rescue {VM}' in gce.output
    assert gce.questions == []
    assert gce.calls == []


def test_no_checklist_when_the_disk_was_not_mounted(gce):
    gce.startup_output = 'ERROR: All mount attempts failed\n'
    assert gce.run('repair') == 1
    assert gce.in_rescue_mode()
    assert 'was not mounted' in gce.output
    assert CHECKLIST not in gce.output


def test_failed_rescue_is_rolled_back(gce, tmp_path):
    before = gce.vm_state()
    gce.fail('insert rescue-disk', times=None)
    assert gce.run('repair') == 1
    assert 'stop' in gce.calls  # the rescue had started
    assert _bundle(tmp_path)
    assert CHECKLIST not in gce.output
    assert gce.vm_state() == before


def test_rescue_options_of_repair_are_used(gce):
    gce.run('repair', '--no-snapshot')
    assert gce.in_rescue_mode()
    assert gce.snapshots == {}


@pytest.mark.parametrize('console', [
    BOOT + BOOTED,
    'a long log without the start of the boot\n' * 5,
], ids=['boot finished', 'no boot start'])
def test_no_fallback_without_a_hanging_boot(gce, tmp_path, console):
    """A healthy VM with a long log shows no boot start either."""
    gce.serial = console
    assert gce.run('repair') == 0
    assert 'Nothing to repair' in gce.output
    assert list(tmp_path.glob('*.zip')) == []
    assert gce.questions == []
    assert gce.calls == []


def test_checklist_is_only_for_linux():
    args = mock.Mock(instance_name=VM, zone=ZONE, quiet=False)

    def rescue(_):
        fallback.current_result().status = 'RESCUE_MODE'
        return 0

    with mock.patch.object(fallback, 'handle_rescue', side_effect=rescue) as run, \
            mock.patch.object(fallback, '_save_evidence', return_value=True), \
            mock.patch.object(fallback, '_print_checklist') as checklist:
        for os_type in ('windows', 'linux'):
            assert fallback.run_fallback(
                args, mock.Mock(), PROJECT, {'os_type': os_type}) == 1
            assert checklist.called == (os_type == 'linux')
    assert run.call_count == 2


@pytest.mark.parametrize('flags, proceed, status', [
    (['--quiet'], 'y', 'FAILED'),
    ([], 'n', 'ABORTED'),
    ([], 'y', 'RESCUE_MODE'),
])
def test_result_document(gce, flags, proceed, status):
    assert gce.run('repair', '--format=json', *flags, proceed=proceed) == 1
    document = json.loads(gce.stdout)
    assert (document['operation'], document['status'], document['success']) == (
        'repair', status, False)
    assert 'neither finished nor showed an error' in document['error']
    assert document['evidenceBundle'].endswith('.zip')
