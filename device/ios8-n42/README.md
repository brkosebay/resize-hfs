# iPhone 5 (N42) helper: Data shrink and LwVM tail release on iOS 8.4.1

`resize-hfs-n42` is an ARMv7 build for one device profile: iPhone5,2 (N42)
on iOS 8.4.1 build 12H321, 16 GB NAND, LwVM with 16 MiB chunks, System
2,384,248,832 B and Data 13,470,220,288 B (journaled HFSX with content
protection). It refuses any other model, build or layout.

```sh
sh device/ios8-n42/build.sh          # signed helper + host dry run in device/ios8-n42/.build/
.build/host-dryrun CAPTURE_DIR OUTDIR 3221225472   # plan on saved headers
```

iOS 8 accepts only SHA-1 code directories, so the build signs with
`ldid -Hsha1`. Run as root over SSH; files stay in `/private/var/root`.

| Command | Writes | What it does |
| --- | --- | --- |
| `inspect` | nothing | Mounted geometry plus block size/count of `rdisk0`, `rdisk0s1`, `rdisk0s1s1`, `rdisk0s1s2` |
| `headers` | nothing | Binary to stdout: LwVM primary + backup (4 KiB each), Data HFSX primary, filesystem-end and provider-end headers (512 B each), fake GPT blocks 0..2 (12 KiB) |
| `gpt` | nothing | Compares the fake GPT that LwVM synthesises on `disk0s1` with the model built from the physical LwVM header |
| `plan --data-size SIZE` | nothing | State (original / shrunk / released), kernel ENOSPC precheck margin, plan IDs. An existing Orchard Boot and Linux layout reports `released` with both operations unavailable. |
| `shrink --data-size SIZE PLAN_ID` | Data HFSX via `ffsctl(HFSIOC_RESIZE_VOLUME)` | One request, journaled in `.resize-hfs-n42-shrink-v1`, run by a detached worker |
| `verify-shrink --data-size SIZE PLAN_ID` | nothing | Journal plus fresh header and mount checks |
| `release-plan --data-size SIZE` | nothing | Release plan ID, the fake-GPT rewrite and the expected LwVM header (SHA-256, changed bytes) |
| `effaceable` | nothing | AppleEffaceableStorage geometry and generation (GroupCount, Generation, GroupIndex, IsFormatted) and disk0's class; `releaseSafe` needs at least 2 groups and a plain IOMedia disk0 |
| `release-probe` | nothing (open/close) | Shared-lock writer open of `/dev/rdisk0s1` and close; tells whether the live release is admitted |
| `release --data-size SIZE PLAN_ID` | LwVM header pair and the effaceable `LwVM` locker (both by iOS's own drivers) | Refuses unless `effaceable` is release-safe; lowers Data's last LBA in the fake GPT; LwVM commits it on the next partition read; checks both header copies and that the effaceable generation rose (normally by one). Run with `n42tool unmapguard on` |
| `verify-release --data-size SIZE PLAN_ID` | nothing | Physical pair equals the modelled header |
| `status` | nothing | Both journals |

SIZE is bytes or `1536MiB`, `2GiB`, `1.5GiB`, `3GiB`: a multiple of 16 MiB
that leaves at least 256 MiB free in Data.

Each write command records a durable intent before the device call and never
retries. An existing journal blocks a second request until it is inspected.

Run the saved-header layout tests on the Mac with `sh device/ios8-n42/test.sh`.
