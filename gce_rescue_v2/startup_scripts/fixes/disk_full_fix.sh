#!/bin/bash
# GCE Repair - Boot disk full fix script (non-destructive)
#
# Runs in two phases:
# 1. Pre-mount: Expands the root partition (growpart) and ext2/3/4 filesystem
#    (resize2fs) after the boot disk has been resized via the GCE API.
# 2. Post-mount: Completes XFS online expansion (xfs_growfs) if applicable, and
#    reports the top space-consuming directories on the boot disk so the
#    customer can review and clean them up manually if desired.
#    NOTE: Never deletes any files from the customer's disk.
#
# The boot disk was already enlarged when this runs, so a partition or
# filesystem that could not be expanded is reported as FAILED. With
# DISK_FULL_EXPAND_ONLY (repair --expand-only) no resize ran first: the fix is
# reported only if the filesystem grew.
#
# When the rescue OS has no xfs_growfs, the target's own is run through the
# shared chroot helper (fixes/lib/chroot.sh), which the composer inlines
# because of this line:
# gce-rescue-requires: chroot

# === GCE-REPAIR-PREMOUNT-BEGIN ===
DISK_FULL_PART_EXPANDED=false
DISK_FULL_FS_EXPANDED=false
DISK_FULL_EXPANDED_DEV=""
DISK_FULL_FSCK_ERROR=""
DISK_FULL_BYTES_BEFORE=""

# Size of an ext2/3/4 filesystem in bytes, to tell how much resize2fs added.
disk_full_ext_bytes() {
    dumpe2fs -h "$1" 2>/dev/null | awk '/^Block count:/ {count = $3}
        /^Block size:/ {size = $3}
        END {if (count && size) printf "%.0f", count * size}'
}

udevadm settle 2>/dev/null || sleep 2

# Picks the first ext2/3/4 or XFS partition on the target disk (same heuristic
# used by rescue_mount.sh; assumes the root filesystem is on that partition).
disk_p_pre=$(lsblk -rf /dev/disk/by-id/google-${disk} 2>/dev/null | grep -iE 'ext[2-4]|xfs' | head -1)
if [ -n "$disk_p_pre" ]; then
    part_dev_name=$(echo "$disk_p_pre" | awk '{print $1}')
    part_fs_type=$(echo "$disk_p_pre" | awk '{print $2}')
    if [ -n "$part_dev_name" ] && [ -b "/dev/$part_dev_name" ]; then
        real_part=$(readlink -f "/dev/$part_dev_name")
        DISK_FULL_EXPANDED_DEV="$real_part"
        if echo "$real_part" | grep -qE '(nvme|mmcblk|loop)[0-9a-z]+p[0-9]+$'; then
            parent_disk=$(echo "$real_part" | sed -E 's/p[0-9]+$//')
        else
            parent_disk=$(echo "$real_part" | sed -E 's/[0-9]+$//')
        fi
        part_num=$(echo "$real_part" | grep -oE '[0-9]+$')

        if [ -b "$parent_disk" ] && [ -n "$part_num" ]; then
            log "[REPAIR] Expanding partition $real_part ($parent_disk partition $part_num)..."
            pttype=$(blkid -p -s PTTYPE -o value "$parent_disk" 2>/dev/null)
            if [ "$pttype" = "gpt" ] && command -v sgdisk >/dev/null 2>&1; then
                log "[REPAIR] Moving backup GPT header to end of $parent_disk with sgdisk -e..."
                sgdisk -e "$parent_disk" 2>&1 | tee -a "$LOGFILE" || true
                partprobe "$parent_disk" 2>/dev/null || true
                udevadm settle 2>/dev/null || true
            fi

            if command -v growpart >/dev/null 2>&1; then
                grow_out=$(growpart "$parent_disk" "$part_num" 2>&1)
                grow_rc=$?
                log "[REPAIR] growpart output (rc=$grow_rc): $grow_out"
                if [ $grow_rc -eq 0 ]; then
                    DISK_FULL_PART_EXPANDED=true
                fi
            fi

            if [ "$DISK_FULL_PART_EXPANDED" = "false" ] && command -v parted >/dev/null 2>&1; then
                parted_out=$(parted -s "$parent_disk" resizepart "$part_num" 100% 2>&1)
                parted_rc=$?
                log "[REPAIR] parted resizepart output (rc=$parted_rc): $parted_out"
                if [ $parted_rc -eq 0 ]; then
                    DISK_FULL_PART_EXPANDED=true
                fi
            fi

            if [ "$DISK_FULL_PART_EXPANDED" = "true" ]; then
                partprobe "$parent_disk" 2>/dev/null || true
                udevadm settle 2>/dev/null || true
                if echo "$part_fs_type" | grep -qiE '^ext[2-4]$'; then
                    log "[REPAIR] Running e2fsck and resize2fs on $real_part..."
                    e2fsck -fy "$real_part" 2>&1 | tee -a "$LOGFILE"
                    fsck_rc=${PIPESTATUS[0]}
                    if [ "$fsck_rc" -ge 4 ]; then
                        # 1 and 2 mean corrected errors; from 4 on, errors are
                        # left, so the filesystem must not be resized.
                        DISK_FULL_FSCK_ERROR="e2fsck could not repair the filesystem on $real_part (exit code $fsck_rc)"
                        log "[REPAIR] ERROR: $DISK_FULL_FSCK_ERROR"
                    else
                        if [ "${DISK_FULL_EXPAND_ONLY:-}" = "true" ]; then
                            DISK_FULL_BYTES_BEFORE=$(disk_full_ext_bytes "$real_part")
                        fi
                        resize2fs "$real_part" 2>&1 | tee -a "$LOGFILE"
                        if [ ${PIPESTATUS[0]} -eq 0 ]; then
                            DISK_FULL_FS_EXPANDED=true
                        fi
                    fi
                fi
            fi
        fi
    fi
fi
# === GCE-REPAIR-PREMOUNT-END ===

SYSROOT="/mnt/sysroot"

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

# Size of the mounted filesystem in bytes.
disk_full_fs_bytes() {
    df -P -B1 "$SYSROOT" 2>/dev/null | tail -1 | awk '{print $2}'
}

# What to do when the root partition has no room to grow. A disk resize adds
# space at the end of the disk, out of reach of a partition another one follows.
disk_full_no_room_advice() {
    local name start other
    # The mounted root, not DISK_FULL_EXPANDED_DEV: that can be a /boot partition.
    name=$(readlink -f "$(findmnt -n -o SOURCE "$SYSROOT" 2>/dev/null)")
    name=${name##*/}
    start=$(cat "/sys/class/block/$name/start" 2>/dev/null)
    if [ -z "$start" ]; then
        echo "if it is the last partition on the disk, re-run with --resize-disk-gb=<GB>, otherwise free space in rescue mode"
        return
    fi
    # "$name/.." is the disk that holds the partition.
    for other in "/sys/class/block/$name/.."/*/start; do
        if [ "$(cat "$other")" -gt "$start" ]; then
            echo "another partition follows the root partition, so --resize-disk-gb would not help; free space in rescue mode"
            return
        fi
    done
    echo "re-run with --resize-disk-gb=<GB> or free space in rescue mode"
}

# A smaller gain can be partition alignment, not new space: on a full disk whose
# last partition ends on a 1 MiB boundary, parted still adds about 1 MiB.
DISK_FULL_MIN_GROWTH=$((32 * 1024 * 1024))

# Count an expansion as a fix. The tools also exit 0 when there is nothing to
# grow, so with --expand-only the filesystem must have grown.
# Arguments: bytes before, bytes after, the line to report.
disk_full_report() {
    if [ "${DISK_FULL_EXPAND_ONLY:-}" = "true" ]; then
        if [ -z "$1" ] || [ -z "$2" ]; then
            failure="the filesystem size could not be read, so the expansion is not confirmed"
            return
        fi
        if [ $(($2 - $1)) -lt "$DISK_FULL_MIN_GROWTH" ]; then
            if [ "${DISK_FULL_PART_EXPANDED:-false}" = "true" ]; then
                failure="less than 32 MiB of unallocated space to expand into; $(disk_full_no_room_advice)"
            else
                failure="the root partition could not be expanded; there may be no unallocated space after it: $(disk_full_no_room_advice)"
            fi
            return
        fi
    fi
    fixes=$((fixes + 1))
    repair_line "$3"
}

log "=== disk_full repair started ==="

if [ ! -d "$SYSROOT" ] || ! mountpoint -q "$SYSROOT"; then
    repair_result "FAILED:sysroot not mounted at $SYSROOT${DISK_FULL_FSCK_ERROR:+ ($DISK_FULL_FSCK_ERROR)}"
else

fixes=0
failure=""

# Resolve mounted device if pre-mount did not expand it yet
if [ "${DISK_FULL_PART_EXPANDED:-false}" = "false" ]; then
    src_dev=$(findmnt -n -o SOURCE "$SYSROOT" 2>/dev/null)
    if [ -n "$src_dev" ] && [ -b "$src_dev" ]; then
        real_part=$(readlink -f "$src_dev")
        DISK_FULL_EXPANDED_DEV="$real_part"
        if echo "$real_part" | grep -qE '(nvme|mmcblk|loop)[0-9a-z]+p[0-9]+$'; then
            parent_disk=$(echo "$real_part" | sed -E 's/p[0-9]+$//')
        else
            parent_disk=$(echo "$real_part" | sed -E 's/[0-9]+$//')
        fi
        part_num=$(echo "$real_part" | grep -oE '[0-9]+$')
        if [ -b "$parent_disk" ] && [ -n "$part_num" ]; then
            pttype=$(blkid -p -s PTTYPE -o value "$parent_disk" 2>/dev/null)
            if [ "$pttype" = "gpt" ] && command -v sgdisk >/dev/null 2>&1; then
                sgdisk -e "$parent_disk" 2>&1 | tee -a "$LOGFILE" || true
            fi
            if command -v growpart >/dev/null 2>&1 && growpart "$parent_disk" "$part_num" 2>&1 | tee -a "$LOGFILE"; then
                if [ ${PIPESTATUS[0]} -eq 0 ]; then
                    DISK_FULL_PART_EXPANDED=true
                fi
            fi
            if [ "${DISK_FULL_PART_EXPANDED:-false}" = "false" ] && command -v parted >/dev/null 2>&1; then
                parted -s "$parent_disk" resizepart "$part_num" 100% 2>&1 | tee -a "$LOGFILE"
                if [ ${PIPESTATUS[0]} -eq 0 ]; then
                    DISK_FULL_PART_EXPANDED=true
                fi
            fi
            partprobe "$parent_disk" 2>/dev/null || true
            udevadm settle 2>/dev/null || true
        fi
    fi
fi

# 1. Record or complete partition/filesystem expansion
if [ -n "${DISK_FULL_FSCK_ERROR:-}" ]; then
    failure="$DISK_FULL_FSCK_ERROR"
elif [ "${DISK_FULL_FS_EXPANDED:-false}" = "true" ]; then
    new_size=$(df -h "$SYSROOT" 2>/dev/null | tail -1 | awk '{print $2}')
    avail_after=$(df -h "$SYSROOT" 2>/dev/null | tail -1 | awk '{print $4}')
    bytes_after=""
    if [ "${DISK_FULL_EXPAND_ONLY:-}" = "true" ]; then
        bytes_after=$(disk_full_ext_bytes "$DISK_FULL_EXPANDED_DEV")
    fi
    disk_full_report "$DISK_FULL_BYTES_BEFORE" "$bytes_after" "[FIXED] disk_full: Expanded root partition and filesystem on ${DISK_FULL_EXPANDED_DEV:-boot disk} (size: ${new_size:-expanded}, available: ${avail_after:-unknown})"
elif [ "${DISK_FULL_PART_EXPANDED:-false}" = "true" ] || [ "${DISK_FULL_EXPAND_ONLY:-}" = "true" ]; then
    # With --expand-only the filesystem is tried even when the partition did
    # not grow: it may have been grown before, and neither tool can tell on a
    # mounted partition. disk_full_report checks the size.
    mounted_fs=$(findmnt -n -o FSTYPE "$SYSROOT" 2>/dev/null)
    if [ "$mounted_fs" = "xfs" ]; then
        log "Expanding XFS filesystem at $SYSROOT..."
        xfs_rc=1
        bytes_before=""
        if [ "${DISK_FULL_EXPAND_ONLY:-}" = "true" ]; then
            bytes_before=$(disk_full_fs_bytes)
        fi
        if command -v xfs_growfs >/dev/null 2>&1; then
            xfs_growfs "$SYSROOT" 2>&1 | tee -a "$LOGFILE"
            xfs_rc=${PIPESTATUS[0]}
        elif [ -x "$SYSROOT/usr/sbin/xfs_growfs" ] || [ -x "$SYSROOT/sbin/xfs_growfs" ]; then
            chroot_enter --no-dns
            chroot_exec xfs_growfs / 2>&1 | tee -a "$LOGFILE"
            xfs_rc=${PIPESTATUS[0]}
            chroot_leave
        fi
        if [ $xfs_rc -eq 0 ]; then
            new_size=$(df -h "$SYSROOT" 2>/dev/null | tail -1 | awk '{print $2}')
            avail_after=$(df -h "$SYSROOT" 2>/dev/null | tail -1 | awk '{print $4}')
            bytes_after=""
            if [ "${DISK_FULL_EXPAND_ONLY:-}" = "true" ]; then
                bytes_after=$(disk_full_fs_bytes)
            fi
            disk_full_report "$bytes_before" "$bytes_after" "[FIXED] disk_full: Expanded root partition and XFS filesystem (size: ${new_size:-expanded}, available: ${avail_after:-unknown})"
        else
            failure="xfs_growfs could not expand the filesystem"
        fi
    elif echo "$mounted_fs" | grep -qiE '^ext[2-4]$' && [ -n "$DISK_FULL_EXPANDED_DEV" ]; then
        log "Expanding ext filesystem on $DISK_FULL_EXPANDED_DEV..."
        if [ "${DISK_FULL_EXPAND_ONLY:-}" = "true" ] && [ -z "$DISK_FULL_BYTES_BEFORE" ]; then
            DISK_FULL_BYTES_BEFORE=$(disk_full_ext_bytes "$DISK_FULL_EXPANDED_DEV")
        fi
        resize2fs "$DISK_FULL_EXPANDED_DEV" 2>&1 | tee -a "$LOGFILE"
        if [ ${PIPESTATUS[0]} -eq 0 ]; then
            new_size=$(df -h "$SYSROOT" 2>/dev/null | tail -1 | awk '{print $2}')
            avail_after=$(df -h "$SYSROOT" 2>/dev/null | tail -1 | awk '{print $4}')
            bytes_after=""
            if [ "${DISK_FULL_EXPAND_ONLY:-}" = "true" ]; then
                bytes_after=$(disk_full_ext_bytes "$DISK_FULL_EXPANDED_DEV")
            fi
            disk_full_report "$DISK_FULL_BYTES_BEFORE" "$bytes_after" "[FIXED] disk_full: Expanded root partition and filesystem on $DISK_FULL_EXPANDED_DEV (size: ${new_size:-expanded}, available: ${avail_after:-unknown})"
        else
            failure="resize2fs could not expand the filesystem on $DISK_FULL_EXPANDED_DEV"
        fi
    else
        failure="a filesystem of type ${mounted_fs:-unknown} cannot be expanded"
    fi
else
    failure="the root partition could not be expanded"
fi

# 2. Non-destructively list top space-consuming directories so customer can review
top_dirs=$(du -xh "$SYSROOT" --max-depth=2 2>/dev/null | grep -v -E "^[0-9.]+[KMGTP]?\s+${SYSROOT}/?$" | sort -rh | head -n 5 | sed "s|${SYSROOT}||g" | awk '{printf "%s (%s), ", $2, $1}' | sed 's/, $//')
if [ -n "$top_dirs" ]; then
    repair_line "[INFO] disk_full: Largest directories on boot disk: $top_dirs"
fi

avail_human=$(df -h "$SYSROOT" 2>/dev/null | tail -1 | awk '{print $4}')
log "=== disk_full repair completed: $fixes fixes applied, free space: ${avail_human:-unknown} ==="

if [ $fixes -gt 0 ]; then
    repair_result "SUCCESS:$fixes"
else
    repair_result "FAILED:Root filesystem not expanded: $failure (${avail_human:-unknown} free)"
fi

fi # end sysroot guard

# Copy full log to affected disk so it survives restore
cp "$LOGFILE" "$SYSROOT/var/log/gce-repair.log" 2>/dev/null || true


