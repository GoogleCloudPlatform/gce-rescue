#!/bin/bash
# GCE Repair - machine ID fix script
#
# Runs after the affected disk is mounted at /mnt/sysroot. Repairs a missing,
# empty or invalid /etc/machine-id. Without it systemd uses a temporary ID or
# none, and services that need the ID fail, such as D-Bus
# (core/diagnose_rules/machine_id.yaml):
#
#   1. Generates a new ID with systemd-machine-id-setup. The tool keeps the ID
#      of /var/lib/dbus/machine-id when that is a regular file with a valid
#      one, so the system keeps its identity where possible.
#   2. Points /var/lib/dbus/machine-id, if present, to /etc/machine-id, unless
#      both already hold the same ID.
#   3. Labels what it created when the system uses SELinux.
#
# systemd-machine-id-setup exits with 0 but changes nothing when the file
# holds "uninitialized" or only zeros, so the file is emptied first and its
# content is checked afterwards.
#
# Safety rules:
#   - A valid /etc/machine-id is never changed.
#   - Replaced files are kept in /var/backups/gce-rescue/ on the root
#     filesystem, or in /etc when a part of that path is a symlink.
#   - /etc/machine-id is put back when no valid ID could be generated. A valid
#     new ID is kept, also when the D-Bus file cannot be linked to it.
#   - Symlinks on the affected disk are never followed: an absolute one would
#     lead to the rescue VM, to its machine ID or to its disk, which is
#     deleted at the end.
#
# All logic lives in functions prefixed machine_id_ (fix scripts share one
# shell, so names must not collide). The script never calls 'exit': later
# fix scripts and the completion signal must still run.
#
# setfiles runs inside the target through the shared chroot helper:
# gce-rescue-requires: chroot

SYSROOT="/mnt/sysroot"
LOGFILE="${LOGFILE:-/var/log/gce-rescue.log}"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] [REPAIR] $1" | tee -a "$LOGFILE" >&2
}

repair_line() {
    echo "GCE-REPAIR-LINE:$1" >&2
    log "$1"
}

repair_result() {
    echo "GCE-REPAIR-RESULT:$1" >&2
    log "Repair result: $1"
}

MACHINE_ID_FILE="/etc/machine-id"
MACHINE_ID_DBUS_FILE="/var/lib/dbus/machine-id"

# Whether a regular file (path inside the target) holds a valid machine ID:
# 32 hexadecimal digits that are not all zero.
machine_id_valid() {
    local file="$SYSROOT$1" id
    [ -f "$file" ] && [ ! -L "$file" ] || return 1
    id=$(head -c 64 "$file" 2>/dev/null | tr -d '\0')
    [[ "$id" =~ ^[0-9a-fA-F]{32}$ ]] && [[ "$id" =~ [1-9a-fA-F] ]]
}

# Whether one of the paths (inside the target) is a symlink.
machine_id_any_symlink() {
    local path
    for path in "$@"; do
        [ -L "$SYSROOT$path" ] && return 0
    done
    return 1
}

# Copies a file or symlink (path inside the target) to the backup directory.
machine_id_backup() {
    mkdir -p "$SYSROOT$MACHINE_ID_BACKUP_DIR" \
        && cp -a "$SYSROOT$1" "$SYSROOT$MACHINE_ID_BACKUP_DIR/$2"
}

# Puts /etc/machine-id back as it was. A regular file is written in place, so
# that it keeps its SELinux label.
machine_id_restore() {
    local file="$SYSROOT$MACHINE_ID_FILE"
    local backup="$SYSROOT$MACHINE_ID_BACKUP_DIR/etc-machine-id"
    case "$1" in
        file) cat "$backup" > "$file" ;;
        symlink) rm -f "$file" && cp -a "$backup" "$file" ;;
        missing) rm -f "$file" ;;
    esac
}

# Repairs /etc/machine-id. Sets MACHINE_ID_ERROR on failure.
machine_id_regenerate() {
    local file="$SYSROOT$MACHINE_ID_FILE" state out
    if [ -L "$file" ]; then
        state="symlink"
    elif [ -f "$file" ]; then
        state="file"
    elif [ -e "$file" ]; then
        MACHINE_ID_ERROR="$MACHINE_ID_FILE is not a regular file"
        return 1
    else
        state="missing"
    fi

    if [ "$state" != missing ] \
            && ! machine_id_backup "$MACHINE_ID_FILE" etc-machine-id; then
        MACHINE_ID_ERROR="could not back up $MACHINE_ID_FILE to $MACHINE_ID_BACKUP_DIR"
        return 1
    fi
    case "$state" in
        symlink) rm -f "$file" ;;
        file) : > "$file" ;;
    esac

    out=$(systemd-machine-id-setup --root="$SYSROOT" 2>&1)
    log "systemd-machine-id-setup (exit code $?): $out"
    if ! machine_id_valid "$MACHINE_ID_FILE"; then
        machine_id_restore "$state" \
            || log "WARNING: could not put $MACHINE_ID_FILE back"
        MACHINE_ID_ERROR="systemd-machine-id-setup did not write a valid $MACHINE_ID_FILE"
        return 1
    fi
    chmod 0444 "$file"
    [ "$state" = file ] || MACHINE_ID_CREATED="$MACHINE_ID_FILE"
    case "$state" in
        missing) state="was missing" ;;
        symlink) state="was a symlink" ;;
        *) state="was empty or invalid" ;;
    esac
    repair_line "[FIXED] machine_id: Regenerated $MACHINE_ID_FILE ($state)"
}

# Links the D-Bus machine ID to /etc/machine-id. Returns 2 when there is
# nothing to do, 1 on failure (MACHINE_ID_ERROR).
machine_id_link_dbus() {
    local file="$SYSROOT$MACHINE_ID_DBUS_FILE"
    if machine_id_any_symlink /var /var/lib /var/lib/dbus; then
        log "A folder of $MACHINE_ID_DBUS_FILE is a symlink; not checked"
        return 2
    fi
    if [ -L "$file" ]; then
        case "$(readlink "$file")" in
            /etc/machine-id|../../../etc/machine-id) return 2 ;;
        esac
    elif [ ! -e "$file" ]; then
        return 2
    elif [ ! -f "$file" ]; then
        MACHINE_ID_ERROR="$MACHINE_ID_DBUS_FILE is not a regular file"
        return 1
    elif machine_id_valid "$MACHINE_ID_DBUS_FILE" \
            && [ "$(cat "$file")" = "$(cat "$SYSROOT$MACHINE_ID_FILE")" ]; then
        return 2
    fi

    if ! machine_id_backup "$MACHINE_ID_DBUS_FILE" dbus-machine-id; then
        MACHINE_ID_ERROR="could not back up $MACHINE_ID_DBUS_FILE to $MACHINE_ID_BACKUP_DIR"
        return 1
    fi
    if ! ln -sfn "$MACHINE_ID_FILE" "$file"; then
        MACHINE_ID_ERROR="could not link $MACHINE_ID_DBUS_FILE to $MACHINE_ID_FILE"
        return 1
    fi
    MACHINE_ID_CREATED="$MACHINE_ID_CREATED $MACHINE_ID_DBUS_FILE"
    repair_line "[FIXED] machine_id: Linked $MACHINE_ID_DBUS_FILE to $MACHINE_ID_FILE"
}

# Files created from the rescue VM have no SELinux label, and an enforcing
# system may deny access to them. Best effort: the ID itself is repaired.
machine_id_label() {
    local config="$SYSROOT/etc/selinux/config" type contexts
    [ -n "$MACHINE_ID_CREATED" ] && [ -f "$config" ] || return 0
    grep -qE '^[[:space:]]*SELINUX=disabled' "$config" && return 0
    type=$(sed -n 's/^[[:space:]]*SELINUXTYPE=\([A-Za-z0-9_-]*\).*/\1/p' "$config" | tail -1)
    contexts="/etc/selinux/${type:-targeted}/contexts/files/file_contexts"
    [ -f "$SYSROOT$contexts" ] || return 0
    if chroot_enter --no-dns; then
        # Unquoted on purpose: a list of fixed paths without spaces.
        # shellcheck disable=SC2086
        if chroot_run 60 setfiles -F "$contexts" $MACHINE_ID_CREATED; then
            chroot_leave
            return 0
        fi
        chroot_leave
    fi
    repair_line "[INFO] machine_id: Could not set the SELinux label of the new files; if access to them is denied, run in the VM: sudo restorecon -v ${MACHINE_ID_CREATED# }"
}

machine_id_repair() {
    local fixes=0 stamp
    stamp=$(date '+%Y%m%d-%H%M%S')
    MACHINE_ID_ERROR=""
    MACHINE_ID_CREATED=""
    MACHINE_ID_BACKUP_DIR="/var/backups/gce-rescue/machine-id-$stamp"
    if machine_id_any_symlink /var /var/backups /var/backups/gce-rescue; then
        MACHINE_ID_BACKUP_DIR="/etc/gce-rescue-backup-machine-id-$stamp"
    fi

    if ! mountpoint -q "$SYSROOT"; then
        repair_result "FAILED:sysroot not mounted at $SYSROOT"
        return
    fi
    if [ ! -d "$SYSROOT/etc" ] || [ -L "$SYSROOT/etc" ]; then
        repair_result "FAILED:no /etc directory on the mounted partition"
        return
    fi

    if machine_id_valid "$MACHINE_ID_FILE"; then
        log "$MACHINE_ID_FILE is valid; left unchanged"
    elif machine_id_regenerate; then
        fixes=$((fixes + 1))
    else
        repair_result "FAILED:$MACHINE_ID_ERROR"
        return
    fi

    machine_id_link_dbus
    case $? in
        0) fixes=$((fixes + 1)) ;;
        1)
            machine_id_label
            [ "$fixes" -eq 0 ] \
                || MACHINE_ID_ERROR="$MACHINE_ID_FILE was regenerated, but $MACHINE_ID_ERROR"
            repair_result "FAILED:$MACHINE_ID_ERROR"
            return
            ;;
    esac
    machine_id_label

    if [ "$fixes" -gt 0 ]; then
        repair_result "SUCCESS:$fixes"
    else
        repair_result "NO_ISSUES:0"
    fi
}

log "=== machine_id repair started ==="
machine_id_repair

# Copy full log to affected disk so it survives restore
if machine_id_any_symlink /var /var/log /var/log/gce-repair.log; then
    log "The path of /var/log/gce-repair.log has a symlink; log not copied"
else
    cp "$LOGFILE" "$SYSROOT/var/log/gce-repair.log" 2>/dev/null || true
fi
