#!/bin/bash
# GCE Repair - machine-id fix script
#
# Runs after the affected disk is mounted at /mnt/sysroot.
# Regenerates a missing, empty, or invalid /etc/machine-id using
# systemd-machine-id-setup --root=/mnt/sysroot, and restores the
# /var/lib/dbus/machine-id symlink if present as a stale file or broken link.

set -euo pipefail

SYSROOT="${SYSROOT:-/mnt/sysroot}"
MACHINE_ID_FILE="${SYSROOT}/etc/machine-id"
DBUS_DIR="${SYSROOT}/var/lib/dbus"
DBUS_MACHINE_ID="${DBUS_DIR}/machine-id"
BACKUP_DIR="${SYSROOT}/var/backups/gce-rescue"

if [ ! -d "${SYSROOT}/etc" ]; then
  echo "ERROR: ${SYSROOT}/etc does not exist; skipping machine-id repair." >&2
  exit 1
fi

is_valid_machine_id() {
  local file="$1"
  [ -f "${file}" ] && grep -Eq '^[0-9a-f]{32}$' "${file}"
}

if is_valid_machine_id "${MACHINE_ID_FILE}"; then
  echo "INFO: /etc/machine-id is already valid; nothing to do."
  exit 0
fi

if [ -e "${MACHINE_ID_FILE}" ] || [ -L "${MACHINE_ID_FILE}" ]; then
  mkdir -p "${BACKUP_DIR}"
  cp -a "${MACHINE_ID_FILE}" "${BACKUP_DIR}/machine-id.bak" 2>/dev/null || true
  rm -f "${MACHINE_ID_FILE}"
fi

echo "INFO: Regenerating /etc/machine-id under ${SYSROOT}."
systemd-machine-id-setup --root="${SYSROOT}"

if [ -e "${DBUS_MACHINE_ID}" ] || [ -L "${DBUS_MACHINE_ID}" ]; then
  if [ ! -L "${DBUS_MACHINE_ID}" ] || [ ! -e "${DBUS_MACHINE_ID}" ]; then
    echo "INFO: Restoring /var/lib/dbus/machine-id symlink."
    mkdir -p "${BACKUP_DIR}"
    cp -a "${DBUS_MACHINE_ID}" "${BACKUP_DIR}/dbus-machine-id.bak" 2>/dev/null || true
    rm -f "${DBUS_MACHINE_ID}"
    ln -s /etc/machine-id "${DBUS_MACHINE_ID}"
  fi
fi

echo "INFO: machine-id repair completed."
