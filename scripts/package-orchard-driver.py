#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Build the reproducible, self-contained Orchard Resize HFS driver bundle."""
import argparse
import gzip
import hashlib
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


ROOT = Path(__file__).resolve().parents[1]
PREFIX = "resize-hfs-driver"
IOS_PACKAGE = ROOT / ".build/ui/device/resize-hfs_0.1_iphoneos-arm.deb"
DRIVER_REVISION = "65128d43e85e622dda94ee95b85d7f1250dfd1e4"
QUALIFIED = {
    "device/ios9/qualified/resize-hfs": "94c2dd8328049ad229154756e867cfb0548b6237025d8340a409656111b8468e",
    "device/ios9/qualified/resize-hfs-device": "f32d4d7f8bd998d88c38106c864976ac847d1437c2efd28af915a77e85bfee9a",
}
SOURCES = {
    "driver/resize-hfs": ("scripts/orchard-driver-launcher.py", 0o755),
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
    "recovery/p105_storage_fence.sh": ("recovery/p105_storage_fence.sh", 0o755),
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


def sha(data):
    return hashlib.sha256(data).hexdigest()


def git_output(arguments, **options):
    environment = dict(os.environ)
    environment["GIT_NO_REPLACE_OBJECTS"] = "1"
    return subprocess.check_output(["git", "-C", ROOT, *arguments], env=environment, **options)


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
            size = int(header[48:58].decode("ascii").strip())
        except (UnicodeDecodeError, ValueError) as error:
            raise ValueError("The iOS package has invalid ar metadata.") from error
        at += 60
        if not name or name in result or at + size > len(data):
            raise ValueError("The iOS package has invalid ar members.")
        result[name] = data[at:at + size]
        at += size + size % 2
    if at != len(data):
        raise ValueError("The iOS package has invalid ar padding.")
    return result


def tar_member(archive, name):
    candidates = {name, "./" + name}
    found = [member for member in archive.getmembers() if member.name in candidates]
    if len(found) != 1 or not found[0].isfile():
        raise ValueError(f"The iOS package does not contain {name}.")
    opened = archive.extractfile(found[0])
    if opened is None:
        raise ValueError(f"The iOS package cannot read {name}.")
    return found[0], opened.read()


def inspect_ios_package(data):
    members = ar_members(data)
    if (set(members) != {"debian-binary", "control.tar.gz", "data.tar.gz"} or
            members["debian-binary"] != b"2.0\n"):
        raise ValueError("The iOS package has invalid Debian members.")
    with tarfile.open(fileobj=io.BytesIO(members["control.tar.gz"]), mode="r:gz") as control:
        _, fields = tar_member(control, "control")
    text = fields.decode("utf-8")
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
    with tarfile.open(fileobj=io.BytesIO(members["data.tar.gz"]), mode="r:gz") as payload:
        worker, worker_data = tar_member(payload, "usr/libexec/resize-hfs-cli")
        bridge, _ = tar_member(payload, "usr/libexec/resize-hfs-bridge")
        tar_member(payload, "Library/LaunchDaemons/ca.resize-hfs.storage.plist")
    if worker.mode & 0o111 == 0 or bridge.mode & 0o111 == 0:
        raise ValueError("The iOS package workers are not executable.")
    if b"start-bound" not in worker_data or b"identity-bound" not in worker_data:
        raise ValueError("The iOS package worker lacks its unit-bound commands.")
    return sha(worker_data), metadata["Version"]


def regular_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Release input is not a regular file: {path}")
    return path.read_bytes()


def build_checker(directory, revision):
    source = directory / "source"
    for name in CHECKER_SOURCES:
        path = source / name
        path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        path.write_bytes(committed_file(revision, name))
    checker = directory / "check-layout"
    subprocess.run([
        "cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-O2",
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
            "recovery_identity": {
                "kind": "orchard.recovery-identity.v1",
                "provider": {
                    "repository": "OrchardLinux/orchard",
                    "qualified_revision": "6e2d551c309a65088da657dfd4afa150672cff07",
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
                "kind": "resize-hfs.p105-storage-fence.v1",
                "asset": "recovery/p105_storage_fence.sh",
                "marker": "/run/p105-storage-fence",
                "publication": "before-recovery-transport",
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
            "storage_fence": {"path": "recovery/p105_storage_fence.sh",
                              "sha256": sha(files["recovery/p105_storage_fence.sh"][0])},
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
    package_data = regular_file(ios_package_path)
    ios_worker, ios_version = inspect_ios_package(package_data)
    files = {}
    for name, (source, mode) in SOURCES.items():
        files[name] = (committed_file(revision, source), mode)
    for name, expected in QUALIFIED.items():
        if sha(files[name][0]) != expected:
            raise ValueError(f"The hardware-qualified artifact changed: {name}")
    with tempfile.TemporaryDirectory(prefix="resize-hfs-release-") as temporary:
        files[".build/ui/check-layout"] = (build_checker(Path(temporary), revision), 0o755)
    files[".build/ui/device/resize-hfs_0.1_iphoneos-arm.deb"] = (package_data, 0o644)
    reject_source_paths(files)
    document = json.dumps(
        manifest(files, package_data, ios_worker, ios_version, revision),
        sort_keys=True, indent=2,
    ).encode() + b"\n"
    confirm_source_revision(revision)
    archive(output, files, document)
    attest(output, revision, document)
    return output, revision, document


def checked_archive_url(url):
    if (not isinstance(url, str) or any(character.isspace() for character in url) or
            not (url.startswith("https://") or url.startswith("file:///"))):
        raise ValueError("The archive URL must be one absolute HTTPS or file URL.")
    return url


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
    archive_url = checked_archive_url(archive_url)
    revision = source_revision()
    platform_name = host_metadata()["platform"]
    parent = root / "orchard-driver"
    final = parent / revision
    if final.exists() or final.is_symlink():
        raise ValueError(f"The release directory already exists: {final}")
    parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    staged = Path(tempfile.mkdtemp(prefix=".incomplete-", dir=parent))
    try:
        archive_name = f"resize-hfs-driver-{platform_name}.tar.gz"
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
        if final.exists() or final.is_symlink():
            raise ValueError(f"The release directory already exists: {final}")
        os.rename(staged, final)
        sync_directory(parent)
        return final
    except BaseException:
        if staged.exists():
            shutil.rmtree(staged)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", type=Path, help="output .tar.gz path")
    parser.add_argument("--release-root", type=Path,
                        help="atomically create orchard-driver/REVISION with archive metadata")
    parser.add_argument("--archive-url",
                        help="HTTPS or absolute file URL recorded in the controlled release index")
    parser.add_argument("--ios-package", type=Path, default=IOS_PACKAGE,
                        help="deterministically built Resize HFS iphoneos-arm package")
    args = parser.parse_args(argv)
    if args.release_root is not None:
        if args.output is not None:
            parser.error("output cannot be combined with --release-root")
        if args.archive_url is None:
            parser.error("--release-root requires --archive-url")
    elif args.output is None:
        parser.error("provide output or --release-root")
    elif args.archive_url is not None:
        parser.error("--archive-url requires --release-root")
    try:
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
