# P105 native recovery provider

This directory builds the public recipe bundle used by Orchard Tools for the
P105 native recovery route. The bundle contains text recipes and host scripts.
Apple-derived boot files stay in a private local cache. Each transaction also
keeps its SSH private keys outside the public bundle.

## Public bundle

Create a bundle after committing the provider source:

```sh
python3 native_provider/package.py \
  --source native_provider \
  --source-repository shaynelegault/resize-hfs \
  --source-revision REVISION \
  --output p105-native-provider.tar.gz
```

The output has the root `resize-hfs-native-provider` and these members:

| Path | Mode |
| --- | ---: |
| `MANIFEST.json` | `0644` |
| `bin/launch-native` | `0755` |
| `bin/materialize-native` | `0755` |
| `recipe/p105-13G36.json` | `0644` |
| `recipe/p105-13G36.provenance.json` | `0644` |

`package.py` writes Orchard's canonical tar format inside deterministic gzip
framing. A repeated build from the same source revision, platform, and bytes
produces the same archive. The manifest records the host platform because
Tools resolves providers by platform.

The bundle kind is `resize-hfs.native-provider-recipe-bundle.v1`. It contains
no Apple firmware or SSH private key. This topic leaves the provider index
unpublished.

## Private inputs

The recipe pins seven local inputs by byte count and SHA-256:

| Role | Local content |
| --- | --- |
| `ios_kloader` | iOS kloader executable |
| `ibss_raw` | raw patched iBSS |
| `ibec_raw` | raw patched iBEC |
| `base_ramdisk` | qualified IMG3/HFS+ recovery image |
| `devicetree_img3` | decrypted DeviceTree IMG3 |
| `kernelcache_img3` | patched kernelcache IMG3 |
| `recovery_marker` | qualified recovery marker window |

Tools places these files in its transaction-private local cache with mode
`0600`. It rejects a changed source before invoking the materializer.

## Transaction keys

Tools creates a client keypair and a native-host keypair for every run. It
passes the client public-key path and native-host private-key path to the
materializer. The client private key remains in retained Tools state.

The first six lowercase hexadecimal characters from the canonical run UUID
form both comment suffixes:

```text
orchard-p105-host-012abc
orchard-p105-client-012abc
```

The native-host private key is an unencrypted 419-byte OpenSSH Ed25519 key at
mode `0600`. Its public line is 106 bytes including LF. The client public line
is 108 bytes including LF. Both decoded SSH public blobs are 51 bytes.

## Materialization request

Tools writes compact JSON at `native/materialize-request.json` with mode
`0600`, then runs:

```sh
bin/materialize-native \
  --recipe /absolute/provider/recipe/p105-13G36.json \
  --request /absolute/run/native/materialize-request.json \
  --output /absolute/run/native/materialized
```

The request kind is `resize-hfs.native-materialize-request.v1`. It binds the
provider receipts, P105 target, seven source paths, full public-key line hashes,
and decoded public-blob hashes. Source and key paths must be absolute. The
output path must be absent.

The materializer derives the native-host public key through its own OpenSSH
parser and `/usr/bin/ssh-keygen -y`. It checks that result against the request.
It also authenticates every local source before creating output.

## Transaction-private output

The materializer builds a mode-`0700` sibling staging directory, fsyncs its
contents, and atomically renames it to the requested output. A successful run
exits with status zero and writes nothing to stdout.

The private output contains `MANIFEST.json` at mode `0600` plus these eight
listed files:

| Path | Mode |
| --- | ---: |
| `etc/ssh/ssh_host_ed25519_key.pub` | `0644` |
| `inputs/kloader` | `0755` |
| `inputs/iBSS.raw` | `0644` |
| `inputs/iBEC.raw` | `0644` |
| `inputs/ramdisk.dmg` | `0600` |
| `inputs/devicetree.img3` | `0644` |
| `inputs/kernelcache.img3` | `0644` |
| `inputs/recovery-marker` | `0644` |

The output manifest kind is `resize-hfs.native-materialization.v1`. It records
public key identities, source receipts, member receipts, four RAM-disk ranges,
and the canonical `boot_payload_sha256`. The native-host private key has no
separate output member. Its digest is absent from the request and manifest.

The qualified RAM disk is a 33,554,524-byte container. Its 33,554,432-byte HFS+
volume starts at offset 64 and leaves a 28-byte trailer. Materialization changes
only these fixed windows:

| Role | Container offset | Bytes | HFS path |
| --- | ---: | ---: | --- |
| `native_host_private_key` | 12,116,032 | 419 | `/private/etc/ssh/ssh_host_ed25519_key` |
| `native_host_public_key` | 12,120,128 | 106 | `/private/etc/ssh/ssh_host_ed25519_key.pub` |
| `client_authorized_key` | 12,124,224 | 108 | `/private/var/root/.ssh/authorized_keys` |
| `recovery_marker` | 24,379,456 | 2,472 | `/private/etc/p105-recovery-build.json` |

The recovery marker changes only `host_key_public_sha256`. Its output member is
the exact updated HFS window. The private-key range omits `after_sha256`; Tools
compares those bytes with retained transaction state. The other ranges carry
their public post-change digest.

Tools independently checks the output inventory, file modes, member bytes,
HFS+ catalog entries, marker JSON, key agreement, and boot-payload digest. The
public launcher only describes the handoff. Orchard Tools owns device dispatch.

## Host tests

Run the synthetic suite with the system Python 3.9 interpreter:

```sh
PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -B \
  -m unittest native_provider.test_provider -v
```

The opt-in test reads the qualified local inputs without changing them. Supply
a JSON object whose keys match the seven recipe roles and whose values are
absolute local paths:

```sh
P105_NATIVE_PROVIDER_QUALIFIED_INPUTS=/private/path/p105-inputs.json \
PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -B \
  -m unittest native_provider.test_provider.QualifiedInputTests -v
```

Both suites are host-only. They make no device call.

## Open provenance work

The recipe pins the qualified kloader binary and records its upstream source
revision. A clean source rebuild has yet to reproduce that binary byte for
byte.

Apple 13G36 artifacts remain private local inputs. The public provenance file
records their identities and producer evidence. Rebuilding every derived
artifact from a locally supplied IPSW remains a separate recipe task.

Physical acceptance of a freshly materialized key set belongs to the P105
qualification run in Orchard Tools.
