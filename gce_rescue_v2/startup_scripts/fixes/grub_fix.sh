#!/bin/bash
# GCE Repair - GRUB bootloader & configuration fix script
#
# Runs after disk is mounted at /mnt/sysroot.
# Re-installs GRUB bootloader and regenerates grub.cfg configuration.
#
# Reads BOOT_MODE (uefi, bios or unknown), the firmware that the affected disk
# boots with. The result is SUCCESS only when every step that this firmware
# needs has worked; otherwise it is FAILED with the reasons.
#
# Commands inside the target run through the shared chroot helper
# (fixes/lib/chroot.sh), which the composer inlines because of this line:
# gce-rescue-requires: chroot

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

# Remember a needed step that failed or could not be done.
problems=""
problem() {
    log "ERROR: $1"
    problems="${problems:+$problems; }$1"
}

# Mount points of the target that this script mounted, last one first.
grub_mounted=""

# Mounts device $1 at $2 (a path inside the target) and remembers it.
grub_mount() {
    if mount "$1" "$SYSROOT$2" 2>/dev/null; then
        grub_mounted="$2${grub_mounted:+ $grub_mounted}"
    else
        log "WARNING: Could not mount $1 to $SYSROOT$2"
    fi
}

# Undoes grub_mount and chroot_enter; what was mounted before stays mounted.
grub_release() {
    local mp
    for mp in $grub_mounted; do
        umount "$SYSROOT$mp" 2>/dev/null || umount -l "$SYSROOT$mp" 2>/dev/null \
            || log "WARNING: Could not unmount $SYSROOT$mp"
    done
    grub_mounted=""
    chroot_leave
}

# Whether grub.cfg file $1 only loads another one and has no boot entries.
# RHEL 9 loads it with 'configfile', SLES with 'source'.
grub_is_wrapper() {
    grep -qE '^[[:space:]]*(configfile|source)[[:space:]]' "$1" \
        && ! grep -qE '^[[:space:]]*(menuentry|blscfg)' "$1"
}

# The copy of a grub.cfg made by this run, the only one that may be written
# back: a copy that an earlier run left behind can be of an older file.
grub_saved=""

# Copies $1 under a name of this run, if it has content.
grub_save() {
    grub_saved=""
    [ -s "$1" ] || return 0
    grub_saved="$1.gce-repair-backup-$(date '+%Y%m%d-%H%M%S')"
    [ -e "$grub_saved" ] && grub_saved="$grub_saved-$$"
    if ! cp "$1" "$grub_saved" 2>/dev/null; then
        rm -f "$grub_saved"
        grub_saved=""
        log "WARNING: Could not back up $1, so there is nothing to put back if regeneration fails"
    fi
}

# Writes the copy back over $1 after a failed regeneration. A file that still
# matches it is not written to: that write could only damage it.
grub_restore() {
    [ -n "$grub_saved" ] || return 0
    if cmp -s "$grub_saved" "$1"; then
        rm -f "$grub_saved"
        repair_line "grub: Regeneration failed - grub.cfg was not changed"
    elif cp "$grub_saved" "$1" 2>/dev/null; then
        rm -f "$grub_saved"
        repair_line "grub: Regeneration failed - restored the pre-repair grub.cfg from backup"
    else
        problem "could not put back ${1#"$SYSROOT"}, copy it back from ${grub_saved#"$SYSROOT"}"
    fi
}

log "=== GRUB repair started ==="

if [ ! -d "$SYSROOT" ] || ! mountpoint -q "$SYSROOT"; then
    repair_result "FAILED:sysroot not mounted at $SYSROOT"
else

# 1. Bind mounts for chroot (/proc, /sys, /dev, /dev/pts, /run). No DNS:
#    nothing is downloaded.
chroot_enter --no-dns

# 2. Mount a separate /boot, the partition that fstab names. Without it, the
#    configuration would go to the empty folder, which GRUB never reads.
if ! chroot_mount_target /boot; then
    repair_result "FAILED:could not mount the separate /boot partition"
else

if [ -n "${CHROOT_BOOT_UNLISTED:-}" ]; then
    repair_line "[INFO] grub: /boot is on $CHROOT_BOOT_UNLISTED, but its entry in /etc/fstab is commented out. Correct the entry, or later kernel updates do not reach that partition"
fi

# 3. Mount EFI partition if present and unmounted
if [ -d "$SYSROOT/boot/efi" ] && ! mountpoint -q "$SYSROOT/boot/efi"; then
    efi_dev=$(lsblk -rf /dev/disk/by-id/google-${disk:-affected-disk} 2>/dev/null | grep -iE 'vfat|fat|msdos' | head -1 | awk '{print $1}')
    if [ -n "$efi_dev" ] && [ -b "/dev/$efi_dev" ]; then
        log "Mounting EFI partition /dev/$efi_dev to $SYSROOT/boot/efi"
        grub_mount "/dev/$efi_dev" /boot/efi
    fi
fi

fixes=0

# Detect OS family
is_rhel=false
is_debian=false

if [ -f "$SYSROOT/etc/debian_version" ] || ([ -f "$SYSROOT/etc/os-release" ] && grep -qiE 'debian|ubuntu' "$SYSROOT/etc/os-release"); then
    is_debian=true
elif [ -f "$SYSROOT/etc/redhat-release" ] || [ -f "$SYSROOT/etc/rocky-release" ] || [ -f "$SYSROOT/etc/alma-release" ] || ([ -f "$SYSROOT/etc/os-release" ] && grep -qiE 'rhel|centos|rocky|almalinux|fedora|sles|suse' "$SYSROOT/etc/os-release"); then
    is_rhel=true
fi

log "Detected OS family: debian=$is_debian, rhel=$is_rhel"

# Which firmware does the disk boot with? An EFI folder alone does not tell:
# many images have one and can boot either way.
uefi=false
case "${BOOT_MODE:-unknown}" in
    uefi) uefi=true ;;
    bios) ;;
    *) [ -d "$SYSROOT/boot/efi/EFI" ] && uefi=true ;;
esac
log "Boot mode: ${BOOT_MODE:-unknown}, repairing for UEFI: $uefi"

# Resolve real block device for grub-install from sysroot mount
target_disk=""
src_dev=$(findmnt -n -o SOURCE "$SYSROOT" 2>/dev/null)
if [ -n "$src_dev" ]; then
    real_dev=$(readlink -f "$src_dev")
    parent_disk=$(echo "$real_dev" | sed -E 's/p?[0-9]+$//')
    if [ -b "$parent_disk" ]; then
        target_disk="$parent_disk"
    fi
fi

if [ -n "$target_disk" ]; then
    log "Target disk for GRUB installation: $target_disk"
else
    log "WARNING: Could not resolve parent disk from $SYSROOT mount"
fi

# 4. Restore backup config files if original was truncated or missing
if [ ! -s "$SYSROOT/boot/grub/grub.cfg" ] && [ -f "$SYSROOT/boot/grub/grub.cfg.bak" ]; then
    cp "$SYSROOT/boot/grub/grub.cfg.bak" "$SYSROOT/boot/grub/grub.cfg"
    fixes=$((fixes + 1))
    repair_line "[FIXED] grub: Restored /boot/grub/grub.cfg from backup"
fi
if [ -d "$SYSROOT/boot/efi/EFI/debian" ] && [ ! -s "$SYSROOT/boot/efi/EFI/debian/grub.cfg" ] && [ -f "$SYSROOT/boot/efi/EFI/debian/grub.cfg.bak" ]; then
    cp "$SYSROOT/boot/efi/EFI/debian/grub.cfg.bak" "$SYSROOT/boot/efi/EFI/debian/grub.cfg"
    fixes=$((fixes + 1))
    repair_line "[FIXED] grub: Restored /boot/efi/EFI/debian/grub.cfg from backup"
fi

# 5. Regenerate GRUB config inside chroot
log "Regenerating GRUB configuration..."
# Each branch first copies the file it regenerates, for damage containment.
if [ "$is_debian" = true ] && [ -x "$SYSROOT/usr/sbin/update-grub" ]; then
    grub_save "$SYSROOT/boot/grub/grub.cfg"
    chroot_exec update-grub 2>&1 | tee -a "$LOGFILE"
    if [ ${PIPESTATUS[0]} -eq 0 ] && [ -s "$SYSROOT/boot/grub/grub.cfg" ]; then
        fixes=$((fixes + 1))
        repair_line "[FIXED] grub: Successfully regenerated /boot/grub/grub.cfg via update-grub"
        rm -f "$grub_saved"
    else
        problem "update-grub failed"
        grub_restore "$SYSROOT/boot/grub/grub.cfg"
    fi
elif [ -x "$SYSROOT/usr/sbin/grub2-mkconfig" ] || [ -x "$SYSROOT/sbin/grub2-mkconfig" ]; then
    mkconfig_cmd="grub2-mkconfig"
    [ -x "$SYSROOT/sbin/grub2-mkconfig" ] && mkconfig_cmd="/sbin/grub2-mkconfig"

    cfg_dest="/boot/grub2/grub.cfg"
    if [ "$uefi" = true ] && [ -d "$SYSROOT/boot/efi/EFI" ]; then
        efi_cfg=$(find "$SYSROOT/boot/efi/EFI" -name "grub.cfg" 2>/dev/null | head -1)
        # Newer releases (RHEL 9) have a wrapper there that only loads
        # /boot/grub2/grub.cfg, and grub2-mkconfig refuses to overwrite it.
        if [ -n "$efi_cfg" ] && ! grub_is_wrapper "$efi_cfg"; then
            cfg_dest="${efi_cfg#$SYSROOT}"
        fi
    fi
    mkdir -p "$(dirname "$SYSROOT/$cfg_dest")"
    grub_save "$SYSROOT$cfg_dest"
    chroot_exec "$mkconfig_cmd" -o "$cfg_dest" 2>&1 | tee -a "$LOGFILE"
    if [ ${PIPESTATUS[0]} -eq 0 ] && [ -s "$SYSROOT/$cfg_dest" ]; then
        fixes=$((fixes + 1))
        repair_line "[FIXED] grub: Successfully regenerated $cfg_dest via grub2-mkconfig"
        rm -f "$grub_saved"
    else
        problem "grub2-mkconfig failed for $cfg_dest"
        grub_restore "$SYSROOT$cfg_dest"
    fi
elif [ -x "$SYSROOT/usr/sbin/grub-mkconfig" ]; then
    grub_save "$SYSROOT/boot/grub/grub.cfg"
    chroot_exec grub-mkconfig -o /boot/grub/grub.cfg 2>&1 | tee -a "$LOGFILE"
    if [ ${PIPESTATUS[0]} -eq 0 ] && [ -s "$SYSROOT/boot/grub/grub.cfg" ]; then
        fixes=$((fixes + 1))
        repair_line "[FIXED] grub: Successfully regenerated /boot/grub/grub.cfg via grub-mkconfig"
        rm -f "$grub_saved"
    else
        problem "grub-mkconfig failed"
        grub_restore "$SYSROOT/boot/grub/grub.cfg"
    fi
else
    problem "no tool found on the disk to regenerate grub.cfg"
fi

# Verify that a valid grub.cfg exists before attempting bootloader install or declaring success
cfg_valid=false
if [ -s "$SYSROOT/boot/grub/grub.cfg" ] || [ -s "$SYSROOT/boot/grub2/grub.cfg" ] || ([ -n "$cfg_dest" ] && [ -s "$SYSROOT/$cfg_dest" ]); then
    cfg_valid=true
fi

if [ "$cfg_valid" = false ]; then
    log "ERROR: No valid grub.cfg found after regeneration attempt. Aborting bootloader install."
    repair_result "FAILED:grub.cfg missing or empty after repair${problems:+ ($problems)}"
else
    # 6. Reinstall GRUB bootloader (BIOS only; UEFI gets the config regeneration)
    grub_inst=""
    for tool in /sbin/grub-install /usr/sbin/grub-install /sbin/grub2-install /usr/sbin/grub2-install; do
        if [ -x "$SYSROOT$tool" ]; then
            grub_inst="$tool"
            break
        fi
    done
    if [ "$uefi" = true ]; then
        # GRUB starts from a grub.cfg on the EFI partition, and nothing above
        # creates one that is missing.
        if [ -d "$SYSROOT/boot/efi/EFI" ] \
                && [ -z "$(find "$SYSROOT/boot/efi/EFI" -name grub.cfg 2>/dev/null)" ]; then
            problem "grub.cfg is missing on the EFI partition, reinstall the GRUB EFI package"
        fi
        repair_line "[INFO] grub: The VM boots with UEFI, so only the configuration was regenerated; the bootloader files were not reinstalled"
    elif [ -z "$target_disk" ]; then
        problem "bootloader not reinstalled: the disk of $SYSROOT could not be determined"
    elif [ -z "$grub_inst" ]; then
        problem "bootloader not reinstalled: no grub-install on the disk"
    else
        # Name the target: without it, grub-install takes the firmware of the
        # rescue VM, which can be UEFI although this disk boots with BIOS.
        chroot_exec "$grub_inst" --target=i386-pc "$target_disk" 2>&1 | tee -a "$LOGFILE"
        rc=${PIPESTATUS[0]}
        if [ "$rc" -eq 0 ]; then
            fixes=$((fixes + 1))
            repair_line "[FIXED] grub: Executed $(basename "$grub_inst") on $target_disk"
        else
            problem "$(basename "$grub_inst") on $target_disk failed (exit code $rc)"
        fi
    fi

    log "=== GRUB repair completed: $fixes fixes applied ==="

    if [ -n "$problems" ]; then
        repair_result "FAILED:$problems"
    elif [ $fixes -gt 0 ]; then
        repair_result "SUCCESS:$fixes"
    else
        repair_result "FAILED:0 fixes applied"
    fi
fi

fi # end /boot guard

grub_release

fi # end sysroot guard

# Copy full log to affected disk so it survives restore
cp "$LOGFILE" "$SYSROOT/var/log/gce-repair.log" 2>/dev/null || true

