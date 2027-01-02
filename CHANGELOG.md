# Changelog

All notable changes to GCE Rescue will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- `repair`: shared chroot helper for fix scripts (`startup_scripts/fixes/lib/chroot.sh`). A fix script that declares `# gce-rescue-requires: chroot` gets the helper inlined once in the composed startup script: `chroot_enter` (bind mounts plus the DNS configuration of the running rescue OS, so package managers can reach their repositories; if the startup script is stopped mid-fix, an `EXIT` trap restores the target's `resolv.conf`), `chroot_mount_target` (mounts a separate `/boot` or `/boot/efi` that `/etc/fstab` names), `chroot_exec`, `chroot_run` (time limit, output to the log), `chroot_has_cmd`, `chroot_pkg_mgr` (apt-get, dnf, yum or zypper, picked from `OS_FLAVOR` and confirmed by looking on the target disk, so it works even when the target's libc is broken) and `chroot_leave` (puts the target's own `resolv.conf` back exactly as it was, file or symlink, and unmounts only what the helper mounted). Custom `--fix-script` scripts can declare it too; an unknown library or a malformed declaration line is rejected before any change to the VM, and declared libraries count against the script size limit. The initramfs repair now uses the helper: same commands and mounts, except that it now unmounts the `/dev/pts` and `/run` binds it added when it finishes (#210)
- `repair`: out-of-memory kills (`oom`) are repaired by moving the VM to a larger machine type, through the Compute API only (stop, set machine type, start, boot verification on the new boot). The next size of the same series and shape is proposed (shared-core types move to the series' standard types) and only applied after confirmation; `--machine-type` picks another type. With `--quiet`, the change needs `--machine-type`, otherwise `repair` prints the suggestion and exits with code 1. If the VM does not start with the new type, its original type is set back. Needs `compute.instances.setMachineType`, checked before the VM is stopped. The plan warns that the VM is stopped, that restart capacity is not guaranteed and that an ephemeral external IP changes; findings the change does not repair are listed before the prompt. Not applied when every kill is a memory cgroup kill or when the VM belongs to a managed instance group. With another repair, that repair runs first. The prompt suggests a restart when the VM ran out of memory only once (#204, #286)
- `repair`: packaged Windows Safe Mode & SAC/Boot-EMS fix script (`--fix-script=windows_safe_mode_fix.ps1`); backs up the BCD store to `BCD.gce-safe-mode-backup`, sets `safeboot network`, `bootems Yes`, and `ems Yes` offline, flushes the boot partition cache before releasing any temporary drive letter, refuses BitLocker-locked volumes, and prints the `bcdedit /deletevalue {default} safeboot` exit hint (#231)
- `repair`: a missing, empty or invalid `/etc/machine-id` is regenerated with `systemd-machine-id-setup`, and `/var/lib/dbus/machine-id`, if present, is linked to it. A valid machine ID is never changed; replaced files are kept in `/var/backups/gce-rescue/`. `diagnose` also recognizes the messages of systemd for a missing file (#175)
- `diagnose`: report that a debug kernel booted, with the `grubby` command that sets the normal kernel as default, and that `grubenv` is missing on the EFI partition, which makes GRUB ignore the saved default kernel. Both are warnings; the missing `grubenv` is only shown next to another finding, and `repair` does not reinstall GRUB for it. The initramfs guidance now says to check which kernel booted before rebuilding anything (#235)

### Changed
- `repair`: the SELinux, GRUB and disk-full repairs use the shared chroot helper, as the initramfs repair does. The commands inside the affected system are the same. The GRUB repair now unmounts the bind mounts, `/boot` and EFI partitions it mounted when it finishes; before, they stayed mounted. Its commands, and an `xfs_growfs` taken from the affected disk, now run with the fixed `PATH` and C locale of the helper (#273)

### Fixed
- `diagnose`: a VM that booted successfully is no longer reported as critical because a missing `nofail` disk timed out after the boot finished. The device-timeout and mount-dependency fstab rules now ignore matches printed after boot, like the other fstab rules, so `repair` is no longer recommended for a working VM (#416)
- `rescue` / `restore`: rollback now waits for timed-out VM start and stop operations to complete before undoing their changes (#419).
- `rescue`: mount a disk with a damaged journal read-only with `norecovery` and pass `nouuid` only for XFS (including in the manual-intervention hint) (#405)
- `diagnose` / `repair`: a root filesystem that needs a manual `fsck` is reported as damaged. The `(initramfs)` prompt alone no longer leads to an initramfs rebuild (#413)
- `repair`: with several repairs in one run, a result that reaches the serial console late is waited for, and a missing one is reported as a failure. Before, a failed repair could be left out and the run reported as a success (#412)
- `repair`: the GRUB repair finds a separate `/boot` partition also when the fstab repair has commented out its entry. Before, the new `grub.cfg` went to the empty `/boot` folder of the root disk, which GRUB does not read, and the repair was reported as a success (#410)
- `repair`: the GRUB repair keeps the small `grub.cfg` on the EFI partition of SLES, which only loads `/boot/grub2/grub.cfg`, and regenerates that file. Before, it was replaced by a full configuration, so later changes to `/boot/grub2/grub.cfg` had no effect. A missing `grub.cfg` on the EFI partition is now reported as a failure (#411)
- `rescue` / `restore`: the rollback can stop a VM with Local SSD. Before, Compute Engine refused the stop, and the VM stayed on the rescue disk with its original disk detached (#407)
- `rescue` / `restore`: Continue and Rollback compare the saved progress with the VM first. Continue is not offered when the VM has changed since, for example after an interrupted rollback of an earlier version, which could end in a false success; when only the VM was stopped, it is started again. A VM that already boots from its original disk is not stopped by a rollback, and its metadata is not replaced (#408)
- `rescue` / `restore`: a step is no longer saved twice when saving the progress failed once, so a rollback does not undo it twice (#409)
- `repair`: the fstab repair reads the whole `LABEL=` or `PARTLABEL=` value from the serial console. Before, `data.old` was read as `data`, so the repair could also comment out the entry of a healthy disk with that shorter label (#397)
- `diagnose`: the report and the repair plan name the whole label too, and name no label that the repair cannot use (#397)
- `repair`: a second fstab repair no longer overwrites `/etc/fstab.gce-repair-backup`, which keeps the first non-empty backup. A later repair that changes the file saves what it replaces as `/etc/fstab.gce-repair-backup-<date>-<time>` and names it in the results; one that changes nothing leaves no new file. A backup that an earlier version already overwrote cannot be brought back (#399)
- `repair`: a failed GRUB repair puts back only the copy of `grub.cfg` that the same run made. Before, it could write an older copy that an earlier failed run had left on the disk, or a partial one, over `grub.cfg`. A `grub.cfg` that the failed run left unchanged is not written to, and the output says that it was not changed. The copy is named `grub.cfg.gce-repair-backup-<date>-<time>` and is removed after a successful regeneration or once it has been put back. If it cannot be put back, the failure message names it. An interrupted run can leave its copy on the disk; a later run does not use it. A `grub.cfg.gce-repair-backup` left by an earlier version is neither used nor removed (#400)
- `rescue` / `restore`: after rollback starts, an interrupted run no longer offers Continue, which could skip steps already undone and report a false success. If saving rollback intent fails, the run still attempts to restore the VM (#370)
- `rescue`: two VMs in the same zone can be rescued in the same second. The name of the rescue disk now ends in six random digits; before, the second rescue failed because the name was taken, and was rolled back. When a disk cannot be created, the message of Compute Engine is shown, and a name that is taken is no longer reported as "Failed to attach disk" (#378)
- `diagnose`: detect a boot blocked indefinitely on `systemd-networkd-wait-online` (minutes elapsed, `no limit`) and exhausted metadata-server retries with `network is unreachable`, instead of reporting the VM healthy; the network guidance now also points at a missing netplan generator (`netplan.io`) leaving `/etc/netplan/*.yaml` unapplied (#277)
- `rescue`: the Linux mount script mounts the partition that has `/etc` and `/usr`, not the first ext or XFS one, and fails when none does, for example with root on LVM. Before, a disk with `/boot` first had `/boot` mounted and reported success (#314)
- `repair`: wait for a boot completion marker before reporting a normal boot. If the latest boot has not completed within the wait budget, report it as unconfirmed (#318).
- `repair`: after a failed machine type change, the message shows the machine type and the state that the VM really has, and how to start it if it is stopped. Before, it could say that the type was not changed although the change had finished after the time limit, or not mention that the VM was stopped. The original type is now also set back when the VM is still stopping after the failed start. Errors of the change and of the start always include the message of Compute Engine, and a CPU quota error at start is no longer shown as "Failed to create disk". Custom machine types are accepted, and a smaller type gets a warning on a VM with a custom type too (#322)
- `repair`: when the restore phase of an earlier `repair`, or a `restore`, was interrupted, the next `repair` says so, prints the `restore` command that finishes it, changes nothing and exits with code 1, also with `--quiet`. Before, it could offer a Continue that failed, ask to start a stopped VM by hand, or report "No boot issues found" while the rescue disk was still there (#356)
- `diagnose`: detect newer Linux kernel Oops and general protection fault message formats (#327)
- `rescue`: when the disk could not be mounted or the `--fix-script` failed, the reason is shown, the exit code is 1 and `"success"` is `false`; before, both were reported as a success. After a timeout, the output no longer says that the disk is mounted (#321)
- `rescue` / `repair`: a bash `--fix-script` that ends with an exit code other than 0 counts as failed, and its `exit` no longer stops the startup script, which looked like a timeout. A `.ps1` script for a Linux VM or a `.sh` script for a Windows VM is refused before the VM is stopped (#321)
- `repair`: the GRUB repair mounts the `/boot` partition that `/etc/fstab` names, not the first ext or XFS one, and fails when it cannot be mounted. Before, a missing `grub.cfg` could not be repaired on Ubuntu 24.04, where the root partition comes first (#388)
- `repair`: the GRUB repair regenerates `/boot/grub2/grub.cfg` on UEFI VMs with RHEL 9 or Rocky Linux 9, where the file on the EFI partition only loads it. Before, `grub2-mkconfig` refused to overwrite that file and the repair failed (#387)
- `repair`: the GRUB repair reports a failure, with the reason, when a step that the VM needs failed or could not be done, even if another step worked; before, a regenerated `grub.cfg` was enough for success although `grub-install` had failed. Whether the VM boots with BIOS or UEFI is read from its boot disk configuration, no longer guessed from an EFI folder, so the bootloader of a BIOS VM is reinstalled also when the disk has such a folder (#312)
- `repair`: only errors of the latest boot are repaired. The serial console keeps the errors of earlier boots, and one that was already fixed could change the disk again while the real error stayed. When the latest boot has only just started, `repair` waits up to 2 minutes for its result, and changes nothing without one. `diagnose` lists errors of earlier boots separately, without fix commands. The crash kernel of kdump no longer counts as a new boot (#302)
- `diagnose`: user-session systemd startup messages no longer hide CPU lockups, while syslog-prefixed system startup messages remain valid (#328)
- `--format=json` / `--format=yaml`: stdout is now one document that can be parsed, on success and on failure, for all four commands. Progress, prompts and log lines go to stderr. When a command fails, the document has the `error` and the `failedStep`. `repair` accepted the option but printed no document. `rescue` tells a confirmed disk mount from a timeout in `mountStatus`. Exit codes and the output without these formats are unchanged (#320)
- `repair`: when the machine type change after an out-of-memory kill is interrupted, the next `repair` finishes it and starts the VM. Before, the VM stayed stopped (#265)
- `rescue` / `repair`: a disk with a name of more than 41 characters now gets a safety snapshot too. When there is no usable snapshot, both say so and why; before, nothing was shown, or a failed snapshot was named as the backup. `restore` no longer takes the snapshot of a disk with a similar name, such as `web-data` for `web`, for the safety snapshot (#317)
- `restore` / `repair`: when a `rescue` was interrupted before the original disk was attached again, nothing is changed and the saved progress is kept; the message says to run `rescue` and choose Continue or Rollback. Before, `restore` could take another data disk for the original disk and delete the progress (#297)
- `restore`: the plan warns that data on Local SSDs will be permanently lost, and `--quiet` now requires `--force` for a VM with Local SSDs, like `rescue` and `repair`; before, the restore stopped the VM and discarded that data without a word (#325)
- `restore` / `rescue`: an error while saving the progress no longer rolls back a step that worked. Before, it could stop a VM that was already restored and detach its boot disk. Once the VM runs from its original disk, `restore` never rolls back (#296)
- `rescue` / `restore`: when a continued run fails, all completed steps are rolled back, not only those of the last run; before, the VM could be left without a boot disk. If a rollback fails or is interrupted, the progress is kept, so it can be repeated. A rollback no longer deletes the rescue disk when the original disk could not be detached, and reports a rescue disk it could not delete (#295)
- `rescue` / `restore`: Rollback also undoes a step that ran but was not saved because the run was interrupted, and reports success only when the VM is back on the right boot disk (#336)
- `rescue` / `restore`: an attach or detach that takes longer than 300 seconds is no longer missed by the rollback. If the disks have changed when the time is up, the run goes on. Otherwise the rollback first waits for the operation to end, and undoes it if it changed the disks; before, the VM could be left stopped without its boot disk (#323)
- `rescue` / `repair`: a VM with a regional boot disk, with a disk that has a customer-supplied encryption key, or in a managed instance group is refused before it is stopped, with the reason and what to do instead. A VM that its group has abandoned is accepted, although the `created-by` metadata key stays on it (#323)
- `restore`: continuing after an interruption no longer removes the original `startup-script`. The metadata change and the progress are now saved in one request (#337)
- `rescue` / `repair`: a rescue image with another firmware setting than the VM is refused before the VM is stopped, and the message says which image `--rescue-image` needs. Before, a VM that boots with BIOS was stopped, Compute Engine refused the default (UEFI) rescue disk, and everything was rolled back. When the firmware of the VM is not known, the same advice is shown if Compute Engine refuses the disk (#364)
- `rescue` / `repair` / `restore`: check `compute.disks.use`, and `compute.disks.resize` when a resize is planned, before the VM is stopped (#298)
- `diagnose` / `repair`: A Windows VM that booted successfully is no longer reported as broken because of a Windows Boot Manager error from an earlier boot on serial port 2 (#316)
- `diagnose` / `repair`: when several fstab entries fail in the same boot, every one is reported once and repaired, not only the last (entries of an earlier boot are left alone). For other findings the newest matching line wins over every expression of the rule, so an old "no space left" line no longer hides a current one (#303)
- `diagnose`: a kernel log that rsyslog prints a second time (lines with a syslog prefix) is no longer taken for a reboot, so a disk-full or out-of-memory error before it is still reported. A boot with firmware lines starts at the firmware, not at `Linux version` (#301)
- `repair`: the fstab repair keeps the last line of a file that has no final newline; before, that entry was removed, even when it was the root entry. If the repaired file cannot be written, the original is put back (#292)
- `repair`: the fstab repair only comments out entries whose whole identifier matches the failed device; before, `LABEL=db` also disabled `UUID=C3DB-11F2`, and `sdb1` also disabled `sdb10` (#293)
- `repair`: exit with code 1 for remaining boot errors, manual-only faults, skipped disk repairs and unanswered prompts. In rescue mode, `--quiet` prints the recovery commands without prompting (#319)
- `rescue` / `restore`: metadata of the user is no longer lost. `restore` keeps the startup script key of the other OS (`windows-startup-script-ps1` on a Linux VM, `startup-script` on a Windows VM), which `rescue` never set. A rollback puts back only the keys that the run changed, so a key added since then, such as a new SSH key, stays (#324)
- `repair`: a disk-full repair that could not expand the partition or the filesystem is now reported as failed, with the reason; before, it ended as "no issues" when more than 50 MB were free. When `e2fsck` leaves errors, the filesystem is no longer resized. The repair now needs the safety snapshot, like the filesystem repair (`--no-snapshot` is refused before the VM is changed), and gets the same time limit of 30 minutes (#313)
- `restore`: recognize original disks with names such as `my-rescue-disk-test` instead of reporting "Original disk not found" (#299)
- `diagnose`: label out-of-memory kills from an earlier boot and no longer suggest resizing the VM for them (#283)
- `diagnose`: a full disk is also detected when the "No space left on device" message ends with a quote, bracket or period, as in Go and Python logs (#195)
- `repair`: the larger machine type for out-of-memory kills is only proposed when the VM ran out of memory in its latest boot. Kills stay in the serial buffer across reboots, so a kill from an earlier boot used to trigger the proposal even though the check after the change only reads the latest boot; `repair` now says the kill is from an earlier boot and leaves the machine type alone. The memory cgroup check also reads only the latest boot (#266)
- `rescue` / `repair`: the trusted image policy check no longer blocks a `--rescue-image` from the VM's own project, which the policy does not restrict; the hint it prints now includes `--zone` and `--project`; and `repair` runs the check only when a rescue disk is needed, so an out-of-memory repair, which needs no rescue image, is not stopped by it (#326)
- Tests: construct `YAML_PATH` in `test_windows_bugcheck.py` using `Path(__file__).parent.parent` without `.resolve()`, matching all other rule and test files (#240)
- `rescue` / `repair`: increased default `disk_create_timeout` from 300s to 600s so creating large rescue disks (such as 50 GB Windows Server images) does not time out under load (#241)
- `rescue` / `restore` / `repair`: retry transient Compute Engine API HTTP 5xx, 429 rate-limit, socket timeout, and SSL EOF errors with exponential backoff (`RetryingHttpRequest`, default 3 retries), and catch transient exceptions during `BaseOperation._wait_for_status` polling instead of aborting immediately (#242)
- `rescue` / `restore` / `repair`: `StartVMOperation` now re-issues `instances().start()` (up to 2 retries) when a VM transitions through a lingering `STOPPING` state to `TERMINATED` or remains `TERMINATED` across consecutive polls after a start request, and `StopVMOperation` now waits for `TERMINATED` when the VM is already in `STOPPING` state instead of failing (#243)
- Windows: flush volume caches (`Write-VolumeCache`) on all mounted non-`C:` volumes after running `--fix-script` commands and before emitting `GCE-RESCUE-COMPLETE`, preventing cached NTFS writes on the target disk from being lost or leaving the volume dirty when the rescue VM is stopped (#244)
- `diagnose`: live-validated Windows kernel bugcheck patterns (`windows_bugcheck.yaml`) on an EMS-enabled Windows Server 2022 VM (`0x7B INACCESSIBLE_BOOT_DEVICE` and `0xDEADDEAD`), added EMS `<BP>` XML `STOPCODE` / `<INSTANCE CLASSNAME="BLUESCREEN">`, modern `!SAC>` crash banner (`Your (?:PC|device) ran into a problem...`), and port-1 `pvpanic.sys` stacktrace regexes so `windows_bugcheck_generic` catches modern GCE Windows Server BSODs that omit legacy `*** STOP: 0x000000XX` text (#270)
- `diagnose`: the routine `snap auto-import --mount=/dev/sdX` exit message that `systemd-udevd` logs on Ubuntu no longer counts as a failed mount (`fstab_mount_failed`), so `repair` does not go after a healthy fstab when the boot stalls for another reason (#276)
- `repair`: an out-of-memory repair that only changes the machine type no longer requires the disk and snapshot permissions of a full rescue; it checks `compute.instances.get`, `stop`, `start` and `setMachineType` before the VM is stopped (#267)
- Windows: preserve the original `.gce-repair-backup` copy of `BCD` on repeat runs of `windows_bcd_fix.ps1`, copy without `-Force` / `-ErrorAction SilentlyContinue`, and abort before running `bcdboot.exe` if creating the backup fails (Refs #268)
- Windows: preserve the original `.gce-safe-mode-backup` copy of `BCD` on repeat runs of `windows_safe_mode_fix.ps1`, copy without `-Force` / `-ErrorAction SilentlyContinue`, and abort before running `bcdedit.exe` if creating the backup fails (#268)
- Windows: flush the boot partition cache (`Write-VolumeCache`) in `windows_bcd_fix.ps1` before `Remove-PartitionAccessPath` releases its temporary drive letter so repaired BCD writes reach disk before restore (#248)
- `repair`: `BOOT_SUCCESS_MARKERS` and `latest_boot_output()` / `latest_boot_completed()` now recognize Windows guest-agent and metadata-script-runner markers printed on every steady-state reboot (both the `google-guest-agent` CorePlugin/GCEGuestAgentManager/GCEMetadataScriptRunner messages and legacy `GCEGuestAgent`/`GCEWindowsAgent`/`GCEMetadataScripts` lines) while bounding searches to the last Linux or firmware boot banner, and `_verify_boot_after_repair()` evaluates `latest_boot_completed()` against serial port 1 rather than the port-1+port-2 buffer so port 2's firmware banner cannot mask port 1 completion and force the full 180s wait (#236)
- `diagnose`: corpus-verified Windows Boot Manager patterns (`windows_boot_manager.yaml`) against live UEFI Windows Server 2022 and Legacy BIOS/MBR Windows Server 2016 serial captures (`0xc0000225`, `0xc000000f`, `0xc0000034`, `0xc0000098`, `\\Windows\\system32\\winload.efi`), added `0x8000002a` (`STATUS_REGISTRY_HIVE_RECOVERED` on corrupt UEFI `Boot\\BCD` with `BCD.LOG`), broadened `'Boot Configuration Data file'` to `'Boot Configuration Data (?:file|for your PC)'` so UEFI BCD errors also match `windows_boot_manager_bcd_corrupt`, and documented GCE SeaBIOS silent COM1/COM2 behavior for `"BOOTMGR is missing"`
- `diagnose`: Windows Boot Manager failures now show the `gce-rescue repair` command first, as the other repairable categories do; before, only the manual steps were listed (#282)
- `diagnose` / `repair`: serial console text with a character that the output cannot show, such as the `●` of systemd on Windows, no longer ends the command with an error; the character is printed as `?`. The log file is always UTF-8 (#329)
- `repair`: when the VM cannot be read at the start, the API error is shown and nothing is changed; before, the command could end with "cannot access local variable 'local_ssds'" (#329)
- `repair`: after Ctrl+C, the command that rolls back or finishes the interrupted run is printed. Before, the message said to run the same command again, which cannot finish an interrupted restore. The progress display stops too; before, it kept writing over the messages and could crash Python on exit (#329)
- Printed `gcloud` and `gce-rescue` commands name the project (#329)
- `repair`: a VM with Local SSD, a bare metal VM or an accelerator-optimized VM is no longer stopped for a machine type change after an out-of-memory kill, because Compute Engine does not support the change in place; such machine types are also not proposed or accepted (#291)
- `repair`: an API error while preparing the machine type change, such as a missing `compute.machineTypes.list` permission, no longer stops the other repairs (#294)
- `diagnose`: a console full of `A start job is running for ...` lines of a VM that waits for a LUKS passphrase is analysed in seconds instead of minutes (#330)
- `repair`: `Failed to mount /mnt/data` now names the fstab entry to repair, and `mnt-my\x2ddata.mount` is read as `/mnt/my-data` instead of `/mnt/my/data`; before, the failed entry stayed in fstab (#311)
- `diagnose` / `repair`: mount errors from startup scripts and kubelet are no longer read as fstab errors, and an fstab finding without a target no longer blocks another repair (#304)
- `diagnose` / `repair`: `PARTUUID=` and `PARTLABEL=` entries are no longer shown as `UUID=` and `LABEL=` (#380)
- `diagnose` / `rescue` / `repair`: a Windows data disk no longer makes a Linux VM look like Windows; the boot disk decides (#381)
- `diagnose` / `rescue` / `repair`: a Linux VM whose boot disk or project has `windows` in its name, for example `windows-exporter`, is no longer treated as Windows when the disk has a license
- `diagnose`: mounting a device that does not exist is no longer reported as filesystem corruption (#379)
- `rescue` / `repair`: the trusted image policy check also reads the denied projects when the policy has an allowed list, and accepts values with the `is:` prefix (#392)
- `restore` / `repair`: all pages of the snapshot list are read, so the newest safety snapshot is also found in a project with many snapshots (#391)
- `diagnose`: automatic repair is also recommended when the missing device is an NVMe device or a `/dev/disk/by-partuuid/` or `/dev/disk/by-partlabel/` path (#390)

## [2.7.1] - 2026-11-23

### Security
- `rescue` / `restore` / `repair`: the saved progress record used to resume or roll back an interrupted run is now checked before use. A record that is malformed, belongs to another VM, zone or project, or contains unexpected fields is ignored with a warning, and its text is never printed unescaped. The log file of a resumed run is always a new file in the current directory
- `rescue` / `restore`: before resuming or rolling back, gce-rescue now confirms that each disk it would delete, attach or detach belongs to the rescue of this VM. Rescue disks and pre-rescue snapshots record the VM's instance ID, original boot disk and its auto-delete setting in their description for this. The boot disk counts as confirmed only through the record on the rescue disk attached to the VM. Otherwise (for example after the rescue disk was detached, or after `--no-snapshot`) you are shown the disk's details, including any gce-rescue snapshot of it, and must type its name before it is used. If the boot disk cannot be put back, a rollback detaches and deletes nothing, so the VM keeps the disk it boots from; a rollback never detaches the current boot disk unless it puts a boot disk back. Steps that cannot be confirmed are skipped and the command to check the disk is printed. A rollback no longer deletes the safety snapshot; the delete command is printed instead. A rescue disk attached as a data disk (for example one you kept and attached again) is never deleted. `restore` only detaches the rescue disk when it is a disk named `rescue-disk-<number>` attached as the boot disk, and turns auto-delete back on only when the rescue disk recorded it
- Windows `rescue`: gce-rescue no longer creates the `rescue_admin` account or a password for it. After rescue, get a password with `gcloud compute reset-windows-password VM --user=rescue_admin` (printed in the rescue output). `restore` puts the VM's `windows-keys` metadata back to its state before rescue, so the account is not created on the restored OS
- `diagnose` / `repair`: control characters from the serial console are escaped in the report and in the debug log instead of being passed to the terminal
- `repair`: fstab repair targets read from the serial console are limited to plain device names, identifiers and paths before they are written into the rescue startup script
- `rescue`: other startup and Sysprep scripts in metadata (`startup-script-url`, `windows-startup-script-cmd`/`-bat`/`-url`, `sysprep-specialize-script-*`) are paused while the VM is in rescue mode, so the rescue OS does not run them; `restore` puts them back. `restore` only brings back the metadata keys that rescue backed up or added
- `rescue`: a new rescue never uses an existing disk as its rescue disk. If a disk with the generated `rescue-disk-<number>` name already exists (another rescue started in the same second, or a disk created in advance), a different name is used

### Fixed
- Rollback reports a failure when re-attaching or detaching a disk, or restoring metadata, does not complete, instead of reporting it as done

### Upgrade notes
- Disks and snapshots created by 2.7.0 or older carry no ownership record. Resuming or rolling back a run started by an older version may ask you to confirm the boot disk, keep the rescue disk for you to delete, and leave auto-delete off on the boot disk (the command to turn it back on is printed)
- A resumed `restore` that was interrupted after detaching the rescue disk asks you to type the boot disk name, and keeps the rescue disk; the command to check it is printed
- If you used Windows rescue with 2.7.0 or older, restore the VM with 2.7.1 and delete local `gce-rescue` log files from that rescue

## [2.7.0] - 2026-11-14

### Added
- `repair`: automatic Windows Boot Manager (BCD) repair. `windows_boot_manager` findings (`0xc000000e`, `0xc000000f`, `0xc0000225`, `0xc000014c`, `BOOTMGR is missing`) are now auto-repaired via `windows_bcd_fix.ps1` without `--fix-script` (#232, #227, contributed by @rubensalmeida)
- Windows: packaged BCD repair script `windows_bcd_fix.ps1` for `repair --fix-script`. It finds the offline Windows volume, refuses BitLocker-locked volumes with unlock steps, backs up an existing BCD store and rebuilds it with `bcdboot` on UEFI and BIOS disks (#150, #197, contributed by @rubensalmeida)
- `repair` / `rescue`: bare `--fix-script` names (for example `--fix-script=windows_bcd_fix.ps1`) now resolve against the packaged `startup_scripts/fixes/` directory when not found in the current directory, missing bare names list available bundled scripts, and `repair --help` lists the bundled script names (#211, #234, contributed by @rubensalmeida)
- `repair`: automatic SELinux repair on Linux. Schedules a full relabel (`/.autorelabel`) when the policy is installed. A `SELINUXTYPE=` that names a policy that is not installed is switched back to the installed one; a missing policy is reinstalled with the package manager and a relabel is scheduled. If the reinstall is not possible, SELinux is disabled on the kernel command line (`selinux=0`) so the VM boots, and the repair output lists the steps to turn it back on. A relabel loop caused by an `autorelabel` kernel argument is ended by removing the argument. A relabel in progress is left alone. Changed files are backed up to `/var/backups/gce-rescue/` (#174)
- `repair`: the User-Agent now records the fix categories applied (`fix/<cat1+cat2>`, or `fix/custom` for `--fix-script`) and rollback API calls are tagged with `step/rollback-<step>`, so a session's rollback is visible in usage tracking
- `repair`: fix scripts receive `OS_FLAVOR` and `BOOT_MODE` environment variables (#92)

### Fixed
- `restore`: the safety-snapshot check looked for `pre-rescue-<vm-name>-*`, but snapshots are named after the boot disk, so restore printed "No safety snapshot found" for any VM whose disk name differs from its name. It now looks up `pre-rescue-<disk-name>-*` (#85)
- `restore` left `enable-guest-attributes=TRUE` on the VM after every rescue, even when the VM never had the key or had it set to `FALSE`. `rescue` now records the key's original value (or that it was absent), and `restore` puts it back or removes it. VMs rescued by an older version keep the current behaviour (#146)
- `restore` re-attached the boot disk with its disk name as the device name and auto-delete off, so Terraform and other config tools saw drift (the original is usually `persistent-disk-0` with auto-delete on). `rescue` now records the boot disk's device name, auto-delete, mode and interface, and `restore` re-attaches it with those values. Without the record (rescued by an older version), the old behaviour is kept (#170)
- `repair --quiet` now checks for an interrupted rescue before starting. If one is found it exits with code 1 and prints the step reached and the commands to roll back or resume, instead of starting a second rescue over the first; it never rolls back or resumes on its own (#154)
- `rescue --quiet` and `restore --quiet` skipped interrupted-run detection, so automation re-running them after a network drop or host reboot failed later on the VM state without saying how to recover. Both now check for an incomplete run of the same command first; if one is found they exit with code 1, change nothing, and print the step reached and the commands to roll back or resume. They never roll back or resume on their own. Interactive behaviour is unchanged (#212, #223, contributed by @kirtxn)
- `repair`: fstab device timeouts that systemd reports by unit name (`A start job is running for dev-sdc.device`, `dev-disk-by\x2duuid-….device`) or by mount point (`Dependency failed for /datadisk.`) are now repaired; previously `repair` reported that it could not identify the fstab entry. Mount point targets match only the fstab mount point field (#109)
- `rescue`: resuming a rescue that was interrupted after its metadata step overwrote `rescue-backup-startup-script` with rescue's own script, so the VM's original startup script was lost and `restore` put rescue's script back in its place. The metadata step now keeps an existing `rescue-backup-*` value, and does not create a backup from a script an earlier attempt of the same rescue set. Same for `windows-startup-script-ps1` (#213, #222, contributed by @kirtxn)

### Security
- `Pipfile.lock`: certifi 2026.10.19 and pyasn1 0.6.5

### Contributors
Thanks to @kirtxn and @rubensalmeida for the changes in this release.

## [2.6.0] - 2026-10-16

### Added
- `repair`: automatic initramfs repair on Linux. Rebuilds the initramfs of the kernel that failed to boot (`dracut` on RHEL-family and SLES, `mkinitramfs` on Debian/Ubuntu), validates the new image before it replaces the old one, adds a missing `initrd` line to the boot entry and regenerates GRUB. If the rebuild fails, the previous installed kernel is made the default; if there is no other kernel, the repair reports FAILED and leaves the disk unchanged. Changed files are backed up to `/var/backups/gce-rescue/`; kernels and modules are never deleted. Not attempted for LVM or LUKS root filesystems (#173, #181, #182, contributed by @kirtxn)
- `repair`: automatic repair of a full boot disk on Linux. Resizes the boot disk (prompts for the size, default +5 GB, or `--resize-disk-gb N`), then grows the root partition and ext4/XFS filesystem in rescue mode and reports the largest directories. No files are deleted. With `--quiet`, the disk is resized only when `--resize-disk-gb` is given (#177, #178, contributed by @srijan116)
- `diagnose`: detects GRUB `file '/boot/initramfs-…' not found` when GRUB wraps the line on the serial console, as seen on RHEL 9 family VMs that stop at the GRUB menu (#182, contributed by @kirtxn)

### Fixed
- `diagnose`: GRUB findings now show "Auto-repair (recommended)"; when GRUB only reports a missing initramfs, the fix steps describe the initramfs rebuild instead of a GRUB reinstall (#183)
- `repair --help` listed filesystem repair, which is not available yet, and said Windows VMs cannot use `repair`; it now lists the supported fixes and the Windows `--fix-script` option
- After an initramfs repair, boot verification waits up to 270 seconds, because a missing storage driver only surfaces after the dracut root-device timeout
- Windows: `rescue` output, `--fix-script` help and the rescue VM instructions no longer assume the original disk is mounted at `D:`; partitions get the next free drive letter from `D:` onward. The `bcdboot` boot-repair hint now assigns a letter to the original disk's EFI partition first instead of targeting the rescue VM's `C:` (#125, #185, contributed by @rubensalmeida)

### Contributors
Thanks to @kirtxn, @srijan116 and @rubensalmeida for the changes in this release. Welcome @rubensalmeida, who made their first contribution in #185.

## [2.5.0] - 2026-08-23

### Added
- `repair`: automatic GRUB bootloader repair on Linux. The `grub` category (missing or empty `grub.cfg`, broken kernel paths, invalid filesystem UUIDs, corrupt EFI modules) is now auto-repaired by chrooting into the affected disk, regenerating the GRUB configuration and reinstalling the bootloader. Detects separate `/boot` and `/boot/efi` partitions and handles Debian/Ubuntu and RHEL-family distributions. Validated end to end against five real failure modes (#157, #158)
- `diagnose`: Windows support. Patterns are now scoped to the VM's operating system, and two Windows categories ship: `windows_boot_manager` (BCD/winload failures such as `0xc000000e`, `0xc0000001`, `0xc0000034`, `0xc0000225`) and `windows_bugcheck` (STOP codes, requires EMS). Windows boot errors are read from serial port 2, where the boot manager and SAC/EMS write them (#152)

### Fixed
- Windows: post-repair boot verification reported a VM as healthy while it was stuck at a boot-manager error, because verification only read serial port 1 with Linux patterns. Verification now applies Windows patterns against port 2 (#124, #152)
- Tests: running `pytest` no longer leaves CLI log files in the repository root (#163)

## [2.4.0] - 2026-07-24

### Added
- `diagnose`: expanded from fstab-only to 21 boot-failure categories (81 patterns) across the boot chain, storage, kernel, and runtime (#148)
- `repair`: multi-category repair engine — dependency-ordered fixes, aggregated serial results, category-based verification timeout floors, mandatory snapshot for destructive fixes, and per-session completion tokens so repeated repairs cannot short-circuit on a stale signal (#151)
- CLI: prints a notice when a newer version is available on PyPI (checked at most once daily, cached; disable with `GCE_RESCUE_DISABLE_VERSION_CHECK=1`) (#156)

### Fixed
- Windows: VMs could become unbootable (`0xc000000e`) after a rescue/restore cycle — same-family rescue disks share a GPT disk GUID, and resolving the collision invalidated the disk's BCD. Rescue now automatically selects an image family different from the target's so the collision never occurs; if a GUID change is still detected (custom images), the mount script warns with repair guidance instead of modifying the BCD (#149)
- `rescue`/`repair`: startup verification timeouts now report how long was waited and capture recent serial output to the log for diagnosis (#133)

### Security
- pyasn1 pinned to 0.6.3 — fixes a denial-of-service via unbounded recursion on crafted ASN.1 input (#130)

## [2.3.1] - 2026-07-01

### Fixed
- Deterministic rescue completion signal for Windows (and Linux). Verification previously relied only on the serial console, which can drop the startup script's final output before the process exits — so the `GCE-RESCUE-COMPLETE` marker never reached serial and verification falsely timed out even though the rescue succeeded. The startup script now sets a guest attribute (`gce-rescue/status=COMPLETE`) and verification polls that first, with the serial marker kept as a fallback (#144).
- `repair` now pre-flights Local SSDs the same way `rescue` does: in `--quiet` mode it requires `--force` (with a clear hint) and shows a data-loss warning before the confirmation prompt, instead of failing mid-operation with a raw "undefined value for discard-local-ssd" API error (#135).

## [2.3.0] - 2026-06-30

### Added
- Up-front detection of organization-policy rescue-image blocks. When a project enforces `constraints/compute.trustedImageProjects` and the default rescue image's project (e.g. `debian-cloud` / `windows-cloud`) is not allowed, `rescue` and `repair` now fail fast **before any change is made** — the VM is never stopped (zero downtime) — with an actionable error that names the allowed image projects and shows a copy-pasteable `--rescue-image` example. A pre-flight org-policy query (`getEffectiveOrgPolicy`) catches the common case; if the policy cannot be read, a creation-time safety net surfaces the same guidance and rolls back cleanly. Previously this surfaced only mid-operation, after the VM was already stopped and snapshotted (#137, #122).
- `--verification-timeout=SECONDS` flag for `rescue` and `repair` to override the startup-script verification timeout. OS-aware defaults (Linux 300s, Windows 600s) replace the previous fixed 120s, fixing intermittent false verification failures on slow-booting Windows rescue VMs whose mount script can take several minutes to detect the affected disk (#131, #123).

### Fixed
- Cleaner error output across `rescue`, `restore`, and `repair`: removed a doubled `ERROR: ERROR:` prefix and stray empty `ERROR:` lines, and operation errors no longer interleave with the live progress spinner — they now print after the step resolves to `FAILED.` (#137).

### Changed
- Dependency and GitHub Actions maintenance updates (#112–#117).

## [2.2.0] - 2026-06-12

### Added
- `--fix-script` flag for `rescue` and `repair`: run a custom fix script (bash on Linux, PowerShell on Windows) against the affected disk after it is mounted in rescue mode. On `repair` this skips diagnosis and applies the supplied fix, followed by automatic restore and boot verification; on `rescue` the VM stays in rescue mode for inspection after the fix runs. Designed for large-scale events where many VMs share one known fix (e.g. a faulty driver or agent update that leaves a fleet unbootable) and for one-off repairs the fix catalog does not cover. The script is validated at pre-flight (existence, size vs the metadata limit, CRLF normalization) and previewed in the confirmation prompt; `--quiet` skips the prompt for automation. Scripts may optionally emit `GCE-REPAIR-RESULT:`/`GCE-REPAIR-LINE:` markers for a per-VM fix summary. Validated end-to-end on Linux and Windows (#110, #63).

## [2.1.0] - 2026-06-05

### Added
- `--rescue-image` flag for `rescue` and `repair` subcommands: supply a custom rescue disk image URL (specific image or family form). The image must match the target VM's OS family (linux/windows) and architecture (x86_64/arm64). Useful for restricted-image org policies, hardened or pre-configured rescue environments, and recovery with a specific kernel/toolset (#94, contributed by @SureshkumarRamakrishnan; #103).

### Fixed
- fstab repair correctly extracts targets for NVMe boot disks (`/dev/nvme0n1p1`-style device paths). Affects users on machine types with NVMe boot disks (e.g. C3, C4) (#98, #100).

## [2.0.1] - 2026-05-21

### Fixed
- Test failures under sandboxed test environments (e.g., Bazel/Forge): CLI handlers were writing log files to the working directory, which is read-only under sandboxed runners. An autouse fixture in `gce_rescue_v2/tests/conftest.py` redirects to `TEST_TMPDIR` when set (#88).

### Changed
- Post-GA README and CI workflow updates (#83).

## [2.0.0] - 2026-03-04

### GA Release
- CLI command renamed from `gce-rescue-v2` to `gce-rescue`
- V1 legacy available as `gce-rescue-v1`
- Development status: Production/Stable

### Fixed
- Bare `except:` in create_disk.py replaced with `except Exception:`
- Package data path in pyproject.toml (`core/patterns/` -> `core/diagnose_rules/`)

## [2.0.0-beta.5] - 2026-02-15

### Added

- **`diagnose` command**: Read-only boot diagnostics from serial console
  - Pattern library for fstab errors (UUID not found, device missing, mount
    failed, emergency mode, dependency failed, device timeout, fsck failed)
  - OS detection and license type display (PAYG, BYOL, free-tier)
  - Tiered deduplication (category + description level)
  - Multiple output formats: table, json, yaml
  - Context lines showing surrounding serial output for each error

- **`repair` command**: Automated diagnose-fix-restore in one command (Linux only)
  - Embeds fix script directly in startup script (no SSH needed)
  - Creates backup snapshot before any changes (default: enabled)
  - Backs up modified files on disk (e.g., `/etc/fstab.gce-repair-backup`)
  - Structured result parsing from serial console markers
  - Multi-line progress display showing rescue/repair/restore phases
  - Supports `--no-snapshot` for faster repair
  - Resume support for interrupted repair operations
  - fstab fix script: comments out invalid UUID, device, and label entries

### Improved

- **Safety and transparency**: Users now see exactly what the tool will change
  - Rescue confirmation lists all major changes (disk detach, metadata
    replacement, rescue disk creation)
  - Restore confirmation shows disk swap, metadata restore, rescue disk deletion
  - All repair failure paths show backup snapshot name for recovery
  - Snapshot cleanup hint shown after successful restore with `gcloud` delete
    command
  - Repair results show fstab backup location on disk

- **Documentation**: Complete overhaul of internal docs
  - Architecture doc rewritten with diagrams and safety mechanism details
  - CLI reference updated with decision tree, diagnose and repair sections
  - FAQ updated with repair safety info, roadmap, and new feature tables
  - Contributing guide updated with fix script and boot pattern guides

### Fixed

- Entry point in pyproject.toml corrected from `gce-rescue` to `gce-rescue-v2`
- Snapshot-on-resume: snapshot name restored from checkpoint context
- Graceful degradation when `instances.get` returns 403

## [2.0.0-beta.4] - 2026-02-02

### Added

- **ARM64 Support**: Automatic architecture detection and rescue image selection
  - Detects ARM64 from disk architecture field or T2A machine type
  - Auto-selects `debian-12-arm64` rescue image for ARM64 instances
  - Works with Ampere Altra (T2A) VMs

- **Unsupported VM Blocking**: Clear validation errors for incompatible VM types
  - Blocks Shielded VMs with Secure Boot (can't boot unsigned rescue disk)
  - Blocks Confidential VMs (encrypted memory prevents external disk access)
  - Includes actionable suggestions in error messages

## [2.0.0-beta.4] - 2026-01-20

### Added

- **Session Recovery**: Resume or rollback interrupted rescue/restore operations
  - Checkpoint stored in VM metadata (`gce-rescue-checkpoint`)
  - Detects incomplete operations on next run
  - Interactive prompt: Continue, Rollback, or Abort
  - Idempotent operations handle partial state gracefully
  - Progress resumes from where it left off (e.g., `(3/5)` not `(0/5)`)
  - Log file persists across session recovery

- **Transitional State Handling**: Graceful handling of VM states
  - Handles STAGING, PROVISIONING, STOPPING states during resume
  - Waits for stable state before proceeding

- **Private Network VM Support**: Better UX for VMs without external IP
  - Shows internal IP when no external IP exists
  - Provides IAP tunnel command for RDP access

### Fixed

- Windows rescue password now preserved across session recovery
- Completed checkpoints auto-cleared to prevent stale state errors

## [2.0.0-beta.3] - 2025-01-14

### Added

- **Serial Console Verification**: Polls serial console for `GCE-RESCUE-COMPLETE` marker
  - 120 second timeout with warning (doesn't fail)
  - Confirms startup script actually ran successfully

- **Progress Spinner**: Visual progress indicator during operations
  - Shows current phase with step count (e.g., `(3/5) [Stopping -> ...]`)
  - Clean single-line updates

- **Browser SSH Option**: Added browser-based SSH connection option
  - Shows both gcloud CLI and Cloud Console SSH URL
  - Includes IAP tunnel hint for private VMs

- **Safer Confirmation Default**: Changed default from Yes to No (`y/N`)
  - Prevents accidental confirmations
  - Explicit 'y' required to proceed

- **Usage Tracking**: User-Agent headers for internal metrics
  - Tracks rescue/restore lifecycle phases
  - Hierarchical labels (rescue/validate, rescue/execute, etc.)

- **Auto Debug Log**: Automatic log file creation on errors
  - Saved to temp directory with timestamp
  - Includes full debug output for troubleshooting

- **Improved CLI Output**: gcloud-style formatting
  - Color-coded status (green OK, red FAIL, yellow WARN)
  - Better error messages with permission guidance
  - Clear next steps after rescue/restore

### Fixed

- SCRATCH disk handling in restore orchestration
- User-Agent format consistency (hyphen not underscore)
- Local SSD warning clarified: "data lost" instead of "disk deleted"

## [2.0.0-beta.2] - 2025-01-07

### Added

- **Local SSD Handling**: Proper handling of VMs with scratch disks
  - SCRATCH disks excluded from detach/restore operations
  - Clear warning when Local SSD data will be lost
  - Prevents restore failures on VMs with ephemeral storage

- **Enhanced Error Messages**: More actionable error guidance
  - Specific suggestions for common failure scenarios

### Fixed

- Early validation for missing project ID
- CLI updated to industry standard format
- Suppressed noisy httplib2 timeout warnings
- Resolved pylint warnings in V1 code

### Documentation

- Comprehensive V2 README rewrite with customer focus
- Added Linux and Windows example workflows
- Updated What's New comparison table

## [2.0.0-beta.1] - 2025-12-11

### Added

- **Windows Support**: Full support for Windows Server VMs
  - Automatic OS detection via `guestOsFeatures`, licenses, and disk source
  - Windows Server 2022 as rescue environment
  - PowerShell startup script for automatic disk mounting
  - Auto-generated `rescue_admin` account for RDP access
  - Credentials displayed immediately after rescue completes

- **Auto-Rollback**: Automatic rollback on failure
  - All operations tracked with rollback data
  - LIFO (Last In, First Out) rollback order
  - Graceful handling of partial failures

- **Safety Snapshots**: Snapshot creation before rescue (default enabled)
  - Async snapshot creation for faster operation
  - `--no-snapshot` flag to skip if needed
  - Snapshot verification before attaching affected disk

- **New CLI**: Simplified, gcloud-style interface
  - Separate `rescue` and `restore` commands
  - Minimal flags for beta (removed risky overrides)
  - `--quiet` mode for automation
  - Multiple output formats: json, yaml, table

- **Modular Architecture**: Clean separation of concerns
  - Individual operation classes (StopVM, StartVM, AttachDisk, etc.)
  - Orchestrators for rescue and restore workflows
  - Validators for pre-flight checks
  - State tracking for rollback

### Changed

- Default rescue image upgraded to Debian 12 (for XFS/Btrfs compatibility)
- Affected disk mount point renamed from "original disk" to "affected disk"
- Improved error messages with actionable suggestions

### Fixed

- XFS filesystem duplicate UUID handling with `nouuid` mount option
- XFS dirty journal handling with `norecovery` fallback
- Windows Guest Agent password reset timing issues

## [1.x] - Legacy

See the original GCE Rescue documentation for v1.x changes.
