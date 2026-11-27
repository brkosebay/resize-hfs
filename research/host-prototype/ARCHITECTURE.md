# Scope and source notes

`ResizeCore` parses one 512-byte primary HFS+ or HFSX volume header; the
header starts 1024 bytes from the beginning of the supplied volume prefix.
It validates signature/version, allocation-block geometry and basic counts,
and calculates byte totals using 64-bit arithmetic. `SavedFile` opens only a
regular file, refuses a final-component symlink, and compares its identity,
size and timestamps before and after reading. These checks do not establish
an atomic snapshot or a structurally consistent filesystem.

The reported journal and content-protection flags are raw volume attribute
bits described by [Apple's HFS format definitions](https://github.com/apple-oss-distributions/hfs/blob/main/core/hfs_format.h).
They do not verify journal integrity, file-key access or physical-flash
encryption.

`ResizeInspect` is a host command which emits aggregate header values. There
is no write backend, helper, user interface, automatic device detection or
resize operation. The current Swift package targets the development host;
it is not an iOS 9 application or a tested on-device helper.

`BlockRange` checks inclusive-end arithmetic on caller-supplied synthetic
geometry, including the one-block case, device bounds and integer overflow.
It does not discover free space, interpret an actual partition table or
authorize changes to LwVM.

`HypotheticalShrink` performs inclusive-range arithmetic for an explicit,
caller-provided extent and target. It verifies both block alignments and
checks 64-bit multiplication and range bounds. Its output is hypothetical
geometry, not a resize plan or an assertion that a filesystem can shrink.
It takes no free-block count and does not infer LwVM chunk ownership.

`GPTLikeHeaderDiagnostic` reports the raw revision and checks the header's
signature, size, reserved word and CRC in a caller-supplied block. Standard
field offsets and checksum rules follow the [UEFI specification](https://uefi.org/specs/UEFI/2.10/05_GUID_Partition_Table_Format.html).
Revision value 1 is labeled as an observation, not accepted as a standard GPT
version or a verified LwVM format. The tool does not check table entries,
compare header pairs, inspect GUIDs or select free space. Its tests use
invented blocks with independent CRC values.

`Revision1SnapshotValidator` separately checks two supplied revision-1
header blocks and two complete entry arrays against caller-supplied media
geometry. The checks cover header and array CRCs, selected header geometry,
mirrored disk-GUID equality, byte-for-byte array equality, and nonoverlapping
in-bounds used ranges. It bounds each array at 1 MiB. The CLI reads only
regular files, rejects final-component symlinks and repeated file identities,
including hard-link aliases, and emits no GUIDs or names.
The supplied files can be synthetic or saved; the checks do not make separate
files an atomic device snapshot, establish an iOS device binding, decode
physical LwVM chunks or establish safe resize or write behavior.

`HypotheticalLwVMReconciliation` models a 1,024-entry map entirely in memory
using caller-supplied fixture entries and chunk limits. It follows the
workspace's [offline reconciliation model](../p105-untethered-storage/lwvm_reconcile_model.py)
and [13G36 static trace](../p105-untethered-storage/LWVM-REPARTITION-13G36-STATIC.md).
It releases indices outside each limit and assigns only exact `0xf111` slots;
other owner-15 markers are preserved. It rejects missing owner limits,
unsupported entry bits, duplicates, gaps and insufficient markers. Requiring
unique contiguous input indices, including those released, is a conservative
model policy beyond the traced maximum-index behavior. Limits are not derived
from partition geometry. No result establishes a device's allocation,
physical mapping, encryption behavior or safe write procedure.

`FixtureResizeScenario` composes the mirrored-table validator, an HFS header,
an explicitly selected Apple HFS partition and the two hypothetical models.
It rejects a mismatched table, absent or non-HFS entry, volume larger than the
selected extent, non-shrinking target or invalid fixture map. The chosen
target and chunk limits are independent caller inputs: the scenario does not
derive LwVM limits from the proposed partition boundary or prove the supplied
HFS header belongs to that partition. A successful result is a test fixture,
not a resize plan or permission to alter a device.

The header layout and byte order follow Apple's public
[HFS Plus Volume Format](https://developer.apple.com/library/archive/technotes/tn/tn1150.html).
No source from the following projects is included:

- [OrchardLinux resize-apfs](https://github.com/OrchardLinux/resize-apfs),
  an MIT-licensed tool targeting APFS and GPT on its documented iOS versions.
- [hfs_resize](https://github.com/danzatt/hfs_resize), a GPL-3.0-or-later
  research tool which calls an HFS resize interface and hardcodes a disk path.
  Its device compatibility, error handling and interaction with this iPad's
  LwVM are not established by its source.
- [openiBoot](https://github.com/iDroid-Project/openiBoot), a GPL-licensed
  research reference for an older LwVM format. Its reader is not proof of this
  device's special chunk markers or a safe modification method.

The implementation uses the public layout specification, not code copied
from these repositories. Select and review licensing before publishing.
