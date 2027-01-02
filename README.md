# GCE Rescue

[![V2 CI](https://github.com/GoogleCloudPlatform/gce-rescue/actions/workflows/v2-ci.yml/badge.svg?branch=main)](https://github.com/GoogleCloudPlatform/gce-rescue/actions/workflows/v2-ci.yml?query=branch%3Amain)
[![PyPI version](https://img.shields.io/pypi/v/gce-rescue)](https://pypi.org/project/gce-rescue/)
[![Python](https://img.shields.io/pypi/pyversions/gce-rescue)](https://pypi.org/project/gce-rescue/)
[![License](https://img.shields.io/github/license/GoogleCloudPlatform/gce-rescue)](https://github.com/GoogleCloudPlatform/gce-rescue/blob/main/LICENSE)

Rescue unbootable Google Compute Engine VMs by swapping disks on the same VM — no new instance created, same IP, no data loss. Creates a safety snapshot before any changes.

**Auto-fix path**: The `repair` command reads serial console output, identifies
the boot failure, and applies a fix automatically end to end.

**Rescue path**: When auto-fix is not available for the detected issue, the
`rescue` command swaps your broken boot disk with a rescue disk and attaches the
original boot disk as a secondary disk, providing a rescue environment for manual
repair. Once fixed, the `restore` command puts your fixed boot disk back.

```bash
gce-rescue diagnose my-vm --zone=us-central1-a    # What's wrong?
gce-rescue repair my-vm --zone=us-central1-a      # Auto-fix it
```

<p align="center">
  <img src="gce-rescue.svg" alt="GCE Rescue Workflow" width="600">
</p>

> **Note**: GCE Rescue is not an officially supported Google Cloud product. The Google Cloud Support team maintains this repository.

**Requirements:** Python >= 3.9, [gcloud CLI](https://cloud.google.com/sdk/docs/install), `roles/compute.instanceAdmin.v1` IAM role.

## Installation

### Google Cloud Shell (recommended)

Open <a href="https://shell.cloud.google.com" target="_blank">Cloud Shell</a> — Python, gcloud, and authentication are already set up.

```bash
pip install gce-rescue
```

Verify the installation:

```bash
gce-rescue -h
```

> If `gce-rescue` is not found after install, start a new shell session or run:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

<details>
<summary><b>Local Machine</b></summary>
<br>

**Linux / macOS**

```bash
curl -sSL https://raw.githubusercontent.com/GoogleCloudPlatform/gce-rescue/main/install.sh | bash
```

May require `sudo` if Python or pip is not installed.

**Windows** (run PowerShell as Administrator)

```powershell
irm https://raw.githubusercontent.com/GoogleCloudPlatform/gce-rescue/main/install.ps1 | iex
```

The installers handle all prerequisites (Python, gcloud, PATH, authentication)
and will prompt before installing anything.

---

**Install from source** (requires Python >= 3.9, [gcloud CLI](https://cloud.google.com/sdk/docs/install), Git)

```bash
git clone https://github.com/GoogleCloudPlatform/gce-rescue.git
cd gce-rescue
pip install .
```

</details>

## Usage

**Start with diagnose** — understand what's wrong (safe, read-only)
   ```bash
   gce-rescue diagnose VM_NAME --zone=ZONE
   ```

**Auto-fix available?** — let repair handle it automatically
   ```bash
   gce-rescue repair VM_NAME --zone=ZONE
   ```

**Already know the fix?** — supply your own fix script (skips diagnosis)
   ```bash
   gce-rescue repair VM_NAME --zone=ZONE --fix-script=fix.sh
   ```
   Ideal for large-scale events where many VMs share one known fix: the script
   runs against the mounted boot disk, then the VM is restored and boot-verified
   automatically. Add `--quiet` for automation.

**Need manual access?** — enter rescue mode, fix it yourself
   ```bash
   gce-rescue rescue VM_NAME --zone=ZONE
   
   # SSH/RDP in, fix the issue on /mnt/sysroot

   gce-rescue restore VM_NAME --zone=ZONE
   ```

| Command | What it does | Modifies VM? |
|---------|-------------|:---:|
| `diagnose` | Identifies boot errors from serial console output | No |
| `repair` | Diagnoses and fixes boot issues automatically | Yes |
| `rescue` | Provides a rescue environment for investigation via SSH/RDP | Yes |
| `restore` | Reverses rescue, puts your fixed boot disk back | Yes |

All operations create a snapshot before changes, roll back automatically on
failure, and can resume if interrupted.

### Repair exit codes

`repair` exits with **0** if no fault needs repair or the repair completes
without detecting further boot errors. An inconclusive boot check alone
doesn't count as a failure. Declining the confirmation also exits with **0**.

It exits with **1** if a repair fails, a fault needs manual repair, a disk
resize is skipped, or a prompt cannot be answered. With `--quiet`, a VM
already in rescue mode is left untouched. The command prints how to continue
or restore the VM and exits with **1**.

If the latest boot neither finishes nor shows a known fault, `repair` saves an
evidence bundle (`gce-rescue-evidence-VM_NAME-TIME.zip`) in the current
directory: the serial port output, the instance description without metadata
values, and the disk layout. Review it before you share it, because programs on
the VM can print private data. `repair` then offers rescue mode and, on Linux,
prints what to check on the disk. With `--quiet` it only saves the bundle. It
exits with **1** in every case, because nothing was repaired.

### Rescue exit codes

`rescue` exits with **0** if the VM is in rescue mode, even if the disk mount
could not be confirmed in time.

It exits with **1** if the VM could not be put into rescue mode, its disk could
not be mounted, or the `--fix-script` failed. In the last two cases the VM
stays in rescue mode, so that you can look into it.

<details>
<summary><b>Sample output: diagnose</b></summary>

```
$ gce-rescue diagnose my-vm --zone=us-central1-a
Diagnosis: my-vm (us-central1-a)
Status:    RUNNING
OS:        Linux (debian-12-bookworm, x86_64, Free)
Result:    Found 1 boot error(s)

  [fstab_bad_uuid] Bad UUID in /etc/fstab (critical)
    Line: UUID=abcd-1234  /data  ext4  defaults  0  2
    Fix:  Remove or correct the fstab entry, then reboot

  Recommended: gce-rescue repair my-vm --zone=us-central1-a
```

</details>

## Authentication

| Environment | Setup |
|---|---|
| Cloud Shell | Pre-authenticated, nothing to do |
| GCE VM (with service account) | Automatic via metadata server |
| GCE VM (without compute scopes) | `gcloud auth application-default login` |
| Local machine | `gcloud auth application-default login` |

More info: [Application Default Credentials](https://cloud.google.com/docs/authentication/provide-credentials-adc)

### Flags

| Flag | Description |
|------|-------------|
| `--zone` | GCP zone (required) |
| `--project` | GCP project (default: current gcloud config) |
| `--no-snapshot` | Skip safety snapshot (faster). `repair` refuses it for filesystem and disk-full repairs, which need the snapshot as their only way back. |
| `--rescue-image` | Custom rescue disk image URL (must match VM's OS family + architecture + firmware). Useful for restricted-image org policies or hardened rescue environments. Needed for a VM that boots with BIOS, which means that its boot disk lists guest OS features without `UEFI_COMPATIBLE`, or none (older or imported images): the default images are UEFI images, and Compute Engine only accepts a rescue disk with the UEFI setting of the VM. Use an image without `UEFI_COMPATIBLE`; `gcloud compute images describe IMAGE --project=PROJECT --format='value(guestOsFeatures[].type)'` shows the features of an image. Available for `rescue` and `repair`. |
| `--fix-script` | Path to a custom fix script (bash on Linux, PowerShell on Windows) to run against the affected disk after it is mounted — skips diagnosis. With `repair` the VM is restored and boot-verified afterwards; with `rescue` it stays in rescue mode for inspection. The affected disk is mounted at `/mnt/sysroot` on Linux; on Windows its partitions get drive letters from `D:` onward (iterate non-`C:` volumes rather than assuming `D:`). Linux scripts receive two exported environment variables describing the affected disk: `OS_FLAVOR` (the boot disk's license name, e.g. `debian-12-bookworm`, `rhel-9-server`, `ubuntu-2204-lts`; the disk name if it has no license, or `unknown`) and `BOOT_MODE` (`uefi`, `bios` or `unknown`, read from the VM's boot disk configuration before rescue, not from the rescue VM's firmware). The script must fit the VM's OS: a `.ps1` file is refused for Linux and a `.sh` file for Windows. The fix counts as failed if a bash script ends with an exit code other than 0, or if the script prints `GCE-REPAIR-RESULT:FAILED:<reason>`. A PowerShell script must not call `exit`, which would end the whole startup script. |
| `--verification-timeout` | Seconds to wait for the rescue VM startup script to complete (serial console marker). Overrides the OS-aware default (Linux: 300, Windows: 600). Raise it for slow-booting VMs. Available for `rescue` and `repair`. |
| `--machine-type` | Machine type `repair` moves the VM to when it finds out-of-memory kills (e.g. `e2-medium`). Without it, `repair` proposes the next size of the same series and asks for confirmation; with `--quiet`, the change is skipped and `repair` exits with code 1. If the VM ran out of memory only once, try a restart first (`gcloud compute instances reset`): a larger machine type costs more to run. Needs `compute.instances.setMachineType`. Custom types such as `e2-custom-2-8192` work too. |
| `--quiet` | No confirmation prompts (for automation) |
| `--format` | Output format: `json`, `yaml`, `table`. See [JSON and YAML output](#json-and-yaml-output) |

### JSON and YAML output

With `--format=json` or `--format=yaml`, stdout gets one document and nothing
else, on success and on failure. Progress, prompts and messages go to stderr.
Exit codes are the same as without `--format`.

```bash
gce-rescue rescue my-vm --zone=us-central1-a --quiet --format=json 2>rescue.log | jq .status
```

| Field | Description |
|-------|-------------|
| `instanceName`, `zone`, `project`, `operation` | What the command ran on, and the command itself |
| `success` | `true` when the command did its work. `false` when it failed, was cancelled or rolled back an earlier run |
| `status` | `RESCUE_MODE` after `rescue`, also when its disk could not be mounted or the `--fix-script` failed; `RUNNING` after `restore` and `repair` (`RESCUE_MODE` if `repair` found no known fault and you chose rescue mode); otherwise `FAILED`, `ABORTED` (declined at a prompt), `ROLLED_BACK` or `INTERRUPTED` |
| `error`, `failedStep` | Only when the exit code is not 0: the reason, and the step that failed (`null` if no step can be named) |
| `mountStatus` | Only for `rescue`, once the VM is in rescue mode: `mounted`, `failed`, or `unconfirmed` when the disk mount was not confirmed in time |
| `evidenceBundle` | Only for `repair`, when the latest boot hangs without a known fault: path of the evidence bundle |
| `repairStatus`, `fixes`, `fixedCount`, `bootVerified`, `bootErrors`, `snapshotName` | Only for `repair`: what was repaired and how the VM booted afterwards (`bootVerified` is `null` when the boot could not be confirmed) |

A successful `diagnose` prints the diagnosis with `operation` and `success`
added; its `status` is the state of the VM.

### Update check

At the end of `rescue`, `restore`, `diagnose`, and `repair`, the CLI checks PyPI
(`https://pypi.org/pypi/gce-rescue/json`) for a newer release and prints an
upgrade notice to stderr if one exists. The check runs at most once every 24
hours (cached in `~/.config/gce-rescue/version-check.json`), never delays or
fails a command, and is skipped entirely with `--quiet`, with machine-readable
`--format` values, or when the environment variable
`GCE_RESCUE_DISABLE_VERSION_CHECK=1` is set — use the variable in restricted
networks where outbound calls to pypi.org are unwanted.

## Features

| Feature | Description |
|---------|-------------|
| **Linux + Windows** | Auto-detects OS, uses appropriate rescue environment |
| **Boot Diagnostics** | Serial console analysis across 21 Linux boot-failure categories (fstab, GRUB, kernel, filesystem, network, storage) and Windows boot-manager / bugcheck errors |
| **Auto-Repair** | Automated fixes on Linux for fstab and GRUB errors, missing or corrupt initramfs, missing or invalid `/etc/machine-id`, full boot disks, SELinux policy/relabel failures, and out-of-memory kills (larger machine type) (more categories planned) |
| **Custom Fix Scripts** | Bring your own fix (`--fix-script`) for known issues at scale — no diagnosis needed |
| **Automatic Rollback** | Operations roll back on failure |
| **Session Recovery** | Resume or rollback interrupted operations |
| **Safety Snapshots** | Backup snapshot before any changes (default) |
| **ARM64 Support** | Automatic architecture detection |

## Permissions

`roles/compute.instanceAdmin.v1` includes all permissions needed for every command.

| Command | Minimum Role |
|---------|-------------|
| `diagnose` | `roles/compute.viewer` |
| `rescue`, `restore`, `repair` | `roles/compute.instanceAdmin.v1` |

```bash
gcloud projects add-iam-policy-binding PROJECT_ID \
    --member="user:EMAIL" \
    --role="roles/compute.instanceAdmin.v1"
```

<details>
<summary><b>Full permissions matrix</b></summary>
<br>

| Permission | `diagnose` | `repair` | `rescue` | `restore` |
|---|:---:|:---:|:---:|:---:|
| `compute.projects.get` | x | x | x | x |
| `compute.instances.get` | x | x | x | x |
| `compute.instances.getSerialPortOutput` | x | x | x | |
| `compute.instances.listReferrers` | | x† | x† | |
| `compute.instances.stop` | | x | x | x |
| `compute.instances.start` | | x | x | x |
| `compute.instances.attachDisk` | | x | x | x |
| `compute.instances.detachDisk` | | x | x | x |
| `compute.instances.setMetadata` | | x | x | x |
| `compute.disks.create` | | x | x | |
| `compute.disks.delete` | | x | x | x |
| `compute.disks.get` | | x | x | x |
| `compute.disks.use` | | x | x | x |
| `compute.disks.createSnapshot` | | x* | x* | |
| `compute.snapshots.create` | | x* | x* | |
| `compute.snapshots.get` | | x* | x* | |
| `compute.snapshots.list` | | x | | x |
| `compute.snapshots.delete` | | x* | x* | |

\* Skippable with `--no-snapshot`, except for filesystem and disk-full repairs

† Only for a VM that was created by a managed instance group

</details>

## V1 Legacy

V1 is available as `gce-rescue-v1` for backward compatibility:

```bash
gce-rescue-v1 -n VM_NAME -z ZONE -p PROJECT
```

See the [V1 documentation](gce_rescue/README.md) for details.

## Uninstall

```bash
pip uninstall gce-rescue

# Linux/macOS (if installed via install script)
rm -rf ~/.gce-rescue
```

## Contact

GCE Rescue Team: gce-rescue-dev@google.com
