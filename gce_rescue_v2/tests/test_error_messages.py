"""Tests for error-message suggestion mapping (core/error_messages.py)."""

from gce_rescue_v2.core import error_messages
from gce_rescue_v2.core.error_messages import (
    ErrorSuggestion,
    get_error_suggestion,
    TRUSTED_IMAGE_BLOCKED,
    PERMISSION_DENIED,
    MACHINE_TYPE_CHANGE_FAILED,
    DISK_ATTACH_FAILED,
    DISK_CREATE_FAILED,
    DISK_NAME_EXISTS,
    VM_START_QUOTA_EXCEEDED,
    VM_NOT_FOUND,
)


class TestTrustedImagePolicyMapping:
    """Issue #122: trustedImageProjects org-policy errors get an actionable message."""

    def test_matches_constraint_violation(self):
        err = ("Constraint constraints/compute.trustedImageProjects violated for"
               " projects/my-proj. Image projects/debian-cloud/global/images/family/"
               "debian-12 is not in the trusted image projects list.")
        assert get_error_suggestion(err, operation='create_disk') is TRUSTED_IMAGE_BLOCKED

    def test_matches_trusted_image_phrase(self):
        err = "Image is not from a trusted image project."
        assert get_error_suggestion(err) is TRUSTED_IMAGE_BLOCKED

    def test_wins_over_permission_match(self):
        """A 403/forbidden-flavored policy error still maps to the policy hint."""
        err = ("403 Forbidden: Constraint constraints/compute.trustedImageProjects"
               " violated.")
        assert get_error_suggestion(err, operation='create_disk') is TRUSTED_IMAGE_BLOCKED

    def test_formatted_message_points_at_rescue_image(self):
        out = TRUSTED_IMAGE_BLOCKED.format(
            vm_name='vm-1', zone='us-central1-a', project='my-proj'
        )
        assert '--rescue-image' in out
        assert 'trustedImageProjects' in out

    def test_plain_permission_error_unaffected(self):
        """A normal permission error still maps to PERMISSION_DENIED (no regression)."""
        assert get_error_suggestion("Permission denied", operation='create_disk') is PERMISSION_DENIED


class TestMachineTypeChangeMapping:
    """Issue #204: machine type change errors are not reported as disk errors."""

    def test_cpu_quota(self):
        err = "Quota 'CPUS' exceeded. Limit: 24.0 in region us-central1."
        assert (get_error_suggestion(err, operation='set_machine_type')
                is MACHINE_TYPE_CHANGE_FAILED)

    def test_cpu_quota_at_start(self):
        err = "Quota 'CPUS' exceeded. Limit: 24.0 in region us-central1."
        suggestion = get_error_suggestion(err, operation='start_vm')
        assert suggestion is VM_START_QUOTA_EXCEEDED
        assert err in suggestion.format(vm_name='vm-1', api_error=err)

    def test_unknown_machine_type(self):
        err = ("The resource 'projects/p/zones/us-central1-a/machineTypes/"
               "e2-huge' was not found")
        assert (get_error_suggestion(err, operation='set_machine_type')
                is MACHINE_TYPE_CHANGE_FAILED)

    def test_missing_vm_still_maps_to_vm_not_found(self):
        err = "The resource 'projects/p/zones/z/instances/vm-1' was not found"
        assert get_error_suggestion(err, operation='set_machine_type') is VM_NOT_FOUND

    def test_other_operations_unaffected(self):
        err = "Quota 'CPUS' exceeded. Limit: 24.0 in region us-central1."
        assert get_error_suggestion(err, operation='create_disk') is DISK_CREATE_FAILED


class TestDiskNameExists:
    """Issue #378: a failed disk creation is not reported as a failed attach."""

    ERR = ("The resource 'projects/p/zones/z/disks/rescue-disk-1763370950403123'"
           " already exists")

    def test_create_disk(self):
        assert get_error_suggestion(self.ERR, operation='create_disk') is DISK_NAME_EXISTS

    def test_attach_is_unaffected(self):
        err = "The disk resource 'projects/p/zones/z/disks/d' is already attached"
        assert get_error_suggestion(err, operation='attach_disk') is DISK_ATTACH_FAILED

    def test_digits_of_a_disk_name_are_not_a_status(self):
        for digits in ('403', '404'):
            err = (f"The disk resource 'projects/p/zones/z/disks/rescue-disk-"
                   f"1763370950{digits}123' is already being used")
            assert get_error_suggestion(err, operation='attach_disk') is None
        assert (get_error_suggestion('<HttpError 403 when requesting x>')
                is PERMISSION_DENIED)
        assert get_error_suggestion('<HttpError 404 when requesting x>') is VM_NOT_FOUND

    def test_shows_the_message_of_the_api(self):
        out = DISK_NAME_EXISTS.format(
            zone='z', project='p', disk_name='d', api_error=self.ERR)
        assert self.ERR in out


def test_every_command_names_the_project():
    """Without --project, gcloud would use the project of its own config."""
    commands = [command for value in vars(error_messages).values()
                if isinstance(value, ErrorSuggestion)
                for command in value.commands
                if command.startswith(('gcloud compute', 'gce-rescue'))]
    assert commands
    assert [c for c in commands if '--project={project}' not in c] == []
