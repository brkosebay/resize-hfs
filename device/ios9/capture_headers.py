# SPDX-License-Identifier: MIT
"""Validate P105 header extracts from a trusted SSH login or local terminal capture."""
import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
from uuid import UUID
import zlib

from mounted_providers import BLOCK, parse_providers


class CaptureError(ValueError):
    pass


def checked_identity(identity):
    if identity.splitlines() != [b"iPad2,5", b"13G36"]:
        raise CaptureError("This capture targets iPad2,5 on build 13G36")


def bounded_output(arguments, limit, operation, timeout=20):
    """Bound both streams while the command is running, including a stuck SSH peer."""
    with subprocess.Popen(arguments, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as child:
        try:
            stdout, stderr = bytearray(), bytearray()
            deadline = time.monotonic() + timeout
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ, (stdout, limit))
                selector.register(child.stderr, selectors.EVENT_READ, (stderr, 8192))
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not (events := selector.select(remaining)):
                        raise CaptureError(f"{operation} timed out")
                    for key, _ in events:
                        buffer, maximum = key.data
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                        elif len(buffer) + len(chunk) > maximum:
                            raise CaptureError(f"{operation} exceeded its output limit")
                        else:
                            buffer.extend(chunk)
            if child.wait(timeout=max(0, deadline - time.monotonic())):
                detail = ascii(stderr.decode("utf-8", "replace").strip()[-400:])
                raise CaptureError(f"{operation} failed: {detail}")
            return bytes(stdout)
        finally:
            if child.poll() is None:
                child.kill()


class Remote:
    def __init__(self, host, config=None, port=None):
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]{0,253}", host):
            raise CaptureError("Use an OpenSSH hostname or configured alias")
        self.ssh = ["ssh", "-nT", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                    "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=8"]
        if config is not None:
            self.ssh += ["-F", str(config)]
        if port is not None:
            if not 0 < port < 65536:
                raise CaptureError("Invalid SSH port")
            self.ssh += ["-p", str(port)]
        self.ssh.append(host)

    def command(self, command, limit, operation):
        return bounded_output([*self.ssh, command], limit, operation)

    def providers(self):
        identity = self.command("sysctl -n hw.machine kern.osversion", 256, "Device identification")
        checked_identity(identity)
        df = self.command("LC_ALL=C df -kP / /private/var", 65536, "Mounted filesystems")
        try:
            registry = self.command("ioreg -a -i -l -p IOService -r -c IOMedia",
                                    16 * 1024 * 1024, "IOMedia inventory")
        except CaptureError:
            # Older versions lack the option to emit class inheritance.
            # The parser still requires typed media and their common ancestry.
            registry = self.command("ioreg -a -l -p IOService -r -c IOMedia",
                                    16 * 1024 * 1024, "IOMedia inventory")
        return parse_providers(df, registry)

    def block(self, media, offset):
        if (not re.fullmatch(r"disk[0-9]+(?:s[0-9]+)*", media.bsd_name) or
                offset < 0 or offset % BLOCK or offset + BLOCK > media.provider_bytes):
            raise CaptureError("Invalid metadata window")
        # A Darwin IOMedia block device is a D_DISK seekable input for BSD dd.
        # Check the actual open descriptor's type and device number. No path is
        # accepted from the CLI. Only this 4 KiB block is copied to stdout.
        path = "/dev/" + media.bsd_name
        command = (f"test ! -L {path} && test -b {path} && exec 3<{path} && "
                   f'test "$(LC_ALL=C stat -f \'%Hp:%Hr:%Lr\' <&3)" = '
                   f"'6:{media.bsd_major}:{media.bsd_minor}' && "
                   f"dd bs={BLOCK} skip={offset // BLOCK} count=1 <&3")
        sample = self.command(command, BLOCK, f"Read-only block at byte {offset} on {media.bsd_name}")
        if len(sample) != BLOCK:
            raise CaptureError("The device returned a short metadata block")
        return sample


def bind_pair(primary, backup, providers):
    if len(primary) != BLOCK or primary != backup or primary[:16] != bytes.fromhex("6a9088cf8afd630ae351e24887e0b98b"):
        raise CaptureError("The physical LwVM header pair is incomplete or differs")
    size, count, checksum = struct.unpack_from("<QII", primary, 32)
    if (size != providers.whole.provider_bytes or not 1 <= count <= 8 or
            zlib.crc32(primary[:44] + bytes(4) + primary[48:]) != checksum):
        raise CaptureError("LwVM medium size, descriptor count or CRC mismatch")
    for name, volume in [("System", providers.system), ("Data", providers.data)]:
        if not 1 <= volume.partition_id <= count:
            raise CaptureError(f"Invalid {name} registry partition ID")
        entry = 0x200 + (volume.partition_id - 1) * 128
        begin, end = struct.unpack_from("<QQ", primary, entry + 32)
        if (primary[entry:entry + 16] != UUID("48465300-0000-11aa-aa11-00306543ecac").bytes or
                primary[entry + 16:entry + 32] != UUID(volume.uuid).bytes or
                primary[entry + 56:entry + 128].decode("utf-16-le").rstrip("\0") != name or
                begin != volume.base or end - begin != volume.provider_bytes):
            raise CaptureError(f"{name} registry identity or virtual range differs from LwVM")


def check_hfs_reread(primary, after):
    # Live allocation counters can move. Identity and geometry must stay fixed.
    for field in (slice(0, 4), slice(40, 48), slice(104, 112)):
        if primary[field] != after[field]:
            raise CaptureError("Mounted HFS identity or geometry changed during capture")


def capture(remote, resizer, parent):
    started = datetime.now(timezone.utc).isoformat()
    providers = remote.providers()
    whole, data = providers.whole, providers.data
    shifted = (whole.provider_bytes - 1) >> 10
    if not 0 < shifted <= 0xffffffff:
        raise CaptureError("Unsupported LwVM medium size")
    backup_offset = (1 << shifted.bit_length()) - BLOCK
    if backup_offset < BLOCK or data.filesystem_bytes < BLOCK:
        raise CaptureError("Invalid LwVM or mounted HFS geometry")
    primary = remote.block(whole, 0)
    backup = remote.block(whole, backup_offset)
    bind_pair(primary, backup, providers)
    samples = {"lwvm-primary.bin": primary, "lwvm-backup.bin": backup}
    hfs_first = remote.block(data, 0)
    samples["hfs-primary.bin"] = hfs_first[1024:1536]
    hfs_last = remote.block(data, data.filesystem_bytes - BLOCK)
    samples["hfs-alternate.bin"] = hfs_last[-1024:-512]
    if data.filesystem_bytes != data.provider_bytes:
        provider_last = remote.block(data, data.provider_bytes - BLOCK)
        samples["hfs-provider-alternate.bin"] = provider_last[-1024:-512]
    else:
        samples["hfs-provider-alternate.bin"] = samples["hfs-alternate.bin"]
    last_primary = remote.block(data, 0)[1024:1536]
    check_hfs_reread(samples["hfs-primary.bin"], last_primary)
    if remote.block(whole, 0) != primary or remote.block(whole, backup_offset) != backup:
        raise CaptureError("LwVM changed during capture")
    if remote.providers() != providers:
        raise CaptureError("Mounted filesystem or provider identity changed during capture")

    return publish(samples, providers, resizer, parent, started)


def publish(samples, providers, resizer, parent, started, source="ssh", nonce=None):
    # A fresh, mode-0700 directory is published only after host validation.
    out = Path(tempfile.mkdtemp(prefix=".p105-incomplete-", dir=parent))
    try:
        for name, sample in samples.items():
            (out / name).write_bytes(sample)
        encoded = bounded_output([resizer, "inspect", "--fixture", str(out), "--json"], 65536, "Swift header validation")
        checked = json.loads(encoded)
        if (checked["format"] != "HFSX" or checked["filesystemBytes"] != providers.data.filesystem_bytes or
                checked["dataPartitionBytes"] != providers.data.provider_bytes or
                checked["mediaBytes"] != providers.whole.provider_bytes or
                checked.get("providerEndAlternateChecked") is not True):
            raise CaptureError("The checked headers disagree with the current mounted geometry")
        record = {"schemaVersion": 1, "scope": "mounted_header_capture", "productType": "iPad2,5",
                  "buildVersion": "13G36", "layoutRevision": checked["layoutRevision"],
                  "source": source, "lwvmHeaderSHA256": hashlib.sha256(samples["lwvm-primary.bin"]).hexdigest(),
                  "providers": asdict(providers)}
        now = datetime.now(timezone.utc).isoformat()
        if nonce is not None:
            record.update(requestNonce=nonce, importedAt=now)
        else:
            record.update(startedAt=started, completedAt=now)
        (out / "capture.json").write_text(json.dumps(record, indent=2) + "\n")
        published = Path(tempfile.mkdtemp(prefix="p105-headers-", dir=parent))
        try:
            out.replace(published)
        except BaseException:
            published.rmdir()
            raise
    except BaseException:
        shutil.rmtree(out)
        raise
    return published


# Fixed files issued by capture.sh. Windows from block devices contain only
# the 4 KiB LwVM headers and 512-byte HFS header extracts.
WINDOW_SIZES = {
    "lwvm-primary.bin": BLOCK, "lwvm-backup.bin": BLOCK,
    "lwvm-primary-after.bin": BLOCK, "lwvm-backup-after.bin": BLOCK,
    "hfs-primary.bin": 512, "hfs-primary-after.bin": 512,
    "hfs-alternate.bin": 512, "hfs-provider-alternate.bin": 512,
}
TERMINAL_LIMITS = {
    "nonce.txt": 33, "status.txt": 512, "devices.txt": 256,
    "identity-before.txt": 256, "identity-after.txt": 256,
    "df-before.txt": 65536, "df-after.txt": 65536,
    "ioreg-before.plist": 16 << 20, "ioreg-after.plist": 16 << 20,
    **WINDOW_SIZES,
}


def fingerprint(metadata):
    return metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_ctime_ns, metadata.st_mtime_ns


def read_terminal_result(directory, nonce):
    if not re.fullmatch(r"[0-9a-f]{32}", nonce):
        raise CaptureError("The terminal capture needs its original 32-digit lowercase hexadecimal nonce")
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(directory_fd)
        if metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077:
            raise CaptureError("Stage the terminal result in an owner-only host directory")
        contents = {}
        identities = {}
        with os.scandir(directory_fd) as entries:
            for entry in entries:
                if entry.name not in TERMINAL_LIMITS:
                    raise CaptureError("Unexpected file in terminal capture directory")
        for name, limit in TERMINAL_LIMITS.items():
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                    or not 0 < info.st_size <= limit):
                raise CaptureError(f"Invalid type, ownership or size for {name}")
            if name in WINDOW_SIZES and info.st_size != limit:
                raise CaptureError(f"Short metadata extract in {name}")
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(name, flags, dir_fd=directory_fd), "rb") as sample:
                identities[name] = fingerprint(info)
                if fingerprint(os.fstat(sample.fileno())) != identities[name]:
                    raise CaptureError(f"{name} changed before it was read")
                contents[name] = sample.read(limit + 1)
            if len(contents[name]) != info.st_size:
                raise CaptureError(f"{name} changed while it was read")
            if name == "nonce.txt" and contents[name] != (nonce + "\n").encode("ascii"):
                raise CaptureError("Terminal capture belongs to a different request")
            if name == "status.txt" and contents[name] != b"complete\n":
                raise CaptureError("Terminal capture did not complete")
        for name, initial in identities.items():
            if fingerprint(os.stat(name, dir_fd=directory_fd, follow_symlinks=False)) != initial:
                raise CaptureError(f"{name} changed during import")
        if fingerprint(os.fstat(directory_fd)) != fingerprint(metadata):
            raise CaptureError("Terminal capture directory changed during import")
        return contents
    finally:
        os.close(directory_fd)


def import_terminal(directory, nonce, resizer, parent):
    files = read_terminal_result(directory, nonce)
    checked_identity(files["identity-before.txt"])
    checked_identity(files["identity-after.txt"])
    before = parse_providers(files["df-before.txt"], files["ioreg-before.plist"])
    after = parse_providers(files["df-after.txt"], files["ioreg-after.plist"])
    if before != after:
        raise CaptureError("Mounted filesystem or provider identity changed during capture")

    # capture.sh selects fixed 64 GB / 40 GiB endpoint windows. The header
    # ranges alone cannot establish that those windows cover the actual ends.
    if (before.whole.provider_bytes != 64_000_000_000 or before.data.filesystem_bytes != 40 << 30
            or before.data.provider_bytes != before.data.filesystem_bytes
            or before.system.filesystem_bytes != 2_716_160_000):
        raise CaptureError("The terminal capture windows require the 64 GB P105 with 40 GiB Data and HFS")
    expected = "".join(f"{role} {medium.bsd_name} 6:{medium.bsd_major}:{medium.bsd_minor}\n"
                       for role, medium in [("whole", before.whole), ("data", before.data)])
    if files["devices.txt"] != expected.encode("ascii"):
        raise CaptureError("Opened block descriptors do not match the mounted registry")

    primary, backup = files["lwvm-primary.bin"], files["lwvm-backup.bin"]
    bind_pair(primary, backup, before)
    if primary != files["lwvm-primary-after.bin"] or backup != files["lwvm-backup-after.bin"]:
        raise CaptureError("LwVM changed during capture")
    check_hfs_reread(files["hfs-primary.bin"], files["hfs-primary-after.bin"])
    if struct.unpack_from(">II", files["hfs-primary.bin"], 40) != (4096, 10_485_760):
        raise CaptureError("Unexpected allocation block geometry for the 40 GiB terminal capture")
    if files["hfs-alternate.bin"] != files["hfs-provider-alternate.bin"]:
        raise CaptureError("The two extracts of the same alternate header differ")
    samples = {name: files[name] for name in WINDOW_SIZES if "-after" not in name}
    return publish(samples, before, resizer, parent, None, source="local_terminal", nonce=nonce)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--ssh-host", help="existing trusted SSH login or alias")
    source.add_argument("--terminal-capture", type=Path, help="private host directory with a completed terminal capture")
    parser.add_argument("--nonce", help="original request nonce for the terminal capture")
    parser.add_argument("--ssh-config", type=Path, help="OpenSSH config for the trusted connection")
    parser.add_argument("--port", type=int, help="SSH port, e.g. an owner's USB forwarding port")
    parser.add_argument("--output-parent", type=Path, required=True, help="existing parent for a new private capture")
    parser.add_argument("--resize-hfs", default="resize-hfs", help="path to the built host CLI")
    args = parser.parse_args()
    try:
        if args.terminal_capture is not None:
            if args.nonce is None or args.ssh_config is not None or args.port is not None:
                parser.error("--terminal-capture needs --nonce and accepts no SSH options")
            print(import_terminal(args.terminal_capture, args.nonce, args.resize_hfs, args.output_parent))
        else:
            if args.nonce is not None:
                parser.error("--nonce applies only to --terminal-capture")
            remote = Remote(args.ssh_host, args.ssh_config, args.port)
            print(capture(remote, args.resize_hfs, args.output_parent))
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Capture failed: {exc}\n")


if __name__ == "__main__":
    main()
