"""Machine type sizing for the oom repair.

Picks the next larger machine type for a VM that runs out of memory. The
candidates come from machineTypes.list for the VM's zone, so only types
that exist there are proposed.
"""

import re
from typing import Any, Dict, List, Optional

# f1-micro and g1-small are the shared-core types of the N1 series.
_SHARED_CORE_SERIES = {'f1': 'n1', 'g1': 'n1'}

_NAME_RE = re.compile(r'[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?')
_VCPU_COUNT_RE = re.compile(r'-\d+')

# Accelerator-optimized series (A2, A3, A4, A4X, G2, G4). g1-small is N1.
_ACCELERATOR_SERIES_RE = re.compile(r'(?:a\d+x?|g[2-9])')


def machine_type_name(machine_type: str) -> str:
    """Return the short name of a machine type given as a name or a URL."""
    return machine_type.rstrip('/').split('/')[-1]


def is_valid_name(name: str) -> bool:
    """Whether the API accepts the text as the name of a machine type."""
    return bool(_NAME_RE.fullmatch(name))


def _series(name: str) -> str:
    series = name.split('-', 1)[0]
    return _SHARED_CORE_SERIES.get(series, series)


def _shape(name: str) -> Optional[str]:
    """Return the name with its vCPU count masked, or None for shared-core.

    e2-standard-4 -> e2-standard-#, c3-standard-4-lssd -> c3-standard-#-lssd.
    Two types with the same shape only differ in size.
    """
    if not _VCPU_COUNT_RE.search(name):
        return None
    return _VCPU_COUNT_RE.sub('-#', name, count=1)


def _is_available(machine_type: Dict[str, Any]) -> bool:
    return not machine_type.get('deprecated', {}).get('state')


def in_place_change_blocker(machine_type: Dict[str, Any]) -> Optional[str]:
    """Return why a machine type cannot be used in an in-place change.

    Compute Engine documents these exclusions for changing the machine type
    of a stopped VM. They apply to the current type and to the new one.

    Args:
        machine_type: A machineTypes item; only 'name' is required.
    """
    name = machine_type.get('name', '')
    if 'metal' in name.split('-'):
        return f"{name} is a bare metal machine type"
    if _ACCELERATOR_SERIES_RE.fullmatch(_series(name)):
        return f"{name} is an accelerator-optimized machine type"
    if name.endswith('lssd') or machine_type.get('bundledLocalSsds'):
        return f"{name} includes Local SSD"
    return None


def next_larger_machine_type(
    current: str, machine_types: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Return the smallest machine type with more memory than the current one.

    Types that do not support an in-place change are never proposed. The
    proposal stays in the same series and shape (e2-standard-2 ->
    e2-standard-4, n2-highmem-4 -> n2-highmem-8). A shared-core type moves
    to the next shared-core type, then to the smallest standard type of its
    series (e2-medium -> e2-standard-2, g1-small -> n1-standard-1).

    Args:
        current: Current machine type, as a name or a URL.
        machine_types: Items of machineTypes.list for the VM's zone.

    Returns:
        The proposed machineTypes item, or None for types missing from the
        list (custom types are never listed), types already at the
        largest size and types that do not support an in-place change.
    """
    name = machine_type_name(current)
    by_name = {mt.get('name'): mt for mt in machine_types}
    current_type = by_name.get(name)
    if current_type is None:
        return None

    series = _series(name)
    shape = _shape(name)

    def same_family(candidate: str) -> bool:
        if _series(candidate) != series:
            return False
        candidate_shape = _shape(candidate)
        if shape is not None:
            return candidate_shape == shape
        return (candidate_shape is None
                or candidate_shape == f'{series}-standard-#')

    candidates = [
        mt for mt in machine_types
        if same_family(mt.get('name', ''))
        and _is_available(mt)
        and in_place_change_blocker(mt) is None
        and mt.get('memoryMb', 0) > current_type.get('memoryMb', 0)
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda mt: mt['memoryMb'])
