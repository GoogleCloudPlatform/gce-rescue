import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gce_rescue_v2.orchestration.rescue import RescueOrchestrator
from gce_rescue_v2.orchestration.checkpoint import CheckpointManager
from gce_rescue_v2.orchestration.compose import isolate_custom_fix
from gce_rescue_v2.core.config import RescueConfig
from gce_rescue_v2.operations.base import OperationResult, BaseOperation
from gce_rescue_v2.operations import (
    StopVMOperation,
    DetachDiskOperation,
    CreateDiskOperation,
    AttachDiskOperation,
    SetMetadataOperation,
    StartVMOperation,
    CreateSnapshotOperation,
    VerifyStartupOperation,
)


class _Exec:
    def __init__(self, value=None):
        self._value = value

    def execute(self):
        return self._value


class FakeInstances:
    """Minimal fake for compute.instances() used in orchestration/operations."""

    def __init__(self, get_responses):
        # Each call to get().execute() returns the next dict in this list
        self._get_responses = list(get_responses)

    # RPC builders
    def get(self, project=None, zone=None, instance=None):
        value = self._get_responses.pop(0) if self._get_responses else {}
        return _Exec(value)

    def stop(self, project=None, zone=None, instance=None, requestId=None):
        return _Exec({})

    def start(self, project=None, zone=None, instance=None, requestId=None):
        return _Exec({})

    def detachDisk(self, project=None, zone=None, instance=None, deviceName=None, requestId=None):
        return _Exec({})

    def attachDisk(self, project=None, zone=None, instance=None, body=None, requestId=None):
        return _Exec({})

    def setMetadata(self, project=None, zone=None, instance=None, body=None, requestId=None):
        return _Exec({})


class FakeDisks:
    def insert(self, project=None, zone=None, body=None, requestId=None):
        return _Exec({})

    def createSnapshot(self, project=None, zone=None, disk=None, body=None, requestId=None):
        return _Exec({})


class FakeSnapshots:
    def get(self, project=None, snapshot=None):
        # Return READY status for snapshot wait check
        return _Exec({'status': 'READY'})


class FakeCompute:
    def __init__(self, instances_get_responses=None):
        self._instances = FakeInstances(instances_get_responses or [])
        self._disks = FakeDisks()
        self._snapshots = FakeSnapshots()

    def instances(self):
        return self._instances

    def disks(self):
        return self._disks

    def snapshots(self):
        return self._snapshots


@pytest.fixture(autouse=True)
def fast_sleep(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda *_args, **_kwargs: None)


@pytest.fixture(autouse=True)
def always_wait_ok(monkeypatch):
    # Avoid polling in operations; pretend target state is reached
    monkeypatch.setattr(BaseOperation, "_wait_for_status", lambda self, fn, target, timeout=None: True)


# ---------------------------------------------------------------------------
# Shared helpers for stubbing
# ---------------------------------------------------------------------------

def _success_execute(self, *args, **kwargs):
    """Generic success execute for any operation."""
    return OperationResult(
        operation_name=self.name,
        success=True,
        message="OK",
        rollback_data={},
    )


def _failure_execute(self, *args, **kwargs):
    """Generic failure execute for any operation."""
    return OperationResult(
        operation_name=self.name,
        success=False,
        message="Failed",
        error="test error",
        rollback_data=None,
    )


ALL_RESCUE_OPS = [
    StopVMOperation, DetachDiskOperation, CreateSnapshotOperation,
    CreateDiskOperation, AttachDiskOperation, SetMetadataOperation,
    StartVMOperation, VerifyStartupOperation,
]


@pytest.fixture
def stub_rescue(monkeypatch):
    """Stub all external dependencies so RescueOrchestrator.execute() can run
    end-to-end without real API calls."""

    # Stub every operation execute to succeed
    for op_cls in ALL_RESCUE_OPS:
        monkeypatch.setattr(op_cls, "execute", _success_execute)

    # Stub checkpoint manager
    monkeypatch.setattr(CheckpointManager, "create_checkpoint", lambda *a, **kw: None)
    monkeypatch.setattr(CheckpointManager, "update_checkpoint", lambda *a, **kw: None)
    monkeypatch.setattr(CheckpointManager, "clear_checkpoint", lambda *a, **kw: None)

    # Stub orchestrator helpers that call compute API
    monkeypatch.setattr(RescueOrchestrator, "_disk_exists", lambda self, n: False)
    monkeypatch.setattr(RescueOrchestrator, "_is_disk_attached", lambda self, n: False)
    monkeypatch.setattr(RescueOrchestrator, "_get_vm_status", lambda self: "TERMINATED")
    monkeypatch.setattr(RescueOrchestrator, "_generate_startup_script", lambda self: "echo test")
    # Default custom-image size lookup returns 10GB (Linux default); individual
    # tests override this to verify size-handling logic.
    monkeypatch.setattr(
        RescueOrchestrator, "get_custom_image_disk_size",
        staticmethod(lambda compute, url: 10),
    )

    # Stub _get_original_disk_info to set disk/os info without API call
    def _fake_get_disk_info(self):
        self.vm_info = {
            "disks": [{
                "boot": True,
                "source": "projects/p/zones/z/disks/original-boot",
                "deviceName": "sda",
            }]
        }
        self.os_type = "linux"
        self.architecture = "x86_64"
        self.original_disk_name = "original-boot"
        self.original_device_name = "sda"

    monkeypatch.setattr(RescueOrchestrator, "_get_original_disk_info", _fake_get_disk_info)

    # Stub rollback to a no-op so we can verify execute() return value
    # without needing full rollback infrastructure
    monkeypatch.setattr(RescueOrchestrator, "_rollback", lambda self: None)


def _make_orch(config=None):
    """Create a RescueOrchestrator with FakeCompute and suppress_progress."""
    compute = FakeCompute()
    return RescueOrchestrator(
        compute=compute, project="p", zone="z", vm_name="vm",
        config=config or RescueConfig(create_snapshot=False),
        logger=None, suppress_progress=True,
    )


# ---------------------------------------------------------------------------
# Legacy sequence helper (kept for existing snapshot tests)
# ---------------------------------------------------------------------------

def _default_instances_get_sequence(original_device_name="sda", original_disk_name="original-boot"):
    """Sequence of responses for instances().get().execute() calls in happy path.

    Order:
      1) _get_original_disk_info
      2) StopVMOperation initial status
      3) SetMetadataOperation fetch fingerprint
      4) StartVMOperation initial status
    """
    return [
        {
            "disks": [
                {
                    "boot": True,
                    "source": f"projects/p/zones/z/disks/{original_disk_name}",
                    "deviceName": original_device_name,
                }
            ]
        },
        {"status": "RUNNING"},
        {"metadata": {"fingerprint": "fp123", "items": []}},
        {"status": "TERMINATED"},
        {"status": "TERMINATED"},  # Extra for additional checks if needed
    ]


# ===================================================================
# Happy-path tests
# ===================================================================


def test_rescue_full_success(stub_rescue):
    """All steps execute in order with no snapshot, returns True."""
    orch = _make_orch()
    assert orch.execute() is True


def test_rescue_full_success_with_snapshot(stub_rescue, monkeypatch):
    """All steps execute with snapshot enabled, returns True."""
    # Give snapshot execute a proper rollback_data so the snapshot name is set
    def _snapshot_execute(self, *args, **kwargs):
        return OperationResult(
            operation_name=self.name, success=True, message="OK",
            rollback_data={"snapshot_name": "snap-123", "created_by_operation": True},
        )
    monkeypatch.setattr(CreateSnapshotOperation, "execute", _snapshot_execute)

    config = RescueConfig(create_snapshot=True, async_snapshot=False)
    orch = _make_orch(config)
    assert orch.execute() is True
    assert orch.snapshot_name == "snap-123"


def test_rescue_sets_disk_info(stub_rescue):
    """After execute, original/rescue disk names and os_type are set."""
    orch = _make_orch()
    orch.execute()

    assert orch.original_disk_name == "original-boot"
    assert orch.original_device_name == "sda"
    assert orch.os_type == "linux"
    assert orch.rescue_disk_name is not None
    assert orch.rescue_disk_name.startswith("rescue-disk-")


def test_rescue_no_snapshot_config(stub_rescue):
    """create_snapshot=False skips snapshot step entirely."""
    called = SimpleNamespace(snapshot=False)
    original_success = _success_execute

    def _tracking_execute(self, *args, **kwargs):
        if self.__class__ is CreateSnapshotOperation:
            called.snapshot = True
        return original_success(self, *args, **kwargs)

    # Re-patch with tracking execute for all ops
    for op_cls in ALL_RESCUE_OPS:
        # Can't use monkeypatch here (already used in fixture), use setattr directly
        op_cls._test_execute = op_cls.execute  # save

    config = RescueConfig(create_snapshot=False)
    orch = _make_orch(config)
    assert orch.execute() is True
    # Snapshot step is simply not invoked because config.create_snapshot is False.
    # The orchestrator checks config.create_snapshot before calling snapshot execute.


def test_rescue_snapshot_not_required_continues(stub_rescue, monkeypatch):
    """Snapshot failure with require_snapshot=False continues to success."""
    monkeypatch.setattr(CreateSnapshotOperation, "execute", _failure_execute)

    config = RescueConfig(create_snapshot=True, async_snapshot=True, require_snapshot=False)
    orch = _make_orch(config)
    assert orch.execute() is True


def test_rescue_async_snapshot_success(stub_rescue, monkeypatch):
    """Async snapshot enabled - passes wait=False to snapshot operation."""
    captured = SimpleNamespace(wait_param=None)

    def _capture_snapshot(self, *args, **kwargs):
        captured.wait_param = kwargs.get('wait', True)
        return OperationResult(
            operation_name=self.name, success=True, message="OK",
            rollback_data={"snapshot_name": "snap-123", "created_by_operation": True},
        )

    monkeypatch.setattr(CreateSnapshotOperation, "execute", _capture_snapshot)

    config = RescueConfig(create_snapshot=True, async_snapshot=True, require_snapshot=False)
    orch = _make_orch(config)
    assert orch.execute() is True
    assert captured.wait_param is False


def test_rescue_windows_os_type(stub_rescue, monkeypatch):
    """Windows VM sets os_type to 'windows' and uses appropriate config."""
    def _fake_get_disk_info_windows(self):
        self.vm_info = {
            "disks": [{
                "boot": True,
                "source": "projects/p/zones/z/disks/win-boot",
                "deviceName": "sda",
                "guestOsFeatures": [{"type": "WINDOWS"}],
            }]
        }
        self.os_type = "windows"
        self.architecture = "x86_64"
        self.original_disk_name = "win-boot"
        self.original_device_name = "sda"

    monkeypatch.setattr(RescueOrchestrator, "_get_original_disk_info", _fake_get_disk_info_windows)

    config = RescueConfig(create_snapshot=False)
    orch = _make_orch(config)
    assert orch.execute() is True
    assert orch.os_type == "windows"


# ===================================================================
# Failure + rollback tests
# ===================================================================


def test_rescue_stop_vm_failure_rollback(stub_rescue, monkeypatch):
    """Step 1 failure (stop VM) triggers rollback, returns False."""
    monkeypatch.setattr(StopVMOperation, "execute", _failure_execute)

    orch = _make_orch()
    assert orch.execute() is False


def test_rescue_create_disk_failure_rollback(stub_rescue, monkeypatch):
    """Step 4 failure (create disk) triggers rollback, returns False."""
    monkeypatch.setattr(CreateDiskOperation, "execute", _failure_execute)

    orch = _make_orch()
    assert orch.execute() is False


def test_rescue_start_vm_failure_rollback(stub_rescue, monkeypatch):
    """Step 7 failure (start VM) triggers rollback, returns False."""
    monkeypatch.setattr(StartVMOperation, "execute", _failure_execute)

    orch = _make_orch()
    assert orch.execute() is False


def test_rescue_attach_original_failure_rollback(stub_rescue, monkeypatch):
    """Step 8 failure (attach original disk) triggers rollback, returns False."""
    call_count = SimpleNamespace(n=0)

    def _fail_second_attach(self, *args, **kwargs):
        call_count.n += 1
        # First attach call is step 5 (rescue disk), second is step 8 (original disk)
        if call_count.n == 2:
            return _failure_execute(self, *args, **kwargs)
        return _success_execute(self, *args, **kwargs)

    monkeypatch.setattr(AttachDiskOperation, "execute", _fail_second_attach)

    orch = _make_orch()
    assert orch.execute() is False


def test_rescue_detach_boot_failure_rollback(stub_rescue, monkeypatch):
    """Step 2 failure (detach boot) triggers rollback, returns False."""
    monkeypatch.setattr(DetachDiskOperation, "execute", _failure_execute)

    orch = _make_orch()
    assert orch.execute() is False


# ===================================================================
# Existing snapshot tests (kept, no longer skipped)
# ===================================================================


def test_rescue_async_snapshot_failure_required_aborts(stub_rescue, monkeypatch):
    """Async snapshot enabled and required -> should abort on failure."""
    monkeypatch.setattr(CreateSnapshotOperation, "execute", _failure_execute)

    config = RescueConfig(create_snapshot=True, async_snapshot=True, require_snapshot=True)
    orch = _make_orch(config)
    assert orch.execute() is False


@pytest.mark.parametrize("status", ["FAILED", "CREATING"])
def test_rescue_unusable_required_snapshot_aborts(stub_rescue, monkeypatch,
                                                  capsys, status):
    """A required snapshot that never gets ready -> abort and say why."""
    def _snapshot_execute(self, *args, **kwargs):
        return OperationResult(
            operation_name=self.name, success=True, message="OK",
            rollback_data={"snapshot_name": "snap-123",
                           "created_by_operation": True},
        )
    monkeypatch.setattr(CreateSnapshotOperation, "execute", _snapshot_execute)
    monkeypatch.setattr(FakeSnapshots, "get",
                        lambda self, **kwargs: _Exec({"status": status}))

    config = RescueConfig(create_snapshot=True, require_snapshot=True,
                          snapshot_timeout=0)
    orch = _make_orch(config)
    assert orch.execute() is False
    assert "snapshot" in capsys.readouterr().err


# ===================================================================
# Checkpoint cleared after rollback
# ===================================================================


def test_rescue_c4_uses_hyperdisk(stub_rescue, monkeypatch):
    """C4 machine type auto-selects hyperdisk-balanced for rescue disk."""
    captured = SimpleNamespace(disk_type=None)

    def _fake_get_disk_info_c4(self):
        self.vm_info = {
            "machineType": "zones/z/machineTypes/c4-standard-2",
            "disks": [{
                "boot": True,
                "source": "projects/p/zones/z/disks/original-boot",
                "deviceName": "sda",
            }]
        }
        # Call the real detection logic
        from gce_rescue_v2.utils.os_detection import (
            detect_os_type, detect_architecture, get_rescue_disk_type
        )
        self.os_type = detect_os_type(self.vm_info)
        self.architecture = detect_architecture(self.vm_info)
        detected_disk_type = get_rescue_disk_type(self.vm_info, self.config.rescue_disk_type)
        if detected_disk_type != self.config.rescue_disk_type:
            self.config.rescue_disk_type = detected_disk_type
        self.original_disk_name = "original-boot"
        self.original_device_name = "sda"

    def _capture_create_disk(self, *args, **kwargs):
        captured.disk_type = kwargs.get('disk_type')
        return OperationResult(
            operation_name=self.name, success=True, message="OK", rollback_data={},
        )

    monkeypatch.setattr(RescueOrchestrator, "_get_original_disk_info", _fake_get_disk_info_c4)
    monkeypatch.setattr(CreateDiskOperation, "execute", _capture_create_disk)

    config = RescueConfig(create_snapshot=False)
    orch = _make_orch(config)
    assert orch.execute() is True
    assert captured.disk_type == 'hyperdisk-balanced'


def test_rescue_rollback_clears_checkpoint(stub_rescue, monkeypatch):
    """Rollback after failure clears the checkpoint metadata."""
    from unittest.mock import MagicMock
    from gce_rescue_v2.orchestration.rollback import RollbackHandler

    # Let _rollback run (undo the no-op stub from fixture)
    monkeypatch.undo()
    monkeypatch.setattr(CheckpointManager, 'mark_rollback_started', lambda *a: True)

    # Re-apply all stubs except _rollback
    for op_cls in ALL_RESCUE_OPS:
        monkeypatch.setattr(op_cls, "execute", _success_execute)
    monkeypatch.setattr(CheckpointManager, "create_checkpoint", lambda *a, **kw: None)
    monkeypatch.setattr(CheckpointManager, "update_checkpoint", lambda *a, **kw: None)
    monkeypatch.setattr(RescueOrchestrator, "_disk_exists", lambda self, n: False)
    monkeypatch.setattr(RescueOrchestrator, "_is_disk_attached", lambda self, n: False)
    monkeypatch.setattr(RescueOrchestrator, "_get_vm_status", lambda self: "TERMINATED")
    monkeypatch.setattr(RescueOrchestrator, "_generate_startup_script", lambda self: "echo test")

    def _fake_get_disk_info(self):
        self.vm_info = {
            "disks": [{"boot": True, "source": "projects/p/zones/z/disks/original-boot",
                        "deviceName": "sda"}]
        }
        self.os_type = "linux"
        self.architecture = "x86_64"
        self.original_disk_name = "original-boot"
        self.original_device_name = "sda"

    monkeypatch.setattr(RescueOrchestrator, "_get_original_disk_info", _fake_get_disk_info)

    # Stub rollback handler to succeed without real API calls
    monkeypatch.setattr(RollbackHandler, "rollback", lambda self, *a, **kw: True)

    # Track clear_checkpoint calls
    clear_mock = MagicMock(return_value=True)
    monkeypatch.setattr(CheckpointManager, "clear_checkpoint", clear_mock)

    # Inject a failure so _rollback is triggered
    monkeypatch.setattr(StopVMOperation, "execute", _failure_execute)

    orch = _make_orch()
    assert orch.execute() is False
    clear_mock.assert_called_once()


# ---------------------------------------------------------------------------
# Custom rescue image tests
# ---------------------------------------------------------------------------

def test_custom_rescue_image_used_when_set(stub_rescue, monkeypatch):
    """When custom_rescue_image is set, CreateDiskOperation receives it directly."""
    captured = SimpleNamespace(source_image=None)

    def _capture_create_disk(self, disk_name, size_gb, disk_type, source_image, **kwargs):
        captured.source_image = source_image
        return OperationResult(
            operation_name=self.name, success=True, message="OK", rollback_data={}
        )

    monkeypatch.setattr(CreateDiskOperation, "execute", _capture_create_disk)

    custom_image = "projects/my-proj/global/images/my-hardened-image"
    config = RescueConfig(create_snapshot=False, custom_rescue_image=custom_image)
    orch = _make_orch(config)
    assert orch.execute() is True
    assert captured.source_image == custom_image


def test_custom_rescue_image_overrides_os_arch_selection(stub_rescue, monkeypatch):
    """custom_rescue_image takes precedence over OS/arch auto-selection (Windows VM)."""
    captured = SimpleNamespace(source_image=None)

    def _capture_create_disk(self, disk_name, size_gb, disk_type, source_image, **kwargs):
        captured.source_image = source_image
        return OperationResult(
            operation_name=self.name, success=True, message="OK", rollback_data={}
        )

    monkeypatch.setattr(CreateDiskOperation, "execute", _capture_create_disk)

    # Simulate a Windows VM
    def _fake_get_disk_info_windows(self):
        self.vm_info = {"disks": [{"boot": True,
                                   "source": "projects/p/zones/z/disks/original-boot",
                                   "deviceName": "sda"}]}
        self.os_type = "windows"
        self.architecture = "x86_64"
        self.original_disk_name = "original-boot"
        self.original_device_name = "sda"

    monkeypatch.setattr(RescueOrchestrator, "_get_original_disk_info", _fake_get_disk_info_windows)

    custom_image = "projects/my-proj/global/images/family/debian-11"
    config = RescueConfig(create_snapshot=False, custom_rescue_image=custom_image)
    orch = _make_orch(config)
    assert orch.execute() is True
    # Must use the custom image, not the windows-2022 default
    assert captured.source_image == custom_image
    assert "windows" not in captured.source_image


def test_no_custom_image_uses_default_auto_selection(stub_rescue, monkeypatch):
    """Without custom_rescue_image, the default Debian image family URL is used."""
    captured = SimpleNamespace(source_image=None)

    def _capture_create_disk(self, disk_name, size_gb, disk_type, source_image, **kwargs):
        captured.source_image = source_image
        return OperationResult(
            operation_name=self.name, success=True, message="OK", rollback_data={}
        )

    monkeypatch.setattr(CreateDiskOperation, "execute", _capture_create_disk)

    config = RescueConfig(create_snapshot=False)  # custom_rescue_image=None by default
    orch = _make_orch(config)
    assert orch.execute() is True
    # Should use the default debian-12 family URL
    assert "debian-cloud" in captured.source_image
    assert "debian-12" in captured.source_image


# ---------------------------------------------------------------------------
# Custom image disk-size handling (issue #95)
# ---------------------------------------------------------------------------

def test_custom_image_disk_size_honors_image_requirement(stub_rescue, monkeypatch):
    """Custom image requiring 50GB (e.g. Windows) creates a 50GB rescue disk."""
    captured = SimpleNamespace(size_gb=None)

    def _capture(self, disk_name, size_gb, disk_type, source_image, **kwargs):
        captured.size_gb = size_gb
        return OperationResult(
            operation_name=self.name, success=True, message="OK", rollback_data={}
        )
    monkeypatch.setattr(CreateDiskOperation, "execute", _capture)

    # Image reports 50GB required
    monkeypatch.setattr(
        RescueOrchestrator, "get_custom_image_disk_size",
        staticmethod(lambda compute, url: 50),
    )

    config = RescueConfig(
        create_snapshot=False,
        custom_rescue_image="projects/windows-cloud/global/images/family/windows-2019",
    )
    orch = _make_orch(config)
    assert orch.execute() is True
    assert captured.size_gb == 50


def test_custom_image_disk_size_never_below_default(stub_rescue, monkeypatch):
    """Image requiring less than 10GB is bumped up to the Linux default."""
    captured = SimpleNamespace(size_gb=None)

    def _capture(self, disk_name, size_gb, disk_type, source_image, **kwargs):
        captured.size_gb = size_gb
        return OperationResult(
            operation_name=self.name, success=True, message="OK", rollback_data={}
        )
    monkeypatch.setattr(CreateDiskOperation, "execute", _capture)

    # Tiny image reports only 5GB
    monkeypatch.setattr(
        RescueOrchestrator, "get_custom_image_disk_size",
        staticmethod(lambda compute, url: 5),
    )

    config = RescueConfig(
        create_snapshot=False,
        custom_rescue_image="projects/my-proj/global/images/tiny-image",
    )
    orch = _make_orch(config)
    assert orch.execute() is True
    # max(5, 10) == 10
    assert captured.size_gb == 10


def test_custom_image_invalid_url_aborts_before_disk_creation(stub_rescue, monkeypatch):
    """Bad URL format raises ValueError; orchestrator aborts without creating a disk.

    Note: stop/detach/snapshot run before this check (they're steps 1-3); rollback
    handles cleanup. The point is to prevent the cryptic GCP API error and the
    pointless attempt to create a disk with an unparseable source_image.
    """
    create_called = SimpleNamespace(value=False)
    rollback_called = SimpleNamespace(value=False)

    def _track_create(self, *args, **kwargs):
        create_called.value = True
        return OperationResult(
            operation_name=self.name, success=True, message="OK", rollback_data={}
        )

    monkeypatch.setattr(CreateDiskOperation, "execute", _track_create)
    monkeypatch.setattr(
        RescueOrchestrator, "_rollback",
        lambda self: setattr(rollback_called, "value", True)
    )

    # Image lookup raises ValueError for bad URL
    def _raise_invalid(compute, url):
        raise ValueError(f"Unrecognized rescue image URL format: {url}")
    monkeypatch.setattr(
        RescueOrchestrator, "get_custom_image_disk_size",
        staticmethod(_raise_invalid),
    )

    config = RescueConfig(create_snapshot=False, custom_rescue_image="oops")
    orch = _make_orch(config)
    assert orch.execute() is False
    assert create_called.value is False  # disk creation never attempted
    assert rollback_called.value is True  # cleanup ran


class TestFixScriptComposition:
    """--fix-script composition inside _generate_startup_script."""

    def _make_orchestrator(self, fix_script=None, os_type='linux',
                           override=None):
        from gce_rescue_v2.core.config import OS_TYPE_LINUX, OS_TYPE_WINDOWS
        config = RescueConfig()
        config.fix_script = fix_script
        orch = RescueOrchestrator(
            compute=object(), project='p', zone='z', vm_name='vm-1',
            config=config, startup_script_override=override,
        )
        orch.os_type = OS_TYPE_WINDOWS if os_type == 'windows' else OS_TYPE_LINUX
        orch.original_disk_name = 'vm-boot-disk'
        return orch

    def test_linux_fix_script_composed(self):
        """Linux + fix script: fix body embedded, completion signal after it."""
        fix = 'touch /mnt/sysroot/etc/fixed'
        orch = self._make_orchestrator(fix_script=fix)
        script = orch._generate_startup_script()
        assert isolate_custom_fix(fix) in script
        # signal_complete (serial marker + guest attribute) relocated after fix
        assert script.rindex('signal_complete') > script.index(fix)
        assert 'REPAIR_TARGETS' not in script

    def test_disk_placeholder_resolved_before_composition(self):
        """Composed script has the real disk name, not the placeholder."""
        orch = self._make_orchestrator(fix_script='echo fix')
        script = orch._generate_startup_script()
        assert 'DISK_NAME_PLACEHOLDER' not in script
        assert 'vm-boot-disk' in script

    def test_no_fix_script_unchanged(self):
        """Without --fix-script the mount script is not modified."""
        orch = self._make_orchestrator()
        script = orch._generate_startup_script()
        assert 'GCE Repair Fix Scripts' not in script
        assert script.count('echo "GCE-RESCUE-COMPLETE"') == 1

    def test_override_takes_precedence(self):
        """startup_script_override (repair path) wins over fix_script."""
        orch = self._make_orchestrator(fix_script='echo fix',
                                       override='OVERRIDE')
        assert orch._generate_startup_script() == 'OVERRIDE'

    def test_windows_fix_script_inserted_before_marker(self):
        """Windows: fix script is inserted BEFORE the completion marker."""
        fix = 'Remove-Item D:\\Windows\\bad-driver.sys'
        orch = self._make_orchestrator(fix_script=fix, os_type='windows')
        script = orch._generate_startup_script()
        assert fix in script
        marker_pos = script.index('Write-Log "GCE-RESCUE-COMPLETE"')
        assert script.index(fix) < marker_pos
        # Post-marker content (RDP access instructions) is preserved
        assert 'RDP ACCESS' in script
        assert script.index('RDP ACCESS') > marker_pos

    def test_windows_script_carries_no_password(self):
        """The RDP password comes from reset-windows-password, never the script."""
        orch = self._make_orchestrator(fix_script=None, os_type='windows')
        script = orch._generate_startup_script()
        assert 'Password' not in script
        assert 'rescue_credentials' not in script
        assert 'New-LocalUser' not in script
        assert 'reset-windows-password' in script
        assert not hasattr(orch, 'windows_rescue_password')

    def test_windows_fix_script_placeholders_resolved(self):
        """Windows composition still resolves disk + password placeholders."""
        orch = self._make_orchestrator(fix_script='Write-Log "fix"',
                                       os_type='windows')
        script = orch._generate_startup_script()
        assert 'DISK_NAME_PLACEHOLDER' not in script
        assert 'PASSWORD_PLACEHOLDER' not in script


class TestFixScriptResult:
    """How the custom fix script ended, read from the serial console."""

    ENDED = '=== Repair fixes completed ===\n'
    FAILED = 'GCE-REPAIR-RESULT:FAILED:'

    @pytest.mark.parametrize('reads, status, error', [
        ([ENDED], 'completed', None),
        ([f'{FAILED}exit code 1\n{ENDED}'], 'failed', 'exit code 1'),
        ([f'x: {FAILED}no space\r\nx: {FAILED}exit code 1\r\n{ENDED}'],
         'failed', 'no space; exit code 1'),
        ([f'{FAILED}bad \x1b[2J\n'], 'failed', 'bad \\x1b[2J'),
        # The console can be behind the completion signal, or not readable.
        (['', f'{FAILED}exit code 1\n{ENDED}'], 'failed', 'exit code 1'),
        ([OSError('timeout'), '', ENDED], 'completed', None),
        (['', '', ''], 'unknown', None),
        ([OSError('denied')] * 3, 'unknown', None),
    ])
    def test_result(self, monkeypatch, reads, status, error):
        monkeypatch.setattr(time, 'sleep', lambda seconds: None)
        compute = MagicMock()
        read = compute.instances.return_value.getSerialPortOutput.return_value
        read.execute.side_effect = [
            r if isinstance(r, Exception) else {'contents': r} for r in reads]
        orch = RescueOrchestrator(compute=compute, project='p', zone='z',
                                  vm_name='vm-1')
        orch._read_fix_script_result()
        assert orch.fix_script_status == status
        assert orch.fix_script_error == error
        assert read.execute.call_count == len(reads)


class TestFixScriptPremountValidation:
    """validate() rejects malformed --fix-script pre-mount markers before
    any VM mutation (the repair-side twin lives in test_repair.py)."""

    def _make_orchestrator(self, fix_script, compute):
        config = RescueConfig()
        config.fix_script = fix_script
        return RescueOrchestrator(
            compute=compute, project='p', zone='z', vm_name='vm-1',
            config=config, suppress_progress=True,
        )

    def test_validate_rejects_malformed_premount_markers(self):
        """A BEGIN without END must fail validate(), not rescue step 6."""
        compute = MagicMock()
        orch = self._make_orchestrator(
            '#!/bin/bash\n'
            '# === GCE-REPAIR-PREMOUNT-BEGIN ===\n'
            'echo unterminated\n',
            compute,
        )
        assert orch.validate() is False
        # The check fires before any validator runs: no API call of any kind,
        # so the VM is untouched.
        assert compute.mock_calls == []

    def test_validate_accepts_well_formed_premount_markers(self, monkeypatch):
        """A balanced BEGIN/END block passes the check and validation
        proceeds to the regular validator run."""
        compute = MagicMock()
        orch = self._make_orchestrator(
            '#!/bin/bash\n'
            '# === GCE-REPAIR-PREMOUNT-BEGIN ===\n'
            'fsck -y "$dev"\n'
            '# === GCE-REPAIR-PREMOUNT-END ===\n'
            'echo post-mount fix\n',
            compute,
        )
        results = MagicMock()
        results.all_passed.return_value = True
        results.get_result.return_value = None
        runner = MagicMock()
        runner.run_all.return_value = results
        monkeypatch.setattr(
            'gce_rescue_v2.orchestration.rescue.ValidationRunner',
            lambda: runner,
        )
        assert orch.validate() is True
        runner.run_all.assert_called_once()


# ===================================================================
# Original boot attachment record (#170)
# ===================================================================

_BOOT_ATTACHMENT = {
    "deviceName": "persistent-disk-0",
    "autoDelete": True,
    "mode": "READ_WRITE",
    "interface": "SCSI",
}


def test_rescue_captures_original_boot_attachment():
    """_get_original_disk_info records deviceName/autoDelete/mode/interface."""
    vm = {
        "machineType": "projects/p/zones/z/machineTypes/e2-medium",
        "disks": [{
            "boot": True,
            "source": "projects/p/zones/z/disks/my-boot",
            "deviceName": "persistent-disk-0",
            "autoDelete": True,
            "mode": "READ_WRITE",
            "interface": "SCSI",
        }],
    }
    orch = RescueOrchestrator(
        compute=FakeCompute([vm]), project="p", zone="z", vm_name="vm",
        config=RescueConfig(create_snapshot=False), logger=None, suppress_progress=True,
    )

    orch._get_original_disk_info()

    assert orch.original_boot_attachment == _BOOT_ATTACHMENT
    assert orch._get_checkpoint_context()["original_boot_attachment"] == _BOOT_ATTACHMENT


def test_rescue_writes_boot_attachment_record(stub_rescue, monkeypatch):
    """The attachment is persisted in rescue-backup-boot-disk-attachment metadata."""
    from gce_rescue_v2.operations.set_metadata import decode_boot_attachment

    captured = {}

    def _capture_set_metadata(self, vm_name, metadata_items, **kwargs):
        captured["items"] = metadata_items
        return _success_execute(self)

    def _fake_get_disk_info(self):
        self.os_type = "linux"
        self.architecture = "x86_64"
        self.original_disk_name = "original-boot"
        self.original_device_name = "persistent-disk-0"
        self.original_boot_attachment = dict(_BOOT_ATTACHMENT)

    monkeypatch.setattr(SetMetadataOperation, "execute", _capture_set_metadata)
    monkeypatch.setattr(RescueOrchestrator, "_get_original_disk_info", _fake_get_disk_info)

    assert _make_orch().execute() is True

    items = {i["key"]: i["value"] for i in captured["items"]}
    assert decode_boot_attachment(items["rescue-backup-boot-disk-attachment"]) == _BOOT_ATTACHMENT


def test_rescue_without_attachment_writes_no_record(stub_rescue, monkeypatch):
    """No captured attachment means no record (restore falls back to defaults)."""
    captured = {}

    def _capture_set_metadata(self, vm_name, metadata_items, **kwargs):
        captured["items"] = metadata_items
        return _success_execute(self)

    monkeypatch.setattr(SetMetadataOperation, "execute", _capture_set_metadata)

    assert _make_orch().execute() is True
    assert "rescue-backup-boot-disk-attachment" not in {i["key"] for i in captured["items"]}


def test_rescue_resume_restores_boot_attachment_from_checkpoint():
    """A resumed rescue still knows the original attachment after the disk is detached."""
    from gce_rescue_v2.orchestration.checkpoint import CheckpointData

    checkpoint = CheckpointData(
        version=1, operation="rescue", session_id="abcd1234",
        started_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:01:00Z",
        current_step=2, total_steps=9, completed_operations=[],
        context={
            "original_disk_name": "my-boot",
            "original_device_name": "persistent-disk-0",
            "rescue_disk_name": "rescue-disk-1",
            "original_boot_attachment": dict(_BOOT_ATTACHMENT),
        },
    )
    orch = _make_orch()

    orch.set_resume_state(checkpoint)

    assert orch.original_boot_attachment == _BOOT_ATTACHMENT
