# resize-hfs

Resize HFS brings the Resize APFS workflow to the original iPad mini. The
ARMv7 app shows the HFS filesystem, its backing Data partition and the LwVM
chunks available to Orchard. Enter a size, review the proposed layout, then
follow the operation from the app or over USB.

## Install the iPad app

The first write profile is the 64 GB Wi-Fi iPad mini (`iPad2,5`) on iOS 9.3.5
build 13G36. The device needs an existing root SSH login and a working iOS
package manager. From this directory on a Mac with Xcode, run the following.

```sh
python3 App/package.py
python3 host/ipad.py login
python3 host/ipad.py install-ui
```

Open **Resize HFS** on the Home Screen. The app can keep Data at its current
partition size or prepare an offline plan to release whole chunks and create
an unformatted Linux partition. The filesystem worker keeps a receipt on
the iPad when the app closes. Back up the device before changing storage.

The earlier native CLI completed a physical shrink to 40 GiB. The new app,
variable-size worker and offline partition writer still need end-to-end tests
on hardware. The Mac walkthrough uses synthetic storage.
[App controls and recovery](App/README.md) · [Hardware record](docs/validation.md#restored-p105-native-cli-resize)

The Swift tools also inspect saved headers or a paired USB device. A macOS
image lab exercises the host HFS driver. [Resize APFS feature comparison](docs/resize-apfs-parity.md)

Orchard can drive the multi-environment workflow through the versioned
[`resize-hfs driver` JSON Lines protocol](docs/orchard-driver.md). The protocol
binds every receipt to the selected device and stops uncertain storage writes
at an inspection boundary.

After building the deterministic iOS package with `python3 App/package.py`,
assemble one controlled local qualification directory with:

```sh
python3 scripts/package-orchard-driver.py \
  --release-root .build/release \
  --archive-url file:///absolute/path/to/.build/release/orchard-driver/REVISION/resize-hfs-driver-darwin-arm64.tar.gz
```

Replace `REVISION` and the host suffix with the current full commit and
platform. The revision directory contains the archive, its external
attestation input, a byte-identical manifest copy, the one-host index, and
`SHA256SUMS`. The archive contains the Python import closure, the iOS package and qualified
inspection tools, the host layout checker, the Linux recovery worker and its
protocol documentation, and a per-file SHA-256 manifest. Its
entry point is `resize-hfs-driver/driver/resize-hfs`. The launcher checks the
whole extracted tree under isolated `/usr/bin/python3` before importing a
bundled module. Its `/bin/sh` wrapper and verifier resolve only paths inside the
extracted bundle.
The packager also writes `<archive>.attestation.json`, a timestamp-free input
that binds the Git revision, manifest digest, and exact archive digest. A
publisher signature or build-system attestation over that file supplies
authenticity; the archive's own hashes supply integrity.

The manifest requires `orchard.recovery-identity.v1`. Orchard revision
`044a63c6caaa412f81be852394f746c73b0bfbec` qualifies this capability. Its
recovery publishes the protected P105 identity record before binding the USB
gadget. The record binds the one-boot `/install/ecid` selected by Orchard Tools
in DFU to profile `p105ap` and the current kernel boot ID. The bundle consumes
that external record. The same Orchard revision deploys and runs its
manifest-bound storage fence before exposing transport, then publishes
`/run/orchard/storage-ready`. The driver bundle consumes the fence and marker
as external capabilities.

The November 2026 handover records the last verified iPad layout, the tested
ARMv7 reader and how to resume after restoring the device. [P105 handover](docs/p105-handover.md)

## Run the CLI on a restored iPad mini

The native CLI runs on the 64 GB Wi-Fi iPad mini 1 with iOS 9.3.5 (13G36).
On a Mac with Xcode, connect the test iPad by USB and use its existing root
OpenSSH login. From this checkout, build both executables and prepare the iPad.

~~~sh
swift build --product resize-hfs
sh device/ios9/build-data.sh
python3 host/ipad.py prepare
~~~

The installer copies the signed ARMv7 executable over SFTP, checks its SHA-256
by reading it back, runs it on the iPad, and installs it at
`/private/var/root/resize-hfs`. The iPad measures its mounted volumes. The Mac
checks the collected headers independently and saves the reviewed plan.
This route uses Python 3.9+, macOS OpenSSH and the USB service built into macOS.

The write command supports the previously measured Data filesystem transition
from 60,701,716,480 bytes to 40 GiB on a designated restore-test device.
On 27 November 2026 this CLI completed the transition on the freshly restored
iPad. Independent header reads confirmed the smaller filesystem and byte-identical
LwVM tables. [Restored-device test](docs/validation.md#restored-p105-native-cli-resize)

This single-step command requires the plan ID from this iPad and retains
the original Data partition. The app can prepare a separate recovery plan
for that space.
See [iPad commands, verification and recovery](device/ios9/README.md#native-data-filesystem-cli).

## Inspect and plan a P105 Data resize

From a Mac or Linux host with Swift 5.9 or later and libimobiledevice on
`PATH`, connect the paired iPad by USB and run these commands.

```sh
swift run resize-hfs inspect --device
swift run resize-hfs plan --device --data-size 40GiB --json
```

When several devices are connected, select one with `--udid ID` using
`idevice_id -l`. The live report reads the product, hardware model, OS build
and disk usage from iOS. It also queries the named System, Data, Linux and
Boot media providers through the diagnostics relay. A live plan compares
the requested filesystem size with the observed Data provider and identifies
any observed Linux entry. Verifying HFS allocation-block alignment, tail
ownership and Orchard's usable free run requires saved filesystem and LwVM
headers.

To include the whole disk's capacity and a filesystem measurement over paired USB,
build the optional host companion with libimobiledevice and libplist 2.3 or
later development headers. The diagnostics relay publishes whole-disk geometry.
Apple File Conduit (AFC) reports the capacity, free bytes and block size of the
filesystem containing `/var/mobile/Media`. Both queries use ordinary USB pairing.
The CLI looks for the companion beside its executable and on `PATH`.

```sh
swift build --product resize-hfs
cc -std=c11 -O2 host/resize-hfs-iomedia.c -o "$(swift build --show-bin-path)/resize-hfs-iomedia" \
  $(pkg-config --cflags --libs libimobiledevice-1.0 libplist-2.0)
```

To review the same size request against saved header pairs, run these
commands from this directory.

```sh
swift run resize-hfs inspect --fixture Fixtures/p105-40gib --json
swift run resize-hfs plan --fixture Fixtures/p105-40gib --data-size 40GiB
swift run resize-hfs inspect --fixture Fixtures/p105-released
```

`inspect` reads the current LwVM header pair and both saved Data filesystem
headers. When an earlier LwVM pair is present, it also reports how many bytes
in whole physical chunks have moved from Data ownership to free space.

| Observed in the synthetic fixture | Filesystem-only shrink | Simulated partition release |
| --- | ---: | ---: |
| HFSX filesystem | 42,949,672,960 B | 42,949,672,960 B |
| Data partition | 60,701,716,480 B | 42,949,672,960 B |
| Inside Data beyond the filesystem | 17,752,043,520 B | 0 B |
| Newly free in whole chunks since baseline | 0 B | 17,783,848,960 B |
| Largest contiguous free run eligible for Orchard root | 0 B | 17,716,740,096 B |

`plan --fixture` takes the desired **filesystem** size in bytes, KiB, MiB or GiB and
rounds it down to an HFS allocation block. On the first fixture, the filesystem
already matches the request. The plan calls for verifying it before releasing
the Data tail. The original last chunk was only partly occupied. Releasing
265 whole 64 MiB chunks would join six already-free chunks, producing the
271-chunk run observed in the second fixture. iOS lets a partition end no
further than the medium's whole chunks less eight, plus a 0x6000-byte header
reserve (iOS 8.4.1 LwVM, N42 kernelcache: geometry 0x80a71afc, header check
0x80a71f30; a header past it fails "LwVM::probe - header fails sanity checks").
Virtual ranges follow each other, so a new entry gets only the room between
Data's end and that limit: 264 whole chunks, not 271. resize-hfs refuses
headers with a partition past the limit and reports free runs capped at the
room (`virtualRoomBytes`). The USB installer can use the first eight chunks
for a 512 MiB XBOOTLDR partition, leaving 17,179,869,184 B for root starting at
chunk 690.

Both commands default to text and accept `--json`. In a JSON fixture plan, `observed`
describes the input and `projectedOrchard` describes space the proposed layout
could offer. Saved headers establish geometry. Filesystem health checks
and applying a resize belong to the device-helper
milestone. The fixture directory includes regeneration and independent Orchard
dry-plan checks. [Fixture format and verification](Fixtures/README.md)

## Saved-file inspection

Requires Swift 5.9 or later on macOS or Linux.

```sh
swift test -j 2
swift run -j 2 resize-inspect /path/to/saved-volume-prefix.bin
swift run -j 2 inspect-hfs-image /path/to/saved-raw-volume-image.hfs
swift run -j 2 inspect-gpt-header /path/to/saved-header-block.bin 4096
swift run -j 2 inspect-lwvm-header /path/to/saved-lwvm-header.bin
swift run -j 2 inspect-revision1-fixture \
  primary-header.bin primary-entries.bin backup-header.bin backup-entries.bin \
  4096 MEDIA_BLOCK_COUNT
```

`resize-inspect` reads the primary HFS+ or HFSX header at byte 1024. It reports
aggregate geometry and attribute bits, including the journal and content
protection flags. A saved prefix can be enough for this inspection; the
result alone cannot establish that a full backup exists.

`inspect-hfs-image` requires the complete declared volume in its saved file and
checks the primary and filesystem-end alternate header geometry. A larger
backing file can contain a smaller filesystem after a filesystem-only shrink.
Its result covers the selected headers; filesystem checking remains separate.

`inspect-gpt-header` checks one saved header block and reports its raw revision.
The observed LwVM-facing revision value `0x00000001` is distinct from UEFI GPT
revision 1.0 (`0x00010000`). `inspect-revision1-fixture` checks the selected
header geometry, CRCs, mirrored entry arrays and used ranges from four saved
files. It emits aggregate values without partition names or GUIDs.

`inspect-lwvm-header` reads one saved 4 KiB LwVM header and checks its CRC
using the inspected iOS 9.3.5/13G36 contract. It reports the raw media size and
partition count. The allocation map, partition entries and backup header
remain unchecked. See [the header diagnostic](docs/lwvm-header.md).

The library retains in-memory shrink geometry and LwVM reconciliation fixtures.
Their inputs are invented maps and explicit caller-supplied bounds. Those
models provide no mapping from a device's partition view to physical LwVM
chunks. The executable inspectors open regular files read-only, reject device
files and final-component symlinks, and check file identity during reads.

## Image experiments

The macOS lab binds every filesystem operation to a newly created disk image.
It checks the image's backing relationship before each mutation and keeps a
verified copy for restore tests. Its evidence covers the host's HFS driver.
The iPad's iOS 9 ABI and LwVM behavior need separate device qualification.

See [the image lab](docs/image-lab.md) for the command and current results.
Generated images and operation receipts stay outside Git.
Its `--grow-back` option now tests a shrink from 192 MiB to 96 MiB followed
by growth to 192 MiB, with separate verification and recovery checkpoints.

## Device scope

The first research target is the original iPad mini Wi-Fi (`iPad2,5`, P105AP),
running iOS 9.3.5 build 13G36 with HFSX and LwVM. Native disposable-image
tests now cover shrinking and growing, with full sentinel checks and native
filesystem checking. A native Data shrink to 40 GiB has now relocated four
protected files and passed full content checks. A later RAM recovery boot
passed forced read-only filesystem checking with System and Data unmounted.
After returning to iOS, a fresh process verified all four protected files
and the 40 GiB filesystem. Recovery after an interrupted physical operation
remains open, alongside LwVM writes.
A free-block count in an HFS header cannot determine a safe shrink target.

Orchard subsequently qualified persistent Linux writes and flash reclamation
on the measured 64 GB P105. The remaining storage-preparation step for
`resize-hfs` is to reduce Data's LwVM entry and verify which chunks Orchard
can allocate. [P105 storage qualification](https://github.com/OrchardLinux/orchard/blob/41d1c8a08fb8fdfe6cfa97388bc7839cc8484e7b/docs/bring-up/p105-sftl-device-qualification.md#write-erase-and-native-reuse-on-23-november-2026) · [Installer handoff](https://github.com/OrchardLinux/orchard/pull/94#issuecomment-6954525230)

## License and source

Original project code is MIT licensed. [Source notes](docs/provenance.md)
record the imported research and external format references. Apple firmware,
kernel captures, calibration, raw device data and credentials stay private.

## P105 file protection and recovery research

Native tests now record file-class access across passcode lock and unlock
on iOS 9.3.5. [The results](docs/ios9-content-protection.md) state the
measured scope, the completed physical relocation and the remaining tests
for interrupted operations and relocation while passcode-locked.
An original [LwVM recovery model](docs/lwvm-update-recovery.md) adds eighteen
saved-file tests for the traced header-pair and chunk rules. A physical
partition update still needs native recovery and provider qualification.

Native P105 [process-stop and restore checks](docs/ios9-process-stops.md)
now cover exits before a resize request and after its successful return on
disposable iOS HFSX images. Four protected files also passed measured
placement beyond the proposed 40 GiB boundary and fresh-process verification.
A later native Data shrink moved all four below the boundary with their full
content hashes and protection classes intact. The LwVM commit path remains
under qualification.

The P105 [key-store ordering fixture](docs/lwvm-update-recovery.md#key-store-ordering-fixture)
adds twelve host tests for failures before header I/O and recovery after a
key-store change. It uses invented keys with a declared crypto mock.

A [P105 layout proposal](docs/p105-storage-proposal.md) passed saved-code
conversion into a 40 GiB Data partition and a 17.75 GB Linux range, with
independent header/map checks and nine host fault cases. Physical allocation
remains under qualification.

The [P105 NAND study](docs/p105-nand-storage.md) records the 64 GB device's
reported geometry and the imported read-only driver's row-address mismatch.
Its saved-file inspector checks row boundaries across the reported CAUs.

The [RAM recovery checks](docs/validation.md#p105-ram-recovery-and-raw-device-admission)
now include a bounded storage snapshot with System and Data unmounted.
Boot13's scoped kernel rule admitted read-only opens of all four raw nodes.
The helper checked both physical LwVM headers and repeated the virtual GPT
and HFS reads; the six partition-metadata blocks matched the earlier iOS
capture. After boot15, one native request shrank the Data filesystem from
60,701,716,480 bytes to 42,949,672,960 bytes. Its partition retains the larger
size. Independent reads confirmed the new filesystem geometry and unchanged
LwVM headers. [The physical test](docs/validation.md#p105-physical-data-shrink)
records its scope and remaining checks. Boot14 verified
the watchdog disabled and kept USB/SSH access through 24 minutes of RAM
recovery. Its supervised writer-open control completed one permission
refusal, with a reaped child and unchanged sampled metadata. Boot15 then
completed one accepted writer open and close, verified the recreated
partitions and exported matching pre/post metadata. Physical resize and
partition-update recovery remain under qualification.
