"""
Names of safety snapshots, and finding the ones of a disk.

Everything that creates or looks for a safety snapshot uses this module, so
that `restore` and `repair` search for the name that `rescue` gave it.
"""

import hashlib
from typing import Any, Dict, List

# Compute Engine allows 63 characters. `pre-rescue-`, a dash and a Unix time
# of 10 digits leave 41 for the disk.
_MAX_DISK_PART = 41
_HASH_LENGTH = 8


def safety_snapshot_prefix(disk_name: str) -> str:
    """Start of the names of a disk's safety snapshots; a Unix time follows.

    A disk name that does not fit is cut and gets a hash of the whole name,
    because two disks can start with the same characters.
    """
    if len(disk_name) > _MAX_DISK_PART:
        digest = hashlib.sha256(disk_name.encode()).hexdigest()[:_HASH_LENGTH]
        disk_name = f"{disk_name[:_MAX_DISK_PART - _HASH_LENGTH - 1]}-{digest}"
    return f"pre-rescue-{disk_name}-"


def find_safety_snapshots(compute, project: str, zone: str,
                          disk_name: str) -> List[Dict[str, Any]]:
    """Return the safety snapshots of a disk, the newest first.

    The name alone is not enough: `pre-rescue-web-*` also matches the
    snapshots of a disk called `web-data`.
    """
    query = {'project': project,
             'filter': f"name:{safety_snapshot_prefix(disk_name)}*"}
    items = []
    while True:
        response = compute.snapshots().list(**query).execute()
        items.extend(response.get('items', []))
        if not response.get('nextPageToken'):
            break
        query['pageToken'] = response['nextPageToken']
    disk_path = f"/zones/{zone}/disks/{disk_name}"
    snapshots = [s for s in items
                 if s.get('sourceDisk', disk_path).endswith(disk_path)]
    return sorted(snapshots, key=lambda s: s.get('creationTimestamp', ''),
                  reverse=True)
