"""Tests for org-policy image pre-flight (issue #122, Layer 1)."""

from unittest.mock import Mock

import pytest

from gce_rescue_v2.cli import preflight


def _vm(os_type='linux', arch='x86_64'):
    """Minimal vm_info for OS/arch detection."""
    if os_type == 'windows':
        return {'disks': [{'boot': True,
                           'licenses': ['projects/windows-cloud/global/licenses/windows-server-2022']}]}
    disks = [{'boot': True, 'licenses': ['projects/debian-cloud/global/licenses/debian-12']}]
    vm = {'disks': disks}
    if arch == 'arm64':
        vm['disks'][0]['architecture'] = 'ARM64'
    return vm


@pytest.mark.parametrize('script, linux, windows', [
    ('fix.sh', True, False),
    ('dir.ps1/FIX.SH', True, False),
    ('fix.ps1', False, True),
    ('fix', True, True),
    ('fix.txt', True, True),
    (None, True, True),
])
def test_fix_script_must_match_the_os(script, linux, windows):
    assert (preflight.check_fix_script_os(_vm(), script) is None) == linux
    assert (preflight.check_fix_script_os(_vm('windows'), script)
            is None) == windows


class TestResolveRescueImageProject:
    def test_linux_default(self):
        assert preflight.resolve_rescue_image_project(_vm('linux')) == 'debian-cloud'

    def test_windows_default(self):
        assert preflight.resolve_rescue_image_project(_vm('windows')) == 'windows-cloud'

    def test_custom_image_url_parsed(self):
        url = 'projects/my-proj/global/images/family/my-fam'
        assert preflight.resolve_rescue_image_project(_vm(), rescue_image_url=url) == 'my-proj'

    def test_unparseable_url_returns_empty(self):
        assert preflight.resolve_rescue_image_project(_vm(), rescue_image_url='garbage') == ''


class TestCheckImageOrgPolicy:
    def _patch_policy(self, monkeypatch, policy):
        """Make the policy fetch return `policy` (None simulates unreadable)."""
        monkeypatch.setattr(preflight, '_fetch_trusted_image_policy',
                            lambda compute, project: policy)

    def test_blocked_when_not_in_allowed(self, monkeypatch):
        self._patch_policy(monkeypatch, {'listPolicy': {'allowedValues': ['projects/gokulr']}})
        err = preflight.check_image_org_policy(Mock(), 'gokulr', 'debian-cloud', command='rescue')
        assert err is not None
        assert '--rescue-image' in err
        assert 'debian-cloud' in err

    def test_example_uses_first_allowed_project(self, monkeypatch):
        # The suggested --rescue-image example should reference a real allowed
        # project, not the generic PROJECT placeholder.
        self._patch_policy(monkeypatch, {'listPolicy': {'allowedValues': ['projects/my-approved']}})
        err = preflight.check_image_org_policy(Mock(), 'gokulr', 'debian-cloud')
        assert 'projects/my-approved/global/images/IMAGE' in err

    def test_allowed_when_in_allowed(self, monkeypatch):
        self._patch_policy(monkeypatch, {'listPolicy': {'allowedValues': ['projects/debian-cloud']}})
        assert preflight.check_image_org_policy(Mock(), 'gokulr', 'debian-cloud') is None

    def test_all_values_allow(self, monkeypatch):
        self._patch_policy(monkeypatch, {'listPolicy': {'allValues': 'ALLOW'}})
        assert preflight.check_image_org_policy(Mock(), 'gokulr', 'debian-cloud') is None

    def test_denied_values(self, monkeypatch):
        self._patch_policy(monkeypatch, {'listPolicy': {'deniedValues': ['projects/debian-cloud']}})
        err = preflight.check_image_org_policy(Mock(), 'gokulr', 'debian-cloud')
        assert err is not None

    def test_fail_open_on_read_error(self, monkeypatch):
        # _fetch returns None when the policy can't be read -> must NOT block
        self._patch_policy(monkeypatch, None)
        assert preflight.check_image_org_policy(Mock(), 'gokulr', 'debian-cloud') is None

    def test_empty_image_project_skips(self):
        assert preflight.check_image_org_policy(Mock(), 'gokulr', '') is None

    def test_own_project_not_blocked_by_allowed_values(self, monkeypatch):
        # The policy does not restrict images in the VM's own project, so an
        # allowed list that names another project must not block it.
        self._patch_policy(monkeypatch, {'listPolicy': {'allowedValues': ['projects/other']}})
        assert preflight.check_image_org_policy(Mock(), 'gokulr', 'gokulr') is None

    def test_own_project_not_blocked_by_all_values_deny(self, monkeypatch):
        self._patch_policy(monkeypatch, {'listPolicy': {'allValues': 'DENY'}})
        assert preflight.check_image_org_policy(Mock(), 'gokulr', 'gokulr') is None

    def test_own_project_skips_policy_read(self, monkeypatch):
        def _fail(compute, project):
            raise AssertionError('policy must not be read for the own project')
        monkeypatch.setattr(preflight, '_fetch_trusted_image_policy', _fail)
        assert preflight.check_image_org_policy(Mock(), 'gokulr', 'gokulr') is None

    def test_other_project_still_blocked_by_all_values_deny(self, monkeypatch):
        self._patch_policy(monkeypatch, {'listPolicy': {'allValues': 'DENY'}})
        assert preflight.check_image_org_policy(Mock(), 'gokulr', 'other-proj') is not None

    def test_hint_includes_zone(self, monkeypatch):
        self._patch_policy(monkeypatch, {'listPolicy': {'allowedValues': ['projects/my-approved']}})
        err = preflight.check_image_org_policy(
            Mock(), 'gokulr', 'debian-cloud', command='repair',
            instance_name='vm-1', zone='us-central1-a')
        assert ('gce-rescue repair vm-1 --zone=us-central1-a --project=gokulr '
                '--rescue-image=projects/my-approved/global/images/IMAGE') in err
