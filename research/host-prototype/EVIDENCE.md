# iPad mini 1 read-only observations

On 27 October 2026, a target-pinned iOS 9.3.5 13G36 preflight inspected
filesystem metadata through the running iPad's own storage stack. It opened
the reported raw media and Data volume read-only and queried `statfs` for
`/private/var`. Its temporary probe was removed after the check. The iPad's
raw NAND, controller state and Linux storage path were not tested.

The Data primary volume header identified HFSX version 5 with 4,096-byte
allocation blocks. Its attributes value `0xc0002000` includes Apple's HFS
journal and content-protection flags. The `statfs` block count agreed with
the header count; reported free counts differed by 18 blocks. The checks
were made on a running filesystem and were not an atomic snapshot. The
figures describe observed fields, not a safe shrink size or verified file-key
and journal state.

The raw media reported a 4,096-byte block size. A bounded check found
`EFI PART` signatures at native logical block 1 and the reported last native
block. Both contained revision value `0x00000001`, a 92-byte header size,
zero in the reserved field, and a matching header CRC. That revision differs
from standard GPT revision 1.0 (`0x00010000`). At the corresponding 512-byte
primary and backup positions, the check found no `EFI PART` signature.
An offline trace of the matching 13G36 LightweightVolumeManager shows a
conditional `_gptReadFromFake` path setting revision 1 and a 92-byte header
size, then calculating a header CRC. Its live binding and the complete table
format remain unverified.

The initial header-only checks did not verify partition-entry-array CRCs or
compare disk GUIDs. A later bounded read of the same revision-1 view found
matching primary and backup entry arrays with matching reported CRCs. It
reported two nonoverlapping used ranges spanning native LBAs 6 through
15,482,885, with 15,482,880 blocks in total. The inclusive span equals that
total, so the reported ranges leave no gap inside their combined span. The
check compared header disk GUIDs without printing them; it did not establish
their identity.

A subsequent read-only comparison found entry 2 has an Apple HFS type and
spans native LBAs 663,131 through 15,482,885. Its 60,701,716,480-byte size
matches the raw Data device geometry and the HFSX volume-header size; the
mounted Data source also matched the expected device. These observations are
consistent with an association between the entry and Data. They do not prove
the kernel's device-to-entry binding: the reads were not atomic, and matching
geometry by itself is not a binding check.

A passive iOS registry scan then found one IOMedia-derived parent entry for
the observed media and one exact IOMedia child entry for the Data device. The
parent was an ancestor of the child in the IOService plane. This supports a
shared media hierarchy but does not prove that entry 2 creates that child or
that resizing either layer is safe.

A further sequential read-only comparison found that entry 2's calculated
start and size matched the Data IOMedia entry's `Base` and `Size`; the
registry's partition ID and location both reported 2. It also found the exact
`IOGUIDPartitionScheme` class in the direct provider chain. These observations
support the association but were not atomic and do not prove that this
read-only GPT-like view and the live IOMedia fields have equivalent source
or update semantics. They do not qualify a resize or write.

The reads were not an atomic snapshot. The reported used ranges do not
establish the usable endpoints of the partition view, physical LwVM chunk
mapping, available shrink space or resize safety. The saved LwVM header
contains special markers whose meaning is unresolved. The independent
[iOS dual-boot project](https://github.com/danzatt/ios-dualboot) documents
an iOS-specific revision in its own procedure; its code and example do not
prove this device's format or a safe resize.

A fresh read-only LwVM header aggregate reported a 64,000,000,000-byte media
size matching the header and a matching candidate CRC. Marker counts were
`f000`: 1, `f111`: 6 and `f3ff`: 71. Owner entries numbered 41 and 905,
with unique low-10-bit values within each owner. These aggregates match an
older saved capture. The comparison did not cover the full header, and the
observations were not atomic. They establish neither safe or free capacity
nor qualification for writes. The [private aggregate receipt](../p105-untethered-storage/private/lwvm-header-aggregate-result-ae96ec44602ca2e3/result.json)
records the check.

A later read-only iOS registry scan found one exact `IOMedia` entry for
`disk0` and one exact `LightweightVolumeManager` entry, with a direct provider
relationship. The media size matched 64,000,000,000 bytes, and its preferred
4,096-byte block size was aligned. Remote probe cleanup completed. This
supports using that geometry for the conditional chunk calculation described
in the offline trace. The scan does not establish live method dispatch or
qualify the map for writes. The [private provider receipt](../p105-untethered-storage/private/lwvm-provider-result-daf6410752fdeea0/result.json)
records the classifications.

A separate host-only test inspected previously saved System and Data volume
prefixes using `resize-inspect`. Both reported HFSX. An independent
big-endian field check matched the tool's block counts and geometry, and both
input hashes remained unchanged. Those files contain only prefixes, not full
backups. They do not establish active NAND mapping or resize behavior.

## Disposable macOS HFSX experiment

On the development Mac, a separate test used the native HFS resize `fsctl`
on a disposable HFSX volume in a virtual disk image. The filesystem's reported
size changed from 128 MiB to 64 MiB; the backing virtual device remained
128 MiB. A sentinel file matched after the volume was detached and reattached
read-only. `diskutil verifyVolume` then completed its full checks with exit
status zero, and the backing image's hash stayed unchanged during that
verification. A separate direct `fsck` invocation reported a permission
warning, which the later `diskutil` verification did not report.

This result covers one synthetic macOS HFSX volume and a clean detach and
reattach. It does not establish iOS 9 behavior, on-device shrinking, LwVM
repartitioning, NAND write safety or recovery after interruption. The detailed
[private workspace receipt](../p105-untethered-storage/private/hfs-macos-fsctl-lab-20261027/summary.json)
and fixture are external to this repository.

A second disposable Mac HFSX experiment tested relocation. Before a shrink
from 128 MiB to 64 MiB, physical mappings placed all 512 blocks of a 2 MiB
sentinel beyond the proposed end; each block matched its raw virtual-disk
bytes. After the shrink, all 512 mapped below the new end and matched their
raw bytes again. The sentinel content remained intact after a clean detach
and read-only reattach. `diskutil verifyVolume` completed its checks with
exit status zero, and the image hash remained unchanged through read-only
reattachment and verification. The
[relocation experiment receipt](../p105-untethered-storage/private/hfs-macos-relocation-lab-20261027/README.md)
describes the fixture and the initial setup error.

This clean Mac-only test did not exercise iOS 9, protected Data, LwVM or
power-loss recovery. It does not establish a safe on-device shrink target.

The detailed preflight receipt is stored privately in the device-research
workspace. Neither captured volume bytes nor device identifiers are part of
this project. A future resize requires separately verified backups,
filesystem and partition operations, recovery semantics and post-reboot
readback.
