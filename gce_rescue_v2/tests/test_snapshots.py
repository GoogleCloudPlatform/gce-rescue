"""Tests for the names of safety snapshots and the search for them."""

import re
from unittest.mock import Mock

import pytest

from gce_rescue_v2.utils.snapshots import (
    find_safety_snapshots,
    safety_snapshot_prefix,
)

TIMESTAMP = '1700000000'


@pytest.mark.parametrize('disk', ['web', 'd' * 41])
def test_disk_name_that_fits_is_used_as_it_is(disk):
    assert safety_snapshot_prefix(disk) == f'pre-rescue-{disk}-'


@pytest.mark.parametrize('length', [41, 42, 62, 63])
def test_snapshot_name_is_valid_for_compute_engine(length):
    name = safety_snapshot_prefix('d' * length) + TIMESTAMP
    assert len(name) == 63
    assert re.fullmatch(r'[a-z]([-a-z0-9]*[a-z0-9])?', name)


def test_long_names_with_the_same_beginning_differ():
    first, second = 'd' * 62 + '1', 'd' * 62 + '2'
    assert safety_snapshot_prefix(first) != safety_snapshot_prefix(second)


def _snapshot(name, disk=None, created='', zone='z'):
    item = {'name': name, 'creationTimestamp': created}
    if disk:
        item['sourceDisk'] = ('https://www.googleapis.com/compute/v1/'
                              f'projects/p/zones/{zone}/disks/{disk}')
    return item


def _find(items, disk='web'):
    compute = Mock()
    listing = compute.snapshots.return_value.list
    # The API leaves `items` out when there is nothing to list.
    response = {'items': items} if items else {}
    listing.return_value.execute.return_value = response
    found = find_safety_snapshots(compute, 'p', 'z', disk)
    listing.assert_called_once_with(
        project='p', filter=f'name:{safety_snapshot_prefix(disk)}*')
    return [s['name'] for s in found]


def test_no_snapshots():
    assert _find([]) == []


def test_newest_snapshot_is_first():
    assert _find([
        _snapshot('pre-rescue-web-1', 'web', '2026-01-01T00:00:00Z'),
        _snapshot('pre-rescue-web-3', 'web', '2026-03-01T00:00:00Z'),
        _snapshot('pre-rescue-web-2', 'web', '2026-02-01T00:00:00Z'),
    ]) == ['pre-rescue-web-3', 'pre-rescue-web-2', 'pre-rescue-web-1']


def test_snapshots_of_other_disks_are_left_out():
    assert _find([
        _snapshot('pre-rescue-web-data-1', 'web-data'),
        _snapshot('pre-rescue-web-1', 'web', zone='other'),
        _snapshot('pre-rescue-web-2', 'web'),
        _snapshot('pre-rescue-web-3'),  # the API did not say which disk
    ]) == ['pre-rescue-web-2', 'pre-rescue-web-3']


def test_all_pages_are_read():
    """The newest snapshot can be on any page (#391)."""
    compute = Mock()
    listing = compute.snapshots.return_value.list
    listing.return_value.execute.side_effect = [
        {'items': [_snapshot('pre-rescue-web-1', 'web',
                             '2026-01-01T00:00:00Z'),
                   _snapshot('pre-rescue-web-data-4', 'web-data',
                             '2026-04-01T00:00:00Z')],
         'nextPageToken': 'page2'},
        # A page can be empty although more pages follow.
        {'nextPageToken': 'page3'},
        {'items': [_snapshot('pre-rescue-web-2', 'web',
                             '2026-02-01T00:00:00Z'),
                   _snapshot('pre-rescue-web-3', 'web',
                             '2026-03-01T00:00:00Z')]},
    ]
    found = find_safety_snapshots(compute, 'p', 'z', 'web')
    assert [s['name'] for s in found] == [
        'pre-rescue-web-3', 'pre-rescue-web-2', 'pre-rescue-web-1']
    query = {'project': 'p', 'filter': 'name:pre-rescue-web-*'}
    assert [c.kwargs for c in listing.call_args_list] == [
        query, {**query, 'pageToken': 'page2'},
        {**query, 'pageToken': 'page3'}]
