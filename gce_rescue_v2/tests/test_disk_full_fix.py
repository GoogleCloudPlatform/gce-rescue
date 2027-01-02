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

# RESIZE_RCS holds the exit code of each resize2fs call, in order; EXT_MIB and
# XFS_MIB the filesystem size in MiB each read of it returns, in order.
HARNESS = r"""
disk=boot
log() { echo "$1" >> "$LOGFILE"; }
udevadm() { :; }
partprobe() { :; }
blkid() { echo dos; }
readlink() { echo "${@: -1}"; }
lsblk() { [ "$PREMOUNT" = yes ] && echo "sdb1 $FSTYPE"; }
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
findmnt() {
    case "$3" in
        SOURCE) [ -z "$ROOT_PART" ] || echo "$DEV/$ROOT_PART" ;;
        *) echo "$FSTYPE" ;;
    esac
}
next_size() {  # the call file, then the sizes
    echo "$1" >> "$DEV/reads"
    local n
    n=$(grep -c "^$1$" "$DEV/reads")
    shift
    shift $((n - 1))
    echo "$1"
}
df() {
    local size=15G
    [ "$2" = -B1 ] && size=$(($(next_size df $XFS_MIB) * 1048576))
    printf 'Filesystem Size Used Avail\n/dev/sdb1 %s 9G 6G\n' "$size"
}
dumpe2fs() {  # 4096-byte blocks, so 256 to a MiB
    local mib
    mib=$(next_size dumpe2fs $EXT_MIB)
    [ -n "$mib" ] || return 1
    printf 'Block count:              %s\n' $((mib * 256))
    printf 'Block size:               4096\n'
}
du() { :; }
cp() { :; }
growpart() { return "$GROW_RC"; }
parted() { return "$PARTED_RC"; }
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


def fake_sysfs(sys_dir, layout):
    """The partition starts as /sys shows them, for sdb1 and sdb2 on sdb.

    The other disk has a later partition, which must not count.
    """
    starts = {'sdb/sdb1': 2048, 'sda/sda2': 999999}
    if layout != 'last':  # sdb2 behind sdb1, or before it
        starts['sdb/sdb2'] = 4096 if layout == 'followed' else 1024
    (sys_dir / 'class/block').mkdir(parents=True)
    for part, start in starts.items():
        device = sys_dir / 'devices' / part
        device.mkdir(parents=True)
        (device / 'start').write_text(f'{start}\n')
        try:
            (sys_dir / 'class/block' / device.name).symlink_to(
                device, target_is_directory=True)
        except OSError:
            pytest.skip('needs symlinks')


@pytest.fixture
def repair(tmp_path):
    """Run the script; returns its result, its lines and the disk commands."""
    def run(fstype='ext4', grow=0, fsck=0, resize='0 0', xfs=0, mounted=True,
            host_xfs=True, parted=None, expand_only=False, premount=True,
            ext_mib='10000 11000', xfs_mib='10000 11000',
            layout='last', root_part='sdb1'):
        if expand_only and layout != 'unknown':
            fake_sysfs(tmp_path / 'sys', layout)
        root = tmp_path / 'root'
        for name in ('proc', 'run', 'usr/sbin'):
            (root / name).mkdir(parents=True)
        (root / 'usr/sbin/xfs_growfs').write_text('#!/bin/sh\n')
        (root / 'usr/sbin/xfs_growfs').chmod(0o755)
        for name in ('sdb', 'sdb1', root_part):
            (tmp_path / name).touch()
        script = SCRIPT.read_text()
        for old, new in (('SYSROOT="/mnt/sysroot"', 'SYSROOT="$ROOT"'),
                         ('"/dev/$part_dev_name"', '"$DEV/$part_dev_name"'),
                         ('[ -b ', '[ -e '),  # no block device here
                         ('/sys/class/block', '$DEV/sys/class/block')):
            assert old in script
            script = script.replace(old, new)
        env = {**os.environ, 'ROOT': root.as_posix(),
               'DEV': tmp_path.as_posix(),
               'LOGFILE': (tmp_path / 'log').as_posix(), 'FSTYPE': fstype,
               'GROW_RC': str(grow), 'FSCK_RC': str(fsck),
               'RESIZE_RCS': resize, 'XFS_RC': str(xfs),
               'MOUNTED': 'yes' if mounted else 'no',
               'HOST_XFS': 'yes' if host_xfs else 'no',
               'PARTED_RC': str(grow if parted is None else parted),
               'PREMOUNT': 'yes' if premount else 'no',
               'EXT_MIB': ext_mib, 'XFS_MIB': xfs_mib,
               'ROOT_PART': root_part,
               'DISK_FULL_EXPAND_ONLY': 'true' if expand_only else ''}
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


FLAG = 're-run with --resize-disk-gb=<GB> or free space in rescue mode'
FOLLOWED = ('another partition follows the root partition, so '
            '--resize-disk-gb would not help; free space in rescue mode')
UNKNOWN = ('if it is the last partition on the disk, re-run with '
           '--resize-disk-gb=<GB>, otherwise free space in rescue mode')
NO_SPACE = ('FAILED:Root filesystem not expanded: less than 32 MiB of '
            f'unallocated space to expand into; {FLAG} (6G free)')
NOT_EXPANDED = ('FAILED:Root filesystem not expanded: the root partition '
                'could not be expanded; there may be no unallocated space '
                'after it: ')

# growpart finds nothing to grow (1); parted and the resize still exit 0.
FULL_DISK = {'grow': 1, 'parted': 0, 'expand_only': True}


@pytest.mark.parametrize('fstype, premount', [
    ('ext4', True), ('ext4', False), ('xfs', True)])
def test_expand_only_without_unallocated_space_is_not_a_fix(
        repair, fstype, premount):
    result, lines, _ = repair(fstype=fstype, premount=premount,
                              ext_mib='10000 10000', xfs_mib='10000 10000',
                              **FULL_DISK)
    assert result == NO_SPACE
    assert lines == []


@pytest.mark.parametrize('fstype, premount', [
    ('ext4', True), ('ext4', False), ('xfs', True)])
@pytest.mark.parametrize('grow', [0, 1])
def test_expand_only_counts_a_filesystem_that_grew(
        repair, fstype, premount, grow):
    """With 1 the partition was grown before; only the filesystem was not."""
    result, lines, _ = repair(fstype=fstype, premount=premount, grow=grow,
                              parted=0, expand_only=True)
    assert result == 'SUCCESS:1'
    assert lines[0].startswith('[FIXED] disk_full: Expanded root partition')


@pytest.mark.parametrize('fstype, premount', [
    ('ext4', True), ('ext4', False), ('xfs', True)])
@pytest.mark.parametrize('gained_mib, expected', [
    (1, NO_SPACE), (31, NO_SPACE), (32, 'SUCCESS:1')])
def test_expand_only_alignment_gain_is_not_a_fix(
        repair, fstype, premount, gained_mib, expected):
    """parted adds about 1 MiB to a full disk with an aligned partition."""
    sizes = f'10000 {10000 + gained_mib}'
    result, _, _ = repair(fstype=fstype, premount=premount, ext_mib=sizes,
                          xfs_mib=sizes, **FULL_DISK)
    assert result == expected


@pytest.mark.parametrize('resize, sizes, expected', [
    ('1 0', '10000 10000', 'FAILED:'), ('1 0', '10000 11000', 'SUCCESS:1')])
def test_expand_only_checks_the_size_after_a_retried_resize(
        repair, resize, sizes, expected):
    result, _, calls = repair(resize=resize, ext_mib=sizes, grow=0,
                              expand_only=True)
    assert result.startswith(expected)
    assert calls == ['e2fsck', 'resize2fs', 'resize2fs']


@pytest.mark.parametrize('premount', [True, False])
@pytest.mark.parametrize('layout, advice', [
    ('last', FLAG), ('followed', FOLLOWED), ('unknown', UNKNOWN)])
def test_expand_only_partition_that_cannot_be_expanded(
        repair, premount, layout, advice):
    """Both tools refuse. A larger disk helps only the last partition."""
    result, _, calls = repair(grow=1, expand_only=True, premount=premount,
                              layout=layout, ext_mib='10000 10000')
    assert result == f'{NOT_EXPANDED}{advice} (6G free)'
    assert calls == ['resize2fs']


@pytest.mark.parametrize('fstype, tool', [
    ('ext4', 'resize2fs'), ('xfs', 'xfs_growfs')])
def test_expand_only_grows_a_filesystem_behind_a_boot_partition(
        repair, fstype, tool):
    """The mounted root partition already ends the disk, so growpart has
    nothing to grow and parted refuses a partition in use."""
    result, lines, calls = repair(fstype=fstype, grow=1, expand_only=True,
                                  root_part='sdb2')
    assert result == 'SUCCESS:1'
    assert lines[0].startswith('[FIXED] disk_full: Expanded root partition')
    assert calls == [tool]


@pytest.mark.parametrize('root_part, layout, advice', [
    ('sdb2', 'followed', FLAG), ('sdb2', 'preceded', FOLLOWED),
    ('', 'followed', UNKNOWN)])
def test_expand_only_advice_is_about_the_root_partition(
        repair, root_part, layout, advice):
    """The partition expanded before the mount, sdb1, can be /boot."""
    result, _, _ = repair(ext_mib='10000 10000', expand_only=True,
                          layout=layout, root_part=root_part)
    assert result == ('FAILED:Root filesystem not expanded: less than 32 MiB '
                      f'of unallocated space to expand into; {advice} '
                      '(6G free)')


def test_expand_only_small_gap_before_a_partition_names_no_flag(repair):
    result, _, _ = repair(ext_mib='10000 10016', layout='followed',
                          expand_only=True)
    assert result == ('FAILED:Root filesystem not expanded: less than 32 MiB '
                      f'of unallocated space to expand into; {FOLLOWED} '
                      '(6G free)')


def test_expand_only_unreadable_size_is_not_a_fix(repair):
    result, lines, _ = repair(ext_mib='', expand_only=True)
    assert result.startswith('FAILED:Root filesystem not expanded: the '
                             'filesystem size could not be read')
    assert lines == []


def test_expand_only_failing_xfs_growfs_is_not_called_out_of_space(repair):
    result, _, _ = repair(fstype='xfs', xfs=1, expand_only=True)
    assert 'xfs_growfs could not expand the filesystem (' in result


def test_after_a_resize_a_partition_failure_names_no_flag(repair):
    result, _, _ = repair(grow=1)
    assert '--resize-disk-gb' not in result


def test_after_a_resize_the_size_is_not_compared(repair):
    result, _, _ = repair(ext_mib='10000 10000')
    assert result == 'SUCCESS:1'
