"""Full runs of the commands against a simulated VM (see simulated_gce.py).

Every test asks what the user is left with: does the VM boot from its own
disk, is everything back as it was, and if not, can the next run still fix it.

Cases that are known to fail carry the reason and are strict: when a fix makes
one pass, the suite fails until its entry is removed here.
"""

import copy
import json
import re
import threading
import time
from unittest import mock

import pytest

from gce_rescue_v2.orchestration.checkpoint import CheckpointManager

from . import simulated_gce
from .simulated_gce import (
    BIOS_IMAGE, BOOT_DISK, PROJECT, ZONE, ApiError, SimulatedGCE,
)

METADATA = {'startup-script': 'echo mine', 'owner': 'me'}

# The requests that change something, in order. An interruption is tested
# after each of them: at that moment the request was accepted, and saving the
# progress has not started.
RESCUE_CALLS = [
    'setMetadata', 'stop',                     # save progress, step 1
    'setMetadata', 'detach boot-disk',         # step 2
    'setMetadata', 'snapshot boot-disk',       # step 3
    'setMetadata', 'insert rescue-disk',       # step 4
    'setMetadata', 'attach rescue-disk',       # step 5
    'setMetadata', 'setMetadata',              # step 6, saves progress too
    'start',                                   # step 7
    'setMetadata', 'attach boot-disk',         # step 8
    'setMetadata', 'setMetadata', 'setMetadata',  # step 9, progress removed
]
RESTORE_CALLS = [
    'setMetadata', 'stop',                     # save progress, step 1
    'setMetadata', 'detach rescue-disk',       # step 2
    'setMetadata', 'detach boot-disk',         # step 3
    'setMetadata', 'attach boot-disk',         # step 4
    'setMetadata', 'setMetadata',              # step 5, saves progress too
    'start',                                   # step 6
    'setMetadata', 'delete rescue-disk',       # step 7
    'setMetadata', 'setMetadata',              # progress removed
]

FSTAB_TIMEOUT = (
    '[ TIME ] Timed out waiting for device /dev/sdc.\n'
    '[DEPEND] Dependency failed for /data.\n'
    'You are in emergency mode.\n')
OUT_OF_MEMORY = (
    'java invoked oom-killer: gfp_mask=0x140cca\n'
    'oom-kill:constraint=CONSTRAINT_NONE,global_oom,task=java,pid=812\n'
    'Out of memory: Killed process 812 (java) total-vm:4096000kB\n')

BOOT = '[    0.000000] Linux version 6.1.0-18-cloud-amd64 (x)\n'
BOOTED = '[    9.000000] systemd[1]: Startup finished in 9.0s.\n'
PANIC = ('[    1.500000] Kernel panic - not syncing: VFS: Unable to mount '
         'root fs on unknown-block(0,0)\n')

MACHINE_TYPE_CALLS = ['setMetadata', 'stop', 'setMachineType', 'start',
                      'setMetadata']


def known_failure(reason):
    # Only a failed assertion counts, so a crash is never hidden.
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason)


def cases(calls, known_failures=None, only=None):
    """One case per request, numbered from 1.

    Args:
        calls: RESCUE_CALLS or RESTORE_CALLS.
        known_failures: Reason by position.
        only: Positions to use (default: all).
    """
    known_failures = known_failures or {}
    return [
        pytest.param(
            position, id=f"{position:02d}-{call.replace(' ', '-')}",
            marks=[known_failure(known_failures[position])]
            if position in known_failures else [])
        for position, call in enumerate(calls, 1)
        if only is None or position in only
    ]


@pytest.fixture
def gce():
    simulated = SimulatedGCE(metadata=METADATA)
    with simulated.active():
        yield simulated


@pytest.fixture
def gce_with_data_disk():
    simulated = SimulatedGCE(metadata=METADATA, data_disk='data-disk')
    with simulated.active():
        yield simulated


@pytest.fixture
def rescued(gce):
    """A VM in rescue mode; `gce.original` is its state before the rescue."""
    gce.original = gce.vm_state()
    assert gce.run('rescue', '--quiet') == 0
    return gce


def assert_restored(gce, before, earlier_output=''):
    """The VM and its disks are exactly as before the rescue.

    A resumed run may leave two things to the user, but only if it says so:
    auto-delete that is not turned on again, and a rescue disk that is kept.
    Both happen when it cannot prove what the disk is. `earlier_output` is
    what runs before the last one said.
    """
    output = earlier_output + gce.output
    expected, actual = copy.deepcopy(before), gce.vm_state()
    if '--auto-delete' in output:
        for disk in expected['disks']:
            if disk['boot']:
                disk['autoDelete'] = False
    for name in gce.rescue_disks():
        if (f'Kept disk [{name}]' in output
                or f'Disk [{name}] named in the checkpoint was not deleted' in output):
            actual['existing disks'].remove(name)
    assert actual == expected


def plain(calls):
    return [re.sub(r'(rescue-disk)-\d+', r'\1', call) for call in calls]


# --- complete runs ----------------------------------------------------------

def test_rescue_and_restore(gce):
    before = gce.vm_state()

    assert gce.run('rescue', '--quiet') == 0
    assert gce.in_rescue_mode()
    assert plain(gce.calls) == RESCUE_CALLS
    assert len(gce.snapshots) == 1

    assert gce.run('restore', '--quiet') == 0
    assert plain(gce.calls) == RESTORE_CALLS
    assert_restored(gce, before)
    assert gce.vm_state() == before


def test_rescue_and_restore_with_data_disk(gce_with_data_disk):
    gce = gce_with_data_disk
    before = gce.vm_state()
    assert gce.run('rescue', '--quiet') == 0
    assert gce.in_rescue_mode()
    assert gce.run('restore', '--quiet') == 0
    assert gce.vm_state() == before


def test_repair_fstab(gce):
    before = gce.vm_state()
    gce.console_fault = FSTAB_TIMEOUT
    gce.reboot()

    assert gce.run('repair', '--quiet') == 0
    assert gce.console_fault == ''
    assert gce.vm_state() == before


GRUB_RESCUE = ("error: no such device: 1234-5678.\n"
               "Entering rescue mode...\ngrub rescue> \n")


@pytest.mark.parametrize('late, last, code, message', [
    (8, 'FAILED:grub-install failed', 1, 'grub-install failed'),
    (8, 'SUCCESS:1', 0, '2 issues fixed'),
    (900, 'FAILED:grub-install failed', 1, 'no result for 1 of the 2 repairs'),
])
def test_result_of_the_second_fix_is_late(gce, late, last, code, message):
    """The completion signal arrives before the last result does."""
    gce.console_fault = FSTAB_TIMEOUT + GRUB_RESCUE
    gce.reboot()

    def completed(name, query, payload):
        if not gce.in_rescue_mode():
            raise ApiError(404, 'not found')
        if gce.console_fault:
            gce.console_fault = ''
            gce.serial += ('GCE-REPAIR-LINE:[FIXED] fstab: entry\n'
                           'GCE-REPAIR-RESULT:SUCCESS:1\n')
            gce.print_later(late, f'GCE-REPAIR-RESULT:{last}\n')
        token = re.search('COMPLETE-[0-9a-f]{12}',
                          gce.metadata()['startup-script'])
        return {'variableValue': token.group()}

    gce.startup_output = ''
    gce._instances_getGuestAttributes = completed
    assert gce.run('repair', '--quiet') == code
    assert message in gce.output
    assert ('Repair complete' in gce.output) == (code == 0)
    assert gce.attached() == [(BOOT_DISK, True)]


def test_repair_fstab_without_target_does_not_stop_the_vm(gce):
    gce.console_fault = 'systemd[1]: Failed to mount Data Disk.\n'
    gce.reboot()

    assert gce.run('repair', '--quiet') == 1
    assert gce.calls == []
    assert 'could not identify specific fstab entries' in gce.output


def test_repair_out_of_memory(gce):
    expected = dict(gce.vm_state(), machineType='e2-medium')
    gce.console_fault = OUT_OF_MEMORY
    gce.reboot()
    # The machine type changed but the model still reports the fault.
    assert gce.run('repair', '--quiet', '--machine-type=e2-medium') == 1
    assert gce.calls == MACHINE_TYPE_CALLS
    assert gce.vm_state() == expected


def test_quiet_repair_in_rescue_mode(rescued):
    assert rescued.run('repair', '--quiet') == 1
    assert rescued.questions == []
    assert rescued.calls == []
    assert 'gce-rescue repair vm-1 --zone=us-central1-a --project=test-project' in rescued.output
    assert 'gce-rescue restore vm-1 --zone=us-central1-a --project=test-project' in rescued.output


# --- metadata of the user (#324) ---------------------------------------------

def add_ssh_key(gce):
    """The user adds an SSH key to the VM's metadata."""
    gce.vm['metadata']['items'].append(
        {'key': 'ssh-keys', 'value': 'me:ssh-ed25519 AAAA'})
    gce.vm['metadata']['fingerprint'] += '-ssh'


def with_ssh_key(before):
    return dict(before, metadata=dict(
        before['metadata'], **{'ssh-keys': 'me:ssh-ed25519 AAAA'}))


def test_restore_keeps_the_script_of_the_other_os():
    gce = SimulatedGCE(metadata=dict(
        METADATA, **{'windows-startup-script-ps1': 'Write-Host mine'}))
    with gce.active():
        before = gce.vm_state()
        assert gce.run('rescue', '--quiet') == 0
        assert gce.run('restore', '--quiet') == 0
        assert gce.vm_state() == before


# From the request that sets the rescue metadata on.
@pytest.mark.parametrize('position', cases(
    RESCUE_CALLS, only=range(12, 17)))
def test_rescue_roll_back_keeps_a_key_added_since(gce, position):
    before = gce.vm_state()
    gce.interrupt(position)
    gce.run('rescue', '--quiet')
    add_ssh_key(gce)

    assert gce.run('rescue', choice='2') == 0
    assert_restored(gce, with_ssh_key(before))


def test_failed_rescue_rolls_back_the_metadata_of_an_earlier_attempt():
    """Too much metadata to save the progress in the same request."""
    gce = SimulatedGCE(metadata=dict(METADATA, large='x' * 200_000,
                                     larger='y' * 200_000))
    with gce.active():
        before = gce.vm_state()
        gce.interrupt(12)  # the rescue metadata is set, but not saved
        assert gce.run('rescue', '--quiet') == 130
        assert 'rescue-mode' in gce.metadata()

        gce.fail('start')
        assert gce.run('rescue', choice='1') == 1
        assert_restored(gce, before)


@pytest.mark.parametrize('position', cases(
    RESTORE_CALLS, only=range(10, 13)))
def test_restore_roll_back_keeps_a_key_added_since(rescued, position):
    rescued.interrupt(position)
    rescued.run('restore', '--quiet')
    add_ssh_key(rescued)

    rescued.run('restore', choice='2')
    if rescued.in_rescue_mode():
        assert 'ssh-keys' in rescued.metadata()
        assert rescued.run('restore', '--quiet') == 0
    assert_restored(rescued, with_ssh_key(rescued.original))


# --- interrupted rescue -----------------------------------------------------

@pytest.mark.parametrize('position', cases(RESCUE_CALLS))
def test_interrupted_rescue_continue(gce, position):
    before = gce.vm_state()
    gce.interrupt(position)
    assert gce.run('rescue', '--quiet') == 130

    code = gce.run('rescue', choice='1')
    # The last two requests come after the rescue is complete.
    assert code == 0 or (position >= 17 and not gce.questions)
    assert gce.in_rescue_mode()

    assert gce.run('restore', '--quiet') == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('position', cases(RESCUE_CALLS))
def test_interrupted_rescue_roll_back(gce, position):
    before = gce.vm_state()
    gce.interrupt(position)
    assert gce.run('rescue', '--quiet') == 130

    code = gce.run('rescue', choice='2')
    if position >= 17 and not gce.questions:
        # Complete, so there is nothing to roll back; restore undoes it.
        assert gce.in_rescue_mode()
        code = gce.run('restore', '--quiet')
    assert code == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('position', cases(RESCUE_CALLS))
def test_interrupted_rescue_then_restore(gce, position):
    """Restore either works, or refuses and leaves the rescue to continue."""
    before = gce.vm_state()
    gce.interrupt(position)
    gce.run('rescue', '--quiet')

    if gce.run('restore', '--quiet') != 0:
        assert gce.run('rescue', choice='1') == 0
        assert gce.run('restore', '--quiet') == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('position', cases(RESCUE_CALLS))
def test_interrupted_rescue_then_restore_with_data_disk(
        gce_with_data_disk, position):
    """The data disk must not be taken for the original boot disk."""
    gce = gce_with_data_disk
    before = gce.vm_state()
    gce.interrupt(position)
    gce.run('rescue', '--quiet')

    if gce.run('restore', '--quiet') != 0:
        assert 'gce-rescue rescue' in gce.output
        assert gce.calls == []
        assert gce.run('rescue', choice='1') == 0
        assert gce.run('restore', '--quiet') == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('position', cases(RESCUE_CALLS, only=range(3, 16)))
def test_interrupted_rescue_then_repair(gce_with_data_disk, position):
    """Repair keeps the saved progress and offers to roll it back."""
    gce = gce_with_data_disk
    before = gce.vm_state()
    gce.interrupt(position)
    gce.run('rescue', '--quiet')
    assert gce.run('repair', '--quiet') == 1
    assert gce.calls == []

    # '1' is Rollback here.
    assert gce.run('repair', choice='1') == 0
    assert_restored(gce, before)


# --- interrupted restore ----------------------------------------------------

# The steps are complete at the 14th request, so nothing is left to finish.
@pytest.mark.parametrize('flags', [(), ('--quiet',)], ids=['ask', 'quiet'])
@pytest.mark.parametrize('position', cases(RESTORE_CALLS, only=range(1, 14)))
def test_interrupted_restore_phase_then_repair(gce, position, flags):
    """Repair changes nothing and names the command that gets the VM back."""
    before = gce.vm_state()
    gce.console_fault = FSTAB_TIMEOUT
    gce.reboot()
    gce.interrupt(len(RESCUE_CALLS) + position)
    assert gce.run('repair', '--quiet') == 130
    interrupted = gce.vm_state()

    assert gce.run('repair', *flags) == 1
    assert gce.calls == []
    assert gce.questions == []
    assert gce.vm_state() == interrupted
    [command] = re.findall(r'\$ gce-rescue (.*)', gce.output)
    assert command == f'restore vm-1 --zone={ZONE} --project={PROJECT}'

    assert gce.run('restore', choice='1') == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('position', cases(RESTORE_CALLS))
def test_interrupted_restore_continue(rescued, position):
    rescued.interrupt(position)
    assert rescued.run('restore', '--quiet') == 130

    code = rescued.run('restore', choice='1')
    # The last two requests come after the restore is complete.
    assert code == 0 or (position >= 14 and not rescued.questions)
    assert_restored(rescued, rescued.original)


@pytest.mark.parametrize('position', cases(RESTORE_CALLS))
def test_interrupted_restore_roll_back(rescued, position):
    """The VM is back in rescue mode, and a new restore still works.

    Once it was started on its own disk, staying there is fine too.
    """
    rescued.interrupt(position)
    assert rescued.run('restore', '--quiet') == 130

    rescued.run('restore', choice='2')
    assert rescued.in_rescue_mode() or position >= 11
    if rescued.in_rescue_mode():
        assert rescued.run('restore', '--quiet') == 0
    assert_restored(rescued, rescued.original)


# --- failures ---------------------------------------------------------------

@pytest.mark.parametrize('call', [
    'stop', 'detach', 'insert', 'attach rescue-disk', 'start',
    'attach boot-disk',
])
def test_failed_rescue_rolls_back(gce, call):
    before = gce.vm_state()
    gce.fail(call)
    assert gce.run('rescue', '--quiet') == 1
    assert_restored(gce, before)


@pytest.mark.parametrize('call', [
    'stop', 'detach rescue-disk', 'detach boot-disk', 'attach boot-disk',
    'start',
])
def test_failed_restore_can_be_repeated(rescued, call):
    rescued.fail(call)
    assert rescued.run('restore', '--quiet') == 1
    assert rescued.in_rescue_mode()
    assert rescued.run('restore', '--quiet') == 0
    assert_restored(rescued, rescued.original)


@pytest.mark.parametrize('position', cases(
    RESCUE_CALLS, only=range(1, 13)))
def test_resumed_rescue_fails(gce, position):
    """The boot disk is back, or another run can put it back."""
    before = gce.vm_state()
    gce.interrupt(position)
    gce.run('rescue', '--quiet')
    gce.fail('start')
    assert gce.run('rescue', choice='1') == 1
    output = gce.output

    assert gce.run('rescue', choice='1') == 0
    assert gce.run('restore', '--quiet') == 0
    assert_restored(gce, before, output)


@pytest.mark.parametrize('position', cases(
    RESTORE_CALLS, only=range(1, 8)))
def test_resumed_restore_fails(rescued, position):
    rescued.interrupt(position)
    rescued.run('restore', '--quiet')
    rescued.fail('attach boot-disk')
    assert rescued.run('restore', choice='1') == 1

    assert rescued.run('restore', choice='1') == 0
    assert_restored(rescued, rescued.original)


# What a rollback does after the last disk was attached.
RESCUE_ROLLBACK_CALLS = [
    'detach boot-disk', 'stop', 'setMetadata', 'detach rescue-disk',
    'delete rescue-disk', 'attach boot-disk', 'start', 'setMetadata',
]
RESTORE_ROLLBACK_CALLS = [
    'setMetadata', 'detach boot-disk', 'attach boot-disk',
    'attach rescue-disk', 'start', 'setMetadata',
]


@pytest.mark.parametrize('fault', ['fail', 'interrupt'])
@pytest.mark.parametrize('position', cases(RESCUE_ROLLBACK_CALLS))
def test_rescue_rollback_can_be_repeated(gce, position, fault):
    before = gce.vm_state()
    gce.interrupt('attach boot-disk')
    gce.run('rescue', '--quiet')

    # The first metadata write records rollback intent before any undo.
    getattr(gce, fault)(position + 1)
    gce.run('rescue', choice='2')
    assert gce.calls[0] == 'setMetadata'
    assert plain(gce.calls)[1:position + 1] == RESCUE_ROLLBACK_CALLS[:position]
    if (fault, position) == ('fail', 1):
        # The original disk could not be detached: stay on the rescue disk.
        assert gce.in_rescue_mode()
    output = gce.output
    if 'gce-rescue-checkpoint' in gce.metadata():
        assert gce.run('rescue', choice='2') == 0
        output += gce.output
    assert_restored(gce, before, output)


@pytest.mark.parametrize('fault', ['fail', 'interrupt'])
@pytest.mark.parametrize('position', cases(RESTORE_ROLLBACK_CALLS))
def test_restore_rollback_can_be_repeated(rescued, position, fault):
    rescued.interrupt(10)  # the metadata was put back
    rescued.run('restore', '--quiet')

    getattr(rescued, fault)(position + 1)
    rescued.run('restore', choice='2')
    assert rescued.calls[0] == 'setMetadata'
    assert (plain(rescued.calls)[1:position + 1]
            == RESTORE_ROLLBACK_CALLS[:position])
    output = rescued.output
    if 'gce-rescue-checkpoint' in rescued.metadata():
        assert rescued.run('restore', choice='2') == 0
        output += rescued.output
    assert rescued.in_rescue_mode()
    assert rescued.run('restore', '--quiet') == 0
    assert_restored(rescued, rescued.original, output)


@pytest.mark.parametrize('position', range(1, 15))
def test_stopped_vm_is_stopped_again_after_rollback(gce, position):
    gce.vm['status'] = 'TERMINATED'
    before = gce.vm_state()
    gce.interrupt(position)
    assert gce.run('rescue', '--quiet') == 130
    assert gce.run('rescue', choice='2') == 0
    assert_restored(gce, before)


def test_prompt_names_the_next_restore_step(rescued):
    rescued.interrupt('detach rescue-disk', sent=False)
    rescued.run('restore', '--quiet')
    rescued.run('restore', choice='3')
    assert 'Resume from "Detach Rescue Disk"' in rescued.output


def test_failed_rollback_of_a_first_run_can_be_repeated(gce):
    before = gce.vm_state()
    gce.fail('insert')
    gce.fail('attach boot-disk')
    assert gce.run('rescue', '--quiet') == 1
    assert gce.vm['status'] == 'TERMINATED'

    assert gce.run('rescue', choice='2') == 0
    assert_restored(gce, before)


def test_failed_rescue_rollback_cannot_continue(gce):
    before = gce.vm_state()
    gce.fail('start', times=2)  # rescue start and the rollback start
    assert gce.run('rescue', '--quiet') == 1
    assert 'gce-rescue-checkpoint' in gce.metadata()
    assert gce.run('rescue', choice='3') == 0
    assert 'Rollback was started' in gce.output
    assert '[1] Continue' not in gce.output
    assert gce.run('rescue', choice='2') == 0
    assert_restored(gce, before)


def test_failed_restore_rollback_cannot_continue(rescued):
    rescued.fail('start', times=2)  # original start and the rollback start
    assert rescued.run('restore', '--quiet') == 1
    assert 'gce-rescue-checkpoint' in rescued.metadata()
    assert rescued.run('restore', choice='3') == 0
    assert 'Rollback was started' in rescued.output
    assert '[1] Continue' not in rescued.output
    assert rescued.run('restore', choice='2') == 0
    assert rescued.in_rescue_mode()
    assert rescued.run('restore', '--quiet') == 0
    assert_restored(rescued, rescued.original)


# --- the VM has changed since the run was interrupted ------------------------

def test_rescue_with_local_ssd_rolls_back(gce):
    """The rollback can stop the VM that runs from the rescue disk."""
    gce.add_local_ssd()
    before = gce.vm_state()
    gce.fail('attach boot-disk')
    assert gce.run('rescue', '--quiet', '--force') == 1
    assert 'ROLLBACK FAILED' not in gce.output
    assert_restored(gce, before)


@pytest.mark.parametrize('choice', ['1', '2'])
@pytest.mark.parametrize('position', cases(
    RESCUE_CALLS, only=range(1, len(RESCUE_CALLS))))
def test_interrupted_rescue_with_local_ssd(gce, position, choice):
    gce.add_local_ssd()
    before = gce.vm_state()
    gce.interrupt(position, sent=False)
    assert gce.run('rescue', '--quiet', '--force') == 130
    assert gce.run('rescue', choice=choice) == 0
    if gce.in_rescue_mode():
        assert gce.run('restore', '--quiet', '--force') == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('position', [11, 12])  # started, step 6 saved
def test_declined_restore_rollback_keeps_the_vm_running(rescued, position):
    """Enter at the disk question does not stop a restored VM."""
    rescued.interrupt(position)
    assert rescued.run('restore', '--quiet') == 130
    state = rescued.vm_state()
    rescued.decline_disks = True
    assert rescued.run('restore', choice='2') == 1
    rescued.decline_disks = False
    assert rescued.calls == []
    assert rescued.vm_state() == state
    assert 'Nothing was rolled back' in rescued.output
    assert rescued.run('restore', choice='1') == 0
    assert_restored(rescued, rescued.original)


def test_rollback_keeps_what_changed_after_the_user_started_the_vm(gce):
    gce.fail('start', times=2)  # the rescue, and the rollback
    assert gce.run('rescue', '--quiet') == 1
    gce.vm['status'] = 'RUNNING'
    for item in gce.vm['metadata']['items']:
        if item['key'] == 'startup-script':
            item['value'] = 'echo new'
    assert gce.run('rescue', choice='2') == 0
    assert 'stop' not in gce.calls and 'start' not in gce.calls
    assert gce.metadata()['startup-script'] == 'echo new'
    assert 'gce-rescue-checkpoint' not in gce.metadata()
    assert gce.attached() == [(BOOT_DISK, True)]


def forget_rollback(gce):
    """Versions up to 2.8.0 did not save that a rollback had started."""
    gce.clear_faults()  # the rollback can end before the interruption
    for item in gce.vm['metadata']['items']:
        if item['key'] == 'gce-rescue-checkpoint':
            checkpoint = json.loads(item['value'])
            checkpoint['context'].pop('rollback_started', None)
            item['value'] = json.dumps(checkpoint)


@pytest.mark.parametrize('undone', range(2, 9))
@pytest.mark.parametrize('position', cases(
    RESCUE_CALLS, only=range(2, len(RESCUE_CALLS) + 1)))
def test_rescue_after_an_interrupted_rollback_of_an_old_version(
        gce, position, undone):
    """Continue either finishes the rescue or is not offered."""
    before = gce.vm_state()
    gce.interrupt(position)
    gce.run('rescue', '--quiet')
    gce.interrupt(undone)
    gce.run('rescue', choice='2')
    forget_rollback(gce)
    if 'gce-rescue-checkpoint' in gce.metadata():
        code = gce.run('rescue', choice='3')
        if '[1] Continue' in gce.output:
            code = gce.run('rescue', choice='1')
            assert gce.in_rescue_mode() == (code == 0)
        else:
            assert gce.run('rescue', choice='2') == 0
    if gce.in_rescue_mode():
        assert gce.run('restore', '--quiet') == 0
    assert gce.vm['status'] == 'RUNNING'
    assert gce.attached() == [(BOOT_DISK, True)]
    assert 'rescue-mode' not in gce.metadata()


@pytest.mark.parametrize('undone', range(2, 8))
@pytest.mark.parametrize('position', cases(
    RESTORE_CALLS, only=range(2, len(RESTORE_CALLS) + 1)))
def test_restore_after_an_interrupted_rollback_of_an_old_version(
        rescued, position, undone):
    rescued.interrupt(position)
    rescued.run('restore', '--quiet')
    rescued.interrupt(undone)
    rescued.run('restore', choice='2')
    forget_rollback(rescued)
    if 'gce-rescue-checkpoint' in rescued.metadata():
        rescued.run('restore', choice='3')
        if '[1] Continue' in rescued.output:
            assert rescued.run('restore', choice='1') == 0
            assert rescued.attached() == [(BOOT_DISK, True)]
        else:
            assert rescued.run('restore', choice='2') == 0
    if rescued.in_rescue_mode():
        assert rescued.run('restore', '--quiet') == 0
    assert rescued.vm['status'] == 'RUNNING'
    assert rescued.attached() == [(BOOT_DISK, True)]
    assert 'rescue-mode' not in rescued.metadata()


def test_rescue_is_not_continued_when_the_user_put_the_disk_back(gce):
    gce.interrupt('attach boot-disk', sent=False)
    gce.run('rescue', '--quiet')
    boot, = [d for d in gce.vm['disks']]
    gce.vm['disks'] = [dict(boot, source=boot['source'].replace(
        gce.rescue_disks()[0], BOOT_DISK), deviceName='persistent-disk-0')]
    assert gce.run('rescue', choice='3') == 0
    assert 'has changed since' in gce.output
    assert '[1] Continue' not in gce.output
    assert gce.run('rescue', choice='2') == 0
    assert 'stop' not in gce.calls
    assert gce.vm['status'] == 'RUNNING'
    assert gce.attached() == [(BOOT_DISK, True)]


@pytest.mark.parametrize('command, call', [
    ('rescue', 'attach rescue-disk'), ('restore', 'attach boot-disk')])
def test_step_is_saved_once_after_a_failed_save(gce, monkeypatch, command,
                                                call):
    if command == 'restore':
        assert gce.run('rescue', '--quiet') == 0
    before = gce.vm_state()
    save = CheckpointManager._set_vm_metadata
    failed = []

    def fail_once(manager, *args):
        if not failed and gce.calls and gce.calls[-1].startswith(call):
            failed.append(call)
            return False
        return save(manager, *args)

    monkeypatch.setattr(CheckpointManager, '_set_vm_metadata', fail_once)
    gce.interrupt('attach boot-disk' if command == 'rescue'
                  else 'delete rescue-disk', sent=False)
    assert gce.run(command, '--quiet') == 130
    assert failed
    checkpoint = json.loads(gce.metadata()['gce-rescue-checkpoint'])
    steps = [op['step'] for op in checkpoint['completed_operations']]
    assert steps == sorted(set(steps))

    assert gce.run(command, choice='2') == 0  # one rollback is enough
    if command == 'rescue':
        assert_restored(gce, before)
    else:
        assert gce.in_rescue_mode()


def test_rollback_does_not_start_if_intent_cannot_be_saved(gce):
    before = gce.vm_state()
    gce.interrupt('attach boot-disk')
    assert gce.run('rescue', '--quiet') == 130
    interrupted = gce.vm_state()
    gce.fail('setMetadata', times=3)
    assert gce.run('rescue', choice='2') == 1
    assert gce.vm_state() == interrupted
    assert gce.calls == ['setMetadata'] * 3
    assert gce.run('rescue', choice='2') == 0
    assert_restored(gce, before)


def test_failed_rescue_rolls_back_when_checkpoint_cannot_be_saved(gce):
    before = gce.vm_state()
    gce.fail('setMetadata', times=3)
    gce.fail('start', times=1)
    assert gce.run('rescue', '--quiet') == 1
    assert_restored(gce, before)


def test_failed_rollback_retries_saving_intent(gce, monkeypatch):
    from gce_rescue_v2.orchestration.checkpoint import CheckpointManager

    before = gce.vm_state()
    mark = CheckpointManager.mark_rollback_started
    calls = []

    def fail_once(manager, *args):
        calls.append(True)
        return False if len(calls) == 1 else mark(manager, *args)

    monkeypatch.setattr(CheckpointManager, 'mark_rollback_started', fail_once)
    gce.fail('start', times=2)
    assert gce.run('rescue', '--quiet') == 1
    assert len(calls) == 2
    assert gce.run('rescue', choice='3') == 0
    assert '[1] Continue' not in gce.output
    assert gce.run('rescue', choice='2') == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('position', range(1, 18))
@pytest.mark.parametrize('choice', ['1', '2'])
def test_interrupted_restore_with_large_metadata(position, choice):
    """Too large to save the progress together with the metadata step."""
    metadata = dict(METADATA, data='x' * 200_000)
    metadata['startup-script'] += '#' * 100_000
    gce = SimulatedGCE(metadata=metadata)
    with gce.active():
        before = gce.vm_state()
        assert gce.run('rescue', '--quiet') == 0
        gce.interrupt(position)
        gce.run('restore', '--quiet')
        output = gce.output
        gce.run('restore', choice=choice)
        if 'choose Continue' in gce.output:
            assert gce.run('restore', choice='1') == 0
        output += gce.output
        if gce.in_rescue_mode():
            assert gce.run('restore', '--quiet') == 0
        assert_restored(gce, before, output)


@pytest.mark.parametrize('reads', range(4))
def test_finished_restore_is_not_rolled_back(rescued, reads):
    """The VM cannot be read while the last step is saved."""
    rescued.outage(after='delete rescue-disk', reads=reads)
    assert rescued.run('restore', '--quiet') == 0
    assert rescued.vm['status'] == 'RUNNING'
    assert rescued.attached() == [(BOOT_DISK, True)]


def saves(calls):
    """Positions of the requests that only save progress."""
    return [n for n, call in enumerate(calls, 1) if call == 'setMetadata'
            and calls[n - 2:n - 1] != ['setMetadata']]


@pytest.mark.parametrize('position', cases(
    RESCUE_CALLS, only=saves(RESCUE_CALLS)))
def test_rescue_goes_on_when_progress_is_not_saved(gce, position):
    before = gce.vm_state()
    for attempt in range(3):
        gce.fail(position + attempt)
    assert gce.run('rescue', '--quiet') == 0
    assert 'Failed to save' in gce.output
    assert gce.in_rescue_mode()
    assert gce.run('restore', '--quiet') == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('position', cases(
    RESTORE_CALLS, only=saves(RESTORE_CALLS)))
def test_restore_goes_on_when_progress_is_not_saved(rescued, position):
    for attempt in range(3):
        rescued.fail(position + attempt)
    assert rescued.run('restore', '--quiet') == 0
    assert 'Failed to save' in rescued.output
    assert_restored(rescued, rescued.original)


@pytest.mark.parametrize('call', [
    'insert', 'attach rescue-disk', 'start', 'attach boot-disk'])
def test_unsaved_step_is_saved_with_the_next_one(gce, call):
    """Later steps fail, so the missing step is needed for the rollback."""
    before = gce.vm_state()
    for attempt in range(3):
        gce.fail(5 + attempt)  # saving "Detach Boot Disk"
    gce.interrupt(call)
    gce.run('rescue', '--quiet')
    assert gce.run('rescue', choice='2') == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('reads', range(4))
@pytest.mark.parametrize('call', [
    'stop', 'detach rescue-disk', 'detach boot-disk', 'attach boot-disk',
    'start'])
def test_restore_during_an_outage_can_be_finished(rescued, call, reads):
    rescued.outage(after=call, reads=reads)
    code = rescued.run('restore', '--quiet')
    output = rescued.output
    if code != 0 or 'choose Continue to remove it' in output:
        assert rescued.run('restore', choice='1') == 0
        output += rescued.output
    assert_restored(rescued, rescued.original, output)


OOM_REPAIR = ('repair', '--quiet', '--machine-type=e2-medium')


@pytest.fixture
def out_of_memory(gce):
    gce.console_fault = OUT_OF_MEMORY
    gce.reboot()
    return gce


@pytest.mark.parametrize('flags', [OOM_REPAIR, ('repair',)],
                         ids=['quiet', 'prompt'])
@pytest.mark.parametrize('sent', [True, False])
@pytest.mark.parametrize('position', cases(MACHINE_TYPE_CALLS))
def test_interrupted_machine_type_change(out_of_memory, position, sent, flags):
    """The next run finishes the change and starts the VM."""
    gce = out_of_memory
    expected = dict(gce.vm_state(), machineType='e2-medium')
    gce.interrupt(position, sent=sent)
    assert gce.run(*OOM_REPAIR) == 130
    assert 'Run the same repair command again' in gce.output
    stopped = gce.vm['status'] != 'RUNNING'

    gce.run(*(flags if stopped else OOM_REPAIR))
    assert gce.vm_state() == expected


def test_unfinished_machine_type_change_needs_the_type(out_of_memory):
    gce = out_of_memory
    gce.interrupt('stop')
    gce.run(*OOM_REPAIR)
    for flags in (('--quiet',), ('--quiet', '--machine-type=e2-standard-2')):
        assert gce.run('repair', *flags) == 1
        assert gce.calls == []
        assert '--quiet --machine-type=e2-medium' in gce.output


def test_unfinished_machine_type_change_can_be_declined(out_of_memory):
    gce = out_of_memory
    gce.interrupt('stop')
    gce.run(*OOM_REPAIR)
    assert gce.run('repair', finish='n') == 1
    assert gce.calls == []
    assert 'gcloud compute instances start vm-1' in gce.output


def test_unfinished_machine_type_change_without_capacity(out_of_memory):
    """The original type comes back although an earlier run changed it."""
    gce = out_of_memory
    before = gce.vm_state()
    gce.interrupt('setMachineType')
    gce.run(*OOM_REPAIR)
    gce.fail('start')
    assert gce.run(*OOM_REPAIR) == 1
    assert gce.vm_state() == before


CPU_QUOTA = "Quota 'CPUS' exceeded. Limit: 24.0 in region us-central1."
RUNNING_ORIGINAL = ('Instance [vm-1] is running with its original machine '
                    'type e2-small.')


def test_refused_machine_type_change(out_of_memory):
    gce = out_of_memory
    before = gce.vm_state()
    gce.fail('setMachineType', message=CPU_QUOTA)
    assert gce.run(*OOM_REPAIR) == 1
    assert CPU_QUOTA in gce.output
    assert RUNNING_ORIGINAL in gce.output
    assert gce.vm_state() == before


def test_refused_machine_type_change_and_no_restart(out_of_memory):
    """The message says that the VM is stopped, why, and how to start it."""
    gce = out_of_memory
    gce.fail('setMachineType', message=CPU_QUOTA)
    gce.fail('start', message='The zone has no capacity')
    assert gce.run(*OOM_REPAIR) == 1
    assert gce.vm['status'] == 'TERMINATED'
    assert CPU_QUOTA in gce.output
    assert ('could not be started again: Failed to start VM: The zone has no '
            'capacity') in gce.output
    assert ('Instance [vm-1] is stopped with its original machine type '
            'e2-small.') in gce.output
    assert 'gcloud compute instances start vm-1' in gce.output


def test_cpu_quota_error_at_start(out_of_memory):
    gce = out_of_memory
    before = gce.vm_state()
    gce.fail('start', message=CPU_QUOTA)
    assert gce.run(*OOM_REPAIR) == 1
    assert CPU_QUOTA in gce.output
    assert 'Failed to start VM: quota exceeded' in gce.output
    assert 'disk' not in gce.output
    assert RUNNING_ORIGINAL in gce.output
    assert gce.vm_state() == before


def test_change_that_finishes_at_the_time_limit(out_of_memory, monkeypatch):
    """The last poll is too early, but the VM already has the new type."""
    gce = out_of_memory
    expected = dict(gce.vm_state(), machineType='e2-medium')
    monkeypatch.setitem(simulated_gce._DURATION, 'setMachineType', 301)
    gce.run(*OOM_REPAIR)
    assert 'Machine type changed e2-small -> e2-medium' in gce.output
    assert gce.vm_state() == expected


def test_change_that_finishes_after_the_time_limit(out_of_memory, monkeypatch):
    """It finishes while the VM is started again with its old type."""
    gce = out_of_memory
    expected = dict(gce.vm_state(), machineType='e2-medium')
    monkeypatch.setitem(simulated_gce._DURATION, 'setMachineType', 305)
    assert gce.run(*OOM_REPAIR) == 1
    assert 'Timeout waiting for machine type change' in gce.output
    assert ('Instance [vm-1] is running with the new machine type '
            'e2-medium.') in gce.output
    assert gce.vm_state() == expected


def test_vm_still_stopping_after_a_failed_start(out_of_memory):
    """The original type is set back once the VM has stopped."""
    gce = out_of_memory
    before = gce.vm_state()
    gce.fail('start')
    gce.stopping_after_failed_start = 20
    assert gce.run(*OOM_REPAIR) == 1
    assert RUNNING_ORIGINAL in gce.output
    assert gce.vm_state() == before


def _custom_vm():
    gce = SimulatedGCE(machine_type='e2-custom-2-6144')
    gce.console_fault = OUT_OF_MEMORY
    gce.reboot()
    return gce


def test_change_to_a_custom_machine_type():
    gce = _custom_vm()
    expected = dict(gce.vm_state(), machineType='e2-custom-2-10240')
    with gce.active():
        gce.run('repair', '--quiet', '--machine-type=e2-custom-2-10240')
    assert 'has no more memory' not in gce.output
    assert gce.vm_state() == expected


def test_smaller_type_for_a_custom_vm_gets_a_warning():
    gce = _custom_vm()
    with gce.active():
        gce.run(*OOM_REPAIR)
    assert ('e2-medium (4 GB) has no more memory than e2-custom-2-6144 '
            '(6 GB)') in gce.output


def test_custom_vm_without_permission_to_look_up_its_type():
    gce = _custom_vm()
    gce.denied.add('compute.machineTypes.get')
    with gce.active():
        gce.run(*OOM_REPAIR)
    assert gce.vm['machineType'].endswith('e2-medium')


@pytest.mark.parametrize('name', ['e2-huge', 'E2_huge', 'e2/huge'])
def test_unknown_machine_type_changes_nothing(out_of_memory, name):
    assert out_of_memory.run('repair', '--quiet', f'--machine-type={name}') == 1
    assert f'Machine type {name} is not available' in out_of_memory.output
    assert out_of_memory.calls == []


def test_vm_started_by_hand_after_an_interrupted_change(out_of_memory):
    gce = out_of_memory
    before = gce.vm_state()
    gce.interrupt('stop')
    gce.run(*OOM_REPAIR)
    gce.finish_operations()
    gce.vm['status'] = 'RUNNING'
    gce.console_fault = ''
    gce.reboot()
    assert gce.run('repair', '--quiet') == 0
    assert gce.vm_state() == before


def test_repair_while_the_vm_still_starts(out_of_memory, monkeypatch):
    """The interrupted run sent the start; the next one waits for it."""
    gce = out_of_memory
    gce.interrupt('start')
    gce.run(*OOM_REPAIR)
    gce.console_fault = ''
    gce.reboot()
    gce.vm['status'] = 'STAGING'
    sleep = time.sleep

    def started(seconds):
        if seconds >= 5:  # not the spinner
            gce.vm['status'] = 'RUNNING'
        sleep(seconds)

    monkeypatch.setattr('time.sleep', started)
    assert gce.run(*OOM_REPAIR) == 0
    assert 'STAGING' not in gce.output
    assert gce.vm['machineType'].endswith('e2-medium')


def test_machine_type_change_without_saved_progress(out_of_memory):
    gce = out_of_memory
    expected = dict(gce.vm_state(), machineType='e2-medium')
    for position in range(1, 4):
        gce.fail(position)
    gce.run(*OOM_REPAIR)
    assert 'the progress could not be saved' in gce.output
    assert gce.vm_state() == expected


# --- disk operations that end after the limit (#323) -------------------------

# The commands wait 300 seconds for an operation.
RESCUE_DISK_CALLS = [
    'detach boot-disk', 'attach rescue-disk', 'attach boot-disk']
RESTORE_DISK_CALLS = [
    'detach rescue-disk', 'detach boot-disk', 'attach boot-disk']


@pytest.mark.parametrize('call', RESCUE_DISK_CALLS)
def test_rescue_goes_on_when_the_disks_have_changed(gce, call):
    gce.delay(call, 301)
    assert gce.run('rescue', '--quiet') == 0
    assert plain(gce.calls) == RESCUE_CALLS
    assert gce.in_rescue_mode()


@pytest.mark.parametrize('call', RESTORE_DISK_CALLS)
def test_restore_goes_on_when_the_disks_have_changed(rescued, call):
    rescued.delay(call, 301)
    assert rescued.run('restore', '--quiet') == 0
    assert plain(rescued.calls) == RESTORE_CALLS
    assert_restored(rescued, rescued.original)


@pytest.mark.parametrize('failing, call', [
    ('insert', 'attach boot-disk'), ('start', 'detach rescue-disk')])
def test_rollback_goes_on_when_the_disks_have_changed(gce, failing, call):
    before = gce.vm_state()
    gce.fail(failing)
    gce.delay(call, 301)
    assert gce.run('rescue', '--quiet') == 1
    assert_restored(gce, before)


@pytest.mark.parametrize('resumed', [False, True])
@pytest.mark.parametrize('call', RESCUE_DISK_CALLS)
def test_late_change_of_a_rescue_is_undone(gce, call, resumed):
    before = gce.vm_state()
    if resumed:
        gce.interrupt('stop')
        gce.run('rescue', '--quiet')
    gce.delay(call, 400)
    assert gce.run('rescue', choice='1') == 1
    assert_restored(gce, before)


@pytest.mark.parametrize('resumed', [False, True])
@pytest.mark.parametrize('call', RESTORE_DISK_CALLS)
def test_late_change_of_a_restore_is_undone(rescued, call, resumed):
    if resumed:
        rescued.interrupt('stop')
        rescued.run('restore', '--quiet')
    rescued.delay(call, 400)
    assert rescued.run('restore', choice='1') == 1
    assert rescued.in_rescue_mode()
    assert rescued.run('restore', '--quiet') == 0
    assert_restored(rescued, rescued.original)


@pytest.mark.parametrize('call', RESCUE_DISK_CALLS)
def test_late_operation_that_fails_is_not_undone(gce, call):
    before = gce.vm_state()
    gce.delay(call, 400, 'RESOURCE_NOT_READY')
    assert gce.run('rescue', '--quiet') == 1
    assert_restored(gce, before)
    assert 'ROLLBACK FAILED' not in gce.output


@pytest.mark.parametrize('choice', ['1', '2'])
@pytest.mark.parametrize('call', RESCUE_DISK_CALLS)
def test_rescue_undoes_nothing_while_a_disk_operation_runs(gce, call, choice):
    before = gce.vm_state()
    gce.delay(call, 1000)
    assert gce.run('rescue', '--quiet') == 1
    assert plain(gce.calls)[-1] == call
    assert 'gcloud compute operations describe operation-' in gce.output

    assert gce.run('rescue', choice=choice) == 0
    if choice == '1':
        assert gce.in_rescue_mode()
        assert gce.run('restore', '--quiet') == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('choice', ['1', '2'])
@pytest.mark.parametrize('call', RESTORE_DISK_CALLS)
def test_restore_undoes_nothing_while_a_disk_operation_runs(
        rescued, call, choice):
    rescued.delay(call, 1000)
    assert rescued.run('restore', '--quiet') == 1
    assert plain(rescued.calls)[-1] == call

    assert rescued.run('restore', choice=choice) == 0
    if choice == '2':
        assert rescued.in_rescue_mode()
        assert rescued.run('restore', '--quiet') == 0
    assert_restored(rescued, rescued.original)


# --- VMs that are not supported (#323) ---------------------------------------

def regional_boot_disk(gce):
    disk = gce.vm['disks'][0]
    disk['source'] = disk['source'].replace(
        f'zones/{ZONE}', 'regions/us-central1')


def customer_key_on_boot_disk(gce):
    gce.vm['disks'][0]['diskEncryptionKey'] = {'sha256': 'aGFzaA=='}


def customer_key_on_data_disk(gce):
    gce.vm['disks'][1]['diskEncryptionKey'] = {'sha256': 'aGFzaA=='}


def created_by_group(gce, scope=f'zones/{ZONE}'):
    gce.vm['metadata']['items'].append({
        'key': 'created-by',
        'value': f'projects/123/{scope}/instanceGroupManagers/web'})


def in_zonal_group(gce):
    created_by_group(gce)
    gce.groups = [f'zones/{ZONE}/unmanaged', f'zones/{ZONE}/web']


def in_regional_group(gce):
    created_by_group(gce, 'regions/us-central1')
    gce.groups = ['regions/us-central1/web']


def in_unknown_group(gce):
    in_zonal_group(gce)
    gce.denied.add('compute.instances.listReferrers')


@pytest.mark.parametrize('command', ['rescue', 'repair'])
@pytest.mark.parametrize('kind, messages', [
    (regional_boot_disk, [
        'Regional boot disk [boot-disk] is not supported',
        'can only detach and re-attach a zonal boot disk',
        '--disk=boot-disk --disk-scope=regional']),
    (customer_key_on_boot_disk, [
        'Disk [boot-disk] has a customer-supplied encryption key',
        'needs the key to start the VM again',
        'start vm-1 --csek-key-file=KEY_FILE --zone=us-central1-a']),
    (customer_key_on_data_disk, [
        'Disk [data-disk] has a customer-supplied encryption key']),
    (in_zonal_group, [
        'VM belongs to managed instance group [web]',
        'can recreate a stopped VM from its instance template',
        'abandon-instances web --instances=vm-1 --zone=us-central1-a'
        ' --project=test-project']),
    (in_regional_group, [
        'VM belongs to managed instance group [web]',
        'abandon-instances web --instances=vm-1 --region=us-central1'
        ' --project=test-project']),
    (in_unknown_group, [
        "Required 'compute.instances.listReferrers' permission",
        'gcloud compute instances remove-metadata vm-1 --keys=created-by'
        ' --zone=us-central1-a --project=test-project']),
])
def test_unsupported_vm_is_not_changed(gce_with_data_disk, command, kind,
                                       messages):
    gce = gce_with_data_disk
    kind(gce)
    gce.console_fault = FSTAB_TIMEOUT
    gce.reboot()
    before = gce.vm_state()

    assert gce.run(command, '--quiet') == 1
    assert gce.calls == []
    assert gce.vm_state() == before
    for message in messages:
        assert message in gce.output


@pytest.mark.parametrize('groups', [[], [f'zones/{ZONE}/unmanaged']])
def test_vm_that_its_group_has_abandoned(gce, groups):
    """The created-by key stays on it."""
    created_by_group(gce)
    gce.groups = groups
    before = gce.vm_state()
    assert gce.run('rescue', '--quiet') == 0
    assert gce.run('restore', '--quiet') == 0
    assert gce.vm_state() == before


def test_machine_type_of_a_vm_that_its_group_has_abandoned(out_of_memory):
    created_by_group(out_of_memory)
    out_of_memory.run(*OOM_REPAIR)
    assert out_of_memory.calls == MACHINE_TYPE_CALLS


def test_disk_with_a_cloud_kms_key(gce):
    gce.vm['disks'][0]['diskEncryptionKey'] = {
        'kmsKeyName': 'projects/p/locations/l/keyRings/r/cryptoKeys/k'}
    assert gce.run('rescue', '--quiet') == 0


@pytest.mark.parametrize('kind', [customer_key_on_boot_disk, in_zonal_group])
def test_unsupported_vm_in_rescue_mode_is_restored(rescued, kind):
    kind(rescued)
    assert rescued.run('restore', '--quiet') == 0


# --- safety snapshot --------------------------------------------------------

def test_disk_with_the_longest_name():
    gce = SimulatedGCE(boot_disk='d' * 63)
    before = gce.vm_state()
    with gce.active():
        assert gce.run('rescue', '--quiet') == 0
        [snapshot] = gce.snapshots
        assert f'Backup snapshot: {snapshot}' in gce.output

        assert gce.run('restore', '--quiet') == 0
        assert f'Safety snapshot still exists: {snapshot}' in gce.output
        assert 'No safety snapshot found' not in gce.output
    assert gce.vm_state() == before


def test_restore_ignores_the_snapshot_of_another_disk():
    """`pre-rescue-web-*` also matches the snapshots of `web-data`."""
    gce = SimulatedGCE(boot_disk='web')
    gce.snapshots['pre-rescue-web-data-1700000000'] = {
        'name': 'pre-rescue-web-data-1700000000', 'status': 'READY',
        'sourceDisk': f'projects/{PROJECT}/zones/{ZONE}/disks/web-data'}
    with gce.active():
        assert gce.run('rescue', '--quiet', '--no-snapshot') == 0
        assert gce.run('restore', '--quiet') == 0
    assert 'No safety snapshot found' in gce.output
    assert 'web-data' not in gce.output


def break_snapshot(gce, fault):
    """Make the next snapshot unusable; returns the reason the user reads."""
    if fault == 'refused':
        gce.denied.add('compute.snapshots.create')
        return "Required 'compute.snapshots.create' permission"
    if fault == 'error':  # the request is accepted, the operation fails
        gce.fail('snapshot', message="Quota 'SNAPSHOTS' exceeded")
        return "Quota 'SNAPSHOTS' exceeded"
    gce.snapshot_status = fault
    return f'status {fault}'


NO_BACKUP = pytest.mark.parametrize(
    'fault', ['refused', 'error', 'FAILED', 'CREATING'])


@NO_BACKUP
def test_rescue_without_backup_says_so(gce, fault):
    reason = break_snapshot(gce, fault)
    started = gce.now
    assert gce.run('rescue', '--quiet') == 0
    assert gce.in_rescue_mode()

    assert 'Backup snapshot:' not in gce.output
    [warning] = [line for line in gce.output.splitlines()
                 if line.startswith('WARNING: ')]
    assert reason in warning
    if fault == 'CREATING':  # it may still become a backup
        [snapshot] = gce.snapshots
        assert f'Could not confirm backup snapshot {snapshot}' in warning
        assert f'gcloud compute snapshots describe {snapshot} ' in gce.output
    else:
        assert 'No usable backup snapshot' in warning
        assert ('gcloud compute snapshots create pre-rescue-boot-disk-'
                in gce.output)
        # Nothing to wait for, so the time limit is not used up.
        assert gce.now - started < 300


@NO_BACKUP
def test_repair_without_backup_says_so(gce, fault):
    gce.console_fault = FSTAB_TIMEOUT
    gce.reboot()
    reason = break_snapshot(gce, fault)
    assert gce.run('repair', '--quiet') == 0
    assert gce.console_fault == ''

    assert 'Backup snapshot:' not in gce.output
    [warning] = [line for line in gce.output.splitlines()
                 if line.startswith('  WARNING: ') and reason in line]
    assert ('No usable backup snapshot' in warning) == (fault != 'CREATING')


@pytest.mark.parametrize('flags, warned', [
    ([], True), (['--no-snapshot'], False)])
def test_continued_rescue_without_backup_says_so(gce, flags, warned):
    gce.denied.add('compute.snapshots.create')
    gce.interrupt('attach rescue-disk')
    assert gce.run('rescue', '--quiet') == 130
    gce.denied.clear()

    assert gce.run('rescue', *flags, choice='1') == 0
    assert not gce.snapshots
    assert ('No usable backup snapshot' in gce.output) == warned


def test_continued_rescue_finds_the_snapshot_of_an_unsaved_step(gce):
    for attempt in range(3):
        gce.fail(7 + attempt)  # saving "Create Snapshot"
    gce.interrupt('start')
    assert gce.run('rescue', '--quiet') == 130

    assert gce.run('rescue', choice='1') == 0
    [snapshot] = gce.snapshots
    assert f'Backup snapshot: {snapshot}' in gce.output


def test_restore_does_not_call_a_failed_snapshot_a_backup(gce):
    gce.snapshot_status = 'FAILED'
    assert gce.run('rescue', '--quiet') == 0
    [snapshot] = gce.snapshots
    assert gce.run('restore', '--quiet') == 0
    assert 'Safety snapshot still exists' not in gce.output
    assert f'Failed snapshot still exists: {snapshot}' in gce.output


def test_repair_does_not_name_a_snapshot_it_deleted(gce):
    gce.console_fault = FSTAB_TIMEOUT
    gce.reboot()
    gce.fail('start')
    assert gce.run('repair', '--quiet') == 1
    assert not gce.snapshots
    assert 'Backup snapshot:' not in gce.output


def test_rollback_without_a_snapshot_to_delete(gce):
    """The snapshot was refused later, so there is nothing to undo for it."""
    before = gce.vm_state()
    gce.fail('snapshot')
    gce.fail('start')
    assert gce.run('rescue', '--quiet') == 1
    assert 'ROLLBACK FAILED' not in gce.output
    assert gce.vm_state() == before


# --- messages ---------------------------------------------------------------

def assert_commands_name_the_project(output):
    commands = re.findall(
        r'(?:gcloud compute|gce-rescue (?:rescue|restore|repair|diagnose)) .*',
        output)
    assert commands
    assert [c for c in commands if f'--project={PROJECT}' not in c] == []


@pytest.mark.parametrize(
    'position', cases(RESCUE_CALLS + RESTORE_CALLS))
def test_command_printed_after_interrupted_repair_works(gce, position):
    """Whoever runs the printed command gets the VM back."""
    before = gce.vm_state()
    gce.console_fault = FSTAB_TIMEOUT
    gce.reboot()
    gce.interrupt(position)
    threads = set(threading.enumerate())
    assert gce.run('repair', '--quiet') == 130
    assert set(threading.enumerate()) <= threads  # no progress display left
    assert_commands_name_the_project(gce.output)
    [command] = re.findall(r'\$ gce-rescue (\w+) vm-1 ', gce.output)
    in_rescue_phase = position <= len(RESCUE_CALLS)
    assert command == ('repair' if in_rescue_phase else 'restore')

    code = gce.run(command, choice='1')
    # The last two requests come after the VM is restored.
    done = len(RESCUE_CALLS + RESTORE_CALLS) - 2
    assert code == 0 or (position > done and not gce.questions)
    assert_restored(gce, before)


def test_repair_interrupted_in_the_boot_check(gce, monkeypatch):
    """The VM is restored by then, so no phase is reported as failed."""
    before = gce.vm_state()
    gce.console_fault = FSTAB_TIMEOUT
    gce.reboot()
    monkeypatch.setattr(
        'gce_rescue_v2.orchestration.repair.RepairOrchestrator'
        '._verify_boot_after_repair', mock.Mock(side_effect=KeyboardInterrupt))
    assert gce.run('repair', '--quiet') == 130
    assert 'FAILED' not in gce.output
    assert_restored(gce, before)


@pytest.mark.parametrize('command', ['rescue', 'restore'])
def test_interrupted_command_can_be_run_again(rescued, command):
    if command == 'rescue':
        assert rescued.run('restore', '--quiet') == 0
    rescued.interrupt('stop')
    assert rescued.run(command, '--quiet') == 130
    assert 'Run the same command again to resume or rollback.' in rescued.output


def test_repair_stops_when_the_vm_cannot_be_read(gce, monkeypatch):
    """Even when the next read, by the permission check, would work."""
    def fail(*_):
        raise ApiError(503, 'The service is currently unavailable')

    gce.console_fault = FSTAB_TIMEOUT
    gce.reboot()
    monkeypatch.setattr('gce_rescue_v2.cli.repair._create_tracked_client', fail)
    assert gce.run('repair', '--quiet') == 1
    assert 'The service is currently unavailable' in gce.output
    assert 'Unexpected error' not in gce.output
    assert gce.calls == []


@pytest.mark.parametrize('encoding', ['cp1252', 'cp1254', 'ascii', 'utf-8'])
@pytest.mark.parametrize('command', ['diagnose', 'repair'])
def test_console_text_the_output_cannot_show(gce, command, encoding):
    """systemd marks a failed unit with a character outside of cp1252."""
    text = '\u25cf data.mount - /data'
    gce.console_fault = f'{text}\n{FSTAB_TIMEOUT}'
    gce.fix_line = f'[FIXED] fstab: {text}'
    gce.reboot()
    gce.encoding = encoding
    assert gce.run(command, *(['--quiet'] if command == 'repair' else [])) == 0
    assert 'Unexpected error' not in gce.output
    shown = text if encoding == 'utf-8' else text.replace('\u25cf', '?')
    assert shown in gce.output


@pytest.mark.parametrize('fault', [FSTAB_TIMEOUT, OUT_OF_MEMORY, ''])
def test_commands_of_diagnose_name_the_project(gce, fault):
    gce.console_fault = fault
    gce.reboot()
    assert gce.run('diagnose') == 0
    assert_commands_name_the_project(gce.output)


# --- failures inside the rescue VM ------------------------------------------

FIX_FAILED = ('startup-script: GCE-REPAIR-RESULT:FAILED:exit code 3\r\n'
              '=== Repair fixes completed ===\r\nGCE-RESCUE-COMPLETE\r\n')


def use_windows(gce):
    gce.set_firmware(True)
    gce.vm['disks'][0]['guestOsFeatures'].append({'type': 'WINDOWS'})
    for item in gce.vm['metadata']['items']:
        if item['key'] == 'startup-script':
            item['key'] = 'windows-startup-script-ps1'


@pytest.fixture
def fix_script(tmp_path):
    def flag(name='fix.sh'):
        (tmp_path / name).write_text('echo fix\n')
        return f'--fix-script={tmp_path / name}'
    return flag


@pytest.mark.parametrize('windows, script, reason', [
    (False, 'fix.sh', 'All mount attempts failed'),
    (True, 'fix.ps1', 'Affected disk not found after 60 attempts'),
])
def test_rescue_with_a_failed_mount_fails(gce, fix_script, windows, script,
                                          reason):
    if windows:
        use_windows(gce)
    before = gce.vm_state()
    gce.startup_output = f'startup-script: ERROR: {reason}\r\nmore\r\n'
    assert gce.run('rescue', '--quiet', '--format=json',
                   fix_script(script)) == 1
    assert 'Attaching affected disk] FAILED.' in gce.output
    assert f'disk was not mounted: {reason}\n' in gce.output
    assert 'mounted at' not in gce.output
    assert 'Custom fix script did not run' in gce.output
    assert '"success": false' in gce.output
    assert_commands_name_the_project(gce.output)

    # The disk can still be checked by hand, and the VM can be restored.
    assert gce.in_rescue_mode()
    assert gce.run('restore', '--quiet') == 0
    assert_restored(gce, before)


def test_repair_with_a_failed_mount_names_the_reason(gce, fix_script):
    gce.startup_output = 'ERROR: All mount attempts failed\n'
    assert gce.run('repair', '--quiet', fix_script()) == 1
    assert 'disk was not mounted: All mount attempts failed' in gce.output
    assert 'may still be executing' not in gce.output
    assert gce.in_rescue_mode()


def test_rescue_that_times_out_does_not_claim_a_mount(gce, fix_script):
    gce.startup_output = ''
    assert gce.run('rescue', '--quiet', '--format=json', fix_script()) == 0
    assert ('timed out after 300s; disk mount or custom fix script may still'
            ' be in progress' in gce.output)
    assert 'mount not confirmed' in gce.output
    assert 'disk mounted at' not in gce.output
    assert 'is mounted at' not in gce.output
    assert '"success": true' in gce.output
    assert_commands_name_the_project(gce.output)


@pytest.mark.parametrize('command, message', [
    ('rescue', 'Custom fix script failed'),
    ('repair', 'Fix script reported a problem'),
])
def test_failed_fix_script_fails_the_command(gce, fix_script, command,
                                             message):
    gce.startup_output = FIX_FAILED
    assert gce.run(command, '--quiet', '--format=json', fix_script()) == 1
    assert message in gce.output
    assert 'exit code 3' in gce.output
    assert 'fix script completed' not in gce.output
    if command == 'rescue':
        assert_commands_name_the_project(gce.output)
        assert '"success": false' in gce.output
        assert gce.in_rescue_mode()


def test_continued_rescue_still_reports_a_failed_fix(gce, fix_script,
                                                     monkeypatch):
    def interrupted(self):
        raise KeyboardInterrupt

    gce.startup_output = FIX_FAILED
    with monkeypatch.context() as patch:
        patch.setattr('gce_rescue_v2.orchestration.rescue.RescueOrchestrator'
                      '._read_fix_script_result', interrupted)
        assert gce.run('rescue', '--quiet', fix_script()) == 130
    assert gce.run('rescue', fix_script(), choice='1') == 1
    assert 'Custom fix script failed' in gce.output


@pytest.mark.parametrize('console, message', [
    (None, 'Custom fix script completed'),
    ('GCE-RESCUE-COMPLETE\n', 'Could not confirm the result'),
])
def test_rescue_only_claims_a_fix_it_has_seen(gce, fix_script, console,
                                              message):
    gce.startup_output = console
    assert gce.run('rescue', '--quiet', fix_script()) == 0
    assert message in gce.output


@pytest.mark.parametrize('command', ['rescue', 'repair'])
@pytest.mark.parametrize('windows, script', [
    (False, 'fix.ps1'), (True, 'fix.SH')])
def test_fix_script_for_the_other_os_is_refused(gce, fix_script, command,
                                                windows, script):
    if windows:
        use_windows(gce)
    before = gce.vm_state()
    assert gce.run(command, fix_script(script)) == 1
    assert '--fix-script OS mismatch' in gce.output
    assert gce.calls == gce.questions == []
    assert gce.vm_state() == before


def test_fix_script_does_not_block_a_rollback(gce, fix_script):
    """The OS of a VM without its boot disk is not known."""
    use_windows(gce)
    before = gce.vm_state()
    gce.interrupt('detach boot-disk')
    assert gce.run('rescue', '--quiet') == 130
    assert gce.run('repair', fix_script('fix.ps1')) == 0
    assert_restored(gce, before)


# --- permissions ------------------------------------------------------------

# The run goes on without these.
OPTIONAL_PERMISSIONS = {
    'compute.instances.getSerialPortOutput',  # checking the disk mount
    'compute.snapshots.create',
    'compute.snapshots.get',
    'compute.snapshots.list',
}
RESCUE_PERMISSIONS = [
    'compute.disks.create', 'compute.disks.createSnapshot',
    'compute.disks.get', 'compute.disks.use', 'compute.instances.attachDisk',
    'compute.instances.detachDisk', 'compute.instances.get',
    'compute.instances.setMetadata', 'compute.instances.start',
    'compute.instances.stop',
]
RESTORE_PERMISSIONS = [
    'compute.disks.delete', 'compute.disks.get', 'compute.disks.use',
    'compute.instances.attachDisk', 'compute.instances.detachDisk',
    'compute.instances.get', 'compute.instances.setMetadata',
    'compute.instances.start', 'compute.instances.stop',
]


def test_permission_lists_are_complete(gce):
    # Continuing an interrupted rescue looks up its rescue disk; without the
    # permission, the disk would look as if it did not exist.
    gce.interrupt('insert rescue-disk')
    gce.run('rescue', '--quiet')
    gce.run('rescue', choice='1')
    assert gce.in_rescue_mode()
    assert gce.needed - OPTIONAL_PERMISSIONS == set(RESCUE_PERMISSIONS)
    gce.needed.clear()
    gce.run('restore', '--quiet')
    assert gce.needed - OPTIONAL_PERMISSIONS == set(RESTORE_PERMISSIONS)


@pytest.mark.parametrize('permission', RESCUE_PERMISSIONS)
def test_rescue_without_permission_changes_nothing(gce, permission):
    before = gce.vm_state()
    gce.denied.add(permission)
    assert gce.run('rescue', '--quiet') == 1
    assert gce.calls == []
    assert gce.vm_state() == before


@pytest.mark.parametrize('permission', RESTORE_PERMISSIONS)
def test_restore_without_permission_changes_nothing(rescued, permission):
    before = rescued.vm_state()
    rescued.denied.add(permission)
    assert rescued.run('restore', '--quiet') == 1
    assert rescued.calls == []
    assert rescued.vm_state() == before


# --- the model itself -------------------------------------------------------

def test_two_rescues_in_the_same_second(gce):
    """Another VM in the zone is rescued while this rescue runs (#378)."""
    other = SimulatedGCE(metadata=METADATA, boot_disk='other-boot-disk')
    other.vm['id'] = '7002'
    other.now = gce.now
    gce.disks.update(other.disks)
    other.disks = gce.disks  # both VMs are in one zone
    codes = []
    operation = gce._operation

    def rescue_the_other(call, *args, **kwargs):
        # This rescue has chosen its name, but not created the disk yet.
        if call == 'stop' and not codes:
            with other.active():
                codes.append(other.run('rescue', '--quiet'))
        return operation(call, *args, **kwargs)

    with mock.patch.object(gce, '_operation', rescue_the_other):
        codes.append(gce.run('rescue', '--quiet'))

    assert codes == [0, 0]
    assert len(gce.rescue_disks()) == 2
    assert gce.in_rescue_mode() and other.in_rescue_mode()


def test_rescue_disk_name_is_taken(gce):
    """The disk is left alone, and the reason is shown (#378)."""
    with mock.patch('secrets.randbelow', return_value=403403):
        name = f'rescue-disk-{int(gce.now)}403403'
        gce.disks[name] = {'name': name, 'id': '9', 'status': 'READY',
                           'selfLink': f'https://x/disks/{name}'}
        before = gce.vm_state()
        assert gce.run('rescue', '--quiet') == 1

    assert f'insert {name}' not in gce.calls  # refused
    assert gce.vm_state() == before
    assert 'a disk with this name already exists' in gce.output
    assert f"The resource 'disks/{name}' already exists" in gce.output
    assert 'Failed to attach disk' not in gce.output


class TestModelRefuses:
    """What Compute Engine refuses, the model refuses too."""

    @pytest.fixture
    def api(self, gce):
        from gce_rescue_v2.core.auth import AuthManager
        compute, project = AuthManager().get_client()
        from .simulated_gce import VM, ZONE

        def call(resource, method, **kwargs):
            if resource == 'instances':
                kwargs['instance'] = VM
            request = getattr(getattr(compute, resource)(), method)(
                project=project, zone=ZONE, **kwargs)
            operation = request.execute()
            gce.finish_operations()
            return gce.operation_error(operation)
        return call

    def attach(self, api, disk, **body):
        return api('instances', 'attachDisk',
                   body={'source': f'zones/z/disks/{disk}', **body})

    def refused(self, status, call, *args, **kwargs):
        from googleapiclient.errors import HttpError
        with pytest.raises(HttpError) as error:
            call(*args, **kwargs)
        assert error.value.resp.status == status

    def test_second_boot_disk(self, gce, api):
        api('disks', 'insert', body={'name': 'other'})
        api('instances', 'stop')
        self.refused(400, self.attach, api, 'other', boot=True)
        assert self.attach(api, 'other', boot=False) is None

    def test_boot_disk_changes_need_a_stopped_vm(self, gce, api):
        self.refused(400, api, 'instances', 'detachDisk',
                     deviceName='persistent-disk-0')

    def test_disk_that_is_in_use(self, gce, api):
        self.refused(400, api, 'disks', 'delete', disk=BOOT_DISK)
        self.refused(400, self.attach, api, BOOT_DISK)

    def test_outdated_metadata_fingerprint(self, gce, api):
        body = dict(gce.vm['metadata'], items=[])
        assert api('instances', 'setMetadata', body=body) is None
        self.refused(412, api, 'instances', 'setMetadata', body=body)

    def test_start_without_boot_disk(self, gce, api):
        api('instances', 'stop')
        api('instances', 'detachDisk', deviceName='persistent-disk-0')
        assert 'no boot disk' in api('instances', 'start')
        assert gce.vm['status'] == 'TERMINATED'

    def test_long_snapshot_name(self, gce, api):
        self.refused(400, api, 'disks', 'createSnapshot', disk=BOOT_DISK,
                     body={'name': 's' * 64})

    def test_missing_permission(self, gce, api):
        gce.denied.add('compute.instances.stop')
        self.refused(403, api, 'instances', 'stop')
        assert gce.vm['status'] == 'RUNNING'


# --- errors of earlier boots -------------------------------------------------

@pytest.mark.parametrize('later, command_result, message', [
    ([(60, BOOTED)], 0, 'Nothing to repair'),
    ([], 1, 'neither finished nor showed an error'),
])
def test_old_error_is_not_repaired(gce, later, command_result, message):
    before = gce.vm_state()
    gce.serial = BOOT + FSTAB_TIMEOUT + BOOT
    for seconds, text in later:
        gce.print_later(seconds, text)
    assert gce.run('repair', '--quiet') == command_result
    assert message in gce.output
    assert 'has not finished yet' in gce.output
    assert gce.calls == []
    assert gce.vm_state() == before


def test_repair_right_after_a_reset(gce):
    """No error is on the console yet, but the VM is not healthy either."""
    gce.console_fault = FSTAB_TIMEOUT
    gce.serial = BOOT + BOOTED + BOOT
    gce.print_later(100, FSTAB_TIMEOUT)
    assert gce.run('repair', '--quiet') == 0
    assert plain(gce.calls) == RESCUE_CALLS + RESTORE_CALLS


def test_boot_without_any_result(gce):
    gce.serial = BOOT + BOOTED + BOOT
    assert gce.run('repair', '--quiet') == 1
    assert 'neither finished nor showed an error' in gce.output
    assert gce.calls == []


NO_GRUBENV = "error: file `/EFI/redhat/grubenv' not found.\n"
DEBUG_BOOT = BOOT.replace('-cloud-amd64', '-1.el9.x86_64+debug')


def test_repair_waits_for_the_result_of_a_debug_kernel(gce):
    """That a debug kernel booted does not say whether the boot failed."""
    gce.console_fault = FSTAB_TIMEOUT
    gce.serial = DEBUG_BOOT
    gce.print_later(100, FSTAB_TIMEOUT)
    assert gce.run('repair', '--quiet') == 0
    assert 'has not finished yet' in gce.output
    assert plain(gce.calls) == RESCUE_CALLS + RESTORE_CALLS


@pytest.mark.parametrize('end,message', [
    ('[    1.000000] systemd[1]: Detected KVM.\n',
     'Boot could not be confirmed'),
    (BOOTED, 'VM is booting normally'),
], ids=['unfinished', 'finished'])
@pytest.mark.parametrize('boot', [BOOT, NO_GRUBENV + DEBUG_BOOT])
def test_debug_kernel_is_no_failed_boot_check(gce, boot, end, message):
    """The boot after the machine type change decides, not the kernel."""
    gce.serial = OUT_OF_MEMORY
    gce.print_later(45, boot + end)
    assert gce.run(*OOM_REPAIR) == 0
    assert boot in gce.serial
    assert message in gce.output


@pytest.mark.parametrize('boot', [
    BOOT, DEBUG_BOOT, NO_GRUBENV + BOOT, NO_GRUBENV + DEBUG_BOOT])
def test_relabel_on_a_debug_kernel_is_left_alone(gce, boot):
    gce.serial = boot + ('*** Warning -- SELinux targeted policy relabel is '
                         'required.\n')
    assert gce.run('repair', '--quiet') == 0
    assert 'A relabel is in progress' in gce.output
    assert 'rescue mode' not in gce.output
    assert gce.calls == []


def test_start_of_the_boot_no_longer_on_the_console(gce):
    gce.serial = 'vm-1 kernel: some later message\n' * 5
    assert gce.run('repair', '--quiet') == 0
    assert 'has not finished yet' not in gce.output


def test_unfinished_boot_shows_the_earlier_error(gce):
    gce.serial = BOOT + FSTAB_TIMEOUT + BOOT
    assert gce.run('repair', '--quiet') == 1
    assert 'From an earlier boot (not repaired):' in gce.output
    assert '[FSTAB]' in gce.output


@pytest.mark.parametrize('later', [
    [(100, FSTAB_TIMEOUT)],
    # The VM restarts at once, so the error is never in the latest boot.
    [(20, FSTAB_TIMEOUT + BOOT)],
])
def test_repair_waits_for_the_error_of_the_latest_boot(gce, later):
    before = gce.vm_state()
    gce.console_fault = FSTAB_TIMEOUT
    gce.serial = BOOT + FSTAB_TIMEOUT.replace('sdc', 'sdb') + BOOT
    for seconds, text in later:
        gce.print_later(seconds, text)
    assert gce.run('repair', '--quiet') == 0
    assert plain(gce.calls) == RESCUE_CALLS + RESTORE_CALLS
    assert_restored(gce, before)


def test_error_of_the_latest_boot_is_repaired_without_waiting(gce):
    gce.console_fault = FSTAB_TIMEOUT
    gce.serial = BOOT + PANIC + BOOT + BOOTED
    gce.reboot()
    assert gce.run('repair', '--quiet') == 0
    assert 'has not finished yet' not in gce.output


def test_old_errors_after_a_clean_reboot(gce):
    gce.serial = (BOOT + '[FAILED] Failed to start ssh.service - OpenBSD '
                  'Secure Shell server.\n' + BOOTED + BOOT + BOOTED)
    assert gce.run('repair', '--quiet') == 0
    assert '[SSH]' in gce.output
    assert gce.calls == []


# --- firmware of the VM and of the rescue image -----------------------------

def image_flag(name):
    return f'--rescue-image=projects/{PROJECT}/global/images/{name}'


@pytest.mark.parametrize('command', ['rescue', 'repair'])
@pytest.mark.parametrize('uefi, flags, needed', [
    (False, [], 'without'),
    (False, [image_flag('uefi-image')], 'without'),
    (True, [image_flag(BIOS_IMAGE)], 'with'),
], ids=['bios-default', 'bios-uefi-image', 'uefi-bios-image'])
def test_image_with_other_firmware_changes_nothing(
        gce, command, uefi, flags, needed):
    gce.set_firmware(uefi)
    gce.console_fault = FSTAB_TIMEOUT
    gce.reboot()
    before = gce.vm_state()

    assert gce.run(command, '--quiet', *flags) == 1

    assert gce.calls == []
    assert gce.vm_state() == before
    assert f'Use an image {needed} the UEFI_COMPATIBLE' in gce.output
    assert f'gce-rescue {command} ' in gce.output


@pytest.mark.parametrize('command', ['rescue', 'repair'])
@pytest.mark.parametrize('uefi, flags', [
    (True, []),
    (True, [image_flag('uefi-image')]),
    (False, [image_flag(BIOS_IMAGE)]),
], ids=['uefi-default', 'uefi-uefi-image', 'bios-bios-image'])
def test_image_with_same_firmware_is_used(gce, command, uefi, flags):
    gce.set_firmware(uefi)
    gce.console_fault = FSTAB_TIMEOUT
    gce.reboot()

    assert gce.run(command, '--quiet', *flags) == 0


@pytest.mark.parametrize('command', ['rescue', 'repair'])
def test_unknown_firmware_gets_the_advice_when_the_disk_is_refused(
        gce, command):
    """The boot disk of a VM from an older image lists no features."""
    gce.set_firmware(False, listed=False)
    gce.console_fault = FSTAB_TIMEOUT
    gce.reboot()
    before = gce.vm_state()

    assert gce.run(command, '--quiet') == 1

    assert 'attach' not in ' '.join(gce.calls).replace('attach boot-disk', '')
    assert 'For a BIOS VM, use --rescue-image with an image without' in gce.output
    assert gce.vm_state() == before

    if command == 'rescue':
        assert gce.run(command, '--quiet', image_flag(BIOS_IMAGE)) == 0


def test_repair_without_rescue_disk_does_not_check_the_image(gce):
    """The larger machine type for a memory kill needs no rescue disk."""
    gce.set_firmware(False)
    gce.serial = OUT_OF_MEMORY

    assert gce.run('repair', '--quiet', '--machine-type=e2-medium') == 0
