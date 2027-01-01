"""Tests for org-policy image pre-flight (issue #122, Layer 1)."""

from unittest.mock import MagicMock, Mock

import pytest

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

    @pytest.mark.parametrize('policy, blocked', [
        # A project in both lists is denied.
        ({'allowedValues': ['projects/debian-cloud'],
          'deniedValues': ['projects/debian-cloud']}, True),
        ({'allowedValues': ['projects/debian-cloud'],
          'deniedValues': ['projects/other']}, False),
        ({'allowedValues': ['projects/other'],
          'deniedValues': ['projects/another']}, True),
        # 'is:' means the same as no prefix.
        ({'allowedValues': ['is:projects/debian-cloud']}, False),
        ({'allowedValues': ['is:projects/other']}, True),
        ({'deniedValues': ['is:projects/debian-cloud']}, True),
        ({'deniedValues': ['is:projects/other']}, False),
        ({'allowedValues': ['projects/debian-cloud'],
          'deniedValues': ['is:projects/debian-cloud']}, True),
    ])
    def test_denied_values_and_is_prefix(self, monkeypatch, policy, blocked):
        """Both lists count, with and without the 'is:' prefix (#392)."""
        self._patch_policy(monkeypatch, {'listPolicy': policy})
        err = preflight.check_image_org_policy(
            Mock(), 'gokulr', 'debian-cloud')
        assert (err is not None) == blocked

    def test_hint_names_only_usable_projects(self, monkeypatch):
        self._patch_policy(monkeypatch, {'listPolicy': {
            'allowedValues': ['projects/debian-cloud', 'is:projects/approved'],
            'deniedValues': ['projects/debian-cloud']}})
        err = preflight.check_image_org_policy(
            Mock(), 'gokulr', 'debian-cloud')
        assert 'Allowed image projects:       projects/approved\n' in err
        assert '--rescue-image=projects/approved/global/images/IMAGE' in err

    def test_own_project_not_blocked_by_denied_values(self, monkeypatch):
        self._patch_policy(monkeypatch, {'listPolicy': {
            'allowedValues': ['projects/other'],
            'deniedValues': ['is:projects/gokulr']}})
        assert preflight.check_image_org_policy(
            Mock(), 'gokulr', 'gokulr') is None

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


class TestCheckRescueImageFirmware:
    """Runs of the commands are in test_simulated_vm.py."""

    def _check(self, features, image=None, error=None, **vm):
        compute = MagicMock()
        for call in (compute.images().get, compute.images().getFromFamily):
            call.reset_mock()
            call.return_value.execute.return_value = image
            call.return_value.execute.side_effect = error
        vm_info = {**_vm(**vm)}
        vm_info['disks'][0]['guestOsFeatures'] = [{'type': f} for f in features]
        message = preflight.check_rescue_image_firmware(
            compute, vm_info, 'p', 'z', 'vm-1', session_id='s',
            command='rescue', mode='auto')
        return message, compute.images().getFromFamily

    def test_unknown_vm_firmware_skips_the_image_lookup(self):
        message, lookup = self._check([])
        assert message is None
        lookup.assert_not_called()

    def test_unreadable_image_does_not_block(self):
        message, lookup = self._check(['GVNIC'], error=OSError('offline'))
        assert message is None
        lookup.assert_called_once()

    def test_image_without_features_does_not_block(self):
        assert self._check(['GVNIC'], image={'name': 'x'})[0] is None

    @pytest.mark.parametrize('vm, project, family', [
        ({}, 'debian-cloud', 'debian-12'),
        ({'arch': 'arm64'}, 'debian-cloud', 'debian-12-arm64'),
        ({'os_type': 'windows'}, 'windows-cloud', 'windows-2022'),
    ])
    def test_default_image_of_the_vm_is_checked(self, vm, project, family):
        image = {'guestOsFeatures': [{'type': 'UEFI_COMPATIBLE'}]}
        message, lookup = self._check(['GVNIC'], image=image, **vm)
        lookup.assert_called_once_with(project=project, family=family)
        assert 'VM boots with:    BIOS' in message
        assert f'projects/{project}/global/images/family/{family}' in message
