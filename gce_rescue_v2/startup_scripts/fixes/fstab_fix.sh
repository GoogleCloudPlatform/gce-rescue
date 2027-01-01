#!/bin/bash
# GCE Repair - fstab fix script (targeted matching)
#
# Runs after disk is mounted at /mnt/sysroot.
# Only comments out fstab entries that match identifiers from REPAIR_TARGETS
# (set by the repair orchestrator based on diagnosed boot errors).
#
# This avoids false positives: secondary disk entries that are valid but
# whose disks are not attached in rescue mode are left untouched.
#
# REPAIR_TARGETS contains newline-separated identifiers extracted from serial
# console error messages, written the way fstab writes them: UUID=..., LABEL=...,
# PARTUUID=..., PARTLABEL=..., /dev/... or a mount point.

SYSROOT="/mnt/sysroot"
FSTAB="$SYSROOT/etc/fstab"
BACKUP="$SYSROOT/etc/fstab.gce-repair-backup"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] [REPAIR] $1" | tee -a "$LOGFILE"
}

repair_line() {
    echo "GCE-REPAIR-LINE:$1" >&2
    log "$1"
}

repair_result() {
    echo "GCE-REPAIR-RESULT:$1" >&2
    log "Repair result: $1"
}

# Virtual filesystem types that are always valid (no device check needed)
VIRTUAL_FS="proc sysfs tmpfs devtmpfs devpts securityfs cgroup cgroup2 pstore efivarfs bpf debugfs tracefs fusectl configfs ramfs hugetlbfs mqueue systemd-1 autofs binfmt_misc"

is_virtual_fs() {
    local fstype="$1"
    for vfs in $VIRTUAL_FS; do
        if [ "$fstype" = "$vfs" ]; then
            return 0
        fi
    done
    return 1
}

# Print a device identifier in one form, so that the different ways to write
# the same device compare equal: quotes are removed, /dev/disk/by-uuid/X becomes
# UUID=X (same for label, partuuid and partlabel), and UUIDs are lower case.
canonical_device() {
    local dev="$1"
    dev="${dev//\"/}"
    dev="${dev//\'/}"
    case "$dev" in
        /dev/disk/by-uuid/*)      dev="UUID=${dev#/dev/disk/by-uuid/}" ;;
        /dev/disk/by-label/*)     dev="LABEL=${dev#/dev/disk/by-label/}" ;;
        /dev/disk/by-partuuid/*)  dev="PARTUUID=${dev#/dev/disk/by-partuuid/}" ;;
        /dev/disk/by-partlabel/*) dev="PARTLABEL=${dev#/dev/disk/by-partlabel/}" ;;
    esac
    case "$dev" in
        UUID=*|PARTUUID=*) dev="${dev%%=*}=$(echo "${dev#*=}" | tr 'A-Z' 'a-z')" ;;
    esac
    echo "$dev"
}

# Check if an fstab entry matches any repair target
matches_target() {
    local device mountpoint="$2" target
    device=$(canonical_device "$1")

    while IFS= read -r target; do
        [ -z "$target" ] && continue
        # The root mount is never a target
        [ "$target" = "/" ] && continue
        # Both fields are compared as a whole, never as a substring: "db" is
        # also part of UUID=C3DB-11F2, and sdb1 is also part of sdb10.
        case "$target" in
            /dev/*|*=*)
                if [ "$device" = "$(canonical_device "$target")" ]; then return 0; fi
                ;;
            /*)
                # Mount point (/datadisk, from "Dependency failed for /datadisk.")
                if [ "${mountpoint%/}" = "${target%/}" ]; then return 0; fi
                ;;
        esac
    done <<< "$REPAIR_TARGETS"
    return 1
}

log "=== fstab repair started ==="

# Guard: if no targets provided, nothing to fix
if [ -z "$REPAIR_TARGETS" ]; then
    log "No repair targets provided, skipping fstab repair"
    repair_result "NO_ISSUES:0"
else

log "Repair targets:"
while IFS= read -r t; do
    [ -n "$t" ] && log "  - $t"
done <<< "$REPAIR_TARGETS"

# Verify fstab exists
if [ ! -f "$FSTAB" ]; then
    repair_result "FAILED:fstab not found at $FSTAB"
else

# Copy the file as it is before this run. The copy becomes $BACKUP only while
# there is none: a later run must not replace the first backup.
saved="$BACKUP-$(date '+%Y%m%d-%H%M%S')"
[ -e "$saved" ] && saved="$saved-$$"
if ! cp "$FSTAB" "$saved"; then
    rm -f "$saved"
    repair_result "FAILED:could not create backup"
else
log "Backup created: $saved"

fixes=0
line_num=0
tmpfile=$(mktemp)

# The second test keeps a last line that does not end with a newline: read
# returns false for it, but still fills $line.
while IFS= read -r line || [ -n "$line" ]; do
    line_num=$((line_num + 1))

    # Pass through empty lines and comments unchanged
    if echo "$line" | grep -qE '^\s*$|^\s*#'; then
        echo "$line" >> "$tmpfile"
        continue
    fi

    # Parse fstab fields: device mountpoint fstype options dump pass
    device=$(echo "$line" | awk '{print $1}')
    mountpoint=$(echo "$line" | awk '{print $2}')
    fstype=$(echo "$line" | awk '{print $3}')
    field_count=$(echo "$line" | awk '{print NF}')

    # Check for malformed entries (need at least device, mountpoint, fstype)
    if [ "$field_count" -lt 3 ]; then
        # Only comment out malformed entries if they match a target
        if matches_target "$device" "$mountpoint"; then
            echo "# GCE-REPAIR: commented out malformed entry (${field_count} fields)" >> "$tmpfile"
            echo "#$line" >> "$tmpfile"
            fixes=$((fixes + 1))
            repair_line "[FIXED] fstab: Commented out malformed entry on line $line_num"
            continue
        fi
        echo "$line" >> "$tmpfile"
        continue
    fi

    # Skip virtual filesystems - they don't need validation
    if is_virtual_fs "$fstype"; then
        echo "$line" >> "$tmpfile"
        continue
    fi

    # Never comment out the root mount
    if [ "$mountpoint" = "/" ]; then
        echo "$line" >> "$tmpfile"
        continue
    fi

    # Check if this entry matches any diagnosed repair target
    if matches_target "$device" "$mountpoint"; then
        # Extract a short identifier for the repair message
        short_id="$device"
        if echo "$device" | grep -q '^UUID='; then
            uuid=$(echo "$device" | sed 's/UUID=//')
            short_id="${uuid:0:12}..."
        elif echo "$device" | grep -q '^PARTUUID='; then
            partuuid=$(echo "$device" | sed 's/PARTUUID=//')
            short_id="${partuuid:0:12}..."
        fi

        echo "# GCE-REPAIR: commented out entry matching diagnosed error" >> "$tmpfile"
        echo "#$line" >> "$tmpfile"
        fixes=$((fixes + 1))
        repair_line "[FIXED] fstab: Commented out entry for $mountpoint ($short_id)"
        continue
    fi

    # Entry doesn't match any target, keep it
    echo "$line" >> "$tmpfile"

done < "$FSTAB"

# An empty $BACKUP is what a failed copy leaves, so it does not count.
if [ $fixes -eq 0 ]; then
    rm -f "$saved"
elif [ ! -s "$BACKUP" ] && mv -f "$saved" "$BACKUP"; then
    saved="$BACKUP"
    log "Backup kept as: $saved"
fi

# Replace fstab only when something changed. A failed copy (for example on a
# full disk) can leave a partial file, so the file from before is put back.
if [ $fixes -eq 0 ]; then
    log "=== fstab repair completed: 0 issues fixed ==="
    repair_result "NO_ISSUES:0"
elif cp "$tmpfile" "$FSTAB"; then
    if [ "$saved" != "$BACKUP" ]; then
        repair_line "[INFO] fstab: The fstab from before this repair is at ${saved#"$SYSROOT"}"
    fi
    log "=== fstab repair completed: $fixes issues fixed ==="
    repair_result "SUCCESS:$fixes"
elif cp "$saved" "$FSTAB"; then
    [ "$saved" != "$BACKUP" ] && rm -f "$saved"
    repair_result "FAILED:could not write fstab, the original was put back"
else
    repair_result "FAILED:could not write fstab, copy it back from $saved"
fi
rm -f "$tmpfile"

fi # backup guard
fi # fstab exists guard
fi # targets guard

# Copy full log (mount + repair) to affected disk so it survives restore
cp "$LOGFILE" "$SYSROOT/var/log/gce-repair.log" 2>/dev/null || true
