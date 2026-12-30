"""Tests for the automated machine ID repair (issue #175).

startup_scripts/fixes/machine_id_fix.sh runs against fake root filesystems.
The commands that need root are replaced by shell functions, so the host is
never touched.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from gce_rescue_v2.orchestration.compose import required_fix_libs
from gce_rescue_v2.orchestration.repair import (
    FIX_EXECUTION_ORDER, RepairOrchestrator,
)

FIXES = Path(__file__).parent.parent / 'startup_scripts' / 'fixes'
SCRIPT = FIXES / 'machine_id_fix.sh'

NEW_ID = 'a' * 32
OLD_ID = '0123456789abcdef0123456789abcdef'
ETC = '/etc/machine-id'
DBUS = '/var/lib/dbus/machine-id'

HARNESS = r'''
mountpoint() { [ "$MOUNTED" = yes ]; }
chroot_enter() { echo "enter $*" >> "$WORK/calls"; }
chroot_run() { shift; echo "$*" >> "$WORK/calls"; [ "$SETFILES" = ok ]; }
chroot_leave() { echo leave >> "$WORK/calls"; }
'''

# Behaves like the real tool (systemd 255): exit code 0 without a change when
# the file has a valid ID, "uninitialized" or only zeros.
TOOL = r'''
systemd-machine-id-setup() {
    local file="${1#--root=}/etc/machine-id" dbus
    dbus="${1#--root=}/var/lib/dbus/machine-id"
    [ "$TOOL_MODE" = fail ] && { echo partial > "$file"; return 1; }
    grep -qsE '^([0-9a-f]{32}|uninitialized)$' "$file" && return 0
    if [ ! -L "$dbus" ] && grep -qsE '^[0-9a-f]{32}$' "$dbus"; then
        cat "$dbus" > "$file"
    else
        echo "$NEW_ID" > "$file"
    fi
}
'''


def _bash_usable() -> bool:
    bash = shutil.which('bash')
    if bash is None:
        return False
    try:
        proc = subprocess.run(
            [bash, '-c', 'test -f "$1"', '_', SCRIPT.as_posix()],
            capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


needs_bash = pytest.mark.skipif(
    not _bash_usable(),
    reason='runs the fix script against a fake root; needs bash')
needs_symlinks = pytest.mark.skipif(
    os.name == 'nt', reason='bash on Windows copies instead of linking')


class Disk:
    """A root filesystem in a temporary folder."""

    def __init__(self, tmp_path):
        self.root = tmp_path / 'root'
        self.work = tmp_path / 'work'
        self.work.mkdir()
        (self.root / 'etc').mkdir(parents=True)

    def path(self, name):
        return self.root / name.lstrip('/')

    def write(self, name, text):
        self.path(name).parent.mkdir(parents=True, exist_ok=True)
        self.path(name).write_bytes(text.encode())

    def link(self, name, target):
        self.path(name).parent.mkdir(parents=True, exist_ok=True)
        self.path(name).symlink_to(target)

    def read(self, name):
        return self.path(name).read_text().strip()

    def backups(self):
        return {p.name: p for p in
                self.root.glob('var/backups/gce-rescue/machine-id-*/*')}

    def repair(self, tool=TOOL, tool_mode='', mounted='yes', setfiles='ok'):
        """Run the script; returns its result, its lines and the calls."""
        script = SCRIPT.read_text(encoding='utf-8').replace(
            'SYSROOT="/mnt/sysroot"', 'SYSROOT="$ROOT"')
        assert 'SYSROOT="$ROOT"' in script
        env = {**os.environ, 'ROOT': self.root.as_posix(),
               'WORK': self.work.as_posix(),
               'LOGFILE': (self.work / 'log').as_posix(),
               'NEW_ID': NEW_ID, 'TOOL_MODE': tool_mode, 'MOUNTED': mounted,
               'SETFILES': setfiles}
        path = self.work / 'fix.sh'
        path.write_bytes((HARNESS + tool + script).encode())
        proc = subprocess.run([shutil.which('bash'), path.as_posix()],
                              env=env, capture_output=True, text=True,
                              timeout=60)
        [result] = re.findall(r'^GCE-REPAIR-RESULT:(.*)$', proc.stderr, re.M)
        lines = re.findall(r'^GCE-REPAIR-LINE:(.*)$', proc.stderr, re.M)
        calls = self.work / 'calls'
        return result, lines, (calls.read_text().splitlines()
                               if calls.exists() else [])


INVALID = {
    'empty': '',
    'too-short': 'abc123\n',
    'not-hex': 'z' * 32 + '\n',
    'two-lines': OLD_ID + '\n' + OLD_ID + '\n',
    'zeros': '0' * 32 + '\n',
    'uninitialized': 'uninitialized\n',
}


@needs_bash
class TestMachineId:

    def test_missing_file_is_created(self, tmp_path):
        disk = Disk(tmp_path)
        result, lines, calls = disk.repair()
        assert result == 'SUCCESS:1'
        assert disk.read(ETC) == NEW_ID
        assert lines == [
            '[FIXED] machine_id: Regenerated /etc/machine-id (was missing)']
        assert calls == []  # no SELinux on this disk
        assert not disk.path(DBUS).exists()

    @pytest.mark.parametrize('content', INVALID.values(), ids=INVALID.keys())
    def test_invalid_file_is_regenerated_in_place(self, tmp_path, content):
        disk = Disk(tmp_path)
        disk.write(ETC, content)
        inode = disk.path(ETC).stat().st_ino
        result, _, _ = disk.repair()
        assert result == 'SUCCESS:1'
        assert disk.read(ETC) == NEW_ID
        assert disk.path(ETC).stat().st_ino == inode  # keeps its label
        assert disk.backups()['etc-machine-id'].read_bytes() == content.encode()

    @pytest.mark.parametrize('content', [
        OLD_ID + '\n', OLD_ID, OLD_ID.upper() + '\n'],
        ids=['newline', 'no-newline', 'upper-case'])
    def test_valid_id_is_never_changed(self, tmp_path, content):
        disk = Disk(tmp_path)
        disk.write(ETC, content)
        result, lines, _ = disk.repair()
        assert (result, lines) == ('NO_ISSUES:0', [])
        assert disk.path(ETC).read_bytes() == content.encode()
        assert disk.backups() == {}

    def test_id_is_recovered_from_dbus(self, tmp_path):
        disk = Disk(tmp_path)
        disk.write(DBUS, OLD_ID + '\n')
        assert disk.repair()[0] == 'SUCCESS:1'
        assert disk.read(ETC) == disk.read(DBUS) == OLD_ID

    @pytest.mark.parametrize('before', [None, 'broken\n'])
    def test_failure_puts_the_file_back(self, tmp_path, before):
        disk = Disk(tmp_path)
        if before is not None:
            disk.write(ETC, before)
        result, lines, _ = disk.repair(tool_mode='fail')
        assert result == ('FAILED:systemd-machine-id-setup did not write a '
                          'valid /etc/machine-id')
        assert lines == []
        if before is None:
            assert not disk.path(ETC).exists()
        else:
            assert disk.path(ETC).read_bytes() == before.encode()

    def test_directory_is_left_alone(self, tmp_path):
        disk = Disk(tmp_path)
        disk.path(ETC).mkdir()
        result, _, _ = disk.repair()
        assert result == 'FAILED:/etc/machine-id is not a regular file'

    def test_nothing_runs_without_a_mounted_root(self, tmp_path):
        disk = Disk(tmp_path)
        assert disk.repair(mounted='no')[0].startswith('FAILED:sysroot not')
        assert not disk.path(ETC).exists()

    @needs_symlinks
    @pytest.mark.parametrize('link', [
        '/var', '/var/backups', '/var/backups/gce-rescue'])
    def test_backup_does_not_follow_a_symlink(self, tmp_path, link):
        """It would end up on the rescue disk, which is deleted later."""
        outside = tmp_path / 'rescue-vm'
        outside.mkdir()
        disk = Disk(tmp_path)
        disk.write(ETC, 'broken\n')
        disk.link(link, outside)
        assert disk.repair()[0] == 'SUCCESS:1'
        assert list(outside.iterdir()) == []
        [backup] = disk.root.glob('etc/gce-rescue-backup-machine-id-*/*')
        assert backup.read_text() == 'broken\n'

    @needs_symlinks
    @pytest.mark.parametrize('link', ['/var/log', '/var/log/gce-repair.log'])
    def test_log_copy_does_not_follow_a_symlink(self, tmp_path, link):
        outside = tmp_path / 'rescue-vm'
        outside.mkdir()
        disk = Disk(tmp_path)
        is_file = link.endswith('.log')
        disk.link(link, outside / 'log' if is_file else outside)
        assert disk.repair()[0] == 'SUCCESS:1'
        assert list(outside.iterdir()) == []

    def test_log_is_copied_to_the_disk(self, tmp_path):
        disk = Disk(tmp_path)
        disk.path('/var/log').mkdir(parents=True)
        disk.repair()
        assert 'Repair result: SUCCESS:1' in disk.read('/var/log/gce-repair.log')

    def test_new_id_is_kept_when_dbus_cannot_be_linked(self, tmp_path):
        disk = Disk(tmp_path)
        disk.path(DBUS).mkdir(parents=True)
        result, _, _ = disk.repair()
        assert result == ('FAILED:/etc/machine-id was regenerated, but '
                          '/var/lib/dbus/machine-id is not a regular file')
        assert disk.read(ETC) == NEW_ID

    @needs_symlinks
    def test_symlink_is_replaced_and_its_target_not_touched(self, tmp_path):
        """An absolute link would lead to the ID of the rescue VM."""
        host = tmp_path / 'host-machine-id'
        host.write_text('b' * 32 + '\n')
        disk = Disk(tmp_path)
        disk.link(ETC, host)
        result, _, _ = disk.repair()
        assert result == 'SUCCESS:1'
        assert not disk.path(ETC).is_symlink()
        assert disk.read(ETC) == NEW_ID
        assert host.read_text() == 'b' * 32 + '\n'
        assert os.readlink(disk.backups()['etc-machine-id']) == str(host)


@needs_bash
@needs_symlinks
class TestDbusLink:

    @pytest.mark.parametrize('content', ['', 'c' * 32 + '\n'],
                             ids=['empty', 'other-id'])
    def test_stale_copy_is_linked(self, tmp_path, content):
        disk = Disk(tmp_path)
        disk.write(ETC, OLD_ID + '\n')
        disk.write(DBUS, content)
        result, lines, _ = disk.repair()
        assert result == 'SUCCESS:1'
        assert lines == ['[FIXED] machine_id: Linked /var/lib/dbus/machine-id '
                         'to /etc/machine-id']
        assert os.readlink(disk.path(DBUS)) == ETC
        assert disk.read(ETC) == OLD_ID
        assert disk.backups()['dbus-machine-id'].read_bytes() == content.encode()

    @pytest.mark.parametrize('target', [ETC, '../../../etc/machine-id'])
    def test_correct_link_is_kept(self, tmp_path, target):
        disk = Disk(tmp_path)
        disk.write(ETC, OLD_ID + '\n')
        disk.link(DBUS, target)
        assert disk.repair()[0] == 'NO_ISSUES:0'
        assert os.readlink(disk.path(DBUS)) == target

    def test_wrong_link_is_replaced(self, tmp_path):
        disk = Disk(tmp_path)
        disk.link(DBUS, '/nowhere')
        assert disk.repair()[0] == 'SUCCESS:2'
        assert os.readlink(disk.path(DBUS)) == ETC


@needs_bash
class TestSelinuxLabel:

    CONTEXTS = '/etc/selinux/targeted/contexts/files/file_contexts'

    def _disk(self, tmp_path, mode='enforcing'):
        disk = Disk(tmp_path)
        disk.write('/etc/selinux/config',
                   f'SELINUX={mode}\nSELINUXTYPE=targeted\n')
        disk.write(self.CONTEXTS, '')
        return disk

    def test_created_file_is_labelled(self, tmp_path):
        result, lines, calls = self._disk(tmp_path).repair()
        assert result == 'SUCCESS:1'
        assert calls == ['enter --no-dns',
                         f'setfiles -F {self.CONTEXTS} /etc/machine-id',
                         'leave']
        assert len(lines) == 1

    def test_failed_label_is_reported(self, tmp_path):
        result, lines, calls = self._disk(tmp_path).repair(setfiles='fail')
        assert result == 'SUCCESS:1'
        assert lines[-1].startswith('[INFO] machine_id: Could not set')
        assert lines[-1].endswith('sudo restorecon -v /etc/machine-id')
        assert calls[-1] == 'leave'

    def test_not_labelled_when_selinux_is_disabled(self, tmp_path):
        assert self._disk(tmp_path, mode='disabled').repair()[2] == []

    def test_file_changed_in_place_keeps_its_label(self, tmp_path):
        disk = self._disk(tmp_path)
        disk.write(ETC, '')
        assert disk.repair()[2] == []


@needs_bash
@pytest.mark.skipif(shutil.which('systemd-machine-id-setup') is None,
                    reason='needs systemd-machine-id-setup')
@pytest.mark.parametrize('content', [None, *INVALID.values()],
                         ids=['missing', *INVALID.keys()])
def test_with_the_real_tool(tmp_path, content):
    disk = Disk(tmp_path)
    if content is not None:
        disk.write(ETC, content)
    assert disk.repair(tool='')[0] == 'SUCCESS:1'
    assert re.fullmatch('[0-9a-f]{32}', disk.read(ETC))
    assert disk.read(ETC) != '0' * 32


class TestWiring:

    def _errors(self, *categories):
        return {'boot_errors': [
            {'name': f'{c}_x', 'category': c, 'severity': 'error',
             'description': c, 'detected_pattern': ''} for c in categories]}

    def test_finding_is_fixable(self):
        orch = RepairOrchestrator(None, 'p', 'z', 'vm')
        diagnosis = self._errors('machine_id')
        assert orch.get_fixable_categories(diagnosis) == ['machine_id']
        assert orch.get_unfixable_categories(diagnosis) == []

    def test_runs_before_initramfs_and_grub(self):
        order = FIX_EXECUTION_ORDER
        assert (order.index('fstab') < order.index('machine_id')
                < order.index('initramfs') < order.index('grub'))

    def test_uses_the_chroot_library(self):
        assert required_fix_libs(
            [SCRIPT.read_text(encoding='utf-8')]) == ['chroot']
