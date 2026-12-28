"""The Linux mount script must pick the root partition, not the first one."""
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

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


@pytest.mark.parametrize('second, root_dev, expected', [
    ('sdb2 xfs', 'sdb2', 'sdb2 xfs'),       # /boot is listed first
    ('sdb2 LVM2_member', 'none', ''),       # root is inside LVM
])
def test_picks_root_partition(second, root_dev, expected):
    text = SCRIPT.read_text()
    block = text.split('log "Detecting filesystem type..."')[1]
    block = block.split('rmdir "$probe_dir"')[0]

    result = subprocess.run(
        ['bash', '-c', FAKES + block + 'echo "$disk_p"'],
        env={'PATH': '/usr/bin:/bin', 'SECOND': second, 'ROOT_DEV': root_dev},
        capture_output=True, text=True, check=True)

    assert result.stdout.strip() == expected


def test_fallback_script_picks_root_partition():
    text = RescueOrchestrator._get_linux_fallback_script(
        SimpleNamespace(original_disk_name='test'))
    block = 'disk_p=""' + text.split('disk_p=""')[1].split('rmdir "$probe_dir"')[0]

    result = subprocess.run(
        ['bash', '-c', FAKES + block + 'echo "$disk_p"'],
        env={'PATH': '/usr/bin:/bin', 'SECOND': 'sdb2 xfs', 'ROOT_DEV': 'sdb2'},
        capture_output=True, text=True, check=True)

    assert result.stdout.strip() == 'sdb2 xfs'
