#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Build the reproducible, self-contained Orchard Resize HFS driver bundle."""
import argparse
from contextlib import contextmanager
import fcntl
import gzip
import hashlib
import ipaddress
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
PREFIX = "resize-hfs-driver"
IOS_PACKAGE = ROOT / ".build/ui/device/resize-hfs_0.1_iphoneos-arm.deb"
IOS_PACKAGE_MAX_BYTES = 32 << 20
IOS_TAR_MAX_BYTES = 64 << 20
QUALIFIED_IOS_PACKAGE_SHA256 = "a4150f49108785bea9e9badcf4c7adf9760b35b28e85335e97796464fe05d932"
QUALIFIED_IOS_WORKER_SHA256 = "6f02a1d25a7924746895af51382a663e8c9211cb2630829b676b7d4c67cecfca"
DRIVER_REVISION = "c8d06ba5cddc7142844f50b5e556264c3f90e56b"
DRIVER_TOPICS = {
    "R1.1": "c108c09b23263d1373bb2bd8b7299944db24f757",
    "R1.2": "bd54c568d979c082c2fe829cd7cf8515118fb901",
    "R1.3": "c11b0999b4cdcc367cd4db099d9d540514059a09",
    "R1.4": DRIVER_REVISION,
}
ORCHARD_RECOVERY_REVISION = "044a63c6caaa412f81be852394f746c73b0bfbec"
ORCHARD_STORAGE_FENCE_SHA256 = "8def6de97efdd687479b974ebe7998c6697a565d1de083cf21c3ae23a076f9a7"
ORCHARD_STORAGE_READY_SHA256 = "ed1a545bb85e55816bbf9566b028b2a0bc456b88f49f6f266c0401048824194b"
FORBIDDEN_PRIVATE_MARKERS = (
    b"-----BEGIN OPENSSH PRIVATE KEY-----",
    b"-----BEGIN PRIVATE KEY-----",
    b"-----BEGIN RSA PRIVATE KEY-----",
    b"-----BEGIN EC PRIVATE KEY-----",
    b"openssh-key-v1\0",
)
QUALIFIED = {
    "device/ios9/qualified/resize-hfs": "94c2dd8328049ad229154756e867cfb0548b6237025d8340a409656111b8468e",
    "device/ios9/qualified/resize-hfs-device": "f32d4d7f8bd998d88c38106c864976ac847d1437c2efd28af915a77e85bfee9a",
}
SOURCES = {
    "driver/resize-hfs": ("scripts/orchard-driver-entrypoint.sh", 0o755),
    "libexec/orchard-driver-launcher.py": ("scripts/orchard-driver-launcher.py", 0o644),
    "host/orchard_driver.py": ("host/orchard_driver.py", 0o644),
    "host/ipad.py": ("host/ipad.py", 0o644),
    "host/recovery.py": ("host/recovery.py", 0o644),
    "host/recovery_export.py": ("host/recovery_export.py", 0o644),
    "host/usbmux.py": ("host/usbmux.py", 0o644),
    "device/ios9/capture_headers.py": ("device/ios9/capture_headers.py", 0o644),
    "device/ios9/mounted_providers.py": ("device/ios9/mounted_providers.py", 0o644),
    "device/ios9/qualified/resize-hfs": ("device/ios9/qualified/resize-hfs", 0o755),
    "device/ios9/qualified/resize-hfs-device": ("device/ios9/qualified/resize-hfs-device", 0o755),
    "recovery/linux_media.py": ("recovery/linux_media.py", 0o644),
    "docs/orchard-driver.md": ("docs/orchard-driver.md", 0o644),
    "LICENSE": ("LICENSE", 0o644),
    "NOTICE": ("NOTICE", 0o644),
}
CHECKER_SOURCES = (
    "recovery/check_layout.c",
    "device/ios9/layout.c",
    "device/ios9/layout.h",
    "device/ios9/data_resize.h",
)
CONTROL_INVENTORY = {
    "control": ("file", 0o644, 1, 8192),
    "postinst": ("file", 0o755, 1, 65536),
    "prerm": ("file", 0o755, 1, 65536),
    "postrm": ("file", 0o755, 1, 65536),
}
DATA_DIRECTORIES = {
    "Applications", "Applications/ResizeHFS.app", "Applications/ResizeHFS.app/Fonts",
    "Applications/ResizeHFS.app/LaunchScreen.storyboardc",
    "Applications/ResizeHFS.app/_CodeSignature", "Library", "Library/LaunchDaemons",
    "usr", "usr/libexec", "usr/share", "usr/share/doc", "usr/share/doc/ca.resize-hfs.app",
}
DATA_FILES = {
    "Applications/ResizeHFS.app/Fonts/JetBrainsMono-Regular.ttf": 0o644,
    "Applications/ResizeHFS.app/Fonts/JetBrainsMono-SemiBold.ttf": 0o644,
    "Applications/ResizeHFS.app/Fonts/OFL.txt": 0o644,
    "Applications/ResizeHFS.app/Icon-60@2x.png": 0o644,
    "Applications/ResizeHFS.app/Icon-76.png": 0o644,
    "Applications/ResizeHFS.app/Icon-76@2x.png": 0o644,
    "Applications/ResizeHFS.app/Icon.png": 0o644,
    "Applications/ResizeHFS.app/Info.plist": 0o644,
    "Applications/ResizeHFS.app/LaunchScreen.storyboardc/01J-lp-oVM-view-Ze5-6b-2t3.nib": 0o644,
    "Applications/ResizeHFS.app/LaunchScreen.storyboardc/Info.plist": 0o644,
    "Applications/ResizeHFS.app/LaunchScreen.storyboardc/UIViewController-01J-lp-oVM.nib": 0o644,
    "Applications/ResizeHFS.app/ResizeHFS": 0o755,
    "Applications/ResizeHFS.app/_CodeSignature/CodeResources": 0o644,
    "usr/libexec/resize-hfs-bridge": 0o755,
    "usr/libexec/resize-hfs-cli": 0o700,
    "Library/LaunchDaemons/ca.resize-hfs.storage.plist": 0o644,
    "usr/share/doc/ca.resize-hfs.app/LICENSE": 0o644,
    "usr/share/doc/ca.resize-hfs.app/NOTICE": 0o644,
}
DATA_INVENTORY = {
    **{name: ("directory", 0o755, 0, 0) for name in DATA_DIRECTORIES},
    **{name: ("file", mode, 1, 16 << 20) for name, mode in DATA_FILES.items()},
}
DATA_INVENTORY["usr/libexec/resize-hfs-cli"] = ("file", 0o700, 1, 4 << 20)
DATA_INVENTORY["usr/libexec/resize-hfs-bridge"] = ("file", 0o755, 1, 4 << 20)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def git_directory():
    dot_git = ROOT / ".git"
    info = dot_git.lstat()
    if stat.S_ISDIR(info.st_mode):
        return dot_git.resolve()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("The release checkout has an unsafe .git entry.")
    raw = dot_git.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("The release worktree has invalid Git metadata.") from error
    match = re.fullmatch(r"gitdir: ([^\r\n]+)\n?", text)
    if match is None:
        raise ValueError("The release worktree has invalid Git metadata.")
    path = Path(match.group(1))
    if not path.is_absolute():
        path = dot_git.parent / path
    path = path.resolve()
    if not path.is_dir():
        raise ValueError("The release worktree Git directory is missing.")
    return path


def git_output(arguments, **options):
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    environment["GIT_NO_REPLACE_OBJECTS"] = "1"
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_GLOBAL"] = "/dev/null"
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    command = [
        "/usr/bin/git", "--git-dir", str(git_directory()), "--work-tree", str(ROOT),
        "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *arguments,
    ]
    return subprocess.check_output(command, env=environment, **options)


def source_revision():
    status = git_output(["status", "--porcelain=v1", "--untracked-files=all"])
    if status:
        raise ValueError("The release source tree has uncommitted files.")
    revision = git_output(["rev-parse", "--verify", "HEAD"], text=True).strip()
    if len(revision) != 40 or any(character not in "0123456789abcdef" for character in revision):
        raise ValueError("Git did not return a full source revision.")
    return revision


def confirm_source_revision(revision):
    if source_revision() != revision:
        raise ValueError("The release source revision changed during packaging.")


def committed_file(revision, path):
    if (not isinstance(path, str) or not path or path.startswith("/") or ".." in Path(path).parts or
            Path(path).as_posix() != path):
        raise ValueError(f"Invalid committed release path: {path}")
    try:
        return git_output(["show", f"{revision}:{path}"])
    except subprocess.CalledProcessError as error:
        raise ValueError(f"Release input is absent from the recorded commit: {path}") from error


def verify_executing_packager(revision):
    source = "scripts/package-orchard-driver.py"
    running = Path(__file__).resolve()
    if running != ROOT / source or regular_file(running, 4 << 20) != committed_file(revision, source):
        raise ValueError("The executing packager differs from the recorded commit.")


def host_metadata():
    system = platform.system().lower()
    machine = platform.machine().lower()
    machine = {"aarch64": "arm64", "amd64": "x86_64"}.get(machine, machine)
    return {"platform": f"{system}-{machine}", "system": system, "machine": machine}


def ar_members(data):
    if not data.startswith(b"!<arch>\n"):
        raise ValueError("The iOS package is not a Debian ar archive.")
    at = 8
    result = {}
    while at < len(data):
        if at + 60 > len(data):
            raise ValueError("The iOS package has a truncated ar header.")
        header = data[at:at + 60]
        if header[58:60] != b"`\n":
            raise ValueError("The iOS package has an invalid ar header.")
        try:
            name = header[:16].decode("ascii").strip().rstrip("/")
            modified = int(header[16:28].decode("ascii").strip())
            owner = int(header[28:34].decode("ascii").strip())
            group = int(header[34:40].decode("ascii").strip())
            mode = int(header[40:48].decode("ascii").strip(), 8)
            size = int(header[48:58].decode("ascii").strip())
        except (UnicodeDecodeError, ValueError) as error:
            raise ValueError("The iOS package has invalid ar metadata.") from error
        at += 60
        if (header[:16] != f"{name:<16}".encode("ascii") or
                name not in ("debian-binary", "control.tar.gz", "data.tar.gz") or name in result or
                modified or owner or group or mode != 0o100644 or size <= 0 or at + size > len(data)):
            raise ValueError("The iOS package has invalid ar members.")
        result[name] = data[at:at + size]
        at += size
        if size % 2:
            if data[at:at + 1] != b"\n":
                raise ValueError("The iOS package has invalid ar padding.")
            at += 1
    if at != len(data):
        raise ValueError("The iOS package has invalid ar padding.")
    return result


def tar_octal(field, label):
    value = field.rstrip(b"\0 ").lstrip(b" ")
    if not value or any(byte not in b"01234567" for byte in value):
        raise ValueError(f"The iOS package has invalid {label} tar metadata.")
    return int(value, 8)


def tar_text(field, label):
    end = field.find(b"\0")
    if end < 0:
        end = len(field)
    elif any(field[end:]):
        raise ValueError(f"The iOS package has noncanonical {label} tar metadata.")
    try:
        return field[:end].decode("ascii")
    except UnicodeDecodeError as error:
        raise ValueError(f"The iOS package has non-ASCII {label} tar metadata.") from error


def canonical_tar_path(raw, label, directory):
    if directory:
        if not raw.endswith("/") or raw.endswith("//"):
            raise ValueError(f"The iOS package has a noncanonical {label} tar directory.")
        raw = raw[:-1]
    elif raw.endswith("/"):
        raise ValueError(f"The iOS package has a noncanonical {label} tar file.")
    if not raw.startswith("./") or "\\" in raw:
        raise ValueError(f"The iOS package has a noncanonical {label} tar path.")
    path = raw[2:]
    parts = path.split("/")
    if not path or any(not part or part in (".", "..") for part in parts):
        raise ValueError(f"The iOS package has an unsafe {label} tar path.")
    return path


def gunzip_bounded(data, label):
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as compressed:
            raw = compressed.read(IOS_TAR_MAX_BYTES + 1)
    except (OSError, EOFError) as error:
        raise ValueError(f"The iOS package has an invalid {label} gzip stream.") from error
    if len(raw) > IOS_TAR_MAX_BYTES:
        raise ValueError(f"The iOS package {label} tar exceeds its size limit.")
    return raw


def inspect_tar(data, label, inventory):
    raw = gunzip_bounded(data, label)
    if not raw or len(raw) % 512:
        raise ValueError(f"The iOS package {label} tar has an invalid block length.")
    at = 0
    result = {}
    ended = False
    while at + 512 <= len(raw):
        header = raw[at:at + 512]
        if not any(header):
            if at + 1024 > len(raw) or any(raw[at + 512:at + 1024]) or any(raw[at + 1024:]):
                raise ValueError(f"The iOS package has invalid {label} tar termination.")
            ended = True
            break
        recorded_checksum = tar_octal(header[148:156], label)
        checked = header[:148] + b" " * 8 + header[156:]
        if sum(checked) != recorded_checksum:
            raise ValueError(f"The iOS package has an invalid {label} tar checksum.")
        if header[257:263] != b"ustar\0" or header[263:265] != b"00":
            raise ValueError(f"The iOS package {label} is not a canonical ustar archive.")
        if (tar_octal(header[108:116], label) != 0 or tar_octal(header[116:124], label) != 0 or
                tar_octal(header[136:148], label) != 0 or
                tar_text(header[265:297], label) != "root" or
                tar_text(header[297:329], label) != "wheel" or
                tar_text(header[157:257], label) or tar_text(header[345:500], label) or
                any(header[329:345]) or any(header[500:512])):
            raise ValueError(f"The iOS package has unexpected {label} tar metadata.")
        member_kind = "file" if header[156:157] == b"0" else "directory" if header[156:157] == b"5" else None
        if member_kind is None:
            raise ValueError(f"The iOS package has an unsafe {label} tar member type.")
        path = canonical_tar_path(
            tar_text(header[0:100], label), label, member_kind == "directory")
        if path in result:
            raise ValueError(f"The iOS package repeats {path} in {label}.")
        expected = inventory.get(path)
        if expected is None:
            raise ValueError(f"The iOS package has an unexpected {label} path: {path}.")
        kind, expected_mode, minimum, maximum = expected
        mode = tar_octal(header[100:108], label)
        size = tar_octal(header[124:136], label)
        if member_kind != kind or mode != expected_mode or not minimum <= size <= maximum:
            raise ValueError(f"The iOS package has invalid type, mode or size for {path}.")
        content_at = at + 512
        content_end = content_at + size
        padded_end = content_at + ((size + 511) // 512) * 512
        if padded_end > len(raw) or any(raw[content_end:padded_end]):
            raise ValueError(f"The iOS package has invalid padding for {path}.")
        result[path] = raw[content_at:content_end]
        at = padded_end
    if not ended or set(result) != set(inventory):
        raise ValueError(f"The iOS package {label} tar inventory is incomplete.")
    return result


def inspect_ios_package(data):
    if not 0 < len(data) <= IOS_PACKAGE_MAX_BYTES:
        raise ValueError("The iOS package exceeds its size limit.")
    members = ar_members(data)
    if (list(members) != ["debian-binary", "control.tar.gz", "data.tar.gz"] or
            members["debian-binary"] != b"2.0\n"):
        raise ValueError("The iOS package has invalid Debian members.")
    control = inspect_tar(members["control.tar.gz"], "control", CONTROL_INVENTORY)
    try:
        text = control["control"].decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("The iOS package control file is not UTF-8.") from error
    metadata = {}
    for name in ("Package", "Version", "Architecture"):
        values = [match.group(1) for match in re.finditer(
            rf"^{name}: ([^\r\n]+)$", text, re.MULTILINE,
        )]
        if len(values) != 1:
            raise ValueError(f"The iOS package has invalid {name} metadata.")
        metadata[name] = values[0]
    if (metadata["Package"] != "ca.resize-hfs.app" or metadata["Version"] != "0.1" or
            metadata["Architecture"] != "iphoneos-arm"):
        raise ValueError("The iOS package identity is not Resize HFS for ARM.")
    payload = inspect_tar(members["data.tar.gz"], "data", DATA_INVENTORY)
    worker_data = payload["usr/libexec/resize-hfs-cli"]
    if (b"start-bound" not in worker_data or b"identity-bound" not in worker_data or
            b"recovery-ticket-bound" not in worker_data):
        raise ValueError("The iOS package worker lacks its unit-bound commands.")
    return sha(worker_data), metadata["Version"]


def regular_file(path, limit=None):
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() or before.st_mode & 0o022 or
                limit is not None and not 0 < before.st_size <= limit):
            raise ValueError(f"Release input is not a protected bounded regular file: {path}")
        maximum = before.st_size if limit is None else min(before.st_size, limit)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(maximum + 1)
        after = os.fstat(fd)
        identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
        if (len(data) != before.st_size or
                identity != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
            raise ValueError(f"Release input changed while it was read: {path}")
        return data
    finally:
        os.close(fd)


def build_checker(directory, revision):
    source = directory / "source"
    for name in CHECKER_SOURCES:
        path = source / name
        path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        path.write_bytes(committed_file(revision, name))
    checker = directory / "check-layout"
    subprocess.run([
        "/usr/bin/cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-O2",
        source / "recovery/check_layout.c", source / "device/ios9/layout.c", "-o", checker,
    ], check=True)
    return checker.read_bytes()


def file_entry(path, data, mode):
    return {"path": path, "bytes": len(data), "mode": format(mode, "04o"), "sha256": sha(data)}


def reject_source_paths(files):
    source = os.fsencode(str(ROOT))
    for name, (data, _) in files.items():
        if source in data:
            raise ValueError(f"Release input embeds the source checkout path: {name}")


def reject_private_material(files):
    for name, (data, _) in files.items():
        if any(marker in data for marker in FORBIDDEN_PRIVATE_MARKERS):
            raise ValueError(f"Release input contains private key material: {name}")


def assigned_digest(data, name, digits):
    expression = re.compile(
        rb"^" + re.escape(name.encode()) + rb' = "([0-9a-f]{' + str(digits).encode() + rb'})"$',
        re.MULTILINE,
    )
    matches = expression.findall(data)
    if len(matches) != 1:
        raise ValueError(f"Release runtime lacks one exact {name} assignment.")
    return matches[0].decode()


def verify_runtime_contract(files):
    for path in ("host/recovery.py", "recovery/linux_media.py"):
        data = files[path][0]
        if assigned_digest(data, "ORCHARD_RECOVERY_REVISION", 40) != ORCHARD_RECOVERY_REVISION:
            raise ValueError(f"Release runtime and manifest disagree on Orchard revision: {path}")
        if assigned_digest(data, "STORAGE_FENCE_SHA256", 64) != ORCHARD_STORAGE_FENCE_SHA256:
            raise ValueError(f"Release runtime and manifest disagree on the storage fence: {path}")


def manifest(files, ios_package, ios_worker, ios_version, revision):
    entries = [file_entry(path, data, mode) for path, (data, mode) in sorted(files.items())]
    return {
        "kind": "resize-hfs.orchard-driver-bundle.v1",
        "schema": 1,
        "driver": {"entrypoint": "driver/resize-hfs", "protocol": 1,
                   "python_minimum": "3.9"},
        "host": host_metadata(),
        "source": {"revision": revision, "repository": "shaynelegault/resize-hfs",
                   "driver_revision": DRIVER_REVISION},
        "attestation": {
            "external": "<archive>.attestation.json",
            "contract": "The in-bundle hashes check integrity. Sign or attest the external source revision, manifest SHA-256, and archive SHA-256 to authenticate the publisher.",
        },
        "target": {
            "board": "p105", "hardware_model": "p105ap", "product": "iPad2,5",
            "ios_build": "13G36", "capacity_bytes": 64_000_000_000,
            "data_target_bytes": 40 << 30,
        },
        "requirements": {
            "driver_topics": DRIVER_TOPICS,
            "recovery_identity": {
                "kind": "orchard.recovery-identity.v1",
                "provider": {
                    "repository": "OrchardLinux/orchard",
                    "qualified_revision": ORCHARD_RECOVERY_REVISION,
                },
                "record": "/run/orchard/identity.json",
                "exact_keys": ["profile", "ecid", "boot_id"],
                "profile": "p105ap",
                "ecid": {"type": "integer", "minimum": 1, "maximum": (1 << 64) - 1,
                         "binding": "tools-dfu-selected-unit"},
                "boot_id": {"format": "canonical-uuid", "binding": "current-boot"},
                "owner_uid": 0,
                "mode": "0600",
                "publication": "before-usb-gadget-bind",
                "p105_source": {
                    "path": "/install/ecid",
                    "selection": "orchard-tools-dfu-ecid",
                    "format": "lowercase-hex-newline",
                    "owner_uid": 0,
                    "link_count": 1,
                    "forbidden_mode_bits": "0022",
                },
                "bundle_role": "consumer",
            },
            "recovery_storage_fence": {
                "kind": "orchard.recovery-storage-fence.v1",
                "provider": {
                    "repository": "OrchardLinux/orchard",
                    "qualified_revision": ORCHARD_RECOVERY_REVISION,
                },
                "source_path": "runtime/recovery/storage-fence",
                "deployed_path": "/install/storage-fence",
                "sha256": ORCHARD_STORAGE_FENCE_SHA256,
                "owner_uid": 0,
                "mode": "0755",
                "link_count": 1,
                "maximum_bytes": 65_536,
                "marker": {
                    "path": "/run/orchard/storage-ready",
                    "sha256": ORCHARD_STORAGE_READY_SHA256,
                    "bytes": 6,
                    "owner_uid": 0,
                    "mode": "0644",
                    "link_count": 1,
                },
                "publication": "before-recovery-transport",
                "bundle_role": "consumer",
            },
        },
        "artifacts": {
            "ios_package": {"path": ".build/ui/device/resize-hfs_0.1_iphoneos-arm.deb",
                            "package_version": ios_version, "sha256": sha(ios_package),
                            "worker_command": "session start-bound",
                            "identity_command": "identity-bound", "worker_sha256": ios_worker},
            "qualified_data_cli": {"path": "device/ios9/qualified/resize-hfs",
                                   "sha256": QUALIFIED["device/ios9/qualified/resize-hfs"]},
            "qualified_mounted_reader": {"path": "device/ios9/qualified/resize-hfs-device",
                                         "sha256": QUALIFIED["device/ios9/qualified/resize-hfs-device"]},
            "linux_worker": {"path": "recovery/linux_media.py",
                             "sha256": sha(files["recovery/linux_media.py"][0])},
        },
        "files": entries,
    }


def tar_entry(name, data, mode):
    entry = tarfile.TarInfo(name)
    entry.mode = mode
    entry.size = len(data)
    entry.mtime = 0
    entry.uid = entry.gid = 0
    entry.uname = entry.gname = "root"
    return entry


def archive(output, files, document):
    all_files = {**files, "MANIFEST.json": (document, 0o644)}
    directories = {Path(PREFIX)}
    for name in all_files:
        path = Path(PREFIX) / name
        directories.update(parent for parent in path.parents if parent != Path("."))
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as staged:
        staged_path = Path(staged.name)
        with gzip.GzipFile(filename="", fileobj=staged, mode="wb", compresslevel=9, mtime=0) as compressed, \
                tarfile.open(fileobj=compressed, mode="w|", format=tarfile.USTAR_FORMAT) as tar:
            for directory in sorted(directories, key=str):
                entry = tarfile.TarInfo(str(directory) + "/")
                entry.type = tarfile.DIRTYPE
                entry.mode = 0o755
                entry.mtime = 0
                entry.uid = entry.gid = 0
                entry.uname = entry.gname = "root"
                tar.addfile(entry)
            for name, (data, mode) in sorted(all_files.items()):
                entry = tar_entry(str(Path(PREFIX) / name), data, mode)
                tar.addfile(entry, io.BytesIO(data))
        staged.flush()
        os.fsync(staged.fileno())
    os.chmod(staged_path, 0o644)
    os.replace(staged_path, output)


def attest(output, revision, document):
    record = {
        "kind": "resize-hfs.orchard-driver-attestation-input.v1",
        "schema": 1,
        "source_revision": revision,
        "manifest_sha256": sha(document),
        "archive_sha256": sha(output.read_bytes()),
    }
    encoded = json.dumps(record, sort_keys=True, indent=2).encode() + b"\n"
    target = Path(str(output) + ".attestation.json")
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as staged:
        staged.write(encoded)
        staged.flush()
        os.fsync(staged.fileno())
    staged_path = Path(staged.name)
    os.chmod(staged_path, 0o644)
    os.replace(staged_path, target)
    return target


def package(output, ios_package_path, revision=None):
    revision = source_revision() if revision is None else revision
    verify_executing_packager(revision)
    package_data = regular_file(ios_package_path, IOS_PACKAGE_MAX_BYTES)
    ios_worker, ios_version = inspect_ios_package(package_data)
    if (sha(package_data) != QUALIFIED_IOS_PACKAGE_SHA256 or
            ios_worker != QUALIFIED_IOS_WORKER_SHA256):
        raise ValueError("The iOS package differs from the qualified R1.4 receipts.")
    files = {}
    for name, (source, mode) in SOURCES.items():
        files[name] = (committed_file(revision, source), mode)
    for name, expected in QUALIFIED.items():
        if sha(files[name][0]) != expected:
            raise ValueError(f"The hardware-qualified artifact changed: {name}")
    verify_runtime_contract(files)
    with tempfile.TemporaryDirectory(prefix="resize-hfs-release-") as temporary:
        files[".build/ui/check-layout"] = (build_checker(Path(temporary), revision), 0o755)
    files[".build/ui/device/resize-hfs_0.1_iphoneos-arm.deb"] = (package_data, 0o644)
    reject_source_paths(files)
    reject_private_material(files)
    document = json.dumps(
        manifest(files, package_data, ios_worker, ios_version, revision),
        sort_keys=True, indent=2,
    ).encode() + b"\n"
    confirm_source_revision(revision)
    archive(output, files, document)
    attest(output, revision, document)
    return output, revision, document


def checked_archive_url(url, expected_archive):
    if not isinstance(url, str) or any(character.isspace() for character in url):
        raise ValueError("The archive URL must be one absolute HTTPS or file URL.")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as error:
        raise ValueError("The archive URL has an invalid authority.") from error
    if parsed.query or parsed.fragment or parsed.username is not None or parsed.password is not None:
        raise ValueError("The archive URL cannot contain credentials, a query, or a fragment.")
    if parsed.scheme == "https":
        host = parsed.hostname or ""
        valid_host = False
        try:
            ipaddress.ip_address(host)
            valid_host = True
        except ValueError:
            labels = host.rstrip(".").split(".")
            valid_host = (len(host) <= 253 and all(
                re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                for label in labels
            ))
        if (not parsed.netloc or not valid_host or parsed.netloc.endswith(":") or
                port is not None and not 1 <= port <= 65535):
            raise ValueError("The HTTPS archive URL has an invalid authority.")
    elif parsed.scheme == "file":
        expected = expected_archive.resolve().as_uri()
        if url != expected:
            raise ValueError("The file archive URL must name the final archive exactly.")
    else:
        raise ValueError("The archive URL must use HTTPS or file.")
    return url


@contextmanager
def release_lock(root):
    root.mkdir(mode=0o755, parents=True, exist_ok=True)
    lock = root / ".orchard-driver-release.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock, flags, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or
                info.st_mode & 0o077):
            raise ValueError("The release lock is not a protected current-user file.")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def write_release_file(path, data, mode=0o644):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags, mode)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(fd)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def release_directory(root, archive_url, ios_package_path):
    revision = source_revision()
    platform_name = host_metadata()["platform"]
    parent = root / "orchard-driver"
    final = parent / revision
    archive_name = f"resize-hfs-driver-{platform_name}.tar.gz"
    archive_url = checked_archive_url(archive_url, final / archive_name)
    with release_lock(root):
        if final.exists() or final.is_symlink():
            raise ValueError(f"The release directory already exists: {final}")
        parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        staged = Path(tempfile.mkdtemp(prefix=".incomplete-", dir=parent))
        try:
            output = staged / archive_name
            _, packaged_revision, document = package(output, ios_package_path, revision)
            if packaged_revision != revision:
                raise ValueError("The packaged source revision changed.")
            attestation_name = archive_name + ".attestation.json"
            manifest_name = "MANIFEST.json"
            index_name = "index.json"
            write_release_file(staged / manifest_name, document)
            index = {
                "kind": "resize-hfs.orchard-driver-index.v1",
                "schema": 1,
                "drivers": {
                    platform_name: {
                        "url": archive_url,
                        "bytes": output.stat().st_size,
                        "sha256": sha(output.read_bytes()),
                    },
                },
            }
            index_bytes = json.dumps(index, sort_keys=True, indent=2).encode() + b"\n"
            write_release_file(staged / index_name, index_bytes)
            checksummed = sorted((archive_name, attestation_name, manifest_name, index_name))
            sums = "".join(
                f"{sha((staged / name).read_bytes())}  {name}\n" for name in checksummed
            ).encode()
            write_release_file(staged / "SHA256SUMS", sums)
            sync_directory(staged)
            sync_directory(parent)
            if final.exists() or final.is_symlink():
                raise ValueError(f"The release directory already exists: {final}")
            os.rename(staged, final)
            try:
                sync_directory(parent)
            except OSError:
                pass
            return final
        except BaseException:
            if staged.exists():
                shutil.rmtree(staged)
            raise


def inspect_ios_package_file(path):
    data = regular_file(path, IOS_PACKAGE_MAX_BYTES)
    worker_sha256, version = inspect_ios_package(data)
    package_sha256 = sha(data)
    return {
        "kind": "resize-hfs.ios-package-inspection.v1",
        "schema": 1,
        "bytes": len(data),
        "sha256": package_sha256,
        "package_version": version,
        "worker_sha256": worker_sha256,
        "matches_qualified_release": (
            package_sha256 == QUALIFIED_IOS_PACKAGE_SHA256 and
            worker_sha256 == QUALIFIED_IOS_WORKER_SHA256
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", type=Path, help="output .tar.gz path")
    parser.add_argument("--release-root", type=Path,
                        help="atomically create orchard-driver/REVISION with archive metadata")
    parser.add_argument("--archive-url",
                        help="HTTPS or absolute file URL recorded in the controlled release index")
    parser.add_argument("--ios-package", type=Path, default=IOS_PACKAGE,
                        help="deterministically built Resize HFS iphoneos-arm package")
    parser.add_argument("--inspect-ios-package", action="store_true",
                        help="inspect package structure without admitting a release")
    args = parser.parse_args(argv)
    if args.inspect_ios_package:
        if args.output is not None or args.release_root is not None or args.archive_url is not None:
            parser.error("--inspect-ios-package cannot be combined with release output options")
    elif args.release_root is not None:
        if args.output is not None:
            parser.error("output cannot be combined with --release-root")
        if args.archive_url is None:
            parser.error("--release-root requires --archive-url")
    elif args.output is None:
        parser.error("provide output or --release-root")
    elif args.archive_url is not None:
        parser.error("--archive-url requires --release-root")
    try:
        if args.inspect_ios_package:
            print(json.dumps(
                inspect_ios_package_file(args.ios_package.resolve()), sort_keys=True,
            ))
            return
        if args.release_root is not None:
            result = release_directory(
                args.release_root.resolve(), args.archive_url, args.ios_package.resolve())
        else:
            result = package(args.output.resolve(), args.ios_package.resolve())[0]
        print(result)
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as error:
        parser.exit(1, f"Orchard driver bundle failed: {error}\n")


if __name__ == "__main__":
    main()
