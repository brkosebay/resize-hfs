# SPDX-License-Identifier: MIT
"""One offline LwVM table transaction on the 64 GB P105 Linux block provider."""
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import sys
import zlib

BLOCK = 4096
MEDIA = 64_000_000_000
BACKUP = (64 << 20) - BLOCK
MAGIC = bytes.fromhex("6a9088cf8afd630ae351e24887e0b98b")
SYS_BLOCK = Path("/sys/class/block")
DEV_ROOT = Path("/dev")
MOUNTINFO = Path("/proc/self/mountinfo")
FENCE_MARKER = Path("/run/p105-storage-fence")
BLKROSET = 0x125D
BLKROGET = 0x125E
BLKRRPART = 0x125F
BLKFLSBUF = 0x1261


def digest(data):
    return hashlib.sha256(data).hexdigest()


def header(value):
    data = base64.b64decode(value, validate=True)
    if (len(data) != BLOCK or data[:16] != MAGIC or struct.unpack_from("<Q", data, 32)[0] != MEDIA or
            zlib.crc32(data[:44] + bytes(4) + data[48:]) != struct.unpack_from("<I", data, 44)[0]):
        raise ValueError("Invalid 64 GB LwVM header or checksum.")
    return data


def read(fd, offset):
    data = os.pread(fd, BLOCK, offset)
    if len(data) != BLOCK:
        raise ValueError("Short read of recovery media.")
    return data


def storage(marker=FENCE_MARKER, sys_block=SYS_BLOCK):
    """Return the marker-bound whole disk and every settled LwVM child."""
    devices = sorted(p for p in sys_block.glob("applesftl*") if (p / "dev").is_file())
    disks = [p for p in devices if re.fullmatch(r"applesftl[0-9]+", p.name) and
             not (p / "partition").exists()]
    if len(disks) != 1:
        raise ValueError("Expected one whole applesftl disk in recovery.")
    disk = disks[0]
    pattern = re.compile(re.escape(disk.name) + r"p[0-9]+")
    children = [p for p in devices if pattern.fullmatch(p.name) and (p / "partition").is_file()]
    if len(children) < 2 or len(devices) != len(children) + 1:
        raise ValueError("The applesftl partition children are incomplete or ambiguous.")
    try:
        lines = marker.read_text().splitlines()
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError("The boot storage fence marker is missing.") from error
    expected = ["resize-hfs.p105-storage-fence.v1", "whole=" + disk.name]
    expected.extend("node=" + p.name for p in [disk, *children])
    if lines != expected:
        raise ValueError("The live applesftl nodes differ from the boot storage fence.")
    return disk, [disk, *children]


def require_idle(nodes, mountinfo=MOUNTINFO):
    try:
        mounted = {line.split()[2] for line in mountinfo.read_text().splitlines()
                   if len(line.split()) >= 3}
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError("Could not inspect recovery mounts.") from error
    for node in nodes:
        dev = (node / "dev").read_text().strip()
        if not re.fullmatch(r"[0-9]+:[0-9]+", dev):
            raise ValueError("Invalid applesftl device number.")
        if dev in mounted:
            raise ValueError("Internal storage must remain unmounted in recovery.")
        holders = node / "holders"
        if not holders.is_dir() or any(holders.iterdir()):
            raise ValueError("Internal storage has an active holder.")


def require_fenced(nodes):
    if any((node / "ro").read_text().strip() != "1" for node in nodes):
        raise ValueError("Every internal block node must start read-only.")


def open_node(node, flags, dev_root=DEV_ROOT):
    fd = os.open(dev_root / node.name,
                 flags | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        major, minor = map(int, (node / "dev").read_text().strip().split(":"))
        if not stat.S_ISBLK(st.st_mode) or st.st_rdev != os.makedev(major, minor):
            raise ValueError("The opened recovery node differs from sysfs.")
    except Exception:
        os.close(fd)
        raise
    return fd


def require_whole(fd, disk, read_only):
    size_request = 0x80001272 | (struct.calcsize("P") << 16)  # BLKGETSIZE64 encodes sizeof(size_t).
    size = struct.unpack("=Q", fcntl.ioctl(fd, size_request, bytes(8)))[0]
    if size != MEDIA or int((disk / "size").read_text()) * 512 != MEDIA:
        raise ValueError("The live provider differs from the 64 GB disk.")
    ioctl_ro = struct.unpack("=I", fcntl.ioctl(fd, BLKROGET, bytes(4)))[0]
    sysfs_ro = (disk / "ro").read_text().strip()
    if ioctl_ro not in (0, 1) or sysfs_ro != str(ioctl_ro) or bool(ioctl_ro) != read_only:
        raise ValueError("The whole-disk storage fence differs from the requested state.")


def set_read_only(fd, disk, value):
    fcntl.ioctl(fd, BLKROSET, struct.pack("=I", int(value)))
    observed = struct.unpack("=I", fcntl.ioctl(fd, BLKROGET, bytes(4)))[0]
    if observed != int(value) or (disk / "ro").read_text().strip() != str(int(value)):
        raise ValueError("The whole-disk storage fence did not change state.")


def restore_fence(control, expected_disk):
    """Raise the parent fence first, then explicitly fence every current child."""
    set_read_only(control, expected_disk, True)
    disk, nodes = storage()
    if disk.name != expected_disk.name:
        raise ValueError("The whole applesftl disk changed during apply.")
    for node in nodes[1:]:
        fd = open_node(node, os.O_RDONLY)
        try:
            fcntl.ioctl(fd, BLKROSET, struct.pack("=I", 1))
        finally:
            os.close(fd)
    require_fenced(nodes)
    require_idle(nodes)


def transaction(fd, request, action, flush):
    # The host has independently rebuilt the proposal, run native fsck, and
    # bound these witness blocks to the raw medium on the unmounted iPad.
    before, after = header(request["before"]), header(request["after"])
    if before[16:32] != after[16:32] or before == after:
        raise ValueError("The proposed pair must change this disk.")
    pair = read(fd, 0), read(fd, BACKUP)
    hashes = [digest(copy) for copy in pair]
    if action == "inspect":
        state = "proposed" if pair == (after, after) else "original" if pair == (before, before) else "mixed"
        return {"pair": state, "headerSHA256": hashes}
    if action not in ("preflight", "apply"):
        raise ValueError("Unknown recovery action.")
    if pair != (before, before):
        raise ValueError("The live copies differ from the reviewed preimage.")
    anchors = request["anchors"]
    if not 2 <= len(anchors) <= 3:
        raise ValueError("The unmounted HFS metadata witnesses are missing.")
    for key, value in anchors.items():
        off = int(key)
        if off % BLOCK or not BACKUP < off <= MEDIA-BLOCK or digest(read(fd, off)) != value:
            raise ValueError("Data changed since the unmounted HFS check.")
    if action == "preflight":
        return {"pair": "original", "headerSHA256": hashes, "witnessesMatch": True}
    for offset in (BACKUP, 0):
        if os.pwrite(fd, after, offset) != BLOCK:
            raise ValueError("Short partition write. Check the saved intent and both copies.")
        os.fsync(fd)
        flush(fd)
        if read(fd, offset) != after:
            raise ValueError("Partition copy readback failed. Check the existing transaction.")
    if (read(fd, 0), read(fd, BACKUP)) != (after, after):
        raise ValueError("The committed pair disagrees.")
    return {"pair": "proposed", "headerSHA256": [digest(after)] * 2}


def execute(disk, nodes, request, action):
    """Run one checked action; only apply may lower the whole-disk fence."""
    require_idle(nodes)
    require_fenced(nodes)
    # Keep a non-exclusive control reference during apply so a separately
    # exclusive writer can claim the disk after the read-only validation.
    control_flags = os.O_RDONLY if action == "apply" else os.O_RDONLY | os.O_EXCL
    control = open_node(disk, control_flags)
    try:
        require_whole(control, disk, True)
        if action != "apply":
            return transaction(control, request, action, lambda _fd: None)

        # Validate both copies and all native-fsck witnesses while every node
        # remains read-only. The write descriptor repeats the same validation.
        transaction(control, request, "preflight", lambda _fd: None)
        lowered = True
        try:
            set_read_only(control, disk, False)
            try:
                require_fenced(nodes[1:])
            except ValueError as error:
                raise ValueError("A partition fence changed with the whole disk.") from error
            require_idle(nodes)
            writer = open_node(disk, os.O_RDWR | os.O_EXCL)
            try:
                require_whole(writer, disk, False)
                result = transaction(writer, request, "apply",
                                     lambda fd: fcntl.ioctl(fd, BLKFLSBUF))
                fcntl.ioctl(writer, BLKRRPART)
                return result
            finally:
                os.close(writer)
        finally:
            if lowered:
                restore_fence(control, disk)
    finally:
        os.close(control)


def main():
    if sys.platform != "linux" or os.geteuid() != 0:
        raise ValueError("Run the media check as root in the P105 Linux recovery environment.")
    if b"apple,p105ap" not in Path("/proc/device-tree/compatible").read_bytes().split(b"\0"):
        raise ValueError("This recovery command requires apple,p105ap.")
    payload = sys.stdin.buffer.read(32769)
    if len(payload) > 32768:
        raise ValueError("Oversized recovery request.")
    request = json.loads(payload)
    action = request["action"]
    if action not in ("inspect", "preflight", "apply"):
        raise ValueError("Unknown recovery action.")
    disk, nodes = storage()
    print(json.dumps(execute(disk, nodes, request, action)))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as error:
        sys.exit("resize-hfs recovery: " + str(error))
