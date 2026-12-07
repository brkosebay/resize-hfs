# Resize HFS for the iPad mini 1

## Current implementation, 27 November 2026

The ARMv7 UIKit app implements storage overview and size editing, followed
by review, a confirmation prompt and a result that survives reopening the
app. The detached HFS worker supports shrink checkpoints and grow-back
inside the Data partition. It also reads existing single-step receipts.
The app can export reviewed partition changes for an offline HFS check and
a Linux recovery write. The owner can keep Data, leave chunks free, or create
an unformatted Linux partition. Replacing a following partition requires
an explicit choice in the editor. [App and CLI guide](../App/README.md)

The device record includes a physical 40 GiB filesystem and a retained
60,701,716,480-byte partition. Tests for the new package cover the UIKit
workflow and the worker using fixtures. Physical tests of the new UI,
stepwise stop, grow-back and the offline writer remain open. The dated
design and device research below explain how the app reached this point.

The first Orchard milestone is a CLI that can leave **verified, unallocated
LwVM space** after iOS Data. Orchard can then offer that space to its installer.
Start with the profile for which there is physical evidence, the 64 GB iPad
mini Wi-Fi (`iPad2,5`, P105AP), running iOS 9.3.5 build 13G36. Discover the
connected unit's build, capacity and layout on each run. [Orchard maintainer's
handoff on PR #94][handoff]

## Review of the current code, 26 November 2026

| Area | What the evidence establishes | Consequence for the CLI |
| --- | --- | --- |
| Native HFSX | On 4 November, mounted Data shrank from 60,701,716,480 B to 42,949,672,960 B (40 GiB). Four files, one per protection class A–D, moved below the boundary and retained their contents. Unmounted read-only fsck passed. A fresh iOS process verified them after reboot. The passcode had been removed for this relocation. [Physical test](validation.md#p105-physical-data-shrink) · [File protection](ios9-content-protection.md#physical-relocation-and-a-later-boot) | The LwVM Data entry still owned all 60,701,716,480 B at that checkpoint. The 17,752,043,520 B difference released **zero new bytes** to Orchard. Support this partly completed layout as a starting point. |
| Public `resize-hfs` at `1955488` | Five Swift host inspectors read regular files. The macOS image lab exercises shrink, grow and restore. Native iOS image tests covered 192 → 96 MiB and growth back to 192 MiB. The public ARMv7 target builds a passive probe. The physical shrink used a private research helper. The two `wip/` branches archive an older prototype, CI draft and layout proposal. [Package](../Package.swift) · [Device probe](../device/ios9/README.md) · [Validation](validation.md) | Package a reproducible device helper. Use the Swift HFS inspectors and lab journals as checks. Validate the full LwVM header pair and ownership map before accepting a live plan. |
| Shayne's Orchard contributions | P105 board and RAM/USB bring-up, the checked LwVM pair parser (`029b55b6`), and the allocation design credited in `951daa8e` are upstream. The later 64 GB flash work (`4f9e0610`) recorded a 64 MiB ext4 write surviving fresh Linux recovery and iOS boots, including reclamation. The 16 GB SFTL writer still lacks a supported model. [Board bring-up][board] · [Parser][parser] · [Allocation][allocation] · [Hardware qualification][storage] | The later device had an ext4 partition. Its flash test establishes persistence on that geometry. A new inspection must establish how the owner's iPad is partitioned today. PR #94 closed with the Data-entry shrink explicitly assigned to `resize-hfs`. [Maintainer decision][handoff] |
| Resize APFS v0.4.4 (`9432265`) | The app offers a size editor, before/after review, shrink and grow, and a choice to leave free space or create an unformatted Linux partition. Its worker survives closing the UI, measures progress and can stop between shrink steps. On reconnect the app displays the same operation and can acknowledge its result. The release includes a verified iPhone 8 Plus shrink. [Release][apfs-release] · [Planner][apfs-planner] · [Operation service][apfs-service] | Match this workflow. HFS needs its own sizing, progress and recovery evidence. The APFS app and its delivery routes target newer devices and iOS versions. |

Orchard has two relevant consumers. The Python installer can populate an
existing unencrypted Linux entry or allocate one from suitable free chunks.
The upstream USB receiver on Orchard `41d1c8a0` and the Rust planner in Tools
`ee9411b` can also use that space for XBOOTLDR and root. The planner budgets
at least 8 GiB for root and, when creating boot, another 512 MiB rounded to
chunks, with room for both descriptors. The upstream protocol records its
LwVM path as awaiting a device test. A contiguous free run leaves both
consumers a choice. Keep the November 4 proposal for a single 17.75 GB Linux
entry as a regression fixture. [Python installer][python-installer] ·
[USB receiver contract][receiver] · [Rust planner][rust-planner] ·
[Historical proposal](p105-storage-proposal.md)

## Phase 1 — CLI

### 1. Ship read-only inspection and plan review first

Add a `resize-hfs` host executable to the existing Swift package for macOS
and Linux. Start with `resize-hfs inspect --fixture DIR --json` and
`resize-hfs plan --fixture DIR --data-size 40GiB`. The size names the desired
**Data filesystem** size. Print the requested and aligned sizes, current HFS
size, Data partition size, LwVM chunk size, and largest contiguous run
Orchard could actually use. Distinguish observed free space from a proposed
release. HFS free-block counts measure usage. For a **new filesystem shrink**,
enable `apply` only when a qualified minimum or a tested target-selection rule
admits that size on the observed layout. Otherwise show a read-only preview.
The 40 GiB figure is one device result.

**First PR acceptance.** A synthetic fixture reproduces the November 4
mismatch and reports 17,752,043,520 B inside Data and 0 B newly released.
A second fixture shows a verified free run that Orchard also recognizes.
Compare with Orchard's full, shrunk and allocated test headers. Exercise
different valid copies, bad CRCs, fragmented runs, a partial tail chunk and
an existing Linux partition. Review includes a layout revision and a reason
for every unavailable action. [HFS image checks](../Sources/ResizeCore/HFSImageHeaders.swift) ·
[Orchard cross-language fixtures][fixtures]

Shayne's PR #94 already contains `shrink_proof` and `check_proof`. Use their
device, Data identity, table digest, unmounted HFS headers and later size
confirmation as the starting receipt format. The draft accepted a caller's
fsck result. Have the native helper capture the checker result for a live
receipt, and keep identifying data in the owner's private record. [PR #94
proof implementation][proof]

### 2. Add a live reader and an operation that survives disconnects

Package an ARMv7 C or Objective-C helper and add `inspect --device` over the
owner's existing trusted connection. Use the probe's iOS 9 build and binary
audit as the starting point for a separate helper target. Use one versioned
service for the CLI and later UIKit app. On iOS, bind System
and Data to their media identity and range because BSD minor numbers can swap
after reopening or reboot. Inspect the HFS headers, the revision-1 virtual
partition view and both physical LwVM copies. Validate identities, CRCs,
complete chunk ownership and provider size. Report 64-bit byte counts end to
end. Public builds and CI use synthetic identities and data. [P105 snapshot](validation.md#p105-bounded-native-lwvm-snapshot)

Add `plan`, `apply PLAN_ID`, `status OP_ID` and `verify OP_ID` to that service.
Apply rechecks the reviewed device identity, table digest and sizes, requires
confirmation and associates one request ID with one operation. Record intent
before each mutation and independent observations after it. Persist intent on the host before entering
a recovery step and keep a worker journal across ordinary client disconnects.
Serialize writers per device. On duplicate requests return the existing
operation. A stale heartbeat shows status unavailable. An uncertain return
or a lost worker leaves the outcome unknown until safe readback resolves it.
Reconnecting reads status. A mixed result stays in recovery and requires a
fresh reviewed plan before another write. Test reconnect, process death,
double submission and changed layouts with the protocol that the UI will use.
[Image-lab journal](../lab/journal.py) ·
[APFS service][apfs-service]

### 3. Qualify filesystem shrink and grow within the existing Data partition

Bring the research helper's original, redistributable parts into the build,
or reimplement the measured behavior behind the same interface. Start on
disposable images with a known restore, then qualify physical operations on
a backed-up or designated restore-test P105. Bind the test to the measured
geometry, iOS build and protection state. Verify size from the live volume,
primary header and filesystem-end alternate. On the measured split-size layout
also check the alternate at the retained provider's end. Compare geometry
while allowing live free-block counters to advance. Run native read-only fsck
with Data unmounted, then reopen and hash the protected test files after reboot.
Qualify interruption and lock-state behavior separately. A single native
resize may show an indeterminate progress indicator. Enable stepwise stopping
only at independently verified boundaries. [Process-stop results](ios9-process-stops.md) ·
[Native image growth](validation.md#p105-native-image-growth)

Test growth into space Data still owns first. An already-shrunk filesystem
can also proceed straight to partition-release review after its size and
health are freshly verified. Both cases avoid a redundant shrink. Record
`filesystem verified, partition release pending` as a distinct result.

### 4. Release Data's LwVM tail and verify the Orchard handoff

In the qualified native recovery environment with System and Data unmounted,
plan the smallest Data descriptor and map change covering the verified HFS
size. Round retained coverage up to whole chunks. Follow Data's logical chunk
indices to their physical slots and release just the complete trailing chunks.
Verify Data's identity, start, encryption attributes and retained mappings,
and compare every other partition's descriptor and ownership with its preimage.
Account for virtual address room, contiguous physical runs and descriptor slots.
LwVM translates the native revision-1 partition view. Its commit behavior
differs from Orchard's Linux-side allocator for already-free chunks. [LwVM study](lwvm-update-recovery.md) ·
[Orchard receiver][receiver]

The blocking device evidence is retained-key consistency, the actual discard
range on success and failure, and recovery with divergent or torn headers.
The native provider can update its key store before the header pair, discard
on an error, and commit a staged proposal during later partition I/O. Exercise
these states on fixtures first. Use a known-safe observation path for an
uncertain transaction. Header restoration alone cannot recover discarded data
or a changed key store. Require a rehearsed restore route for the physical
qualification. [Recovery and key-store tests](lwvm-update-recovery.md)

**CLI acceptance on hardware.** Fresh reads agree on both headers, their
checksums, retained ownership and the smaller Data provider. Normal iOS boots,
Data unlocks, protected contents match, and unmounted filesystem checking
passes. A separate Orchard inspection and dry plan offer the expected free
run with the expected byte count. Record the exact helper build, both observed
sizes and the table digest for the handoff. This completes a shrink. For
growth beyond Data's current provider, first expand into verified free chunks,
read back both copies and the kernel-visible larger capacity, then grow HFS.
Verify the restored size, filesystem health and protected contents after
reboot. Report an existing boot or Linux partition as a growth limit.

## Phase 2 — iOS 9 UI

Build a thin ARMv7 UIKit client, using Objective-C where the iOS 9 toolchain
requires it. Follow the APFS sequence of storage overview, adjust Data size,
review, progress, verification and result. Show HFS size, Data partition size
and usable Orchard space separately, with journal and protection status when
they affect a choice. Offer the target range and stop behavior the service
has qualified. After app closure, USB loss or a RAM recovery boot, reconnect
to the same operation. Acknowledge its verified result with **Done**. Keep the
host CLI usable while ordinary iOS and its UI are offline. Test those screens
against recorded CLI scenarios, including a verified filesystem with partition
release pending and an unknown write outcome. [APFS workflow][apfs-workflow]

## Orchard merge sequence

Land the read-only CLI and fixtures in `resize-hfs` first. Follow with the
worker and image tests, then a separate hardware-backed change for LwVM
release and grow-back. Publish versioned host/helper artifacts with checksums.
The CLI contract and fixtures can go to Orchard for review during phase 1.
Propose P105/HFS dispatch in `OrchardLinux/tools` at `orchard resize`, with
profile data and the measured capability in `OrchardLinux/orchard`. An
owner-visible **Continue in Orchard** action can hand the verified space to
the existing boot/root allocator. A read-only installation preview against
the released layout is the integration test. Other capacities and builds
can gain write capabilities as their geometry, provider and recovery behavior
are established. [Current Orchard resize entry point][orchard-resize] ·
[Installer handoff][handoff]

[handoff]: https://github.com/OrchardLinux/orchard/pull/94#issuecomment-6954525230
[proof]: https://github.com/shaynelegault/hardware/blob/1e4ed7e4574cc8e5030fa82f20b9c605c6171758/src/orchard/lwvm.py#L126-L177
[board]: https://github.com/OrchardLinux/orchard/commit/f5877e5d6b92133e526a94521416d3b293dc8bc2
[parser]: https://github.com/OrchardLinux/orchard/commit/029b55b66bf2089c769fdfaaa9e861c9d5a6b289
[allocation]: https://github.com/OrchardLinux/orchard/commit/951daa8ec2b1ca8778de375a3ab559e4de200592
[storage]: https://github.com/OrchardLinux/orchard/blob/41d1c8a08fb8fdfe6cfa97388bc7839cc8484e7b/docs/bring-up/p105-sftl-device-qualification.md#write-erase-and-native-reuse-on-23-november-2026
[python-installer]: https://github.com/OrchardLinux/orchard/blob/41d1c8a08fb8fdfe6cfa97388bc7839cc8484e7b/src/orchard/install_layout.py
[receiver]: https://github.com/OrchardLinux/orchard/blob/41d1c8a08fb8fdfe6cfa97388bc7839cc8484e7b/docs/install-protocol.md#lwvm-disks
[rust-planner]: https://github.com/OrchardLinux/tools/blob/ee9411b570174ce0db634d50c0a06599623790b0/crates/boards/src/install_plan.rs
[fixtures]: https://github.com/OrchardLinux/tools/blob/ee9411b570174ce0db634d50c0a06599623790b0/crates/formats/tests/lwvm.rs
[orchard-resize]: https://github.com/OrchardLinux/tools/blob/ee9411b570174ce0db634d50c0a06599623790b0/docs/resize.md
[apfs-release]: https://github.com/OrchardLinux/resize-apfs/releases/tag/v0.4.4
[apfs-planner]: https://github.com/OrchardLinux/resize-apfs/blob/94322659248925fb0c0e1695e8d4395110c69522/Sources/ResizeCore/Planner.swift
[apfs-service]: https://github.com/OrchardLinux/resize-apfs/blob/94322659248925fb0c0e1695e8d4395110c69522/Sources/ResizeCore/Service.swift
[apfs-workflow]: https://github.com/OrchardLinux/resize-apfs/blob/94322659248925fb0c0e1695e8d4395110c69522/Sources/ResizeCore/Workflow.swift

## Earlier comparison against Resize APFS `ac165892`

The earlier comparison used OrchardLinux/resize-apfs at
[`ac1658923378dcb800523d7dcd45002fc2bc5862`](https://github.com/OrchardLinux/resize-apfs/tree/ac1658923378dcb800523d7dcd45002fc2bc5862),
checked against the upstream head on 4 November 2026. The first HFS device
target is the 64 GB iPad mini Wi-Fi, iPad2,5/P105AP, on iOS 9.3.5/13G36.

Resize APFS lets the owner choose a size, review the change and follow a
privileged operation across app restarts. The service coordinates filesystem
and partition changes, checks the result and offers an unformatted Linux
partition. Its README records hardware-tested APFS shrinking and growing on
J71b with iPadOS 17.7.11; Linux partition creation remains unverified there.

| Capability | HFS evidence | Work needed on P105 |
| --- | --- | --- |
| Inspect storage and select a target | Saved inspectors; bounded native reads in iOS and RAM recovery; matching LwVM/GPT metadata across those boots; measured 40 GiB Data proposal | Establish a supported minimum and expose supported targets |
| Shrink the filesystem | One physical Data shrink to 40 GiB relocated four protected files with full content checks; unmounted native fsck and independent HFS readback passed; a fresh iOS process verified the same files and 40 GiB size after reboot | Qualify recovery from an interrupted physical resize and supported target sizes |
| Grow the filesystem | Native iOS image growth from 96 MiB to 192 MiB, with full sentinel checks, fsck and independent host readback; host stop/restore checks | Qualify provider expansion before filesystem growth on internal storage |
| Resize the partition and optionally allocate Linux | Saved native conversion accepts the 40 GiB Data proposal and 17,752,043,520-byte Linux entry | Qualify key retention, discard controls, header writes and readback through the native LwVM provider |
| Keep operation status across disconnects | Durable image-lab records and one-use device research runners preserve uncertain outcomes | Build the shared operation service, persist its receipts beyond RAM recovery and reconnect the UI to the same operation |
| Launch and present a device utility | ARMv7 helpers and a verified USB/SSH RAM recovery boot | Package the A5 boot path and an iOS 9 interface with review, progress and recovery screens |

The operation order follows the storage dependency. A shrink must verify the
reduced HFS filesystem before releasing its partition space. Growth requires
the larger backing partition to be committed and read back first. LwVM can
change the encryption-key store before header I/O, so recovery must account
for both stores. The [LwVM study](lwvm-update-recovery.md) records that ordering
and the discard-array defect, together with host-tested candidate controls.

An interrupted call remains unresolved until fresh evidence establishes what
happened. A successful native return also requires independent readback before
the utility reports completion. Existing free-block counts supply usage
information; they do not establish a safe minimum for protected-file relocation.

Boot14 repeated bounded raw reads with System and Data unmounted, using the
same scoped read-only kernel as boot13. The partition metadata matched the
earlier captures. A volatile `wdt=-1` argument disabled the watchdog, which a
typed registry query verified at 544 and 1,452 seconds within the same boot.
USB and SSH stayed accessible through that interval.

The supervised writer-open control then completed one `O_RDWR` attempt with
`EPERM`. Its child exited and was reaped, the storage graph matched, and all
sampled metadata remained equal. The test exposed and fixed a decoder bug
that rejected valid high-bit device identifiers. Boot15 subsequently passed
an accepted writer open and close with System and Data unmounted. It verified
the recreated partitions and all ten pre/post metadata samples. Boot16 later
checked the physically shrunk 40 GiB Data filesystem with System and Data
unmounted, then returned to iOS for a fresh full-content check of the four
protected test files. Interrupted physical resize recovery and LwVM commit
recovery still need device tests.

At the time of this comparison, the [NAND study](p105-nand-storage.md)
tracked the Linux block device needed to use the allocated area. The later
physical write and reclamation results are in [Orchard's qualification
record][storage].
