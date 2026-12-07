# Resize HFS on iOS 9

Build the package on macOS with Xcode and Python 3.9 or later. Connect the
iPad by USB. Enter the device's existing root password in Terminal when SSH
asks. The login also starts the Mac's USB receiver for recovery plans.

```sh
python3 App/package.py
python3 host/ipad.py login
python3 host/ipad.py install-ui
```

The package is at `.build/ui/device/resize-hfs_0.1_iphoneos-arm.deb`.
The installer checks a signed mounted-volume reader on the device, checks
the package after copying it, then asks the device's dpkg to install it.
The app connects to a local launchd socket. The installed CLI is
`/usr/libexec/resize-hfs-cli`.

On an iPad with `uiopen`, `uiopen resize-hfs://open` opens the app at its
current screen. Resize requests go through the review screen or the CLI.

## Choose a size

Open **Resize HFS** and tap **Adjust size**. The editor starts at the current
filesystem size. Drag the HFS boundary or enter a target in GiB. You can also
type how much space to leave after HFS. The preview lists unallocated space
and the size of a proposed Linux partition. Its map draws each run of chunks
in physical disk order. **Review changes** shows the current and proposed
capacities.

| Choice | What happens |
|---|---|
| **Keep Data partition** | HFS shrinks or grows inside Data's existing capacity. |
| **Leave unallocated** | The recovery plan releases complete chunks beyond the verified HFS boundary. Growth can reclaim free chunks for Data. |
| **Create Linux partition** | The plan assigns available space to an unformatted Linux partition. |

The editor lists each following partition that a replacement would remove.
Enable erasure explicitly to include supported, unencrypted Linux or boot
partitions in that plan. The filesystem worker supports allocation-block
aligned targets from 40 GiB through 60,701,716,480 bytes on the measured
64 GB P105 profile. Its physical acceptance record covers the earlier
single-step shrink to 40 GiB. On other 32-bit ARM devices running iOS 9 or
10, the same installer checks the CPU and HFS mounts. The app can inspect
their geometry and preview proposed sizes.

The minimum in the editor accounts for the blocks HFS keeps in reserve.
If available space falls below what the requested shrink needs, the worker
stops at its last verified size. Reopen the editor to review a new target.

Back up the iPad before applying a change. The measured Data resize used an
unlocked restore-test iPad with the passcode off. Shrinks run in steps of
up to 4 GiB. Before each call the worker estimates how much data lies in
the tail from the HFS allocation bitmap. It starts with a 256 MiB relocation
budget and adjusts it using the previous call's duration. If the inline
extents cannot supply the bitmap, it uses a bounded size step. The helper
checks both LwVM copies and reads the primary HFS
header and its alternates after each step. **Stop after this step** takes
effect at a verified boundary. Growth inside an existing Data partition
uses one kernel call. [Apple’s HFS Plus allocation file format](https://developer.apple.com/library/archive/technotes/tn/tn1150.html#AllocationFile)

The app follows operations started from the CLI while it is open. A connection
loss prompts it to read the worker's receipt again. It restores an unfinished
size edit when the same volume and layout return. During a shrink the app
shows the percentage of blocks relocated in the current step when the HFS
driver reports it. The main progress bar advances after a verified size change.
[Apple’s HFS resize implementation](https://github.com/apple-oss-distributions/hfs/blob/d1bac2f062e6e9c0dfcce302d9aacb10173d0eea/core/hfs_resize.c#L3326)

**Done** acknowledges a verified result. If a previous CLI resize already
finished, the first launch opens that result for review. When a worker stops before its result is known, the app
checks the recorded sizes against fresh headers. An unresolved kernel call
requires offline inspection before another resize. HFS has no APFS snapshots.
If another tool changes storage after a completed resize, the result screen
shows the recorded size alongside the current mounted size. **Done** closes
that earlier result.

## Partition changes in recovery

Tap **Prepare recovery plan** on the review screen. If HFS must shrink first,
the overview offers **Review filesystem resize**. After that shrink verifies,
tap **Export recovery plan** to send the JSON over the existing USB login.
The Mac validates the plan and saves it under
`.local/recovery-exports/<request-id>/ResizeHFS-Recovery.json` in this checkout.
The iPad shows the saved path once the Mac confirms receipt. The receiver
runs for up to 30 minutes. Run `python3 host/ipad.py login` again if the USB
session closed or the receiver expired. **Share plan…** opens the iOS share
menu for manual transfer.
For growth past Data's current boundary, expand Data first. When the app sees
both expanded headers on the next iOS boot, it offers the filesystem grow.

Use existing trusted recovery environments for this 64 GB iPad. The native
RAM recovery must have System and Data unmounted and provide `fsck_hfs`.
The Linux recovery must expose the whole P105 applesftl block device and
have Python 3. Use the path shown after export in place of the example file
and supply your configured SSH aliases.

```sh
python3 host/recovery.py ResizeHFS-Recovery.json review
python3 host/recovery.py ResizeHFS-Recovery.json prove --ssh-host NATIVE_RECOVERY
python3 host/recovery.py ResizeHFS-Recovery.json apply --ssh-host LINUX_RECOVERY --confirm PLAN_ID
python3 host/recovery.py ResizeHFS-Recovery.json status --ssh-host LINUX_RECOVERY
```

**review** rebuilds the proposal and prints its ID. **prove** runs a forced
read-only filesystem check and records the physical blocks that cover the
HFS headers. In Linux, **apply** checks those witnesses again and saves a
write intent on the Mac. It writes the backup table first, flushes it and
reads it back before writing the primary. Keep the records under
`.local/recovery/PLAN_ID/` for **status** if the connection drops. A mixed
pair requires recovery. After returning to normal iOS, reconnect over USB
and run the following check.

```sh
python3 host/recovery.py ResizeHFS-Recovery.json verify
```

The Mac checks the mounted filesystem and the exact partition table. After
an expansion it makes the reviewed grow target available to the worker.
Tap **Refresh storage** on the iPad to see the result or finish that grow.

## CLI and development

From the Mac, use the same USB login to follow the app's worker. The target
is an integer number of bytes. Use the ID printed by the reviewed plan.

```sh
python3 host/ipad.py session plan BYTES
python3 host/ipad.py session start BYTES PLAN_ID
python3 host/ipad.py session status
python3 host/ipad.py session stop PLAN_ID
python3 host/ipad.py session verify PLAN_ID
python3 host/ipad.py session result PLAN_ID
python3 host/ipad.py session done PLAN_ID
```

**verify** checks that the reviewed result matches the current storage.
**result** can also show a completed receipt after the layout has changed.

Use `sh App/build.sh device` for the signed ARMv7 app bundle.
`sh App/build.sh simulator` builds a fixture-backed bundle for a current
iOS simulator. `sh UITests/smoke.sh` runs the same controller in UIKit on
macOS through Catalyst and saves screenshots under `.build/ui/catalyst/`.
Only the simulator and test builds include the fixture service.
