"""The Linux mount script must pick the root partition, not the first one."""
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from gce_rescue_v2.operations.verify_startup import STARTUP_FAILURE_MARKERS
from gce_rescue_v2.orchestration.rescue import RescueOrchestrator

SCRIPT = Path(__file__).parents[1] / 'startup_scripts' / 'rescue_mount.sh'

# Fake lsblk, mount and umount, so no real disk or root access is needed.
# Only the device named in $ROOT_DEV gets /etc and /usr when mounted.
FAKES = '''
disk=test
lsblk() { printf "sdb1 xfs\\n$SECOND\\n"; }
mount() { [ "$3" = "/dev/$ROOT_DEV" ] && mkdir "$4/etc" "$4/usr"; return 0; }
umount() { rm -rf "$1/etc" "$1/usr"; }
'''


def run(tmp_path, block, second, root_dev):
    # From a file: bash on Windows cuts off a long '-c' argument.
    path = tmp_path / 'probe.sh'
    path.write_bytes((FAKES + block + 'echo "$disk_p"').encode())
    result = subprocess.run(
        [shutil.which('bash'), path.as_posix()],
        env={**os.environ, 'SECOND': second, 'ROOT_DEV': root_dev},
        capture_output=True, text=True, check=True, timeout=60)
    return result.stdout.strip()


@pytest.mark.parametrize('second, root_dev, expected', [
    ('sdb2 xfs', 'sdb2', 'sdb2 xfs'),       # /boot is listed first
    ('sdb2 LVM2_member', 'none', ''),       # root is inside LVM
])
def test_picks_root_partition(tmp_path, second, root_dev, expected):
    text = SCRIPT.read_text()
    block = text.split('log "Detecting filesystem type..."')[1]
    block = block.split('rmdir "$probe_dir"')[0]

    assert run(tmp_path, block, second, root_dev) == expected


def test_fallback_script_picks_root_partition(tmp_path):
    text = RescueOrchestrator._get_linux_fallback_script(
        SimpleNamespace(original_disk_name='test'))
    block = text.split('disk_p=""')[1].split('rmdir "$probe_dir"')[0]

    assert run(tmp_path, 'disk_p=""' + block, 'sdb2 xfs', 'sdb2') == 'sdb2 xfs'


def test_no_root_partition_is_reported_as_a_failure():
    marker = 'ERROR: No supported filesystem found!'
    fallback = RescueOrchestrator._get_linux_fallback_script(
        SimpleNamespace(original_disk_name='test'))
    for text in (SCRIPT.read_text(), fallback):
        assert marker in text
    assert marker in STARTUP_FAILURE_MARKERS


@pytest.mark.parametrize('fs_type, expected_fallback', [
    ('ext4', '-o ro,norecovery'),
    ('xfs', '-o ro,nouuid,norecovery'),
])
def test_mount_fallbacks_for_damaged_journal(tmp_path, fs_type, expected_fallback):
    text = SCRIPT.read_text()
    block = text.split('    mount_success=false\n')[1]
    block = block.split('    # Mount proc, sys, dev for chroot')[0]
    calls_file = tmp_path / 'calls.txt'
    fakes = f'''
fs_type={fs_type}
dev_path=/dev/sdb2
LOGFILE={tmp_path}/rescue.log
STATUS_FILE={tmp_path}/status
mounted=false
log() {{ echo "$1" >> "$LOGFILE"; }}
df() {{ echo "/dev/sdb2 10G 1G 9G 10% /mnt/sysroot"; }}
mountpoint() {{ [ "$mounted" = "true" ]; }}
mount() {{
    echo "$*" >> "{calls_file}"
    if [[ "$*" == *"{expected_fallback}"* ]]; then
        mounted=true
        return 0
    fi
    return 32
}}
'''
    path = tmp_path / 'fallback.sh'
    path.write_text(fakes + block)
    result = subprocess.run(
        [shutil.which('bash'), path.as_posix()],
        capture_output=True, text=True, check=True, timeout=60)
    assert result.returncode == 0
    calls = calls_file.read_text().splitlines()
    assert any(expected_fallback in c for c in calls)
    if fs_type != 'xfs':
        assert all('nouuid' not in c for c in calls)
