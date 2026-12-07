#!/usr/bin/env python3
"""Create a Tools-compatible public P105 native-provider recipe bundle."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
from typing import Optional


ROOT = "resize-hfs-native-provider"
BUNDLE_KIND = "resize-hfs.native-provider-recipe-bundle.v1"
RECIPE_KIND = "resize-hfs.native-recipe.v1"
RECIPE_PATH = "recipe/p105-13G36.json"
PROVENANCE_PATH = "recipe/p105-13G36.provenance.json"
FILES = (
    ("bin/launch-native", 0o755),
    ("bin/materialize-native", 0o755),
    (RECIPE_PATH, 0o644),
    (PROVENANCE_PATH, 0o644),
)
SOURCE_PINS = {
    "ios_kloader": (
        52064,
        "bec212b4d99a1e3b9fa4add663fa884a2435045d1e47051415f4e26e197f8132",
    ),
    "ibss_raw": (
        77824,
        "e3003f7a7f42443e65aba517518941a13b0bf1a6a9f8a1af3a7570e1d4d03d21",
    ),
    "ibec_raw": (
        282624,
        "9f55da1ab7203fe1199593465a5795b5f7a8cdf7d197117b5009239a489fc8a9",
    ),
    "base_ramdisk": (
        33554524,
        "2d9be7ee2010ccb517e9fa1b71060091d7cb7ebfae3ec69b4f2d28bab77f44e9",
    ),
    "devicetree_img3": (
        79984,
        "28a95dec44e4307399b8dcd0064b154ed2a4adc89cea4d4034d830dcb99215f4",
    ),
    "kernelcache_img3": (
        10730204,
        "e9dd002ab8b74c97af619e6ceee608649823d9a62579a2ce4b4031abf2d8d6d2",
    ),
    "recovery_marker": (
        2472,
        "19c49e2f6ad6d6adac31bfddc360a52522c87db686c1acb97959c706969e26c3",
    ),
}
TARGET = {
    "board": "p105",
    "hardware_model": "p105ap",
    "product": "iPad2,5",
    "ios_build": "13G36",
    "capacity_bytes": 64000000000,
}
KEYS = {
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
}
MATERIALIZATION = {
    "request_kind": "resize-hfs.native-materialize-request.v1",
    "output_kind": "resize-hfs.native-materialization.v1",
    "client_public_path_field": "client_public_key_path",
    "native_host_private_path_field": "native_host_private_key_path",
    "network": "forbidden",
}
OUTPUT = {
    "root_mode": "0700",
    "manifest_mode": "0600",
    "ramdisk_mode": "0600",
    "hfs_base_offset": 64,
}
LAUNCH_DESCRIPTION = {
    "kind": "resize-hfs.native-launcher-description.v2",
    "schema": 2,
    "route": {"name": "p105-resize-native", "protocol": 1},
    "automatic_retry": False,
    "device_dispatcher": "Orchard Tools coordinator",
    "materialization_kind": "resize-hfs.native-materialization.v1",
    "target": {
        "board": "p105",
        "hardware_model": "p105ap",
        "product": "iPad2,5",
        "ios_build": "13G36",
        "capacity_bytes": 64000000000,
        "ecid_policy": "run-target",
        "location_policy": "run-target",
        "chip_id": "8942",
        "board_id": "0a",
    },
    "input_members": {
        "ios_kloader": "inputs/kloader",
        "ibss_raw": "inputs/iBSS.raw",
        "ibec_raw": "inputs/iBEC.raw",
        "ramdisk": "inputs/ramdisk.dmg",
        "devicetree_img3": "inputs/devicetree.img3",
        "kernelcache_img3": "inputs/kernelcache.img3",
        "recovery_marker": "inputs/recovery-marker",
    },
    "entry": {
        "kloader": {
            "member": "inputs/kloader",
            "bytes": 52064,
            "sha256": "bec212b4d99a1e3b9fa4add663fa884a2435045d1e47051415f4e26e197f8132",
        },
        "payload": {
            "role": "native-recovery-ibec",
            "member": "inputs/iBEC.raw",
            "bytes": 282624,
            "sha256": "9f55da1ab7203fe1199593465a5795b5f7a8cdf7d197117b5009239a489fc8a9",
        },
        "transition_call_budget": 1,
        "manual_cable_reconnects": 1,
        "observation_timeout_seconds": 30,
        "disconnect_outcome": "submission-unknown-reconnect-then-observe-exact-recovery",
        "identity": {
            "mode": "recovery",
            "product": "Apple Mobile Device (Recovery Mode)",
            "ecid_policy": "run-target",
            "location_policy": "run-target",
            "chip_id": "8942",
            "board_id": "0a",
            "serial_number_policy": "run-target",
        },
    },
    "recovery": {
        "getenv_timeout_seconds": 30,
        "command_timeout_seconds": 30,
        "preflight": {
            "loadaddr": "0x80000000",
            "ramdisk_size": "0x4000000",
            "color_command": "bgcolor 0 0 255",
            "color_reply": "acknowledged",
            "owner_confirmation": "blue-screen-visible",
        },
        "loads": [
            {
                "role": "ramdisk",
                "member": "inputs/ramdisk.dmg",
                "send_timeout_seconds": 180,
                "filesize": "0x200005c",
                "command": "ramdisk",
                "command_reply": "acknowledged",
            },
            {
                "role": "devicetree",
                "member": "inputs/devicetree.img3",
                "send_timeout_seconds": 180,
                "filesize": "0x13870",
                "command": "devicetree",
                "command_reply": "acknowledged",
            },
            {
                "role": "kernelcache",
                "member": "inputs/kernelcache.img3",
                "send_timeout_seconds": 180,
                "filesize": "0xa3badc",
                "command": None,
                "command_reply": None,
            },
        ],
        "console_drain": {
            "interface": 1,
            "input_alt": 1,
            "output_alt": 0,
            "bulk_in_endpoint": 129,
            "bytes_maximum": 4096,
            "timeout_milliseconds": 250,
            "required_bytes": 0,
        },
        "final_loadaddr": "0x80000000",
        "bootx": {
            "command": "bootx",
            "call_budget": 1,
            "outcome_rule": "disconnect-is-unknown-no-replay",
        },
    },
    "native_endpoint": {
        "transport": "usbmux",
        "udid": "9aeaad99a945c43e3cf99559e862b83ddf2e452d",
        "product": "iPad",
        "port": 22,
        "location_policy": "run-target",
        "observation_timeout_seconds": 30,
        "ssh_timeout_seconds": 30,
        "marker_member": "inputs/recovery-marker",
        "marker_path": "/private/etc/p105-recovery-build.json",
        "mounts_command": "/sbin/mount",
        "proof_clock": "host-unix-seconds",
        "bootx_to_keyed_endpoint_seconds_maximum": 300,
        "mounts": [["/dev/md0", "/", "hfs"], ["devfs", "/dev", "devfs"]],
    },
    "operations": [
        "stage-ios",
        "submit-native-recovery-ibec",
        "reconnect-cable",
        "observe-recovery",
        "set-blue",
        "confirm-blue-screen",
        "load-ramdisk",
        "load-devicetree",
        "load-kernelcache",
        "prepare-bootx",
        "bootx",
        "verify-native",
    ],
    "success_receipt": "resize-hfs.native-launch-terminal.v2",
}
PATCH_WINDOWS = (
    {
        "role": "native_host_private_key",
        "hfs_path": "/private/etc/ssh/ssh_host_ed25519_key",
        "offset": 12116032,
        "bytes": 419,
        "mode": "0600",
        "uid": 0,
        "gid": 0,
        "base_sha256": "f728426fa31f6a5c8eb4b1b847260806c74a9f2afe5d5f8e2abcbea74db30891",
    },
    {
        "role": "native_host_public_key",
        "hfs_path": "/private/etc/ssh/ssh_host_ed25519_key.pub",
        "offset": 12120128,
        "bytes": 106,
        "mode": "0644",
        "uid": 0,
        "gid": 0,
        "base_sha256": "9aeaad99a945c43e3cf99559e862b83ddf2e452d5d9b5a596aef95c36b5ddac8",
    },
    {
        "role": "client_authorized_key",
        "hfs_path": "/private/var/root/.ssh/authorized_keys",
        "offset": 12124224,
        "bytes": 108,
        "mode": "0600",
        "uid": 0,
        "gid": 0,
        "base_sha256": "32657197eac9267aff15cc8202aca17319730b08eda5297aaeb68bcdea1ac9a6",
    },
    {
        "role": "recovery_marker",
        "hfs_path": "/private/etc/p105-recovery-build.json",
        "offset": 24379456,
        "bytes": 2472,
        "mode": "0444",
        "uid": 0,
        "gid": 0,
        "base_sha256": "19c49e2f6ad6d6adac31bfddc360a52522c87db686c1acb97959c706969e26c3",
    },
)
SHA256 = re.compile(r"[0-9a-f]{64}")
REVISION = re.compile(r"[0-9a-f]{40}")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
FORBIDDEN_PRIVATE_MARKERS = (
    b"-----BEGIN " + b"OPENSSH PRIVATE KEY-----",
    b"-----BEGIN " + b"PRIVATE KEY-----",
    b"-----BEGIN " + b"RSA PRIVATE KEY-----",
    b"-----BEGIN " + b"EC PRIVATE KEY-----",
)
BLOCK = 512


def canonical(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def regular_bytes(path: Path, expected_mode: int, maximum: int = 2 << 20) -> bytes:
    before = path.lstat()
    require(
        stat.S_ISREG(before.st_mode)
        and before.st_nlink == 1
        and stat.S_IMODE(before.st_mode) == expected_mode,
        f"unsafe public recipe source: {path}",
    )
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
        require(
            stat.S_ISREG(info.st_mode)
            and (info.st_dev, info.st_ino) == (before.st_dev, before.st_ino)
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == expected_mode
            and 0 < info.st_size <= maximum,
            f"unsafe public recipe source: {path}",
        )
        chunks = []
        remaining = info.st_size
        while remaining:
            block = os.read(descriptor, min(remaining, 1 << 20))
            require(bool(block), f"truncated public recipe source: {path}")
            chunks.append(block)
            remaining -= len(block)
        require(not os.read(descriptor, 1), f"growing public recipe source: {path}")
        raw = b"".join(chunks)
    finally:
        os.close(descriptor)
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"public recipe source is not UTF-8 text: {path}") from error
    require(
        b"\0" not in raw and not any(marker in raw for marker in FORBIDDEN_PRIVATE_MARKERS),
        f"public recipe source contains forbidden binary or private data: {path}",
    )
    return raw


def load_object(raw: bytes, name: str) -> dict:
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{name} is not valid JSON") from error
    require(isinstance(value, dict), f"{name} is not a JSON object")
    return value


def validate_recipe(recipe: dict, provenance_raw: bytes) -> None:
    require(
        set(recipe)
        == {
            "kind",
            "schema",
            "target",
            "sources",
            "keys",
            "materialization",
            "output",
            "support_files",
        }
        and recipe.get("kind") == RECIPE_KIND
        and recipe.get("schema") == 1
        and recipe.get("target") == TARGET
        and recipe.get("keys") == KEYS
        and recipe.get("materialization") == MATERIALIZATION
        and recipe.get("output") == OUTPUT
        and recipe.get("support_files") == [PROVENANCE_PATH],
        "native-provider recipe contract differs",
    )
    sources = recipe.get("sources")
    require(isinstance(sources, dict) and set(sources) == set(SOURCE_PINS), "recipe source roles differ")
    provenance_sha256 = sha256(provenance_raw)
    for role, (size, digest) in SOURCE_PINS.items():
        require(
            sources.get(role)
            == {
                "bytes": size,
                "sha256": digest,
                "provenance_receipt_sha256": provenance_sha256,
                "cache": "private-content-addressed",
            },
            f"recipe source pin differs: {role}",
        )


def validate_provenance(provenance: dict) -> None:
    require(
        provenance.get("kind") == "resize-hfs.p105-native-qualified-provenance.v1"
        and provenance.get("schema") == 1
        and provenance.get("target") == TARGET
        and provenance.get("distribution")
        == {
            "contains_apple_derived_bytes": False,
            "contains_private_keys": False,
            "local_sources_required": True,
        },
        "qualified provenance identity differs",
    )
    sources = provenance.get("sources")
    require(isinstance(sources, dict) and set(sources) == set(SOURCE_PINS), "provenance source roles differ")
    for role, (size, digest) in SOURCE_PINS.items():
        source = sources.get(role)
        require(
            isinstance(source, dict)
            and source.get("bytes") == size
            and source.get("sha256") == digest,
            f"qualified provenance source differs: {role}",
        )
    require(
        provenance.get("ramdisk_patch_windows") == list(PATCH_WINDOWS),
        "qualified patch-window provenance differs",
    )


def source_files(source: Path) -> list[tuple[str, int, bytes]]:
    result = [
        (relative, mode, regular_bytes(source / relative, mode))
        for relative, mode in FILES
    ]
    qualified_source_digests = {digest for _, digest in SOURCE_PINS.values()}
    for relative, _, raw in result:
        require(
            sha256(raw) not in qualified_source_digests,
            f"public recipe source is a qualified private input: {relative}",
        )
        if relative.startswith("bin/"):
            require(
                raw.startswith(b"#!"),
                f"public recipe executable has no interpreter line: {relative}",
            )
    by_path = {path: raw for path, _, raw in result}
    provenance = load_object(by_path[PROVENANCE_PATH], "qualified provenance")
    recipe = load_object(by_path[RECIPE_PATH], "native-provider recipe")
    validate_provenance(provenance)
    validate_recipe(recipe, by_path[PROVENANCE_PATH])
    return result


def revision_source_files(
    source: Path, repository_name: str, revision: str
) -> list[tuple[str, int, bytes]]:
    files = source_files(source)
    try:
        source = source.resolve(strict=True)
    except OSError as error:
        raise ValueError("public native-provider source directory is unavailable") from error

    def git(arguments: list[str]) -> bytes:
        try:
            completed = subprocess.run(
                ["git", "-C", str(source), *arguments],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError(
                "public native-provider source revision cannot be verified"
            ) from error
        require(
            completed.returncode == 0,
            "public native-provider source revision cannot be verified",
        )
        return completed.stdout

    try:
        repository = Path(git(["rev-parse", "--show-toplevel"]).decode().strip()).resolve()
        relative_source = source.relative_to(repository)
    except (UnicodeDecodeError, ValueError) as error:
        raise ValueError(
            "public native-provider source is outside its repository"
        ) from error
    origin = git(["config", "--get", "remote.origin.url"]).decode("utf-8").strip()
    require(
        origin
        in {
            f"https://github.com/{repository_name}",
            f"https://github.com/{repository_name}.git",
            f"git@github.com:{repository_name}.git",
            f"ssh://git@github.com/{repository_name}.git",
        },
        "public native-provider source repository differs",
    )
    resolved = git(["rev-parse", "--verify", f"{revision}^{{commit}}"])
    require(
        resolved.decode("ascii").strip() == revision,
        "public native-provider source revision is not an exact commit",
    )
    for relative, _mode, raw in files:
        repository_path = (relative_source / relative).as_posix()
        committed = git(["cat-file", "blob", f"{revision}:{repository_path}"])
        require(
            committed == raw,
            f"public recipe source differs from revision: {relative}",
        )
    return files


def host_identity(
    system: Optional[str], machine: Optional[str]
) -> tuple[str, str, str]:
    raw_system = (system or platform.system()).lower()
    raw_machine = (machine or platform.machine()).lower()
    if raw_system in {"darwin", "macos"}:
        canonical_system = "darwin"
    elif raw_system == "linux":
        canonical_system = "linux"
    else:
        raise ValueError("unsupported native-provider host system")
    if raw_machine in {"arm64", "aarch64"}:
        canonical_machine = "arm64"
    elif raw_machine in {"x86_64", "amd64"}:
        canonical_machine = "x86_64"
    else:
        raise ValueError("unsupported native-provider host machine")
    return (
        f"{canonical_system}-{canonical_machine}",
        canonical_system,
        canonical_machine,
    )


def pax_record(key: str, value: str) -> bytes:
    body = f" {key}={value}\n".encode("utf-8")
    length = len(body) + 1
    while len(str(length)) + len(body) != length:
        length = len(str(length)) + len(body)
    return str(length).encode("ascii") + body


def tar_push(
    output: bytearray, name: str, mode: int, kind: int, raw: bytes
) -> None:
    encoded_name = name.encode()
    encoded_name = encoded_name[:100]
    size_field = f"{len(raw):011o}".encode()
    require(len(size_field) == 11, f"public archive member is too large: {name}")
    header = bytearray(BLOCK)
    header[: len(encoded_name)] = encoded_name
    header[100:107] = f"{mode & 0o7777:07o}".encode()
    header[108:115] = b"0000000"
    header[116:123] = b"0000000"
    header[124:135] = size_field
    header[136:147] = b"00000000000"
    header[156] = kind
    header[257:263] = b"ustar\0"
    header[263:265] = b"00"
    header[265:269] = b"root"
    header[297:301] = b"root"
    header[148:156] = b" " * 8
    checksum = sum(header)
    header[148:155] = f"{checksum:06o}\0".encode()
    output.extend(header)
    output.extend(raw)
    output.extend(b"\0" * ((-len(output)) % BLOCK))


def tar_write(entries: list[tuple[str, int, bytes]]) -> bytes:
    output = bytearray()
    for name, mode, raw in entries:
        require(name and "\0" not in name, "public archive path is invalid")
        if len(name.encode("utf-8")) > 100:
            tar_push(output, "././@PaxHeader", 0o644, ord("x"), pax_record("path", name))
        short_name = name[:100]
        tar_push(output, short_name, mode, ord("0"), raw)
    output.extend(b"\0" * (2 * BLOCK))
    return bytes(output)


def archive(
    source: Path,
    repository: str,
    revision: str,
    host_system: Optional[str] = None,
    host_machine: Optional[str] = None,
) -> tuple[bytes, dict]:
    require(
        REPOSITORY.fullmatch(repository) is not None
        and REVISION.fullmatch(revision) is not None,
        "public native-provider source identity is invalid",
    )
    files = revision_source_files(source, repository, revision)
    host_platform, system, machine = host_identity(host_system, host_machine)
    by_path = {path: raw for path, _, raw in files}
    manifest = {
        "kind": BUNDLE_KIND,
        "schema": 1,
        "route": {"name": "p105-resize-native", "protocol": 1},
        "host": {
            "platform": host_platform,
            "system": system,
            "machine": machine,
        },
        "source": {"repository": repository, "revision": revision},
        "target": TARGET,
        "materializer": {
            "path": "bin/materialize-native",
            "protocol": 1,
            "request_kind": "resize-hfs.native-materialize-request.v1",
            "output_kind": "resize-hfs.native-materialization.v1",
            "network": "forbidden",
            "source_policy": "local-cache-only",
        },
        "launcher": {
            "path": "bin/launch-native",
            "protocol": 2,
            "description": LAUNCH_DESCRIPTION,
        },
        "recipe": {"path": RECIPE_PATH, "sha256": sha256(by_path[RECIPE_PATH])},
        "security": {
            "distribution": "recipe-only",
            "client_private_key": "forbidden",
            "host_private_key": "local-material-only",
        },
        "files": [
            {
                "path": path,
                "bytes": len(raw),
                "mode": f"{mode:04o}",
                "sha256": sha256(raw),
            }
            for path, mode, raw in files
        ],
    }
    manifest_raw = canonical(manifest)
    members = [("MANIFEST.json", 0o644, manifest_raw), *files]
    entries = [
        (f"{ROOT}/{relative}", mode, raw)
        for relative, mode, raw in sorted(members)
    ]
    tar = tar_write(entries)
    packed = io.BytesIO()
    with gzip.GzipFile(
        filename="", mode="wb", fileobj=packed, mtime=0, compresslevel=9
    ) as output:
        output.write(tar)
    raw = packed.getvalue()
    receipt = {
        "kind": "resize-hfs.native-provider-public-archive.v1",
        "schema": 1,
        "bytes": len(raw),
        "sha256": sha256(raw),
        "manifest_sha256": sha256(manifest_raw),
        "platform": host_platform,
        "source": manifest["source"],
        "distribution": "recipe-only",
    }
    return raw, receipt


def exclusive(path: Path, raw: bytes, mode: int) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(
        path,
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0),
        mode,
    )
    try:
        os.fchmod(descriptor, mode)
        offset = 0
        while offset < len(raw):
            written = os.write(descriptor, raw[offset:])
            if written <= 0:
                raise OSError("public archive write made no progress")
            offset += written
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--source-repository", default="shaynelegault/resize-hfs")
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--host-system")
    parser.add_argument("--host-machine")
    parser.add_argument("--output", required=True, type=Path)
    arguments = parser.parse_args()
    raw, receipt = archive(
        arguments.source,
        arguments.source_repository,
        arguments.source_revision,
        arguments.host_system,
        arguments.host_machine,
    )
    exclusive(arguments.output, raw, 0o644)
    sys.stdout.buffer.write(canonical(receipt))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
