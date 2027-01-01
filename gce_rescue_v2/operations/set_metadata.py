"""
Set Metadata operation.

Manages instance metadata for rescue operations. Preserves existing metadata
by backing up conflicting keys with a prefix, and supports full restoration.
"""

from uuid import uuid4
import json
import re
import logging
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

from .base import BaseOperation, OperationResult, extract_error_message
from ..core.config import OS_TYPE_LINUX, OS_TYPE_WINDOWS
from ..core.error_messages import get_error_suggestion, METADATA_SET_FAILED


# Prefix used to backup original metadata keys that conflict with rescue keys
RESCUE_BACKUP_PREFIX = 'rescue-backup-'

# Key used to store checkpoint data for resumable operations
CHECKPOINT_KEY = 'gce-rescue-checkpoint'

# Keys that rescue mode needs to set (may conflict with existing metadata)
RESCUE_CONFLICT_KEYS = [
    'startup-script',
    'windows-startup-script-ps1',
]

# Keys rescue sets that are also legitimate user settings and must survive
# restore unchanged (#146). If the key exists, its value is backed up as
# rescue-backup-<key>; if it does not, the key is listed in
# RESCUE_ABSENT_KEYS_KEY so restore removes it again.
RESCUE_RESTORABLE_KEYS = [
    'enable-guest-attributes',
]

# Keys rescue does not set, but which can change during a rescue session
# and must be put back on restore. `gcloud compute reset-windows-password`,
# which gives access to a Windows rescue, adds the rescue_admin entry to
# windows-keys; left there, the guest agent of the restored OS would create
# that account too. Their pre-rescue state is recorded like
# RESCUE_RESTORABLE_KEYS (backup, or listed as absent).
WINDOWS_KEYS_KEY = 'windows-keys'

# Other startup and Sysprep script keys. The rescue OS would run them
# (a Windows rescue disk runs Sysprep specialize on its first boot), so
# rescue backs them up as rescue-backup-<key>, removes them while the VM
# is in rescue mode, and restore puts them back. The key rescue sets for
# its own script is handled as a RESCUE_CONFLICT_KEYS entry instead.
RESCUE_SUPPRESSED_KEYS = [
    'startup-script-url',
    'windows-startup-script-cmd',
    'windows-startup-script-bat',
    'windows-startup-script-url',
    'sysprep-specialize-script-ps1',
    'sysprep-specialize-script-cmd',
    'sysprep-specialize-script-bat',
    'sysprep-specialize-script-url',
]

# Keys restore may bring back from rescue-backup-<key>. Metadata can be
# written by others, so any other rescue-backup-* key is left as it is.
RESCUE_BACKED_UP_KEYS = frozenset(
    RESCUE_CONFLICT_KEYS + RESCUE_RESTORABLE_KEYS + [WINDOWS_KEYS_KEY]
    + RESCUE_SUPPRESSED_KEYS)

# Keys restore may remove because the record says rescue added them.
RESCUE_ADDED_KEYS = frozenset(RESCUE_RESTORABLE_KEYS + [WINDOWS_KEYS_KEY])

# Comma-separated list of RESCUE_RESTORABLE_KEYS (and recorded keys) that did
# not exist before rescue.
RESCUE_ABSENT_KEYS_KEY = f'{RESCUE_BACKUP_PREFIX}absent-keys'

# JSON record of the original boot disk attachment (deviceName, autoDelete,
# mode, interface), so restore re-attaches the boot disk exactly as it was
# instead of with rescue's secondary-disk settings (#170).
RESCUE_BOOT_ATTACHMENT_KEY = f'{RESCUE_BACKUP_PREFIX}boot-disk-attachment'

# rescue-backup-* keys that hold rescue bookkeeping rather than a backed-up
# user key, so restore must never turn them back into a metadata key.
RESCUE_BACKUP_RECORD_KEYS = {
    RESCUE_ABSENT_KEYS_KEY,
    RESCUE_BOOT_ATTACHMENT_KEY,
}

_DISK_MODES = ('READ_WRITE', 'READ_ONLY')
# Device names Compute Engine accepts; the record is in metadata, so
# anything else is dropped.
_DEVICE_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')

# Marker written with the rescue startup script; present while a VM is in
# rescue mode (or a rescue of it was interrupted after the metadata step).
RESCUE_MODE_KEY = 'rescue-mode'

# OS type of the original disk; tells which script key rescue replaced.
RESCUE_OS_TYPE_KEY = 'rescue-os-type'

# The script key a rescue of the other OS sets. Rescue leaves this one alone,
# without a backup, so it is the user's own.
_UNTOUCHED_SCRIPT_KEYS = {
    OS_TYPE_LINUX: 'windows-startup-script-ps1',
    OS_TYPE_WINDOWS: 'startup-script',
}

# Keys written for the rescue session itself; removed outright on restore,
# except the script key that this rescue did not set.
RESCUE_SESSION_KEYS = [
    RESCUE_MODE_KEY,
    'startup-script',
    'windows-startup-script-ps1',
    'rescue-original-disk',
    'rescue-os-type',
]

# All rescue-related keys (for cleanup during restore)
RESCUE_METADATA_KEYS = [
    'rescue-mode',
    'rescue-original-disk',
    'rescue-os-type',
    'startup-script',
    'windows-startup-script-ps1',
    CHECKPOINT_KEY,  # Clean up checkpoint on restore
]

_logger = logging.getLogger(__name__)


def parse_absent_keys(value: Optional[str]) -> Set[str]:
    """Parse the comma-separated RESCUE_ABSENT_KEYS_KEY value into a set."""
    if not value:
        return set()
    return {key.strip() for key in value.split(',') if key.strip()}


def capture_boot_attachment(disk: Dict[str, Any]) -> Dict[str, Any]:
    """Extract the attachment properties of a boot disk entry (instance.disks[]).

    Args:
        disk: The boot disk entry from instances().get().

    Returns:
        Dict with deviceName, autoDelete, mode and, when set, interface.
    """
    attachment: Dict[str, Any] = {
        'deviceName': disk.get('deviceName'),
        'autoDelete': bool(disk.get('autoDelete', False)),
        'mode': disk.get('mode', 'READ_WRITE'),
    }
    if disk.get('interface'):
        attachment['interface'] = disk['interface']
    return attachment


def encode_boot_attachment(attachment: Dict[str, Any]) -> str:
    """Serialize a boot attachment record for RESCUE_BOOT_ATTACHMENT_KEY."""
    return json.dumps(attachment, sort_keys=True, separators=(',', ':'))


def decode_boot_attachment(value: Optional[str]) -> Optional[Dict[str, Any]]:
    """Parse a RESCUE_BOOT_ATTACHMENT_KEY value, keeping only valid fields.

    Args:
        value: The metadata value, or None when the key is absent.

    Returns:
        Dict with any of deviceName, autoDelete, mode, interface, or None if
        the record is missing or unusable.
    """
    if not value:
        return None
    try:
        raw = json.loads(value)
    except (TypeError, ValueError) as e:
        _logger.debug("Ignoring unreadable boot attachment record: %s", e)
        return None
    if not isinstance(raw, dict):
        return None

    attachment: Dict[str, Any] = {}
    if (isinstance(raw.get('deviceName'), str)
            and _DEVICE_NAME.match(raw['deviceName'])):
        attachment['deviceName'] = raw['deviceName']
    if isinstance(raw.get('autoDelete'), bool):
        attachment['autoDelete'] = raw['autoDelete']
    if raw.get('mode') in _DISK_MODES:
        attachment['mode'] = raw['mode']
    if raw.get('interface') in ('SCSI', 'NVME'):
        attachment['interface'] = raw['interface']
    return attachment or None


def find_boot_attachment(items: List[Dict[str, str]]) -> Optional[Dict[str, Any]]:
    """Return the boot attachment record from metadata items, if present."""
    for item in items:
        if item.get('key') == RESCUE_BOOT_ATTACHMENT_KEY:
            return decode_boot_attachment(item.get('value'))
    return None


def restore_pre_rescue_items(items: List[Dict[str, str]],
                             strip_keys: Iterable[str] = RESCUE_SESSION_KEYS
                             ) -> List[Dict[str, str]]:
    """Rebuild the pre-rescue metadata items from rescue-mode metadata.

    - Keys in `strip_keys` (rescue session keys) are dropped, except the
      startup script key of the other OS: a Linux rescue does not set
      windows-startup-script-ps1, nor a Windows rescue startup-script. When
      the metadata does not say which OS was rescued, both are dropped, so
      that rescue's script never runs on the restored OS.
    - rescue-backup-<key> is restored as <key>, replacing rescue's value,
      for the keys rescue backs up (RESCUE_BACKED_UP_KEYS). Other
      rescue-backup-* keys are kept as they are.
    - Keys listed in RESCUE_ABSENT_KEYS_KEY did not exist before rescue and
      are dropped, unless a backup for them exists. Only keys rescue can
      add (RESCUE_ADDED_KEYS) are dropped this way.
    - Bookkeeping records (RESCUE_BACKUP_RECORD_KEYS) are dropped.
    - Everything else is kept as-is.

    Without bookkeeping records (VM rescued by an older version), keys such as
    enable-guest-attributes are kept with their current value, as before.

    Args:
        items: Current metadata items ({'key': str, 'value': str}).
        strip_keys: Rescue session keys to remove.

    Returns:
        Metadata items as they were before rescue.
    """
    os_type = next((item.get('value') for item in items
                    if item['key'] == RESCUE_OS_TYPE_KEY), None)
    strip = set(strip_keys) - {_UNTOUCHED_SCRIPT_KEYS.get(os_type)}
    backups: Dict[str, str] = {}
    absent: Set[str] = set()
    for item in items:
        key = item['key']
        if key == RESCUE_ABSENT_KEYS_KEY:
            absent = parse_absent_keys(item.get('value')) & RESCUE_ADDED_KEYS
        elif (key.startswith(RESCUE_BACKUP_PREFIX)
              and key[len(RESCUE_BACKUP_PREFIX):] in RESCUE_BACKED_UP_KEYS):
            backups[key[len(RESCUE_BACKUP_PREFIX):]] = item['value']

    result: Dict[str, str] = {}
    for item in items:
        key = item['key']
        value = item['value']

        if key in strip or key in RESCUE_BACKUP_RECORD_KEYS:
            continue
        if (key.startswith(RESCUE_BACKUP_PREFIX)
                and key[len(RESCUE_BACKUP_PREFIX):] in RESCUE_BACKED_UP_KEYS):
            original_key = key[len(RESCUE_BACKUP_PREFIX):]
            result[original_key] = value
            _logger.debug("  Restoring '%s' as '%s'", key, original_key)
        elif key in backups:
            # The backup holds the pre-rescue value; rescue's value is dropped.
            continue
        elif key in absent:
            _logger.debug("  Removing '%s' (added by rescue)", key)
        else:
            result[key] = value

    return [{'key': k, 'value': v} for k, v in result.items()]


def _changed_keys(before: List[Dict[str, str]],
                  after: List[Dict[str, str]]) -> Set[str]:
    """The keys that are added, removed or have another value in `after`."""
    old = {item['key']: item.get('value') for item in before}
    new = {item['key']: item.get('value') for item in after}
    return {key for key in old.keys() | new.keys()
            if key not in old or key not in new or old[key] != new[key]}


class SetMetadataOperation(BaseOperation):
    """Operation that sets instance metadata.

    Uses the current metadata fingerprint to update the VM's metadata. On
    success, stores the previous metadata to enable rollback.
    """

    @property
    def name(self) -> str:
        """Display name for this operation.

        Returns:
            str: Human-friendly operation name.
        """
        return "Set Metadata"

    def execute(self, vm_name: str, metadata_items: list, preserve_existing: bool = True,
                tracking_label: str = None,
                record_keys: Iterable[str] = (),
                saved_with: Optional[Callable[[dict], List[Dict[str, str]]]] = None
                ) -> OperationResult:
        """
        Set metadata on the specified VM instance, preserving existing metadata.

        When preserve_existing=True (default):
        - Existing metadata keys are preserved
        - Conflicting keys (e.g., startup-script) are backed up with prefix
        - Backed up keys can be restored later using restore_backup_keys()

        Args:
            vm_name (str): Name of the VM instance.
            metadata_items (list): List of metadata items as dictionaries of
                form {'key': str, 'value': str}.
            preserve_existing (bool): If True, merge with existing metadata
                and backup conflicting keys. Default True.
            tracking_label (str): Tracking label for usage analytics.
                Format: '{operation_type}-{action_group}-{action_detail}'
                Example: 'rescue-meta-set-rescue-keys'
            record_keys (iterable): Keys whose current state is recorded so
                restore puts it back.
            saved_with (callable, optional): Called with the rollback data
                before the request is made; the items it returns are written
                in the same request.

        Returns:
            OperationResult: Result including `rollback_data` with `vm_name`,
            `original_metadata` and `changed_keys` for restoration.
        """

        self._log_debug(f"Executing {self.name} for {vm_name}")
        self._log_debug(f"  Setting {len(metadata_items)} metadata items (preserve_existing={preserve_existing})")
        if tracking_label:
            self._log_debug(f"  Operation tracking: {tracking_label}")

        try:
            # Get current metadata for rollback
            vm = self.compute.instances().get(
                project=self.project,
                zone=self.zone,
                instance=vm_name
            ).execute()

            original_metadata = vm.get('metadata', {})
            fingerprint = original_metadata.get('fingerprint')
            original_items = original_metadata.get('items', [])

            self._log_debug(f"Original metadata has {len(original_items)} items")

            if preserve_existing:
                # Build final metadata: existing + backup conflicting + new items
                final_items = self._merge_with_backup(original_items, metadata_items,
                                                      record_keys)
            else:
                final_items = metadata_items

            if preserve_existing and any(item['key'] == RESCUE_MODE_KEY
                                         for item in original_items):
                # An earlier attempt of this rescue already set its keys, so
                # this is not the state a rollback has to go back to.
                original_items = restore_pre_rescue_items(original_items)
                original_metadata = {**original_metadata, 'items': original_items}

            changed_keys = _changed_keys(original_items, final_items)
            if preserve_existing:
                # Also when the value is the same now: the rescue owns these
                # keys until it ends (reset-windows-password changes
                # windows-keys later on, for example).
                changed_keys.update(item['key'] for item in metadata_items)
                changed_keys.update(record_keys)
            rollback_data = {
                'vm_name': vm_name,
                'original_metadata': original_metadata,
                'changed_keys': sorted(changed_keys)
            }
            extra_items = saved_with(rollback_data) if saved_with else []
            if extra_items:
                extra_keys = {item['key'] for item in extra_items}
                final_items = [item for item in final_items
                               if item['key'] not in extra_keys] + extra_items

            # Set new metadata
            new_metadata = {
                'fingerprint': fingerprint,
                'items': final_items
            }

            # Use custom compute client with unique User-Agent if tracking_label provided (for tracking)
            if tracking_label:
                compute = self._create_tracked_client(tracking_label)
            else:
                compute = self.compute

            operation = compute.instances().setMetadata(
                requestId=str(uuid4()),
                project=self.project,
                zone=self.zone,
                instance=vm_name,
                body=new_metadata
            ).execute()

            # Wait for operation to complete
            if not self._wait_for_operation(operation):
                error_detail = METADATA_SET_FAILED.format(
                    vm_name=vm_name,
                    zone=self.zone,
                    project=self.project
                )
                self._log_debug(error_detail)
                return OperationResult(
                    operation_name=self.name,
                    success=False,
                    message="Timeout waiting for metadata operation",
                    error=error_detail
                )

            self._log_debug("Metadata set")

            return OperationResult(
                operation_name=self.name,
                success=True,
                message=f"Metadata set ({len(final_items)} items)",
                rollback_data=rollback_data
            )

        except Exception as e:
            error_msg = extract_error_message(e)
            suggestion = get_error_suggestion(error_msg, operation='set_metadata')
            if suggestion:
                error_detail = suggestion.format(
                    vm_name=vm_name,
                    zone=self.zone,
                    project=self.project
                )
            else:
                error_detail = f"Failed to set metadata: {error_msg}"
            self._log_debug(error_detail)
            return OperationResult(
                operation_name=self.name,
                success=False,
                message=f"Failed to set metadata: {error_msg}",
                error=error_detail
            )

    def _merge_with_backup(self, original_items: list, new_items: list,
                           record_keys: Iterable[str] = ()) -> list:
        """
        Merge new metadata items with existing ones, backing up conflicts.

        For keys that exist in both original and new items:
        - If it's a conflict key (like startup-script), backup original with prefix
        - Then set the new value

        Args:
            original_items: Existing metadata items from VM
            new_items: New items to set (rescue metadata)
            record_keys: Keys rescue does not set whose current state
                (value or absence) is recorded so restore puts it back.

        Returns:
            List of merged metadata items with backups
        """
        # Get keys we're about to set
        new_keys = {item['key'] for item in new_items}
        original_keys = {item['key'] for item in original_items}

        # Records left by an earlier attempt of this rescue (resumed session)
        # describe the true pre-rescue state; never overwrite them with the
        # value that attempt itself set.
        absent_keys: Set[str] = set()
        for item in original_items:
            if item['key'] == RESCUE_ABSENT_KEYS_KEY:
                absent_keys = parse_absent_keys(item.get('value'))

        # rescue-mode is written in the same setMetadata call as the rescue
        # startup script, and validation refuses to start a new rescue while
        # it is present. Seeing it here means an earlier attempt of this
        # session already replaced the conflict keys (an interrupt landed
        # after the metadata call but before the checkpoint recorded it), so
        # their current values are rescue's own script, not the user's (#213).
        rescue_already_applied = RESCUE_MODE_KEY in original_keys

        # Build result starting with original items
        result = {}

        for item in original_items:
            key = item['key']
            value = item['value']

            # Skip if this is already a backup key (don't double-backup)
            if key.startswith(RESCUE_BACKUP_PREFIX):
                result[key] = value
                continue

            # Check if this key will be overwritten by new items
            if key in new_keys and key in RESCUE_CONFLICT_KEYS:
                backup_key = f"{RESCUE_BACKUP_PREFIX}{key}"
                if backup_key in original_keys:
                    # An existing backup holds the pre-rescue value; the
                    # current value is the one rescue set (#213).
                    self._log_debug(f"  '{backup_key}' already exists, keeping existing backup")
                elif rescue_already_applied:
                    # The key did not exist before rescue; the current value
                    # is rescue's script and must not become a "backup" that
                    # restore would put back.
                    self._log_debug(f"  '{key}' was set by an earlier attempt of this rescue, not backing it up")
                else:
                    result[backup_key] = value
                    self._log_debug(f"  Backing up '{key}' as '{backup_key}'")
            elif key in new_keys and key in RESCUE_RESTORABLE_KEYS:
                backup_key = f"{RESCUE_BACKUP_PREFIX}{key}"
                if key in absent_keys or backup_key in original_keys:
                    self._log_debug(f"  '{key}' already recorded, keeping existing record")
                else:
                    result[backup_key] = value
                    self._log_debug(f"  Backing up '{key}' as '{backup_key}'")
            elif key in RESCUE_SUPPRESSED_KEYS:
                # Not run by the rescue OS: back it up and leave it out.
                backup_key = f"{RESCUE_BACKUP_PREFIX}{key}"
                if backup_key in original_keys:
                    self._log_debug(f"  '{backup_key}' already exists, keeping existing backup")
                else:
                    result[backup_key] = value
                    self._log_debug(f"  Backing up '{key}' as '{backup_key}' (paused during rescue)")
            elif key not in new_keys:
                # Keep original key as-is (not being overwritten)
                result[key] = value
                backup_key = f"{RESCUE_BACKUP_PREFIX}{key}"
                if (key in record_keys and key not in absent_keys
                        and backup_key not in original_keys):
                    result[backup_key] = value
                    self._log_debug(f"  Recording '{key}' as '{backup_key}'")

        # Record restorable keys that rescue is adding, so restore removes them
        for key in RESCUE_RESTORABLE_KEYS:
            if key in new_keys and key not in original_keys:
                absent_keys.add(key)
        for key in record_keys:
            if (key not in original_keys
                    and f"{RESCUE_BACKUP_PREFIX}{key}" not in original_keys):
                absent_keys.add(key)
        if absent_keys:
            result[RESCUE_ABSENT_KEYS_KEY] = ','.join(sorted(absent_keys))
            self._log_debug(f"  Recording keys added by rescue: {result[RESCUE_ABSENT_KEYS_KEY]}")

        # Add all new items
        for item in new_items:
            result[item['key']] = item['value']

        # Convert back to list format
        return [{'key': k, 'value': v} for k, v in result.items()]

    def rollback(self, rollback_data: dict,
                 tracking_label: Optional[str] = None) -> bool:
        """
        Undo the metadata change made by `execute()`.

        Only the keys that `execute()` changed get their earlier value back
        (or are removed again); keys that were added or edited since then,
        such as a new SSH key, stay as they are now.

        Args:
            rollback_data (dict): Data from `execute()` including `vm_name`,
                `original_metadata` and `changed_keys`. Without
                `changed_keys` (saved by an older version) all of the
                original metadata is written back.
            tracking_label (str, optional): User-Agent for the rollback's
                API call (see BaseOperation.rollback).

        Returns:
            bool: True if rollback succeeded; False otherwise.

        Raises:
            None
        """

        try:
            vm_name = rollback_data['vm_name']
            original_metadata = rollback_data['original_metadata']

            self._log_debug(f"Rolling back {self.name}: restoring metadata")
            self._log_info(f"  Restoring original metadata...")

            # Get current metadata and fingerprint (needed for setMetadata)
            vm = self.compute.instances().get(
                project=self.project,
                zone=self.zone,
                instance=vm_name
            ).execute()

            current_metadata = vm.get('metadata', {})
            items = original_metadata.get('items', [])
            if 'changed_keys' in rollback_data:
                # The saved progress changes along with the metadata.
                undo = {*rollback_data['changed_keys'], CHECKPOINT_KEY}
                items = (
                    [item for item in current_metadata.get('items', [])
                     if item['key'] not in undo]
                    + [item for item in items if item['key'] in undo])

            # Keep rollback intent until all undo steps have finished. Otherwise
            # restoring metadata can re-enable Continue after a later failure.
            current_items = current_metadata.get('items', [])
            for item in current_items if isinstance(current_items, list) else []:
                if item.get('key') != CHECKPOINT_KEY:
                    continue
                try:
                    rolling_back = json.loads(item.get('value', '')).get(
                        'context', {}).get('rollback_started', False)
                except (ValueError, TypeError, AttributeError):
                    rolling_back = False
                if rolling_back:
                    items = [entry for entry in items
                             if entry.get('key') != CHECKPOINT_KEY] + [item]
                break

            restore_metadata = {
                'fingerprint': current_metadata.get('fingerprint'),
                'items': items
            }

            compute = self._rollback_client(tracking_label)
            operation = compute.instances().setMetadata(
                requestId=str(uuid4()),
                project=self.project,
                zone=self.zone,
                instance=vm_name,
                body=restore_metadata
            ).execute()

            # Wait for operation to complete; a failed operation must not
            # be reported as rolled back.
            if not self._wait_for_operation(operation):
                self._log_error(f"Rollback failed: {self.name} did not complete")
                return False

            self._log_info(f"  [OK] Metadata restored")
            return True

        except Exception as e:
            self._log_error(f"Rollback failed: {str(e)}")
            return False
