"""Every finding belongs to the boot that printed it."""

import pytest

from gce_rescue_v2.core.diagnosis import (
    PORT2_HEADER, analyze_serial_output, latest_boot_completed,
    latest_boot_output, merge_windows_serial_output, restarted_since,
    without_latest_boot,
)
from gce_rescue_v2.utils.report_formatter import DiagnosisReportFormatter

BOOT = ('[    0.000000] Linux version 6.1.0-28-cloud-amd64 (x) #1\n'
        '[    0.000000] Command line: BOOT_IMAGE=/boot/vmlinuz-6.1.0-28-cloud'
        '-amd64 root=UUID=x ro crashkernel=512M\n')
CRASH_KERNEL = (
    '[    0.000000] Linux version 6.1.0-28-cloud-amd64 (x) #1\n'
    '[    0.000000] Command line: BOOT_IMAGE=/boot/vmlinuz-6.1.0-28-cloud'
    '-amd64 root=UUID=x ro {} \n'
    '[    9.0] systemd[1]: Startup finished in 9.0s.\n')
SEABIOS = 'SeaBIOS (version 1.8.2-google)\nBooting from Hard Disk 0...\n'
UEFI = ('BdsDxe: loading Boot0001 "UEFI Google PersistentDisk"\n'
        'BdsDxe: starting Boot0001 "UEFI Google PersistentDisk"\n')
OK = '[   12.1] systemd[1]: Startup finished in 12s.\n'
PANIC = ('[    1.5] Kernel panic - not syncing: VFS: Unable to mount root fs '
         'on unknown-block(0,0)\n')
GRUB = "error: file `/boot/grub/i386-pc/normal.mod' not found.\ngrub rescue> \n"
READ_ONLY = '[   50.1] EXT4-fs (sda1): Remounting filesystem read-only\n'
WINDOWS_PANIC = ('Windows failed to start. A recent hardware or software '
                 'change might be the cause.\nStatus: 0xc000000f\n')


def fstab(device):
    return (f'[ TIME ] Timed out waiting for device /dev/{device}.\n'
            'You are in emergency mode.\n')


def findings(serial, status='RUNNING', os_type='linux'):
    """The categories of the latest boot and of earlier boots."""
    errors = analyze_serial_output(
        serial, 'vm-1', 'zone-a', status, os_type).boot_errors
    return ({e.category for e in errors if not e.earlier_boot},
            {e.category for e in errors if e.earlier_boot})


@pytest.mark.parametrize('serial, latest, earlier', [
    (BOOT + fstab('sdb') + BOOT + OK + SEABIOS + GRUB, {'grub'}, {'fstab'}),
    (BOOT + fstab('sdb') + BOOT + OK + BOOT + PANIC,
     {'initramfs'}, {'fstab'}),
    (SEABIOS + GRUB + SEABIOS + BOOT + OK + SEABIOS + BOOT + fstab('sdc'),
     {'fstab'}, {'grub'}),
    (BOOT + OK + READ_ONLY + BOOT + OK, set(), {'readonly'}),
    (BOOT + OK + READ_ONLY, {'readonly'}, set()),
    (BOOT + PANIC + BOOT, set(), {'initramfs'}),
    (BOOT + PANIC + BOOT + OK, set(), set()),
    (BOOT + PANIC, {'initramfs'}, set()),
    (PANIC * 2, {'initramfs'}, set()),  # start of the boot no longer there
])
def test_boot_of_a_finding(serial, latest, earlier):
    assert findings(serial) == (latest, earlier)


def test_new_fstab_error_replaces_the_old_one():
    errors = analyze_serial_output(
        BOOT + fstab('sdb') + BOOT + OK + BOOT + fstab('sdc'),
        'vm-1', 'zone-a', 'RUNNING', 'linux').boot_errors
    assert [e.detected_pattern[-9:] for e in errors] == ['/dev/sdc.']


def test_stopped_vm_after_a_good_boot():
    assert findings(BOOT + fstab('sdb') + BOOT + OK, 'TERMINATED') == (
        set(), {'fstab'})


@pytest.mark.parametrize('option', [
    'elfcorehdr=0x6f000000', 'nr_cpus=1 reset_devices'])
def test_crash_kernel_belongs_to_the_boot_that_panicked(option):
    serial = BOOT + PANIC + CRASH_KERNEL.format(option)
    assert findings(serial) == ({'initramfs'}, set())
    assert not latest_boot_completed(serial)
    # The restart after the dump is a new boot.
    assert findings(serial + SEABIOS + BOOT) == (set(), {'initramfs'})
    assert findings(serial + BOOT) == (set(), {'initramfs'})
    assert latest_boot_completed(serial + BOOT + OK)


def test_crashkernel_option_alone_is_no_crash_kernel():
    assert latest_boot_output(BOOT + PANIC + BOOT) in BOOT


def test_next_boot_option_is_the_same_boot():
    serial = (UEFI + GRUB + 'BdsDxe: failed to start Boot0001 "UEFI Google '
              'PersistentDisk": Not Found\n' + UEFI.replace('0001', '0002'))
    assert findings(serial) == ({'grub'}, set())
    assert findings(serial + UEFI) == (set(), {'grub'})


def test_windows_ports_have_their_own_boots():
    port1 = UEFI + OK + UEFI + 'KERNEL_SECURITY_CHECK_FAILURE\n'
    failed = UEFI + WINDOWS_PANIC
    current = merge_windows_serial_output(port1, failed, 'RUNNING')
    assert 'windows_boot_manager' in findings(current, os_type='windows')[0]
    old = merge_windows_serial_output(port1, failed + UEFI, 'RUNNING')
    assert 'windows_boot_manager' in findings(old, os_type='windows')[1]
    # The start of port 2 says nothing about port 1.
    both = merge_windows_serial_output(UEFI + PANIC, UEFI, 'RUNNING')
    assert findings(both, os_type='unknown') == ({'initramfs'}, set())


def test_without_latest_boot():
    assert without_latest_boot(SEABIOS + PANIC + SEABIOS) == SEABIOS + PANIC
    assert without_latest_boot(SEABIOS + BOOT) == ''
    merged = f'{UEFI}a\n{UEFI}{PORT2_HEADER}{UEFI}b\n{UEFI}'
    assert without_latest_boot(merged) == f'{UEFI}a\n{PORT2_HEADER}{UEFI}b\n'


def test_restarted_since():
    before = SEABIOS + BOOT + PANIC + SEABIOS + BOOT
    assert not restarted_since(before, before)
    assert not restarted_since(before + OK, before)
    assert restarted_since(before + PANIC + SEABIOS, before)
    assert restarted_since(before + SEABIOS + BOOT, before)
    # The console dropped its oldest text.
    long = SEABIOS + 'x' * 3000 + '\n' + SEABIOS
    assert not restarted_since(long[500:], long)
    assert restarted_since(long[500:] + PANIC + SEABIOS, long)


def report(serial):
    result = analyze_serial_output(serial, 'vm-1', 'zone-a', 'RUNNING', 'linux')
    return DiagnosisReportFormatter().format_report({
        **vars(result), 'boot_errors': [vars(e) for e in result.boot_errors]})


def test_report_separates_earlier_boots():
    text = report(BOOT + fstab('sdb') + BOOT + OK + SEABIOS + GRUB)
    latest, earlier = text.split('From earlier boots')
    assert '[GRUB]' in latest and '[FSTAB]' not in latest
    assert '[FSTAB]' in earlier
    assert 'fstab' not in earlier.split('To fix')[1].lower()


@pytest.mark.parametrize('end, advice', [
    (OK, 'No action needed'), ('', 'has not finished yet')])
def test_report_with_errors_of_earlier_boots_only(end, advice):
    text = report(BOOT + OK + READ_ONLY + BOOT + end)
    assert 'No issues in the latest boot' in text
    assert advice in text
    assert 'gce-rescue re' not in text
