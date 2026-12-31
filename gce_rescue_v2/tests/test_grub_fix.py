"""Runs startup_scripts/fixes/grub_fix.sh against fake root filesystems.

The commands that need root or a real disk are replaced by shell functions,
so the host is never touched.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = (Path(__file__).parent.parent / 'startup_scripts' / 'fixes'
          / 'grub_fix.sh')
CHROOT_LIB = SCRIPT.parent / 'lib' / 'chroot.sh'

# $WORK/mounted lists what is mounted below the root; without that file,
# everything is. $WORK/mounts records the mount and umount calls.
HARNESS = r'''
mountpoint() {
    [ "$1" = -d ] && { echo 8:17; return; }
    [ "$2" = "$ROOT" ] || [ ! -e "$WORK/mounted" ] \
        || grep -qxF "${2#"$ROOT"}" "$WORK/mounted"
}
mount() {
    [ "${*: -1}" = "$ROOT$UNMOUNTABLE" ] && return 1
    echo "mount ${*: -1}" >> "$WORK/mounts"
    echo "${*: -1}" | sed "s|^$ROOT||" >> "$WORK/mounted"
}
umount() { echo "umount ${*: -1}" >> "$WORK/mounts"; }
lsblk() { printf '%s\n' "$PARTITIONS"; }
findmnt() { echo "$PARTITION"; }
readlink() { echo "${@: -1}"; }
chroot() {
    shift 3  # the root folder, then /usr/bin/env -i
    while [[ "$1" == *=* ]]; do shift; done
    echo "$*" >> "$WORK/calls"
    case "$(basename "$1")" in
        "$FAILING") return 1 ;;
        update-grub) echo new > "$ROOT/boot/grub/grub.cfg" ;;
        grub2-mkconfig) echo new > "$ROOT$3" ;;
    esac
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


pytestmark = pytest.mark.skipif(
    not _bash_usable(),
    reason='runs the fix script against a fake root; needs bash')


class Disk:
    """A disk with GRUB, mounted at a temporary folder."""

    def __init__(self, tmp_path, family='debian', efi=False):
        self.root = tmp_path / 'root'
        self.work = tmp_path / 'work'
        self.disk = tmp_path / 'sdb'  # stands for the block device
        self.work.mkdir()
        self.disk.touch()
        self.cfg = '/boot/grub/grub.cfg'
        tools = ['update-grub', 'grub-install']
        release = 'debian_version'
        if family == 'rhel':
            self.cfg = '/boot/grub2/grub.cfg'
            tools = ['grub2-mkconfig', 'grub2-install']
            release = 'redhat-release'
        self.write('/etc/' + release, 'x')
        self.write(self.cfg, 'old')
        for tool in tools:
            self.write('/usr/sbin/' + tool, '#!/bin/sh\n')
            (self.root / 'usr/sbin' / tool).chmod(0o755)
        if efi:
            self.write('/boot/efi/EFI/redhat/grub.cfg', 'old')

    def write(self, path, text):
        file = self.root / path.lstrip('/')
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def read(self, path):
        return (self.root / path.lstrip('/')).read_text().strip()

    def remove(self, path):
        (self.root / path.lstrip('/')).unlink()

    def repair(self, boot_mode=None, failing='', partition=None,
               partitions='', unmountable='/none'):
        """Run the script; returns its result, its lines and the commands."""
        script = SCRIPT.read_text().replace(
            'SYSROOT="/mnt/sysroot"', 'SYSROOT="$ROOT"')
        assert 'SYSROOT="$ROOT"' in script
        script = script.replace('[ -b ', '[ -e ')  # no block device here
        env = {k: v for k, v in os.environ.items() if k != 'BOOT_MODE'}
        env.update({
            'ROOT': self.root.as_posix(), 'WORK': self.work.as_posix(),
            'LOGFILE': (self.work / 'log').as_posix(), 'FAILING': failing,
            'PARTITION': (f'{self.disk.as_posix()}1' if partition is None
                          else partition),
            'PARTITIONS': partitions, 'UNMOUNTABLE': unmountable})
        if boot_mode:
            env['BOOT_MODE'] = boot_mode
        # From a file: bash on Windows cuts off a long '-c' argument.
        path = self.work / 'fix.sh'
        path.write_bytes(
            (HARNESS + CHROOT_LIB.read_text() + script).encode())
        proc = subprocess.run([shutil.which('bash'), path.as_posix()],
                              env=env, capture_output=True, text=True,
                              timeout=60)
        [result] = re.findall(r'^GCE-REPAIR-RESULT:(.*)$', proc.stderr, re.M)
        lines = re.findall(r'^GCE-REPAIR-LINE:(.*)$', proc.stderr, re.M)
        calls = self.work / 'calls'
        return result, lines, (calls.read_text().splitlines()
                               if calls.exists() else [])

    def mounts(self, verb):
        """The folders passed to 'mount' or 'umount', in order."""
        calls = self.work / 'mounts'
        lines = calls.read_text().splitlines() if calls.exists() else []
        return [line.split(' ', 1)[1].replace(self.root.as_posix(), '', 1)
                for line in lines if line.startswith(verb + ' ')]

    def install_call(self, tool='grub-install'):
        return f'/usr/sbin/{tool} --target=i386-pc {self.disk.as_posix()}'


@pytest.mark.parametrize('efi', [False, True], ids=['no-efi', 'efi-folder'])
def test_bios_reinstalls_the_bootloader(tmp_path, efi):
    disk = Disk(tmp_path, efi=efi)
    result, lines, calls = disk.repair('bios')
    assert result == 'SUCCESS:2'
    assert calls == ['update-grub', disk.install_call()]
    assert f'[FIXED] grub: Executed grub-install on {disk.disk.as_posix()}' in lines


@pytest.mark.parametrize('efi', [False, True], ids=['no-efi', 'efi-folder'])
def test_uefi_only_regenerates_the_configuration(tmp_path, efi):
    result, lines, calls = Disk(tmp_path, efi=efi).repair('uefi')
    assert result == 'SUCCESS:1'
    assert calls == ['update-grub']
    assert any('bootloader files were not reinstalled' in x for x in lines)


@pytest.mark.parametrize('boot_mode', ['unknown', None])
@pytest.mark.parametrize('efi', [False, True], ids=['no-efi', 'efi-folder'])
def test_unknown_boot_mode_is_decided_by_the_efi_folder(tmp_path, boot_mode, efi):
    disk = Disk(tmp_path, efi=efi)
    result, _, calls = disk.repair(boot_mode)
    assert result == ('SUCCESS:1' if efi else 'SUCCESS:2')
    assert (disk.install_call() in calls) is not efi


def test_failed_bootloader_install_is_a_failure(tmp_path):
    """The configuration was regenerated, but that alone does not boot."""
    disk = Disk(tmp_path)
    result, lines, _ = disk.repair('bios', failing='grub-install')
    assert result == (f'FAILED:grub-install on {disk.disk.as_posix()} failed '
                      '(exit code 1)')
    assert any('regenerated /boot/grub/grub.cfg' in x for x in lines)


@pytest.mark.parametrize('partition', ['', '/nowhere/sdz1'])
def test_unresolved_disk_is_a_failure_with_bios(tmp_path, partition):
    result, _, calls = Disk(tmp_path).repair('bios', partition=partition)
    assert result.startswith('FAILED:bootloader not reinstalled: the disk of')
    assert calls == ['update-grub']


def test_unresolved_disk_does_not_matter_with_uefi(tmp_path):
    result, _, _ = Disk(tmp_path, efi=True).repair('uefi', partition='')
    assert result == 'SUCCESS:1'


def test_missing_install_tool_is_a_failure_with_bios(tmp_path):
    disk = Disk(tmp_path)
    disk.remove('/usr/sbin/grub-install')
    result, _, _ = disk.repair('bios')
    assert result == ('FAILED:bootloader not reinstalled: no grub-install on '
                      'the disk')


@pytest.mark.parametrize('boot_mode', ['bios', 'uefi'])
def test_failed_regeneration_is_a_failure(tmp_path, boot_mode):
    """Also when the bootloader install worked; the old file is kept."""
    disk = Disk(tmp_path)
    result, _, calls = disk.repair(boot_mode, failing='update-grub')
    assert result == 'FAILED:update-grub failed'
    assert (disk.install_call() in calls) is (boot_mode == 'bios')
    assert disk.read('/boot/grub/grub.cfg') == 'old'


def test_missing_regeneration_tool_is_a_failure(tmp_path):
    disk = Disk(tmp_path)
    disk.remove('/usr/sbin/update-grub')
    result, _, _ = disk.repair('bios')
    assert result == ('FAILED:no tool found on the disk to regenerate '
                      'grub.cfg')


def test_every_reason_is_reported(tmp_path):
    disk = Disk(tmp_path)
    disk.remove('/usr/sbin/grub-install')
    result, _, _ = disk.repair('bios', failing='update-grub')
    assert result == ('FAILED:update-grub failed; bootloader not reinstalled: '
                      'no grub-install on the disk')


@pytest.mark.parametrize('boot_mode, written, kept', [
    ('bios', '/boot/grub2/grub.cfg', '/boot/efi/EFI/redhat/grub.cfg'),
    ('uefi', '/boot/efi/EFI/redhat/grub.cfg', '/boot/grub2/grub.cfg'),
])
def test_configuration_is_written_where_the_firmware_reads_it(
        tmp_path, boot_mode, written, kept):
    disk = Disk(tmp_path, family='rhel', efi=True)
    result, _, calls = disk.repair(boot_mode)
    assert result == ('SUCCESS:2' if boot_mode == 'bios' else 'SUCCESS:1')
    assert disk.read(written) == 'new'
    assert disk.read(kept) == 'old'
    assert (disk.install_call('grub2-install') in calls) is (boot_mode == 'bios')


BINDS = ['/proc', '/sys', '/dev', '/dev/pts', '/run']


def _separate_boot(tmp_path, mounted=()):
    """A disk with its own /boot and EFI partitions; only `mounted` is mounted."""
    disk = Disk(tmp_path, efi=True)
    for folder in BINDS:
        (disk.root / folder.lstrip('/')).mkdir(parents=True, exist_ok=True)
    disk.write('/etc/fstab', 'UUID=B /boot ext4 defaults 0 2\n')
    (disk.work / 'mounted').write_bytes(
        ''.join(f'{folder}\n' for folder in mounted).encode())
    return disk


# Existing device names, because the script checks that /dev/<name> exists.
PARTITIONS = 'null ext4\nzero vfat'


@pytest.mark.parametrize('failing, broken_cfg, expected', [
    ('', False, 'SUCCESS:2'),
    ('update-grub', False, 'FAILED:update-grub failed'),
    ('grub-install', False, 'FAILED:grub-install on'),
    ('update-grub', True, 'FAILED:grub.cfg missing or empty after repair'),
])
def test_own_mounts_are_undone_on_every_path(
        tmp_path, failing, broken_cfg, expected):
    disk = _separate_boot(tmp_path)
    if broken_cfg:
        disk.remove(disk.cfg)
    result, _, _ = disk.repair('bios', failing=failing, partitions=PARTITIONS)
    assert result.startswith(expected)
    assert disk.mounts('mount') == BINDS + ['/boot', '/boot/efi']
    assert disk.mounts('umount') == (
        ['/boot/efi', '/boot'] + list(reversed(BINDS)))


def test_earlier_mounts_are_left_mounted(tmp_path):
    """The mount script and the initramfs repair mount some of them before."""
    disk = _separate_boot(tmp_path, mounted=['/proc', '/sys', '/dev', '/boot'])
    result, _, _ = disk.repair('bios', partitions=PARTITIONS)
    assert result == 'SUCCESS:2'
    assert disk.mounts('mount') == ['/dev/pts', '/run', '/boot/efi']
    assert disk.mounts('umount') == ['/boot/efi', '/run', '/dev/pts']


def test_partition_that_did_not_mount_is_not_unmounted(tmp_path):
    disk = _separate_boot(tmp_path, mounted=BINDS)
    disk.repair('bios', partitions=PARTITIONS, unmountable='/boot/efi')
    assert disk.mounts('mount') == disk.mounts('umount') == ['/boot']


def test_dns_settings_of_the_disk_are_not_touched(tmp_path):
    disk = Disk(tmp_path)
    disk.write('/etc/resolv.conf', 'nameserver 10.0.0.2')
    before = (disk.root / 'etc/resolv.conf').stat()
    disk.repair('bios')
    after = (disk.root / 'etc/resolv.conf').stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
