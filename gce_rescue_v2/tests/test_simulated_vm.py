"""Full runs of the commands against a simulated VM (see simulated_gce.py).

Every test asks what the user is left with: does the VM boot from its own
disk, is everything back as it was, and if not, can the next run still fix it.

Cases that are known to fail carry the reason and are strict: when a fix makes
one pass, the suite fails until its entry is removed here.
"""

import copy
import re

import pytest

from .simulated_gce import BOOT_DISK, SimulatedGCE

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
    'setMetadata', 'setMetadata',              # step 6 changes metadata itself
    'setMetadata', 'start',                    # step 7
    'setMetadata', 'attach boot-disk',         # step 8
    'setMetadata', 'setMetadata', 'setMetadata',  # step 9, progress removed
]
RESTORE_CALLS = [
    'setMetadata', 'stop',                     # save progress, step 1
    'setMetadata', 'detach rescue-disk',       # step 2
    'setMetadata', 'detach boot-disk',         # step 3
    'setMetadata', 'attach boot-disk',         # step 4
    'setMetadata', 'setMetadata',              # step 5 changes metadata itself
    'setMetadata', 'start',                    # step 6
    'setMetadata', 'delete rescue-disk',       # step 7
    'setMetadata', 'setMetadata',              # progress removed
]

OUT_OF_MEMORY = (
    'java invoked oom-killer: gfp_mask=0x140cca\n'
    'oom-kill:constraint=CONSTRAINT_NONE,global_oom,task=java,pid=812\n'
    'Out of memory: Killed process 812 (java) total-vm:4096000kB\n')

FAILS_AFTER_RESUME = '#295: a failure after resuming loses the boot disk'
RESTORE_AFTER_FINISH = '#296: a finished restore is rolled back'
RESTORE_OVER_RESCUE = '#297: restore ignores an unfinished rescue'
MACHINE_TYPE_INTERRUPTED = '#265: the VM stays stopped'
DISKS_USE = '#298: compute.disks.use is not checked'
UNSAVED_STEP = '#336: rollback does not undo a step that ran but was not saved'
LOST_SCRIPT = '#337: continuing restore removes the original startup-script'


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


def assert_restored(gce, before):
    """The VM and its disks are exactly as before the rescue.

    A resumed run may leave two things to the user, but only if it says so:
    auto-delete that is not turned on again, and a rescue disk that is kept.
    Both happen when it cannot prove what the disk is.
    """
    expected, actual = copy.deepcopy(before), gce.vm_state()
    if '--auto-delete' in gce.output:
        for disk in expected['disks']:
            if disk['boot']:
                disk['autoDelete'] = False
    for name in gce.rescue_disks():
        if f'Kept disk [{name}]' in gce.output:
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
    gce.console_fault = (
        '[ TIME ] Timed out waiting for device /dev/sdc.\n'
        '[DEPEND] Dependency failed for /data.\n'
        'You are in emergency mode.\n')
    gce.reboot()

    assert gce.run('repair', '--quiet') == 0
    assert gce.console_fault == ''
    assert gce.vm_state() == before


def test_repair_out_of_memory(gce):
    expected = dict(gce.vm_state(), machineType='e2-medium')
    gce.console_fault = OUT_OF_MEMORY
    gce.reboot()
    # The model keeps printing the fault, so the result is not checked.
    gce.run('repair', '--quiet', '--machine-type=e2-medium')
    assert gce.calls == ['stop', 'setMachineType', 'start']
    assert gce.vm_state() == expected


# --- interrupted rescue -----------------------------------------------------

@pytest.mark.parametrize('position', cases(RESCUE_CALLS, {
    4: FAILS_AFTER_RESUME,
}))
def test_interrupted_rescue_continue(gce, position):
    before = gce.vm_state()
    gce.interrupt(position)
    assert gce.run('rescue', '--quiet') == 130

    code = gce.run('rescue', choice='1')
    # The last two requests come after the rescue is complete.
    assert code == 0 or (position >= 18 and not gce.questions)
    assert gce.in_rescue_mode()

    assert gce.run('restore', '--quiet') == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('position', cases(RESCUE_CALLS, {
    2: UNSAVED_STEP, 14: UNSAVED_STEP, 16: UNSAVED_STEP,
}))
def test_interrupted_rescue_roll_back(gce, position):
    before = gce.vm_state()
    gce.interrupt(position)
    assert gce.run('rescue', '--quiet') == 130

    code = gce.run('rescue', choice='2')
    if position >= 18 and not gce.questions:
        # Complete, so there is nothing to roll back; restore undoes it.
        assert gce.in_rescue_mode()
        code = gce.run('restore', '--quiet')
    assert code == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('position', cases(RESCUE_CALLS, {
    4: FAILS_AFTER_RESUME,
}))
def test_interrupted_rescue_then_restore(gce, position):
    """Restore either works, or refuses and leaves the rescue to continue."""
    before = gce.vm_state()
    gce.interrupt(position)
    gce.run('rescue', '--quiet')

    if gce.run('restore', '--quiet') != 0:
        assert gce.run('rescue', choice='1') == 0
        assert gce.run('restore', '--quiet') == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('position', cases(
    RESCUE_CALLS, dict.fromkeys(range(12, 16), RESTORE_OVER_RESCUE),
    only=range(10, 20)))
def test_interrupted_rescue_then_restore_with_data_disk(
        gce_with_data_disk, position):
    """The data disk must not be taken for the original boot disk."""
    gce = gce_with_data_disk
    before = gce.vm_state()
    gce.interrupt(position)
    gce.run('rescue', '--quiet')

    if gce.run('restore', '--quiet') != 0:
        assert gce.run('rescue', choice='1') == 0
        assert gce.run('restore', '--quiet') == 0
    assert_restored(gce, before)


# --- interrupted restore ----------------------------------------------------

@pytest.mark.parametrize('position', cases(RESTORE_CALLS, {
    10: LOST_SCRIPT,
}))
def test_interrupted_restore_continue(rescued, position):
    rescued.interrupt(position)
    assert rescued.run('restore', '--quiet') == 130

    code = rescued.run('restore', choice='1')
    # The last two requests come after the restore is complete.
    assert code == 0 or (position >= 15 and not rescued.questions)
    assert_restored(rescued, rescued.original)


@pytest.mark.parametrize('position', cases(RESTORE_CALLS, {
    2: UNSAVED_STEP, 4: UNSAVED_STEP, 6: UNSAVED_STEP, 8: UNSAVED_STEP,
    10: UNSAVED_STEP, 12: UNSAVED_STEP, 14: UNSAVED_STEP,
}))
def test_interrupted_restore_roll_back(rescued, position):
    """The VM is back in rescue mode, and a new restore still works.

    Once it was started on its own disk, staying there is fine too.
    """
    rescued.interrupt(position)
    assert rescued.run('restore', '--quiet') == 130

    rescued.run('restore', choice='2')
    assert rescued.in_rescue_mode() or position >= 12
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
    RESCUE_CALLS, dict.fromkeys(range(4, 14), FAILS_AFTER_RESUME),
    only=range(1, 14)))
def test_resumed_rescue_fails(gce, position):
    """The boot disk is back, or another run can put it back."""
    before = gce.vm_state()
    gce.interrupt(position)
    gce.run('rescue', '--quiet')
    gce.fail('start')
    assert gce.run('rescue', choice='1') == 1

    assert gce.run('rescue', choice='1') == 0
    assert gce.run('restore', '--quiet') == 0
    assert_restored(gce, before)


@pytest.mark.parametrize('position', cases(
    RESTORE_CALLS, dict.fromkeys(range(4, 8), FAILS_AFTER_RESUME),
    only=range(1, 8)))
def test_resumed_restore_fails(rescued, position):
    rescued.interrupt(position)
    rescued.run('restore', '--quiet')
    rescued.fail('attach boot-disk')
    assert rescued.run('restore', choice='1') == 1

    assert rescued.run('restore', choice='1') == 0
    assert_restored(rescued, rescued.original)


@known_failure(RESTORE_AFTER_FINISH)
def test_finished_restore_is_not_rolled_back(rescued):
    """The VM cannot be read while the last step is saved."""
    rescued.outage(after='delete rescue-disk', reads=1)
    rescued.run('restore', '--quiet')
    assert rescued.vm['status'] == 'RUNNING'
    assert rescued.attached() == [(BOOT_DISK, True)]


@pytest.mark.parametrize('call', [
    pytest.param(call, marks=known_failure(MACHINE_TYPE_INTERRUPTED))
    for call in ('stop', 'setMachineType')
])
def test_interrupted_machine_type_change(gce, call):
    """The interrupted run or the next one starts the VM again."""
    gce.console_fault = OUT_OF_MEMORY
    gce.reboot()
    gce.interrupt(call)
    repair = ('repair', '--quiet', '--machine-type=e2-medium')
    assert gce.run(*repair) == 130
    gce.run(*repair)
    assert gce.vm['status'] == 'RUNNING'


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


def permission_cases(permissions):
    return [pytest.param(p, marks=known_failure(DISKS_USE))
            if p == 'compute.disks.use' else p for p in permissions]


def test_permission_lists_are_complete(gce):
    gce.run('rescue', '--quiet')
    assert gce.needed - OPTIONAL_PERMISSIONS == set(RESCUE_PERMISSIONS)
    gce.needed.clear()
    gce.run('restore', '--quiet')
    assert gce.needed - OPTIONAL_PERMISSIONS == set(RESTORE_PERMISSIONS)


@pytest.mark.parametrize('permission', permission_cases(RESCUE_PERMISSIONS))
def test_rescue_without_permission_changes_nothing(gce, permission):
    before = gce.vm_state()
    gce.denied.add(permission)
    assert gce.run('rescue', '--quiet') == 1
    assert gce.calls == []
    assert gce.vm_state() == before


@pytest.mark.parametrize('permission', permission_cases(RESTORE_PERMISSIONS))
def test_restore_without_permission_changes_nothing(rescued, permission):
    before = rescued.vm_state()
    rescued.denied.add(permission)
    assert rescued.run('restore', '--quiet') == 1
    assert rescued.calls == []
    assert rescued.vm_state() == before


# --- the model itself -------------------------------------------------------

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
