"""Runs startup_scripts/fixes/disk_full_fix.sh with stubbed disk tools.

Every command that would touch a disk is replaced by a shell function, so
the host is never changed.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = (Path(__file__).parent.parent / 'startup_scripts' / 'fixes'
          / 'disk_full_fix.sh')
CHROOT_LIB = SCRIPT.parent / 'lib' / 'chroot.sh'

# RESIZE_RCS holds the exit code of each resize2fs call, in order.
HARNESS = r"""
disk=boot
log() { echo "$1" >> "$LOGFILE"; }
udevadm() { :; }
partprobe() { :; }
blkid() { echo dos; }
readlink() { echo "${@: -1}"; }
lsblk() { echo "sdb1 $FSTYPE"; }
mountpoint() {
    [ "$MOUNTED" = yes ] || return 1
    [ "$2" = "$ROOT" ] || [ "$2" = "$ROOT/proc" ]
}
mount() { echo "mount:${*: -1}" >> "$DEV/calls"; }
umount() { echo "umount:${*: -1}" >> "$DEV/calls"; }
# Hides the rescue OS's xfs_growfs when HOST_XFS=no.
command() {
    [ "$2" = xfs_growfs ] && [ "$HOST_XFS" = no ] && return 1
    builtin command "$@"
}
chroot() {
    shift 3  # the root folder, then /usr/bin/env -i
    while [[ "$1" == *=* ]]; do shift; done
    echo "chroot:$1:$2" >> "$DEV/calls"
    return "$XFS_RC"
}
findmnt() { case "$3" in SOURCE) echo "$DEV/sdb1" ;; *) echo "$FSTYPE" ;; esac; }
df() { printf 'Filesystem Size Used Avail\n/dev/sdb1 15G 9G 6G\n'; }
du() { :; }
cp() { :; }
growpart() { return "$GROW_RC"; }
parted() { return "$GROW_RC"; }
e2fsck() { echo e2fsck >> "$DEV/calls"; return "$FSCK_RC"; }
resize2fs() {
    echo resize2fs >> "$DEV/calls"
    set -- $RESIZE_RCS
    shift $(($(grep -c resize2fs "$DEV/calls") - 1))
    return "$1"
}
xfs_growfs() { echo xfs_growfs >> "$DEV/calls"; return "$XFS_RC"; }
"""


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


pytestmark = pytest.mark.skipif(
    not _bash_usable(), reason='runs the fix script; needs bash')


@pytest.fixture
def repair(tmp_path):
    """Run the script; returns its result, its lines and the disk commands."""
    def run(fstype='ext4', grow=0, fsck=0, resize='0 0', xfs=0, mounted=True,
            host_xfs=True):
        root = tmp_path / 'root'
        for name in ('proc', 'run', 'usr/sbin'):
            (root / name).mkdir(parents=True)
        (root / 'usr/sbin/xfs_growfs').write_text('#!/bin/sh\n')
        (root / 'usr/sbin/xfs_growfs').chmod(0o755)
        for name in ('sdb', 'sdb1'):
            (tmp_path / name).touch()
        script = SCRIPT.read_text()
        for old, new in (('SYSROOT="/mnt/sysroot"', 'SYSROOT="$ROOT"'),
                         ('"/dev/$part_dev_name"', '"$DEV/$part_dev_name"'),
                         ('[ -b ', '[ -e ')):  # no block device here
            assert old in script
            script = script.replace(old, new)
        env = {**os.environ, 'ROOT': root.as_posix(),
               'DEV': tmp_path.as_posix(),
               'LOGFILE': (tmp_path / 'log').as_posix(), 'FSTYPE': fstype,
               'GROW_RC': str(grow), 'FSCK_RC': str(fsck),
               'RESIZE_RCS': resize, 'XFS_RC': str(xfs),
               'MOUNTED': 'yes' if mounted else 'no',
               'HOST_XFS': 'yes' if host_xfs else 'no'}
        # From a file: bash on Windows cuts off a long '-c' argument.
        path = tmp_path / 'fix.sh'
        path.write_bytes(
            (HARNESS + CHROOT_LIB.read_text() + script).encode())
        proc = subprocess.run([shutil.which('bash'), path.as_posix()],
                              env=env, capture_output=True, text=True,
                              timeout=60)
        [result] = re.findall(r'^GCE-REPAIR-RESULT:(.*)$', proc.stderr, re.M)
        lines = re.findall(r'^GCE-REPAIR-LINE:(.*)$', proc.stderr, re.M)
        calls = tmp_path / 'calls'
        return result, lines, (calls.read_text().split()
                               if calls.exists() else [])
    return run


@pytest.mark.parametrize('fsck', [0, 1, 2])
def test_ext4_is_expanded(repair, fsck):
    """1 and 2 mean that e2fsck corrected every error."""
    result, lines, calls = repair(fsck=fsck)
    assert result == 'SUCCESS:1'
    assert calls == ['e2fsck', 'resize2fs']
    assert lines[0].startswith('[FIXED] disk_full: Expanded root partition')


@pytest.mark.parametrize('fsck', [4, 8, 12])
def test_errors_left_by_e2fsck_stop_the_resize(repair, fsck):
    result, lines, calls = repair(fsck=fsck)
    assert result.startswith('FAILED:Root filesystem not expanded: e2fsck '
                             'could not repair the filesystem on ')
    assert f'(exit code {fsck})' in result
    assert result.endswith('(6G free)')
    assert calls == ['e2fsck']
    assert lines == []


def test_e2fsck_error_is_named_when_the_disk_does_not_mount(repair):
    result, _, _ = repair(fsck=4, mounted=False)
    assert result.startswith('FAILED:sysroot not mounted at ')
    assert 'e2fsck could not repair the filesystem' in result


def test_failed_resize_is_tried_again_on_the_mounted_disk(repair):
    result, _, calls = repair(resize='1 0')
    assert result == 'SUCCESS:1'
    assert calls == ['e2fsck', 'resize2fs', 'resize2fs']


def test_failed_resize_is_reported(repair):
    result, lines, _ = repair(resize='1 1')
    assert result.startswith('FAILED:Root filesystem not expanded: resize2fs '
                             'could not expand the filesystem on ')
    assert lines == []


@pytest.mark.parametrize('fstype', ['ext4', 'xfs'])
def test_partition_that_cannot_be_expanded_is_reported(repair, fstype):
    result, _, calls = repair(fstype=fstype, grow=1)
    assert result == ('FAILED:Root filesystem not expanded: the root partition '
                      'could not be expanded (6G free)')
    assert calls == []


def test_xfs_is_expanded(repair):
    result, _, calls = repair(fstype='xfs')
    assert result == 'SUCCESS:1'
    assert calls == ['xfs_growfs']


def test_failed_xfs_growfs_is_reported(repair):
    result, _, _ = repair(fstype='xfs', xfs=1)
    assert result == ('FAILED:Root filesystem not expanded: xfs_growfs could '
                      'not expand the filesystem (6G free)')


def test_unsupported_filesystem_is_reported(repair):
    result, _, _ = repair(fstype='btrfs')
    assert result == ('FAILED:Root filesystem not expanded: a filesystem of '
                      'type btrfs cannot be expanded (6G free)')


@pytest.mark.parametrize('xfs, expected', [(0, 'SUCCESS:1'), (1, 'FAILED:')])
def test_xfs_growfs_of_the_disk_is_used_without_one_in_the_rescue_os(
        repair, tmp_path, xfs, expected):
    """Only /run is mounted by the repair (/proc already was), so only /run
    is unmounted, whether xfs_growfs works or not."""
    result, _, calls = repair(fstype='xfs', xfs=xfs, host_xfs=False)
    run = f'{(tmp_path / "root").as_posix()}/run'
    assert result.startswith(expected)
    assert calls == [f'mount:{run}', 'chroot:xfs_growfs:/', f'umount:{run}']
