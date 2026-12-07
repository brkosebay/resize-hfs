#!/usr/bin/env python3
"""Host-only tests for the public recipe and private P105 materializer."""

from __future__ import annotations

import base64
import gzip
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import uuid

from native_provider import package


HERE = Path(__file__).resolve().parent
MATERIALIZER = HERE / "bin/materialize-native"
LAUNCHER = HERE / "bin/launch-native"
PACKAGER = HERE / "package.py"
RECIPE = HERE / "recipe/p105-13G36.json"
RUN_ID = "12345678-1234-5678-9234-567812345678"
HOST_COMMENT = "orchard-p105-host-123456"
CLIENT_COMMENT = "orchard-p105-client-123456"


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def compact(value: object) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()


def canonical(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def deterministic(label: str, size: int) -> bytes:
    result = bytearray()
    counter = 0
    while len(result) < size:
        result.extend(hashlib.sha256(f"{label}:{counter}".encode()).digest())
        counter += 1
    return bytes(result[:size])


def write(path: Path, raw: bytes, mode: int) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(raw)
    path.chmod(mode)


def command(arguments, expected: int = 0) -> subprocess.CompletedProcess:
    completed = subprocess.run(
        [str(value) for value in arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
        check=False,
    )
    if completed.returncode != expected:
        raise AssertionError(
            f"expected {expected}, got {completed.returncode}: "
            + completed.stderr.decode(errors="replace")
        )
    return completed


def generate_key(path: Path, comment: str) -> None:
    command(
        [
            "/usr/bin/ssh-keygen",
            "-q",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            comment,
            "-f",
            path,
        ]
    )


def public_blob(line: bytes) -> bytes:
    return base64.b64decode(line.split(b" ")[1], validate=True)


def load_materializer():
    name = "native_materializer_" + uuid.uuid4().hex
    loader = importlib.machinery.SourceFileLoader(name, str(MATERIALIZER))
    specification = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(specification)
    loader.exec_module(module)
    return module


def inventory(root: Path):
    result = []
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        raw = path.read_bytes()
        result.append(
            (
                str(path.relative_to(root)),
                stat.S_IMODE(path.stat().st_mode),
                len(raw),
                sha256(raw),
            )
        )
    return result


def committed_provider_source(root: Path) -> tuple[Path, str]:
    repository = root / "repository"
    source = repository / "native_provider"
    for relative, mode in package.FILES:
        write(source / relative, (HERE / relative).read_bytes(), mode)
    command(["/usr/bin/git", "init", "-q", repository])
    command(
        [
            "/usr/bin/git",
            "-C",
            repository,
            "remote",
            "add",
            "origin",
            "https://github.com/shaynelegault/resize-hfs.git",
        ]
    )
    command(["/usr/bin/git", "-C", repository, "add", "native_provider"])
    command(
        [
            "/usr/bin/git",
            "-C",
            repository,
            "-c",
            "user.name=Native Provider Test",
            "-c",
            "user.email=native-provider@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "test source",
        ]
    )
    revision = command(
        ["/usr/bin/git", "-C", repository, "rev-parse", "HEAD"]
    ).stdout.decode("ascii").strip()
    return source, revision


def recipe_document(pins: dict) -> dict:
    return {
        "kind": "resize-hfs.native-recipe.v1",
        "schema": 1,
        "target": {
            "board": "p105",
            "hardware_model": "p105ap",
            "product": "iPad2,5",
            "ios_build": "13G36",
            "capacity_bytes": 64000000000,
        },
        "sources": {
            role: {
                "bytes": size,
                "sha256": digest,
                "provenance_receipt_sha256": sha256(role.encode()),
                "cache": "private-content-addressed",
            }
            for role, (size, digest) in sorted(pins.items())
        },
        "keys": {
            "client_public": {
                "algorithm": "ssh-ed25519",
                "bytes": 108,
                "comment_prefix": "orchard-p105-client-",
                "comment_hex_digits": 6,
            },
            "native_host": {
                "algorithm": "ssh-ed25519",
                "private_format": "openssh",
                "private_bytes": 419,
                "public_bytes": 106,
                "comment_prefix": "orchard-p105-host-",
                "comment_hex_digits": 6,
            },
        },
        "materialization": {
            "request_kind": "resize-hfs.native-materialize-request.v1",
            "output_kind": "resize-hfs.native-materialization.v1",
            "client_public_path_field": "client_public_key_path",
            "native_host_private_path_field": "native_host_private_key_path",
            "network": "forbidden",
        },
        "output": {
            "root_mode": "0700",
            "manifest_mode": "0600",
            "ramdisk_mode": "0600",
            "hfs_base_offset": 64,
        },
        "support_files": [],
    }


def request_document(recipe_raw: bytes, paths: dict, client: Path, host: Path) -> dict:
    client_line = client.read_bytes()
    host_line = host.with_suffix(".pub").read_bytes()
    return {
        "kind": "resize-hfs.native-materialize-request.v1",
        "schema": 1,
        "run_id": RUN_ID,
        "provider": {
            "repository": "example/resize-hfs",
            "revision": "1" * 40,
            "index_sha256": "2" * 64,
            "archive_sha256": "3" * 64,
            "manifest_sha256": "4" * 64,
            "launch_contract_sha256": sha256(canonical(package.LAUNCH_DESCRIPTION)),
            "recipe_sha256": sha256(recipe_raw),
        },
        "client_public_key_path": str(client),
        "native_host_private_key_path": str(host),
        "target": {
            "board": "p105",
            "hardware_model": "p105ap",
            "product": "iPad2,5",
            "ios_build": "13G36",
            "capacity_bytes": 64000000000,
            "ecid": 2155605687720,
        },
        "sources": {
            role: {
                "path": str(paths[role]),
                "bytes": paths[role].stat().st_size,
                "sha256": sha256(paths[role].read_bytes()),
            }
            for role in sorted(paths)
        },
        "keys": {
            "client_public": {
                "sha256": sha256(client_line),
                "blob_sha256": sha256(public_blob(client_line)),
                "comment": CLIENT_COMMENT,
                "bytes": 108,
            },
            "native_host_private": {
                "public_sha256": sha256(host_line),
                "public_blob_sha256": sha256(public_blob(host_line)),
                "public_comment": HOST_COMMENT,
                "private_bytes": 419,
                "public_bytes": 106,
            },
        },
    }


class SyntheticFixture:
    def __init__(self, root: Path):
        self.root = root
        self.module = load_materializer()
        self.host = root / "host"
        self.client_private = root / "client"
        generate_key(self.host, HOST_COMMENT)
        generate_key(self.client_private, CLIENT_COMMENT)
        self.client = self.client_private.with_suffix(".pub")
        old = {
            "native_host_private_key": deterministic("old-host-private", 419),
            "native_host_public_key": deterministic("old-host-public", 106),
            "client_authorized_key": deterministic("old-client", 108),
        }
        old_host_sha = sha256(old["native_host_public_key"])
        marker_value = {
            "schema": 1,
            "model": "iPad2,5",
            "build": "13G36",
            "root_device_expected": "/dev/md0",
            "internal_volumes_expected_unmounted": True,
            "ramdisk_bytes": 33554432,
            "host_key_public_sha256": old_host_sha,
            "usb_serial": "9aeaad99a945c43e3cf99559e862b83ddf2e452d",
        }
        marker = (json.dumps(marker_value, indent=2, sort_keys=True) + "\n").encode()
        marker += b" " * (2472 - len(marker))
        old["recovery_marker"] = marker
        base = bytearray(33554524)
        base[:4] = b"3gmI"
        header = bytearray(512)
        header[:4] = b"H+\x00\x04"
        struct.pack_into(">I", header, 40, 4096)
        struct.pack_into(">I", header, 44, 8192)
        base[64 + 1024 : 64 + 1536] = header
        alternate = 64 + 33554432 - 1024
        base[alternate : alternate + 512] = header
        updated_patches = {}
        for role, values in self.module.PATCHES.items():
            path, offset, size, _digest, mode = values
            raw = old[role]
            base[offset : offset + size] = raw
            updated_patches[role] = (path, offset, size, sha256(raw), mode)
        self.module.PATCHES = updated_patches
        self.module.BASE_HOST_PUBLIC_SHA256 = old_host_sha
        self.module.RAMDISK_RAW_SHA256 = sha256(bytes(base[64 : 64 + 33554432]))
        source = {
            "ios_kloader": deterministic("kloader", 31),
            "ibss_raw": deterministic("ibss", 37),
            "ibec_raw": deterministic("ibec", 41),
            "base_ramdisk": bytes(base),
            "devicetree_img3": deterministic("devicetree", 43),
            "kernelcache_img3": deterministic("kernelcache", 47),
            "recovery_marker": marker,
        }
        self.paths = {}
        for role, raw in source.items():
            path = root / "sources" / role
            write(path, raw, 0o600)
            self.paths[role] = path
        self.module.SOURCE_PINS = {
            role: (len(raw), sha256(raw)) for role, raw in source.items()
        }
        recipe = recipe_document(self.module.SOURCE_PINS)
        self.recipe = root / "recipe.json"
        write(self.recipe, json.dumps(recipe, indent=2, sort_keys=True).encode() + b"\n", 0o644)
        request = request_document(
            self.recipe.read_bytes(), self.paths, self.client, self.host
        )
        self.request = root / "request.json"
        write(self.request, compact(request), 0o600)


class MaterializerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.fixture = SyntheticFixture(self.root)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_materialization_is_deterministic_private_and_tools_shaped(self) -> None:
        first = self.root / "first"
        second = self.root / "second"
        self.fixture.module.materialize(self.fixture.recipe, self.fixture.request, first)
        self.fixture.module.materialize(self.fixture.recipe, self.fixture.request, second)
        self.assertEqual(inventory(first), inventory(second))
        self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o700)
        self.assertEqual(len(inventory(first)), 9)
        manifest_raw = (first / "MANIFEST.json").read_bytes()
        manifest = json.loads(manifest_raw)
        self.assertEqual(canonical(manifest), manifest_raw)
        self.assertEqual(manifest["kind"], "resize-hfs.native-materialization.v1")
        self.assertEqual(
            manifest["provider"]["launch_contract_sha256"],
            json.loads(self.fixture.request.read_bytes())["provider"][
                "launch_contract_sha256"
            ],
        )
        self.assertEqual(len(manifest["files"]), 8)
        ranges = {item["role"]: item for item in manifest["ramdisk"]["changed_ranges"]}
        self.assertEqual(set(ranges), set(self.fixture.module.PATCHES))
        self.assertNotIn("after_sha256", ranges["native_host_private_key"])
        self.assertIn("after_sha256", ranges["recovery_marker"])
        host_private = self.fixture.host.read_bytes()
        self.assertNotIn(host_private, manifest_raw)
        self.assertNotIn(sha256(host_private).encode(), manifest_raw)
        self.assertFalse(any(path.name == self.fixture.client_private.name for path in first.rglob("*")))
        marker = (first / "inputs/recovery-marker").read_bytes()
        host_line = self.fixture.host.with_suffix(".pub").read_bytes()
        self.assertEqual(json.loads(marker)["host_key_public_sha256"], sha256(host_line))
        ramdisk = (first / "inputs/ramdisk.dmg").read_bytes()
        marker_patch = self.fixture.module.PATCHES["recovery_marker"]
        self.assertEqual(ramdisk[marker_patch[1] : marker_patch[1] + marker_patch[2]], marker)
        self.assertEqual(stat.S_IMODE((first / "inputs/ramdisk.dmg").stat().st_mode), 0o600)

    def test_rejects_changed_source_and_link(self) -> None:
        request = json.loads(self.fixture.request.read_bytes())
        changed = self.root / "changed-ibec"
        raw = bytearray(self.fixture.paths["ibec_raw"].read_bytes())
        raw[0] ^= 1
        write(changed, bytes(raw), 0o600)
        request["sources"]["ibec_raw"]["path"] = str(changed)
        changed_request = self.root / "changed-request.json"
        write(changed_request, compact(request), 0o600)
        with self.assertRaisesRegex(ValueError, "qualified source digest differs"):
            self.fixture.module.materialize(
                self.fixture.recipe, changed_request, self.root / "changed-output"
            )
        linked = self.root / "linked-kloader"
        linked.symlink_to(self.fixture.paths["ios_kloader"])
        request = json.loads(self.fixture.request.read_bytes())
        request["sources"]["ios_kloader"]["path"] = str(linked)
        linked_request = self.root / "linked-request.json"
        write(linked_request, compact(request), 0o600)
        with self.assertRaisesRegex(ValueError, "unsafe input file"):
            self.fixture.module.materialize(
                self.fixture.recipe, linked_request, self.root / "linked-output"
            )

    def test_launch_contract_digest_is_bound_into_the_boot_payload(self) -> None:
        original_output = self.root / "original-launch"
        self.fixture.module.materialize(
            self.fixture.recipe, self.fixture.request, original_output
        )
        request = json.loads(self.fixture.request.read_bytes())
        request["provider"]["launch_contract_sha256"] = "5" * 64
        changed_request = self.root / "changed-launch-request.json"
        write(changed_request, compact(request), 0o600)
        changed_output = self.root / "changed-launch"
        self.fixture.module.materialize(
            self.fixture.recipe, changed_request, changed_output
        )
        original = json.loads((original_output / "MANIFEST.json").read_bytes())
        changed = json.loads((changed_output / "MANIFEST.json").read_bytes())
        self.assertNotEqual(
            original["boot_payload_sha256"], changed["boot_payload_sha256"]
        )
        self.assertEqual(
            changed["provider"]["launch_contract_sha256"], "5" * 64
        )

    def test_rejects_wrong_client_key_and_request_mode(self) -> None:
        bad_private = self.root / "bad-client"
        generate_key(bad_private, "orchard-p105-client-abcdef")
        request = json.loads(self.fixture.request.read_bytes())
        request["client_public_key_path"] = str(bad_private.with_suffix(".pub"))
        bad_request = self.root / "bad-request.json"
        write(bad_request, compact(request), 0o600)
        with self.assertRaisesRegex(ValueError, "public-key line fields differ"):
            self.fixture.module.materialize(
                self.fixture.recipe, bad_request, self.root / "bad-output"
            )
        bad_request.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "unsafe input file"):
            self.fixture.module.materialize(
                self.fixture.recipe, bad_request, self.root / "mode-output"
            )

    def test_cli_rejects_existing_output_and_describes_launcher(self) -> None:
        existing = self.root / "existing"
        existing.mkdir(mode=0o700)
        completed = command(
            [
                MATERIALIZER,
                "--recipe",
                self.fixture.recipe,
                "--request",
                self.fixture.request,
                "--output",
                existing,
            ],
            expected=2,
        )
        self.assertEqual(completed.stdout, b"")
        description = json.loads(command([LAUNCHER, "--describe"]).stdout)
        self.assertEqual(description, package.LAUNCH_DESCRIPTION)


class PublicBundleTests(unittest.TestCase):
    @staticmethod
    def tar_files(raw: bytes):
        result = []
        at = 0
        while at + 512 <= len(raw):
            header = raw[at : at + 512]
            if not any(header):
                break
            name = header[:100].split(b"\0", 1)[0].decode()
            size_text = header[124:136].split(b"\0", 1)[0].decode().strip()
            size = int(size_text or "0", 8)
            mode_text = header[100:108].split(b"\0", 1)[0].decode().strip()
            mode = int(mode_text or "0", 8)
            start = at + 512
            data = raw[start : start + size]
            result.append((name, mode, data, header))
            at = start + ((size + 511) // 512) * 512
        return result

    def test_public_bundle_matches_tools_tar_and_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source, revision = committed_provider_source(Path(temporary))
            first, receipt = package.archive(
                source,
                "shaynelegault/resize-hfs",
                revision,
                "darwin",
                "arm64",
            )
            second, second_receipt = package.archive(
                source,
                "shaynelegault/resize-hfs",
                revision,
                "darwin",
                "arm64",
            )
        self.assertEqual(first, second)
        self.assertEqual(receipt, second_receipt)
        self.assertEqual(first[:8], bytes.fromhex("1f8b080000000000"))
        tar = gzip.decompress(first)
        files = self.tar_files(tar)
        self.assertEqual(
            [name for name, _, _, _ in files],
            [
                "resize-hfs-native-provider/MANIFEST.json",
                "resize-hfs-native-provider/bin/launch-native",
                "resize-hfs-native-provider/bin/materialize-native",
                "resize-hfs-native-provider/recipe/p105-13G36.json",
                "resize-hfs-native-provider/recipe/p105-13G36.provenance.json",
            ],
        )
        entries = [(name, mode, data) for name, mode, data, _ in files]
        self.assertEqual(package.tar_write(entries), tar)
        for _name, _mode, data, header in files:
            self.assertEqual(header[108:123], b"0000000\x000000000")
            self.assertEqual(header[136:147], b"00000000000")
            self.assertEqual(header[265:269], b"root")
            self.assertEqual(header[297:301], b"root")
            data.decode("utf-8")
            self.assertNotIn(b"-----BEGIN " + b"OPENSSH PRIVATE KEY-----", data)
            self.assertNotIn(b"openssh-key-" + b"v1" + bytes([0]), data)
        manifest = json.loads(files[0][2])
        self.assertEqual(
            manifest["kind"], "resize-hfs.native-provider-recipe-bundle.v1"
        )
        self.assertEqual(manifest["host"]["platform"], "darwin-arm64")
        self.assertEqual(manifest["recipe"]["path"], "recipe/p105-13G36.json")
        self.assertEqual(
            manifest["launcher"],
            {
                "path": "bin/launch-native",
                "protocol": 2,
                "description": package.LAUNCH_DESCRIPTION,
            },
        )
        self.assertEqual(manifest["security"]["distribution"], "recipe-only")

    def test_packaging_rejects_nonexistent_revision_and_changed_source(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source, revision = committed_provider_source(Path(temporary))
            with self.assertRaisesRegex(
                ValueError, "source revision cannot be verified"
            ):
                package.archive(
                    source,
                    "shaynelegault/resize-hfs",
                    "0" * 40,
                    "darwin",
                    "arm64",
                )
            with self.assertRaisesRegex(ValueError, "source repository differs"):
                package.archive(
                    source,
                    "example/resize-hfs",
                    revision,
                    "darwin",
                    "arm64",
                )
            launcher = source / "bin/launch-native"
            write(launcher, launcher.read_bytes() + b"\n", 0o755)
            with self.assertRaisesRegex(
                ValueError, "public recipe source differs from revision"
            ):
                package.archive(
                    source,
                    "shaynelegault/resize-hfs",
                    revision,
                    "darwin",
                    "arm64",
                )

    def test_native_identity_window_matches_qualified_receipt(self) -> None:
        endpoint = package.LAUNCH_DESCRIPTION["native_endpoint"]
        self.assertEqual(endpoint["proof_clock"], "host-unix-seconds")
        self.assertNotIn("boottime_command", endpoint)
        # orchard-hfs-install-v1/events/037-native-recovery-verified.json
        bootx_at = 1_796_310_184
        keyed_endpoint_at = 1_796_310_480
        self.assertEqual(keyed_endpoint_at - bootx_at, 296)
        self.assertLessEqual(
            keyed_endpoint_at - bootx_at,
            endpoint["bootx_to_keyed_endpoint_seconds_maximum"],
        )

    def test_native_entry_matches_direct_ibec_receipt(self) -> None:
        entry = package.LAUNCH_DESCRIPTION["entry"]
        self.assertEqual(
            entry["kloader"],
            {
                "member": "inputs/kloader",
                "bytes": 52_064,
                "sha256": "bec212b4d99a1e3b9fa4add663fa884a2435045d1e47051415f4e26e197f8132",
            },
        )
        self.assertEqual(entry["payload"]["role"], "native-recovery-ibec")
        self.assertEqual(entry["payload"]["member"], "inputs/iBEC.raw")
        self.assertEqual(entry["payload"]["bytes"], 282_624)
        self.assertEqual(
            entry["payload"]["sha256"],
            "9f55da1ab7203fe1199593465a5795b5f7a8cdf7d197117b5009239a489fc8a9",
        )
        self.assertEqual(entry["manual_cable_reconnects"], 1)
        self.assertEqual(entry["identity"]["mode"], "recovery")
        self.assertNotIn("enter-kdfu", package.LAUNCH_DESCRIPTION["operations"])
        self.assertNotIn("send-ibec", package.LAUNCH_DESCRIPTION["operations"])


class QualifiedInputTests(unittest.TestCase):
    def test_opt_in_local_qualified_materialization(self) -> None:
        mapping_path = os.environ.get("P105_NATIVE_PROVIDER_QUALIFIED_INPUTS")
        if not mapping_path:
            self.skipTest("set P105_NATIVE_PROVIDER_QUALIFIED_INPUTS to a local path map")
        mapping = json.loads(Path(mapping_path).read_bytes())
        module = load_materializer()
        self.assertEqual(set(mapping), set(module.SOURCE_PINS))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = {}
            for role, (size, digest) in module.SOURCE_PINS.items():
                raw = Path(mapping[role]).read_bytes()
                self.assertEqual((len(raw), sha256(raw)), (size, digest))
                path = root / "sources" / role
                write(path, raw, 0o600)
                paths[role] = path
            host = root / "host"
            client_private = root / "client"
            generate_key(host, HOST_COMMENT)
            generate_key(client_private, CLIENT_COMMENT)
            recipe_raw = RECIPE.read_bytes()
            request = request_document(
                recipe_raw, paths, client_private.with_suffix(".pub"), host
            )
            request_path = root / "request.json"
            write(request_path, compact(request), 0o600)
            first = root / "first"
            second = root / "second"
            for output in (first, second):
                completed = command(
                    [
                        MATERIALIZER,
                        "--recipe",
                        RECIPE,
                        "--request",
                        request_path,
                        "--output",
                        output,
                    ]
                )
                self.assertEqual(completed.stdout, b"")
            self.assertEqual(inventory(first), inventory(second))
            manifest = json.loads((first / "MANIFEST.json").read_bytes())
            self.assertEqual(manifest["target"]["ecid"], 2155605687720)
            self.assertEqual(len(manifest["ramdisk"]["changed_ranges"]), 4)


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    unittest.main(verbosity=2)
