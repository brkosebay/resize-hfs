# iOS 9 device CLI and readers

## Native Data filesystem CLI

`python3 host/ipad.py prepare` installs the signed CLI and saves a plan for a
64 GB iPad2,5 on 13G36. Build the two binaries first using the commands in the
[project README](../../README.md#run-the-cli-on-a-restored-ipad-mini).
The Mac asks OpenSSH to use the cable and allows the legacy RSA host-key
algorithm for this iPad connection. SSH prompts for the root password.
The SFTP installation works on a fresh setup that lacks shell utilities
such as `id`. The helper and operation journal live on Data.

The installer prefers the local signed build. When that build is absent it
checks the digest of the [archived ARMv7 CLI](qualified/resize-hfs) and
installs the exact 54,432-byte executable verified on the restored P105.
Its SHA-256 is `94c2dd8328049ad229154756e867cfb0548b6237025d8340a409656111b8468e`.

| Mac command from the checkout | Result |
| --- | --- |
| `python3 host/ipad.py test-resize` | Installs the current build, prints the checked plan and asks for the target size before applying it. Press Return at the prompt to finish after inspection. |
| `python3 host/ipad.py inspect` | Reports mounted System and Data block counts, free bytes and provider sizes. |
| `python3 host/ipad.py plan` | Captures both LwVM headers and three HFSX headers. The Swift CLI checks the capture and the Mac recomputes the native plan ID. |
| `python3 host/ipad.py apply PLAN_ID` | Saves the preimage, executable digest and intent on the Mac. The iPad checks the plan again and issues one mounted Data resize. A fresh process on the iPad and the Mac verify the result. |
| `python3 host/ipad.py status` | Reads the durable operation record on the iPad. |
| `python3 host/ipad.py verify PLAN_ID` | Rereads mounted Data, its primary and alternate headers, and both LwVM copies. When the host intent is available it compares the preimages and rechecks the installed file's full SHA-256. |

Run the live write on an unlocked restore-test iPad with the passcode off
to reproduce the measured file-protection conditions. The native plan checks
the original System and Data geometry, the two HFS descriptors, complete
chunk ownership, and current HFSX geometry. Its ID binds the requested
transition to the LwVM header and the Data creation date and volume ID.
The mounted Data block node can return `EBUSY` on a restored iPad. The
reader opens its raw character counterpart read-only, checks the device
number against the block node and mounted filesystem, and queries its
capacity before reading aligned header windows.
Mounted free space supplies a necessary capacity check. File relocatability
is decided by the running HFS driver.

The worker uses an already-open directory on the Data mount for the resize.
It creates the root-owned journal exclusively and syncs it and its directory
before the kernel call. The worker opens a separate session so it can finish
if the SSH client disappears. Repeated submissions read the existing result.
After a disconnect, use `status` followed by `verify` with the original ID.
An incomplete journal or kernel error needs fresh readback. Preserve the
journal and the Mac's owner-private captures under `.local/p105/`.

The mounted verification checks filesystem size and identity. A complete
offline filesystem check requires Data to be unmounted in recovery.
The installed CLI exposes `inspect`, `plan --data-size 40GiB`, `apply PLAN_ID`,
`status` and `verify PLAN_ID` in an iPad terminal. The binary `headers`
subcommand emits five bounded extracts for the host planner.

## Capture the headers for a live layout plan

On iPad2,5 build 13G36, the host can collect the header extracts through an
existing SSH login. This works with an OpenSSH alias for USB forwarding or
a trusted network connection. It uses the installed Darwin utilities
`sysctl`, `df`, `ioreg`, BSD `stat` and `dd`. The login must be able to read
the mounted media's block devices. OpenSSH uses the owner's known host key
and an existing key login or authenticated multiplexed connection.

```sh
swift build --product resize-hfs
capture_dir=$(python3 device/ios9/capture_headers.py \
  --ssh-host my-ipad --output-parent "$HOME" --resize-hfs .build/debug/resize-hfs) &&
  .build/debug/resize-hfs plan --fixture "$capture_dir" --data-size 40GiB
```

`--ssh-config FILE` selects an OpenSSH configuration and `--port PORT` selects
the forwarded port. The capture checks the mount names and filesystem sizes
against the registry's media ancestry, partition IDs, UUIDs and virtual
ranges. A block read checks the open descriptor's type and major/minor
numbers and copies one 4 KiB block. Both physical LwVM copies bracket the
HFS samples. The primary HFS header, filesystem-end alternate and provider-end
alternate must agree on identity and geometry. When the two ends coincide,
one sample covers both. At most eight blocks (32 KiB) are read.
[Darwin file-descriptor stat](https://github.com/apple-oss-distributions/file_cmds/blob/main/stat/stat.1) ·
[Darwin dd input positioning](https://github.com/apple-oss-distributions/file_cmds/blob/main/dd/position.c)

The host checks the saved headers with the `resize-hfs` CLI and prints a
private directory containing the extracts and a `capture.json` record.
A single capture measures current ownership. A compatible earlier pair is
needed to establish newly released bytes. Filesystem health and the
revision-1 virtual GPT tables require separate checks.

### Import a local iPad terminal capture

This capture supports the 64 GB P105 with both mounted Data and its provider
at 40 GiB. From the repository root, use the paired device's `IPAD_UDID` to
stage a fresh request in its Media share. Run the command printed by the
last line in MTerminal on the iPad.

```sh
request_nonce=$(python3 -c 'import secrets; print(secrets.token_hex(16))')
request_dir="resize-hfs-$request_nonce"
afcclient -u "$IPAD_UDID" mkdir "$request_dir"
afcclient -u "$IPAD_UDID" put device/ios9/capture-terminal.sh "$request_dir/capture.sh"
printf 'sh /var/mobile/Media/%s/capture.sh\n' "$request_dir"
```

The terminal account needs read access to the disk and Data block devices.
A refused open is recorded in `result/status.txt`. After the iPad reports a
completed capture, retrieve the result in the same host shell and run the
plan on the validated extracts.

```sh
private_dir=$(mktemp -d)
afcclient -u "$IPAD_UDID" get -r "$request_dir/result" "$private_dir/result"
chmod 700 "$private_dir/result"
capture_dir=$(python3 -B device/ios9/capture_headers.py \
  --terminal-capture "$private_dir/result" --nonce "$request_nonce" \
  --output-parent "$private_dir" --resize-hfs .build/debug/resize-hfs) &&
  .build/debug/resize-hfs plan --fixture "$capture_dir" --data-size 40GiB
```

The importer checks the completion marker, request nonce and model/build.
It matches the opened block descriptors to both mounted provider observations
and checks stable LwVM and HFS geometry. The Swift inspector validates the
headers before the importer publishes a private fixture. The staged registry
archives contain device-specific identifiers and stay in the private input
directory. The fixture records the import time and contains the five header
extracts plus `capture.json`.

## Mounted System and Data geometry

`resize-hfs-device inspect` reports the running device model and OS build,
then measures the HFS mounts at `/` and `/private/var`. For each mount the
JSON includes the current BSD name, filesystem block size, total bytes, free
bytes and backing provider bytes. `statfs` supplies the mount source and block
counts. The reader looks up that source in IOKit and reads the IOMedia
`Size` property as a 64-bit integer. It samples both mounts twice, comparing
filesystem IDs, registry entry IDs, provider sizes and filesystem geometry.
The second sample supplies the free block count. The current build also
reports the blocks available after the HFS reserve in `filesystemAvailableBytes`.
[Darwin statfs fields](https://github.com/apple-oss-distributions/xnu/blob/xnu-3248.60.10/bsd/sys/mount.h) · [IOKit BSD name matching](https://github.com/apple-oss-distributions/IOKitUser/blob/main/IOKitLib.h)

Build the unsigned ARMv7 executable with an iPhoneOS SDK on macOS.

```sh
/bin/sh device/ios9/build-mounted.sh
python3 -m unittest discover -s device/ios9 -v
```

The build writes `device/ios9/.build/resize-hfs-device` and a static
Mach-O audit. Run the signed reader in an existing authorized shell on a
booted iPad with both volumes mounted.

```sh
./resize-hfs-device inspect
```

A successful result has `schemaVersion` 1 and scope `mounted_geometry`.
An inaccessible provider, unexpected mount, or changing layout returns a
nonzero exit status with a diagnostic on stderr. The report covers mounted
geometry. Calculating Orchard's free run still requires both physical LwVM
headers and their allocation map.

### Run from MTerminal over paired USB

On a booted iPad with MTerminal already installed, the `mobile` user can
launch the reader locally. Use a signed ARMv7 copy that the device's existing
code-signing policy permits. The build above produces the unsigned input.

From the repository root on the paired host, set `IPAD_UDID` to the target
device's identifier. Transfer the archived, device-tested reader and launcher
through the normal AFC Media service. Create `ResizeHFS` on the first transfer.

```sh
afcclient -u "$IPAD_UDID" mkdir ResizeHFS
afcclient -u "$IPAD_UDID" put device/ios9/qualified/resize-hfs-device ResizeHFS/resize-hfs-device
afcclient -u "$IPAD_UDID" put device/ios9/run-mounted.sh ResizeHFS/run
```

Open MTerminal on the iPad as `mobile` and run the following command.

```sh
sh ~/Media/ResizeHFS/run
```

The launcher sets the reader's owner-execute bit, runs `inspect`, displays
its output and saves it to `mounted-result.txt` in the same directory.
A successful run displays the mounted-geometry JSON. A failed reader run
saves its diagnostic and returns its exit status. Retrieve the result on
the paired host with the following command.

```sh
afcclient -u "$IPAD_UDID" get ResizeHFS/mounted-result.txt mounted-result.txt
```

## Passive capability probe

This ARMv7 helper checks for `iPad2,5` and kernel build `13G36`, then reports
fixed-path file categories and bounded, exact IORegistry class counts. Its
successful output contains generic target information and aggregate values.
The probe's input is the running device; it accepts no storage path or attach
request.

Build on macOS with Xcode's iPhoneOS SDK:

```sh
/bin/sh device/ios9/build-capabilities.sh
python3 -m unittest discover -s device/ios9 -v
```

The build uses explicit interface-only link stubs for the old ARMv7 system
libraries. `audit.py` checks the resulting thin Mach-O CPU/subtype, iOS 9.0
minimum, reviewed library pair and 14 required imports. A changed import
set requires review. Legacy linkers can add the separately allowed
`dyld_stub_binder` runtime symbol for [lazy binding](https://github.com/llvm/llvm-project/blob/main/lld/MachO/SyntheticSections.cpp).
The audit inspects the
file without executing it.

On macOS, test discovery also compiles the actual C counter with mocked
registry functions. Its 19 cases cover partial RPC failure, invalidation,
class-read failures and the 64-entry bound. The host executable is checked for
external registry imports before it runs. Its entry point calls only the
counter; the probe's device entry point remains unexecuted. Run it separately
with `/bin/sh device/ios9/test-passive-count.sh`.

The helper requires signing for the owner's jailbroken device. Sign a separate
copy and use the owner's trusted, device-pinned SSH transport. Keep connection
identifiers and credentials outside this project. The tested signed copy used
an ad hoc signature with SHA-1/SHA-256 digests for the legacy target.

On 28 October 2026 the probe ran on the P105 through its existing pinned iOS
SSH route. The output reported one exact `IOHDIXController`, with the drive
class count initially unavailable. A second run treated a successful match
with a null iterator as the documented empty result and reported zero exact
`IOHDIXHDDriveInKernel` instances. The DiskImages framework, `hdiutil` and tested `hdik`
paths were missing. `mount_hfs` and `fsck_hfs` were symlinks. The temporary
executable and report were removed after the test.

A later signed revision used explicit MIG next/validity results and again
reported one controller and zero drive instances. A valid `kIOReturnNoDevice`
result qualified the end of iteration. Its 14 required imports preserve this
passive scope; the optional lazy binder remains a separate linker allowance.

The candidate header records a 256-byte structure with 64-bit fields at offsets
8 and 16. The probe reports those compiler layout facts. It leaves user-client
access, selector dispatch, backing-file attachment and ownership-bound detach
for separate qualification.

The source imports registry matching/release calls, fixed-path `lstat` and
read-only `sysctlbyname`. Attach, raw-media read and filesystem mutation
interfaces are outside the reviewed import set. Source review and a real
device run support the narrow inventory claim; static import checks alone
cannot establish all runtime behavior.
