# P105 handover before restore

The archived handover below covers the device before its restore. The
[native CLI instructions](../device/ios9/README.md#native-data-filesystem-cli)
describe the current SSH/SFTP workflow for the restored iPad. The
[27 November test](validation.md#restored-p105-native-cli-resize) completed
the mounted filesystem shrink. Data's LwVM tail is the next storage milestone.

Device work stopped on 26 November 2026 at the owner's request. The read-only
CLI and the on-device mounted-volume reader worked on the 64 GB iPad mini
Wi-Fi. The next hardware task is to capture both physical LwVM headers on
the restored iPad and run the planner on that capture.

## Last hardware observation

The iPad identified as `iPad2,5`, board `P105AP`, on iOS 9.3.5 build
`13G36`. The signed ARMv7 reader ran in MTerminal. Its mounted filesystems
agreed with a separate host inspection over paired USB.

| Object | Size in bytes | Evidence |
| --- | ---: | --- |
| Whole disk | 64,000,000,000 | IOMedia |
| System filesystem and provider | 2,716,160,000 each | On-device `statfs`, IOKit and paired USB |
| Data filesystem and provider | 42,949,672,960 each (40 GiB) | On-device `statfs`, IOKit and paired USB |
| Linux partition 3 | 17,752,043,520 | Published iOS provider size and Linux content hint |

The 40 GiB plan reported `provider_at_target`. Keeping all three partitions
at their published sizes left an upper bound of 582,123,520 bytes for a
new partition. Orchard requires 8 GiB for a new root. The exact physical
free runs and eligibility of the existing Linux partition still need the
allocation map. Installing to an eligible existing root replaces its contents.

The `mobile` terminal account could inspect the mounted volumes. Its separate
read-only open of `/dev/disk0` failed before the first header read. No
physical header capture, resize, partition write or Orchard install took
place in this session. [Hardware validation](validation.md#p105-paired-usb-inspection-on-26-november-2026)

## Resume after restore

1. Pair the restored iPad with the host and establish an administrator login
   with read access to the disk and Data block devices. Keep the credential
   in the owner's password manager. Verify the restored device's SSH host key
   before using its SSH alias. Pairing, host keys, BSD names, partition sizes
   and Linux ownership can all change across a restore.
2. Build the CLI and the USB companion, then record the fresh inspection and
   plan. These commands run from the checkout root with Swift, libimobiledevice
   and the companion's development dependencies installed. [Host setup](../README.md#inspect-and-plan-a-p105-data-resize)

   ```sh
   swift build --product resize-hfs
   cc -std=c11 -O2 host/resize-hfs-iomedia.c \
     -o "$(swift build --show-bin-path)/resize-hfs-iomedia" \
     $(pkg-config --cflags --libs libimobiledevice-1.0 libplist-2.0)
   .build/debug/resize-hfs inspect --device --json
   .build/debug/resize-hfs plan --device --data-size 40GiB --json
   ```

3. If the fresh inspection confirms `iPad2,5` and build `13G36`, use the
   SSH capture. It discovers the mounted providers and adapts to their
   sizes. Replace `my-ipad` with the owner's verified SSH alias. The
   collector uses batch authentication, so establish key authentication or
   an authenticated OpenSSH control connection first. The device needs
   `sysctl`, `df`, `ioreg`, BSD `stat` and `dd`. Keep the capture in a
   private directory outside the checkout. [Capture options and checks](../device/ios9/README.md#capture-the-headers-for-a-live-layout-plan)

   ```sh
   mkdir -p -m 700 "$HOME/resize-hfs-captures"
   private_dir=$(mktemp -d "$HOME/resize-hfs-captures/p105.XXXXXXXX")
   capture_dir=$(python3 -B device/ios9/capture_headers.py \
     --ssh-host my-ipad --output-parent "$private_dir" \
     --resize-hfs .build/debug/resize-hfs) && \
     .build/debug/resize-hfs plan --fixture "$capture_dir" --data-size 40GiB --json
   ```

4. Use the captured plan to record the HFS size, Data partition size, layout
   revision, largest eligible run and any existing Linux candidate. Exact
   release since a prior state requires a comparable earlier header pair.
   The local MTerminal header collector only supports the measured 64 GB
   layout with both Data and its provider already at 40 GiB.

## What is saved

The repository includes the CLI, three synthetic P105 layouts, Orchard
cross-checks, the host USB companion, the ARMv7 reader source and the
header capture and import tools. The exact mounted-volume reader that ran on
the iPad is 52,224 bytes and has an ad hoc signature with no entitlements.
Its SHA-256 is `f32d4d7f8bd998d88c38106c864976ac847d1437c2efd28af915a77e85bfee9a`.
[Tested reader](../device/ios9/qualified/resize-hfs-device) · [Reader usage](../device/ios9/README.md#mounted-system-and-data-geometry)

The November 4 fixture reproduces a 40 GiB filesystem inside a
60,701,716,480-byte Data partition, with **zero newly released bytes**.
In the released fixture, Orchard recognizes **18,186,502,144 contiguous
bytes**, enough for a 512 MiB boot partition and 17,649,631,232 bytes of
root. The allocated fixture exercises the existing Linux partition case.
[Fixture results and reproduction commands](../Fixtures/README.md)

Local verification before handover passed 75 Swift tests, 8 CLI tests,
63 image-lab tests, 2 host companion tests and 6 Orchard integration tests.
The iOS helper suite passed 38 tests and skipped 3 Xcode-only checks on the
Linux host. Physical LwVM updates, interrupted-write recovery and grow-back
qualification remain open. [Implementation plan](resize-apfs-parity.md#phase-1--cli)
