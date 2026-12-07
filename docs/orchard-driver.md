# Orchard external driver protocol

Orchard invokes Resize HFS through a versioned JSON Lines interface:

```sh
resize-hfs driver --protocol 1 --request -
```

Standard output carries protocol events. Diagnostics use standard error. Each
nonempty input line contains one request. The process flushes every event before
reading the next request. Exit status 0 means every request ended in `ok` or
`needs-action`. Exit status 1 covers rejected, failed and inspection-blocked
requests.

## Request

```json
{"protocol":1,"operation":"ios-plan","run_id":"install-01","target":{"ecid":"0x123456789abc","board":"p105","product":"iPad2,5","build":"13G36","capacity_bytes":64000000000},"records_directory":"/private/var/tmp/orchard-resize","target_bytes":42949672960,"ticket_policy":{"space":"linux","replace_following":false},"ssh":{"alias":"p105-ios","config":"/private/var/tmp/orchard-ssh-config"},"environment":"ios"}
```

`protocol`, `operation`, `run_id`, `target` and `records_directory` are required.
The ECID uses canonical lowercase hexadecimal with a `0x` prefix. The records
path must be absolute, current-user owned and mode 0700. Protocol 1 qualifies a
64,000,000,000-byte P105 running iOS build 13G36. Its Data target is
42,949,672,960 bytes.

Live operations carry `ssh.alias` and an absolute `ssh.config`. The config must
be a current-user regular file without group or world write access. `Include`
and `Match` directives are refused, including their equals forms. Before any
live work, the driver writes the captured bytes to a content-addressed mode-0400
file in private transaction state. It checks that digest again at the mutation
gate. The original path can change after request admission without changing the
transport used by the operation. The current UID owns the ledger and forms the
local state and transport trust boundary.

The operation fields are `target_bytes`, `plan_id`, `ticket`, `ticket_policy`,
`dispatch_intent_sha256`, `ssh` and `environment`. Mutation requests carry the
reviewed lowercase SHA-256 `plan_id` and their caller-selected dispatch-intent
SHA-256. Every status request carries both fields. The iOS plan, shrink and
collection operations require the exact typed policy
`{"space":"linux","replace_following":false}`. A ticket path names the exported recovery JSON. The driver opens the
ticket once without following a final symlink, reads bounded bytes from that
descriptor and uses those frozen bytes for every later plan check and receipt.
Credential-shaped request fields are rejected at every nesting level.

## Operations

Protocol 1 supports `ios-prepare`, `ios-plan`, `ios-shrink`,
`ios-collect-ticket`, `native-prove`, `linux-preflight`, `linux-apply`,
`ios-verify` and `status`.

`ios-prepare` admits one protected bundled Debian package, freezes its package
and worker bytes, and uses the frozen SSH transport. It queries the package
database and reads the installed helper through bounded commands. An exact
package identity, version, root-owned mode-0700 helper and helper digest make
the operation idempotent. When installation is needed, the driver reads the
staged package and worker back before one remote shell runs the staged
`identity-bound` worker immediately before `dpkg`. The result records the
package SHA-256, bundled protocol-worker SHA-256 and installed native-helper
SHA-256. No password or credential enters a request or receipt.

`ios-plan` returns the mounted worker's reviewed plan. `ios-shrink` recomputes
that plan in the same iOS session and publishes its stable intent immediately
before `session start-bound`. That native helper reads the platform ECID and
starts the resize in one device process. A missing or different ECID exits
before the journal or kernel resize path. The accepted asynchronous reply has
schema version 1, state `submitted` and the matching plan ID. A successful
submission without a recovery ticket returns `needs-action` with
`collect-ticket`.

`ios-collect-ticket` requires the reviewed resize plan ID and target byte
count. The native `recovery-ticket-bound` command checks the platform ECID and
completed protocol-2 journal in its process. It derives a deterministic Linux
partition identity from the resize plan and ECID, then runs the device-side
layout planner with `space=linux` and `replaceFollowing=false`. The resulting
count-3 table retains the complete 17,752,043,520-byte former Data tail as p3
with all 265 ownership cells. Retries emit byte-identical material. The host
checks the physical P105 preimage, allocated postimage, policy, unit, build,
resize plan and deterministic partition identity before publishing the
canonical ticket bytes at mode 0400 below
`records_directory/RECOVERY_PLAN_ID/`.
The ticket records `usedBytes` as the completed filesystem size. That
conservative bound prevents the recovery ticket from authorizing another HFS
shrink through a later free-space observation.
Directory and file entries are fsynced before one bound command runs
`identity-bound` followed by `session done RESIZE_PLAN_ID`. The result keeps
the resize plan distinct from the derived recovery plan and returns the path,
ticket SHA-256, recovery plan ID, ticket kind, policy, product and build.
Failed validation or local persistence leaves the completed journal
unacknowledged. A later collection derives the same ticket again.

`native-prove` runs the read-only native recovery checks. `linux-preflight`
checks the native proof and both table copies. `linux-apply` validates the
frozen ticket, protected recovery identity, native proof and fresh preflight
before publishing its stable intent. The worker opens the deployed
`/install/storage-fence` asset without following a symlink. It requires a
root-owned regular file with one link at mode 0755, reads at most 64 KiB from
the fixed descriptor, and verifies the qualified SHA-256. It separately opens
Orchard's protected `/run/orchard/storage-ready` marker. That root-owned regular
file must have one link at mode 0644 with exact bytes `ready\n`. The worker then
enumerates the live `applesftl` disk and partition children. Every node must
remain read-only. Mounts and active holders stop admission. Preflight hashes
the exact bounded Linux worker byte string it executes. Apply captures one
immutable worker buffer and matches it to that receipt. The same bytes cross
the stable gate into the kernel adapter. The parent and every child remain
read-only. Preflight queries the side-effect-free updater capability, requires
the exact ABI, transition bits, readiness flags and before/before pair, then
binds the request and provider to the stable intent. Apply repeats those checks
and issues `APPLE_SFTL_IOC_UPDATE_LWVM` once through a 16-byte pointer envelope
to one frozen 8,192-byte before/after buffer. A nonzero return or lost reply
requires inspection and receives no automatic userspace retry. Any later error
in the same worker triggers a bounded read-only capability and header
inspection. Its validated result survives a conflicting or unwritable local
failure-receipt path in the stable terminal. Success means
the kernel verified backup then primary, flushed each durable stage, reread the
approved pair and installed its immutable fence. After `BLKRRPART`, the worker
waits briefly for only the exact p1, p2 and p3 inventory. It sets every
recreated child's local read-only latch while part0 stays latched, then checks
geometry, mounts, holders, marker and deployed fence again. R1.4 leaves all
nodes read-only for Orchard's later controlled transition.

The preflight, write intent, readback and normalized Linux status receipts
record the qualified Orchard recovery revision and the SHA-256 of the deployed
`/install/storage-fence`. The final Linux command opens and validates
the protected identity record, compares its profile, ECID and admitted boot
ID, then executes the frozen worker bytes in that same Python process. A
changed unit cannot reach the worker. `ios-verify` checks the mounted result.

`status` reads durable records and can query the iOS journal or Linux header
pair. Status and `ios-collect-ticket` run again when their run ID already has a
receipt. A newly validated terminal replaces the prior refreshable receipt. A
per-run process lock covers each live observation through receipt publication,
so a slower older observation cannot replace a newer one.

Every status result for a named mutation carries `mutationStatus`, a
`resize-hfs.driver.mutation-status.v1` receipt. Its state is `not-started`,
`completed` or `inspection-required`. A clean iOS journal or an exact original
Linux header pair with the updater available and unconsumed proves
`not-started` only when no stable or plan-local write
intent exists. The exact completed iOS protocol-2 journal or two approved Linux
postimage headers proves `completed`. Active, stopped, uncertain, mixed,
unavailable or conflicting evidence becomes `inspection-required`; the outer
driver terminal is then `blocked-inspection` with `inspect-media` as its next
action. A saved terminal by itself never proves completion.

The normalized receipt binds the operation, plan ID, caller dispatch-intent
SHA-256, mutation count, canonical observation digest, fixed-ledger key,
stable intent and terminal receipt digests, and the plan-local write-intent
digest. An existing intent must carry the same dispatch-intent SHA-256. A stale
caller receives an inspection receipt without relabeled stable evidence. Its
own `receipt_sha256` covers the remaining
sorted compact JSON object. It contains no timestamp, so an unchanged
observation produces the same normalized receipt across repeated status calls.
Linux receipts also bind the qualified Orchard recovery revision and
storage-fence asset hash.
A local or native status without live mutation evidence reports
`inspection-required`; a status request which identifies no mutation omits the
mutation receipt.

## Unit identity

iOS and native recovery read exactly one eight-byte little-endian
`IODeviceTree:/chosen` `unique-chip-id`. Its integer must equal `target.ecid`.
Product type and build remain separate mounted-iOS checks.

Linux recovery returns `/run/orchard/identity.json` through one bounded fixed
command. The remote command opens the path without following a final symlink
and reports its file metadata with its bytes. Admission requires a root-owned
regular file at mode 0600 whose JSON has exactly `profile`, `ecid` and
`boot_id`. The profile is `p105ap`, the ECID is an integer equal to the target,
and the boot ID is a canonical UUID.

The P105 recovery runs `/install/storage-fence`, publishes the protected
storage-ready marker, publishes this record through the C receiver, then
exposes descriptors, USB and SSH. Its producer binds the host-selected
DFU ECID from the protected one-boot add-on to the canonical P105AP profile and
current boot ID.
A readable malformed or conflicting ADT stops publication. Resize HFS consumes
the protected record and does not infer an ECID from model, capacity or an SSH
alias.

## Events and receipts

A validated request first emits `resize-hfs.driver.event.v1` with status
`running`. One `resize-hfs.driver.terminal.v1` follows. Terminal status is one
of `ok`, `needs-action`, `blocked-inspection` or `failed`.

Terminal receipts bind the target, operation, request digest, plan ID, frozen
ticket and SSH-config digests, observed unit identity, stable ledger key,
intent receipt, caller dispatch-intent SHA-256, dispatch state and mutation
count. `dispatch_state` is
`not-started`, `possible`, `reported` or `replayed`. To verify
`receipt_sha256`, remove that field and hash the remaining object as sorted,
compact JSON.

A malformed input line receives a terminal event whose target, run and
operation fields are null. A validated request keeps those fields through
handler and persistence failures. Once an intent may have reached durable
storage, every uncertain outcome uses `blocked-inspection`, mutation count 1
and dispatch state `possible`.

## Stable mutation ledger

Caller receipts live below `records_directory/driver/ECID/RUN_ID/`. Mutation
replay protection lives below the actual user's fixed state directory:

```text
~/.local/state/resize-hfs/driver-v1/ECID/OPERATION/PLAN_ID/
```

The mutation key binds protocol, target, operation and plan ID. It also binds
the fixed Data target for `ios-shrink`; Linux geometry comes from the reviewed
ticket. The durable intent binds the caller's dispatch-intent SHA-256. The
key excludes `run_id` and `records_directory`, so changing either value
cannot authorize another dispatch. A stable terminal produces a fresh caller
receipt with dispatch state `replayed`. Current ticket bytes still receive
deterministic plan admission before that replay result is returned. The replay
receipt carries the saved operation evidence and names its stable receipt.

Before the mutation gate, the driver creates each fixed-ledger directory at
mode 0700 and fsyncs every directory from its durable anchor through the plan
directory. Intent publication then links and fsyncs its complete record in that
durable plan directory. Caller and ticket-plan directory entries receive the
same parent and directory fsync treatment. Process locks protect receipt
replacement. The atomic stable-intent link chooses one mutation dispatcher;
a concurrent loser cannot replace a reported caller receipt with weaker
inspection evidence.

A stable intent without a valid terminal requires media inspection. Stable
terminal write failure after dispatch first writes a complete plan-bound
inspection receipt under the caller's durable records. That receipt keeps the
known device result. The driver then emits it to standard output and writes a
diagnostic to standard error. Caller receipt write failure follows the same
result-preserving rule. Automatic mutation retry is always false.

## Release artifact

`scripts/package-orchard-driver.py` emits a deterministic gzip-compressed tar
archive with a `resize-hfs-driver` top-level directory. Its canonical release
mode atomically creates
`.build/release/orchard-driver/SOURCE_REVISION/` with the archive, external
attestation input, copied manifest, one-host index, and `SHA256SUMS`. Supply an
explicit HTTPS or absolute `file:///` archive URL so the index remains an exact
build input. HTTPS URLs have an authority and no credentials, query, or
fragment. A file URL must name the final archive exactly. One protected
advisory lock serializes publishers for a release root. The packager refuses an
existing revision directory and leaves no partial revision after failure.

Build the iOS package first. The host layout checker is compiled for the
release host during packaging. Every tracked bundle input and checker source
comes from the recorded Git tree rather than a mutable working-tree path. A
clean-tree and unchanged-HEAD check runs after collection. The generated iOS
package has its own bound digest and payload checks. The iOS payload gate
requires the unit-bound `session start-bound`, `identity-bound`, and
`recovery-ticket-bound` commands.
CI invokes `--inspect-ios-package` for packages built by its current Xcode
toolchain. That mode checks the complete Debian and ustar inventories, modes,
metadata, package identity, and worker commands, then emits their byte counts
and SHA-256 values. Controlled release packaging applies the hardware receipt
gate below after the same structural inspection.
Release admission pins the complete R1.4 Debian package at SHA-256
`a4150f49108785bea9e9badcf4c7adf9760b35b28e85335e97796464fe05d932`
and its installed `resize-hfs-cli` at SHA-256
`6f02a1d25a7924746895af51382a663e8c9211cb2630829b676b7d4c67cecfca`.
Its Debian ar has exactly `debian-binary`, `control.tar.gz`, and `data.tar.gz`.
Both compressed ustar payloads have fixed path inventories, canonical names,
regular-file or directory types, exact modes, bounded sizes, root ownership,
and deterministic metadata. Extra paths, links, devices, duplicate names, and
traversal components stop packaging.

The archive carries `MANIFEST.json`, protocol 1's Python import closure, the
ARM iOS package, both hardware-qualified inspection CLIs, the Linux table
worker, and this document. The manifest binds every
runtime file by relative path, byte count, mode, and SHA-256. It also records
the canonical host platform key, P105 identity and capacity profile, iOS worker
digest, Python 3.9 minimum, and qualified artifact digests. Host keys use
`system-machine`, such as `darwin-arm64`. The launcher verifies this inventory
under `python3 -I -S -B` before it imports the driver. It also rejects every
unlisted file, directory, link, or device node, so a new module cannot shadow a
standard-library import. The mode-0755 `/bin/sh` entry point resolves the
bundle relative to itself and executes `/usr/bin/python3 -I -S -B` on the
mode-0644 verifier under `libexec/`. It does not resolve an interpreter or
helper through `PATH`. Isolated mode excludes `PYTHONPATH`, user packages, and
`sitecustomize` from this pre-import boundary.

The packager writes `<archive>.attestation.json` beside the archive. This
timestamp-free record binds the source Git revision, manifest SHA-256, and the
SHA-256 of the exact gzip archive. The manifest and launcher provide integrity.
Publisher authenticity comes from a signature or build provenance statement
over the external attestation input. The manifest pins the four reviewed
driver topics. R1.1 is `c108c09b23263d1373bb2bd8b7299944db24f757`, R1.2 is
`bd54c568d979c082c2fe829cd7cf8515118fb901`, R1.3 is
`c11b0999b4cdcc367cd4db099d9d540514059a09`, and R1.4 is
`c8d06ba5cddc7142844f50b5e556264c3f90e56b`. The R1.4 revision is the
manifest's reviewed driver revision.

Orchard Tools resolves published archives through
`resize-hfs.orchard-driver-index.v1`, schema 1. Its `drivers` object maps the
manifest's host platform to `url`, `bytes`, and lowercase SHA-256 fields. The
controlled directory writes exactly one such entry. A publisher replaces the
local qualification URL with its authenticated HTTPS release URL during a
later release step.

The native recovery recipe remains a separate
`resize-hfs.native-provider-recipe-bundle.v1` release. Its index belongs to
Orchard board policy. The driver archive and its manifest contain no native
provider URL, firmware, materialized RAM disk, or transaction key.

Credentials, firmware, device captures and operation receipts are outside the
artifact. Orchard supplies its private caller records directory and ephemeral
SSH configuration. The transaction ledger is fixed under the invoking
account's passwd home at `.local/state/resize-hfs/driver-v1`. USB session state
defaults beside it under
`.local/state/resize-hfs`, or under the absolute `XDG_STATE_HOME` or
`RESIZE_HFS_STATE_DIRECTORY` selected by the caller. Runtime state stays
outside the verified bundle tree.

### Linux recovery identity

The manifest requires the external capability
`orchard.recovery-identity.v1`. Orchard revision
`044a63c6caaa412f81be852394f746c73b0bfbec` is the qualified provider. Its
recovery runs the identity publisher before binding the USB gadget. The bundle
consumes the resulting capability. Orchard owns publication.

Orchard Tools selects the P105 by ECID during DFU and seals that unit value into
the one-boot recovery as `/install/ecid`. The provider requires a root-owned
regular file with one link and rejects group or world writes. Publication
creates a root-owned, mode-0600 `/run/orchard/identity.json` with exactly
`profile`, `ecid`, and `boot_id`. The profile is `p105ap`, the ECID is a nonzero
unsigned 64-bit integer bound to the selected DFU unit, and the canonical UUID
names the current kernel boot. Invalid protected input prevents USB exposure.

The same Orchard revision supplies `runtime/recovery/storage-fence` at
`/install/storage-fence`. The driver pins its SHA-256 as
`8def6de97efdd687479b974ebe7998c6697a565d1de083cf21c3ae23a076f9a7`.
Orchard runs the protected asset before exposing recovery transport, then
publishes the exact `ready\n` marker at `/run/orchard/storage-ready`. The
bundle consumes both external capabilities and carries neither file.
