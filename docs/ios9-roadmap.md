# iOS 9 and P105 qualification

The target is `iPad2,5` / P105AP running iOS 9.3.5 build 13G36. Earlier read-only
research found HFSX System and Data volumes behind LightweightVolumeManager.
The partition-facing view reported `EFI PART` with revision `0x00000001` and
4,096-byte logical blocks. The Swift tools retain that raw revision in their
diagnostics.

The portable commands run on the development host. The image helper is a
macOS program that requires Disk Images and Disk Utility to attest the backing
file. Its input format cannot select an iPad's filesystem.

## Before a device writer

1. Establish a restore route that works when normal iOS startup fails. Preserve
   a full-storage backup for data that must survive; a designated disposable
   device can use an accepted erase-and-restore route. Verify compatible
   firmware and DFU/recovery restore access before internal-volume changes.
   Saved volume prefixes cover only their captured ranges.
2. Build an ARMv7 C or Objective-C helper for the exact iOS build. Confirm its
   ABI and privilege requirements using isolated images on that kernel before
   considering the internal mounted filesystem.
3. Qualify filesystem relocation, journal behavior and each error outcome.
   Establish how a filesystem-size result reaches the iOS partition provider.
4. Independently verify LwVM allocation and reconciliation. The fixture model's
   chunk limits are caller inputs; physical chunks need measured bounds and
   generation checks before a write plan can use them.
5. Record every durable step and test recovery after an interrupted operation.
   An uncertain call outcome requires readback and recovery before another
   mutation is considered.

The earlier 13G36 static study found a handler comparing normalized request
`0x80006802` and reading an eight-byte size. Public interface definitions encode
`0x80086802` before normalization. These observations guide the next ABI test;
they leave the complete userspace dispatch and a read-only minimum-size query
unqualified on this target.

A later private prototype passed the native forced read-only HFS scan and
owned-image eject on 13G36. Its corrected descriptor lifecycle passed a full
repeat with a fresh 192 MiB copy and an unchanged complete-image hash.
The [validation record](validation.md#p105-native-hfs-read-only-cycle) records
the initial busy-eject failure and the qualified correction. A subsequent
read-only mount cycle also passed native extent queries over the full four-MiB
sentinel, normal unmount, filesystem checking and eject. One native image
shrink from 192 MiB to 96 MiB then passed relocation and filesystem checks,
followed by fresh backup restoration to the original size. The changed work
image remained intact. The validation record states the measured scope;
durable stop cases and the LwVM provider remain open.

A bounded native read-only snapshot has since passed both physical LwVM
header checks, repeated virtual partition tables and live HFS identity checks.
The saved files also pass independent host checksum and geometry checks.
See [the snapshot result](validation.md#p105-bounded-native-lwvm-snapshot).
The raw allocation map and native update/recovery behavior still need their
own qualification before any physical-volume change.

## Linux storage and boot

The P105 Linux milestone currently uses a host-served NFS root. Its native
recovery keeps the flash controller disabled. An internal Linux area needs a
verified allocation boundary and a block backend that can write and recover
through the A5 storage stack. Startup without a host has its own boot-chain
requirements. Each result needs a separate device test.

## File protection and update recovery

The [ordinary-file tests](ios9-content-protection.md) passed fresh-process
verification before lock, during passcode lock and after unlock. Protected
Data relocation remains open. The raw DiskImages backend loses the storage
protection context, which limits the encryption evidence available from
image-only experiments.

The [native LwVM study and saved-file model](lwvm-update-recovery.md) now
cover header-pair ordering and failure cleanup. The study found a commit
trigger through subsequent partition I/O and a dependency on closed
descendant volumes. The next environment under qualification uses a native
recovery RAM root. Physical update and recovery tests remain pending.

The [native process-stop checks](ios9-process-stops.md) have since passed
both completed operation boundaries, including separate recovery and fresh
backup restoration. The protected-file cohort also passed measured
placement beyond the proposed 40 GiB boundary and fresh-process verification.
Its later physical relocation test remains open. Saved-code replay now
confirms the pair writer's modeled failure branches, while the complete
GPT/key-store commit path needs further work.

The [proposed Data/Linux layout](p105-storage-proposal.md) now passes native
saved-code conversion and independent map checks. Its Linux entry spans
17,752,043,520 bytes after the proposed 40 GiB Data partition. Native RAM
recovery has reached kernel and launchd startup; the initial USB job failed
its runtime setup. Root-device binding and USB startup checks are being
corrected before closed-volume access can qualify.
