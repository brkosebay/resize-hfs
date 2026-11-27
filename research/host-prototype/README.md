# Resize HFS research

This local project investigates how to make room for Linux on older iPhones
and iPads whose iOS storage uses HFS+ or HFSX and LwVM. It takes its project
layout from the idea of separating a reusable core, a command-line interface
and tests, as in [OrchardLinux resize-apfs](https://github.com/OrchardLinux/resize-apfs).

The current tool reads the primary HFS+ or HFSX header from a saved regular
file. It accepts a volume prefix at byte zero and prints a bounded summary.
It does not open block or character devices, follow a final-component symlink,
modify a filesystem, resize HFS, change LwVM, or install Linux. It accepts a
partial image if it contains the header, so a result is not proof that a full
backup exists. It supports HFS+ and HFSX signatures directly at byte 1024;
HFS-wrapped volumes are not supported.

```sh
swift test -j 2
swift run -j 2 resize-inspect /absolute/path/to/saved-volume-prefix.bin
swift run -j 2 inspect-gpt-header /absolute/path/to/saved-header-block.bin 4096
swift run -j 2 inspect-revision1-fixture /path/to/primary-header.bin /path/to/primary-entries.bin /path/to/backup-header.bin /path/to/backup-entries.bin 4096 MEDIA_BLOCKS
```

The second command checks only the signature, revision, size, reserved word
and checksum in one saved header block. It distinguishes the revision value 1
observed on this iPad from standard UEFI revision 1.0. It does not interpret
partition entries, verify a partition table or determine resize safety.

`inspect-revision1-fixture` accepts four saved regular files. It checks
revision-1 header CRCs and selected bounds, entry-array CRCs and byte-for-byte
mirror agreement, plus the bounds and overlap of reported used ranges. It
emits aggregate ranges and counts without GUIDs or names. It performs no
device access, does not establish a coherent device snapshot or LwVM mapping,
and cannot authorize a resize. Array files must contain exactly the declared
entry bytes, without block-padding bytes. All four inputs must be distinct
regular files; the tool rejects hard-link aliases as well as repeated paths.

The library also includes an in-memory LwVM reconciliation model for
caller-invented fixture maps and explicit chunk limits. Its output is
hypothetical. It does not load a device map or select a resize target; see
[architecture notes](ARCHITECTURE.md) for its assumptions and source trace.

`FixtureResizeScenario` tests those components together using a mirrored
fixture table, HFS header, explicit target and invented chunk map. It verifies
basic consistency, but it does not connect the independently supplied chunk
limits to the proposed partition boundary or produce a device resize plan.

The reported free blocks come from a single volume-header field. They do not
establish the minimum shrink size, free contiguous LwVM chunks, journal
integrity, encryption state, or the safety of any on-device operation. Input
files and output can contain sensitive device information; keep them private.

The iPad mini 1 studied in this workspace uses iOS 9.3.5, with HFSX System and
Data volumes on LwVM over Apple NAND translation. Its protected Data volume and
active flash map still require investigation. iOS can access its filesystem
using Apple's storage stack; Linux needs an independent, verified mapping and
write/recovery path before it can safely use the internal flash.

## Work needed for a resize

- Verify the device's HFS resize interface, mount state, minimum-size query,
  journal behavior and failure reporting using disposable images first.
- Determine the exact LwVM layout, special markers, checksum and allocation
  behavior for the supported device. A filesystem resize and release of LwVM
  chunks are separate operations.
- Establish backup, recovery and interruption handling, then validate results
  by independent readback and repeated reboots before proposing device support.
- Establish how Linux can read and safely write its allocated area and boot
  without a host; releasing space alone does not provide these features.

The [evidence notes](EVIDENCE.md) distinguish the iPad's read-only observations
from the remaining resize work. Architecture and provenance are described in
[ARCHITECTURE.md](ARCHITECTURE.md).
This is a local Git repository without a commit or remote. A project license
has not yet been chosen. Do not copy GPL source into a differently licensed
project without reviewing its terms and provenance.
