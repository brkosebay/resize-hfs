# Saved-header fixtures

## N42

`n42/installed.bin` and `n42/released.bin` preserve the geometry and chunk
maps of captured iPhone 5 LwVM headers. Both have a 3 GiB Data partition.
The installed header also has Orchard's Boot and Linux entries. Disk and
partition GUIDs are synthetic. Run the tests with `sh device/ios8-n42/test.sh`.

## Synthetic P105 fixtures

The bundles contain 512-byte Data HFSX header extracts and 4 KiB LwVM
headers. The volume size, media size, partition sizes and physical chunk
numbers model the published 64 GB iPad mini measurements. The identities,
virtual starts, free-block counter and header contents are synthetic.
System starts at virtual byte 4,096 and Data at 2,716,164,096. The metadata
supports testing layout calculations. Filesystem health and a safe shrink
minimum require separate evidence. [P105 layout proposal](../docs/p105-storage-proposal.md)

| Fixture | HFSX bytes | Data partition bytes | Physical free run | Free bytes Orchard offers for a new install |
| --- | ---: | ---: | --- | ---: |
| `p105-40gib` | 42,949,672,960 | 60,701,716,480 | Chunks 947–952 (384 MiB) | 0 |
| `p105-released` | 42,949,672,960 | 42,949,672,960 | Chunks 682–952 | 18,186,502,144 |
| `p105-allocated` | 42,949,672,960 | 42,949,672,960 | Chunks 947–952 (384 MiB) | 0 |

Each bundle carries the same original pair in `lwvm-before-primary.bin`
and `lwvm-before-backup.bin`. The first layout keeps that ownership map.
The second models a completed release. Data's descriptor shrinks by
17,752,043,520 bytes and 265 whole 64 MiB allocation chunks become free
(17,783,848,960 bytes). Its original last chunk was partly occupied. The
six previously free chunks adjoin the release, giving Orchard 271 contiguous
chunks. Tools' USB install planner uses the first eight chunks for XBOOTLDR
(512 MiB) and the next 263 chunks for root (17,649,631,232 bytes).
The third fixture models the historical single-partition proposal. Linux
owns chunks 682–946. The report lists partition 3 under
`orchard.existingRootCandidates` with a physical start of 45,768,245,248
bytes and a length of 17,752,043,520 bytes. The installer must first match
the Linux kernel's partition number, start and length to the LwVM header.
Choosing this target replaces its contents in place. There is no free run
large enough for a new root or the USB installer's 512 MiB XBOOTLDR.

Regenerate into a scratch directory and compare with the committed extracts
from the `resize-hfs` checkout.

```sh
out=$(mktemp -d)
python3 -B Fixtures/generate.py "$out"
diff -r Fixtures/p105-40gib "$out/p105-40gib"
diff -r Fixtures/p105-released "$out/p105-released"
diff -r Fixtures/p105-allocated "$out/p105-allocated"
```

With Orchard and Orchard Tools checked out alongside `resize-hfs`, compare
the built CLI with Orchard's Python parser and root planner at `53bd7307`.
The check also feeds Tools' full, shrunk and allocated LwVM headers through
both CLI commands. Set `RESIZE_HFS_BIN` or `ORCHARD_TOOLS_FIXTURES` to use
a different executable or Tools test data directory.

```sh
swift build --product resize-hfs
PYTHONPATH=../orchard/src python3 -B Fixtures/check_orchard.py -v
```

To also compare the boot and root ranges with the Rust planner, use Tools
revision `ee9411b` and its host-only `install_plan` example. The example
reads a fixture's simulated Inspect message and prints a proposed header.
The test parses that header with Orchard's Python implementation.

```sh
cargo build --locked --manifest-path ../tools/Cargo.toml -p orchard-boards --example install_plan
ORCHARD_RUST_PLANNER=../tools/target/debug/examples/install_plan \
  PYTHONPATH=../orchard/src python3 -B Fixtures/check_orchard.py -v
```
