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
{"protocol":1,"operation":"ios-plan","run_id":"install-01","target":{"ecid":"0x123456789abc","board":"p105","product":"iPad2,5","build":"13G36","capacity_bytes":64000000000},"records_directory":"/private/var/tmp/orchard-resize","target_bytes":42949672960,"ssh":{"alias":"p105-ios","config":"/private/var/tmp/orchard-ssh-config"},"environment":"ios"}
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

The optional fields are `target_bytes`, `plan_id`, `ticket`, `ssh` and
`environment`. Mutation requests carry the reviewed lowercase SHA-256
`plan_id`. A ticket path names the exported recovery JSON. The driver opens the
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
submission without an exported ticket returns `needs-action` with
`collect-ticket`.

`ios-collect-ticket` requires the reviewed resize plan ID and target byte
count. It keeps device-tree admission, product and build checks, the native
`identity-bound` proof, resize-journal read and bounded export read in one
admitted iOS session. The app export has exact version-1 fields for its kind,
request ID, product, build, ECID, target bytes and base64 ticket. The driver
requires the protocol-2 journal to report the reviewed resize as
`mounted_resize_verified`, then checks the inner recovery ticket and layout
before it publishes the exact ticket bytes at mode 0400 below
`records_directory/RECOVERY_PLAN_ID/`.
Directory and file entries are fsynced before the acknowledgement is copied
back to iOS. The acknowledgement command rechecks the ECID immediately before
publishing its receipt. The result returns the path, ticket SHA-256, recovery
plan ID, ticket kind, product and build. A missing export returns
`needs-action` with `export-ticket`; the same run ID may be retried. Failed
validation or local persistence never acknowledges the device export.

`native-prove` runs the read-only native recovery checks. `linux-preflight`
checks the native proof and both table copies. `linux-apply` validates the
frozen ticket, protected recovery identity, native proof and fresh preflight
before publishing its stable intent. Preflight hashes the exact bounded Linux
worker byte string it executes. Apply captures one immutable worker buffer,
matches it to that receipt, and carries the same bytes across the stable gate
into the pair-write command. The final Linux command opens and validates the
protected identity record, compares its profile, ECID and admitted boot ID,
then executes the frozen worker bytes in that same Python process. A changed
unit cannot reach the worker. `ios-verify` checks the mounted result.

`status` reads durable records and can query the iOS journal or Linux header
pair. Status and `ios-collect-ticket` run again when their run ID already has a
receipt. A newly validated terminal replaces the prior refreshable receipt. A
per-run process lock covers each live observation through receipt publication,
so a slower older observation cannot replace a newer one.

Every status result for a named mutation carries `mutationStatus`, a
`resize-hfs.driver.mutation-status.v1` receipt. Its state is `not-started`,
`completed` or `inspection-required`. A clean iOS journal or an exact original
Linux header pair proves `not-started` only when no stable or plan-local write
intent exists. The exact completed iOS protocol-2 journal or two approved Linux
postimage headers proves `completed`. Active, stopped, uncertain, mixed,
unavailable or conflicting evidence becomes `inspection-required`; the outer
driver terminal is then `blocked-inspection` with `inspect-media` as its next
action. A saved terminal by itself never proves completion.

The normalized receipt binds the operation, plan ID, canonical observation
digest, fixed-ledger key, stable intent and terminal receipt digests, and the
plan-local write-intent digest. Its own `receipt_sha256` covers the remaining
sorted compact JSON object. It contains no timestamp, so an unchanged
observation produces the same normalized receipt across repeated status calls.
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

The P105 recovery establishes its storage fence, publishes this record through
the C receiver, then exposes SSH and USB. Its producer binds the host-selected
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
intent receipt, dispatch state and mutation count. `dispatch_state` is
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

The mutation key binds protocol, target, operation, plan ID and target byte
count. It excludes `run_id` and `records_directory`, so changing either value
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
