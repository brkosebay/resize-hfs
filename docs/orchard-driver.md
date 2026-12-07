# Orchard external driver protocol

Orchard invokes Resize HFS through a versioned JSON Lines interface. A release
bundle exposes the entry point as:

```sh
resize-hfs driver --protocol 1 --request -
```

Standard output contains protocol events only. Diagnostics use standard error.
Each nonempty input line contains one request. The process accepts more than one
request and flushes every event as it is written. Exit status 0 means each
request ended in `ok` or `needs-action`. Exit status 1 means at least one request
was rejected, failed or stopped for inspection.

## Request

```json
{"protocol":1,"operation":"ios-plan","run_id":"install-01","target":{"ecid":"0x0123456789ab","board":"p105","product":"iPad2,5","build":"13G36","capacity_bytes":64000000000},"records_directory":"/private/var/tmp/orchard-resize","target_bytes":42949672960,"ssh":{"alias":"p105-ios","config":"/private/var/tmp/orchard-ssh-config"},"environment":"ios"}
```

`protocol`, `operation`, `run_id`, `target` and `records_directory` are required.
The run identifier is safe for use as a directory name. The records path must be
absolute, owned by the current user and mode 0700. A request that carries SSH
uses a configured alias and may name an absolute regular OpenSSH configuration
file. Authentication material remains in the calling process or its SSH agent.

The optional fields are `target_bytes`, `plan_id`, `ticket`, `ssh` and
`environment`. A ticket is an absolute path to the exported recovery JSON.
Mutation requests carry the reviewed lowercase SHA-256 `plan_id`. The driver
rejects password, passphrase, private-key, token, secret and credential fields
at every nesting level.

Protocol 1 supports `ios-plan`, `ios-shrink`, `native-prove`,
`linux-preflight`, `linux-apply`, `ios-verify` and `status`. The current release
qualifies a 64,000,000,000-byte P105 running iOS 9.3.5 build 13G36. Its Data
target is 42,949,672,960 bytes.

`ios-plan` inspects the mounted device and returns its reviewed plan.
`ios-shrink` submits that plan to the mounted HFS worker. When the recovery
ticket has not arrived, the terminal status asks Orchard to collect it.
`native-prove` runs the read-only native recovery checks. `linux-preflight`
checks the offline proof and both partition-table copies. `linux-apply` writes
the reviewed pair through the recovery transaction. `ios-verify` checks the
mounted result. `status` reads durable records and can query either the iOS
journal or Linux media.

## Events and receipts

A validated request first emits `resize-hfs.driver.event.v1` with status
`running`. One `resize-hfs.driver.terminal.v1` event follows. Its status is one
of `ok`, `needs-action`, `blocked-inspection` or `failed`.

Every terminal event includes the target identity, request digest, plan and
ticket digests when available, mutation count, retry policy and a receipt
digest. The ticket digest is captured before dispatch, so the receipt names the
bytes used by the operation. To check `receipt_sha256`, remove that field and
SHA-256 the remaining object encoded as sorted, compact JSON.

A malformed request still receives a terminal event. Its target, run and
operation fields are null, while `request_sha256` binds the rejected input line.
The diagnostic message is also sent to standard error. Request content is never
copied into that event.

## Recovery boundary

Before `ios-shrink` or `linux-apply`, the driver durably publishes an intent.
An interrupted mutation returns `blocked-inspection`. Repeating the same
request returns that receipt. Orchard proceeds through `status`, which can
inspect local receipts, the iOS journal or the Linux header pair. A durable
intent without a terminal receipt also stops at this boundary. The driver does
not replay it.

The records tree is private to the current user. It stores normalized device
identity, request digests and operation receipts under
`driver/ECID/RUN_ID/`. Reuse of a run and operation returns the saved terminal
only after its digest and request binding pass validation.
