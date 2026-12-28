"""The rescue VM must wait for the affected disk long enough.

The disk is attached while the mount script is already waiting for it: only
after the safety snapshot is ready and a planned resize is done.
"""

import inspect
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from gce_rescue_v2.core.config import RescueConfig
from gce_rescue_v2.operations.base import BaseOperation
from gce_rescue_v2.operations.verify_startup import VerifyStartupOperation
from gce_rescue_v2.orchestration.rescue import RescueOrchestrator

SCRIPTS = Path(__file__).parent.parent / 'startup_scripts'
LINUX = (SCRIPTS / 'rescue_mount.sh').read_text(encoding='utf-8')
WINDOWS = (SCRIPTS / 'rescue_mount_windows.ps1').read_text(encoding='utf-8')


def _longest_wait_for_attach():
    """Seconds from the start request until the disk must be attached."""
    config = RescueConfig()
    attach = inspect.signature(
        BaseOperation._wait_for_operation).parameters['timeout'].default
    return (config.vm_start_timeout + config.snapshot_timeout
            + config.operation_timeout + attach)  # operation = resize


def _fallback(os_name):
    orch = RescueOrchestrator(Mock(), 'p', 'z', 'vm')
    orch.original_disk_name = 'disk-1'
    return getattr(orch, f'_get_{os_name}_fallback_script')()


@pytest.mark.parametrize('script, attempts, pause', [
    (LINUX, r'max_attempts=(\d+)', r'sleep (\d+)'),
    (_fallback('linux'), r'\$attempt -ge (\d+)', r'sleep (\d+)'),
    (WINDOWS, r'\$maxAttempts = (\d+)', r'Start-Sleep -Seconds (\d+)'),
    (_fallback('windows'), r'\$maxAttempts = (\d+)',
     r'Start-Sleep -Seconds (\d+)'),
], ids=['linux', 'linux-fallback', 'windows', 'windows-fallback'])
def test_wait_outlasts_the_steps_before_the_attach(script, attempts, pause):
    waits = int(re.search(attempts, script)[1]) * int(
        re.search(pause, script)[1])
    assert waits > _longest_wait_for_attach()


def _run_wait_loop(tmp_path, appears_after):
    """Run the loop of rescue_mount.sh with a clock instead of sleep."""
    loop = re.search(r'^max_attempts=.*?^done$', LINUX, re.M | re.S)[0]
    loop = loop.replace('/dev/disk/by-id/', './')
    script = f'''
disk=vm-1; STATUS_FILE=status; clock=0
log() {{ echo "$1"; }}
sleep() {{
    clock=$((clock + $1))
    [ $clock -lt {appears_after} ] || : > google-vm-1
}}
{loop}
echo "found after $clock"
'''
    (tmp_path / 'loop.sh').write_bytes(script.encode())
    return subprocess.run([shutil.which('bash'), 'loop.sh'], cwd=tmp_path,
                          capture_output=True, text=True, timeout=60)


needs_bash = pytest.mark.skipif(
    shutil.which('bash') is None, reason='runs the wait loop in bash')


@needs_bash
def test_disk_attached_after_a_slow_snapshot_is_found(tmp_path):
    proc = _run_wait_loop(tmp_path, appears_after=600)
    assert proc.returncode == 0
    assert proc.stdout.splitlines()[-1] == 'found after 600'


@needs_bash
def test_missing_disk_is_reported_as_final(tmp_path):
    """The stated time is right, and the verification stops at the line."""
    proc = _run_wait_loop(tmp_path, appears_after=10 ** 6)
    assert proc.returncode == 1
    assert proc.stdout.count('waiting 5 seconds') == 40 * 60 / 5
    line = proc.stdout.splitlines()[-1]
    assert line == 'ERROR: Disk not found after 40 minutes! Giving up.'

    compute = Mock()
    compute.instances().getSerialPortOutput().execute.return_value = {
        'contents': line}
    result = VerifyStartupOperation(compute, 'p', 'z', Mock()).execute(
        vm_name='vm', timeout=10)
    assert not result.success
    assert 'Disk not found' in result.message
