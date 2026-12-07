# SPDX-License-Identifier: MIT
"""One offline LwVM table transaction on the 64 GB P105 Linux block provider."""
import base64
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import sys
import time
import zlib

BLOCK = 4096
MEDIA = 64_000_000_000
BACKUP = (64 << 20) - BLOCK
MAGIC = bytes.fromhex("6a9088cf8afd630ae351e24887e0b98b")
SYS_BLOCK = Path("/sys/class/block")
DEV_ROOT = Path("/dev")
MOUNTINFO = Path("/proc/self/mountinfo")
FENCE_MARKER = Path("/run/orchard/storage-ready")
FENCE_ASSET = Path("/install/storage-fence")
ORCHARD_RECOVERY_REVISION = "e34252259221c1cb423a72059c8597971bf7b2fa"
STORAGE_FENCE_SHA256 = "8def6de97efdd687479b974ebe7998c6697a565d1de083cf21c3ae23a076f9a7"
BLKROSET = 0x125D
BLKROGET = 0x125E
BLKRRPART = 0x125F
APPLE_SFTL_LWVM_UPDATE_ABI_VERSION = 1
APPLE_SFTL_LWVM_HEADER_BYTES = BLOCK
APPLE_SFTL_LWVM_UPDATE_BYTES = BLOCK * 2
APPLE_SFTL_LWVM_TRANSITION_IOS_DATA_TO_LINUX_P3 = 1 << 0
APPLE_SFTL_LWVM_TRANSITION_LINUX_P3_TO_XBOOTLDR_P4 = 1 << 1
APPLE_SFTL_LWVM_CAP_PROGRAM_READY = 1 << 0
APPLE_SFTL_LWVM_CAP_JOURNAL_READY = 1 << 1
APPLE_SFTL_LWVM_CAP_HEADERS_READABLE = 1 << 2
APPLE_SFTL_LWVM_CAP_HEADERS_IDENTICAL = 1 << 3
APPLE_SFTL_LWVM_CAP_HEADERS_VALID = 1 << 4
APPLE_SFTL_LWVM_CAP_UPDATE_AVAILABLE = 1 << 5
APPLE_SFTL_LWVM_CAP_HEADERS_SAME_MEDIA = 1 << 6
APPLE_SFTL_LWVM_CAP_UPDATE_CONSUMED = 1 << 7
APPLE_SFTL_IOC_GET_LWVM_UPDATE_CAPS = 0x8040F700
APPLE_SFTL_IOC_UPDATE_LWVM = 0x4010F701
CAPS_STRUCT = struct.Struct("=16I")
UPDATE_ENVELOPE_STRUCT = struct.Struct("=QII")
KNOWN_TRANSITIONS = (APPLE_SFTL_LWVM_TRANSITION_IOS_DATA_TO_LINUX_P3 |
                     APPLE_SFTL_LWVM_TRANSITION_LINUX_P3_TO_XBOOTLDR_P4)
READY_FLAGS = (APPLE_SFTL_LWVM_CAP_PROGRAM_READY |
               APPLE_SFTL_LWVM_CAP_JOURNAL_READY |
               APPLE_SFTL_LWVM_CAP_HEADERS_READABLE |
               APPLE_SFTL_LWVM_CAP_HEADERS_VALID |
               APPLE_SFTL_LWVM_CAP_HEADERS_SAME_MEDIA)
KNOWN_CAPABILITY_FLAGS = (READY_FLAGS | APPLE_SFTL_LWVM_CAP_HEADERS_IDENTICAL |
                          APPLE_SFTL_LWVM_CAP_UPDATE_AVAILABLE |
                          APPLE_SFTL_LWVM_CAP_UPDATE_CONSUMED)


class UpdateDispatchError(RuntimeError):
    def __init__(self, number, reason):
        super().__init__(reason)
        self.errno = number
        self.reason = reason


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


def checked_marker(marker=FENCE_MARKER, expected_uid=0):
    """Read the protected Orchard fence marker from one fixed descriptor."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(marker, flags)
    except OSError as error:
        raise ValueError("The Orchard storage-ready marker is missing or unsafe.") from error
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != expected_uid or
                stat.S_IMODE(before.st_mode) != 0o644 or before.st_nlink != 1 or
                before.st_size != len(b"ready\n")):
            raise ValueError("The Orchard storage-ready marker metadata is invalid.")
        raw = os.read(fd, len(b"ready\n") + 1)
        after = os.fstat(fd)
        try:
            current = marker.lstat()
        except OSError as error:
            raise ValueError("The Orchard storage-ready marker changed during admission.") from error
        identity = lambda info: (info.st_dev, info.st_ino, info.st_uid,
                                 stat.S_IMODE(info.st_mode), info.st_nlink, info.st_size,
                                 info.st_mtime_ns, info.st_ctime_ns)
        if raw != b"ready\n" or identity(before) != identity(after) or identity(after) != identity(current):
            raise ValueError("The Orchard storage-ready marker changed during admission.")
        return digest(raw)
    finally:
        os.close(fd)


def checked_fence_asset(path=FENCE_ASSET, expected_uid=0,
                        expected_sha256=STORAGE_FENCE_SHA256):
    """Bind this boot to the exact qualified Orchard storage-fence asset."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        raise ValueError("The Orchard storage-fence asset is missing or unsafe.") from error
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != expected_uid or
                stat.S_IMODE(before.st_mode) != 0o755 or before.st_nlink != 1 or
                not 0 < before.st_size <= 65536 or
                not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)):
            raise ValueError("The Orchard storage-fence asset metadata is invalid.")
        raw = os.read(fd, 65537)
        after = os.fstat(fd)
        try:
            current = path.lstat()
        except OSError as error:
            raise ValueError("The Orchard storage-fence asset changed during admission.") from error
        identity = lambda info: (info.st_dev, info.st_ino, info.st_uid,
                                 stat.S_IMODE(info.st_mode), info.st_nlink, info.st_size,
                                 info.st_mtime_ns, info.st_ctime_ns)
        observed_sha256 = digest(raw)
        if (len(raw) != before.st_size or observed_sha256 != expected_sha256 or
                identity(before) != identity(after) or identity(after) != identity(current)):
            raise ValueError("The Orchard storage-fence asset changed during admission.")
        return observed_sha256
    finally:
        os.close(fd)


def node_inventory(nodes):
    result = []
    for node in nodes:
        try:
            number = (node / "dev").read_text().strip()
            partition = ((node / "partition").read_text().strip()
                         if (node / "partition").exists() else None)
        except (OSError, UnicodeDecodeError) as error:
            raise ValueError("Could not inspect the live applesftl inventory.") from error
        if not re.fullmatch(r"[0-9]+:[0-9]+", number):
            raise ValueError("Invalid applesftl device number.")
        if partition is not None and (not re.fullmatch(r"[1-9][0-9]*", partition) or
                                      int(partition) <= 0):
            raise ValueError("Invalid applesftl partition number.")
        result.append((node.name, number, partition))
    return tuple(result)


def enumerate_storage(sys_block=SYS_BLOCK):
    devices = sorted(p for p in sys_block.glob("applesftl*") if (p / "dev").is_file())
    disks = [p for p in devices if re.fullmatch(r"applesftl[0-9]+", p.name) and
             not (p / "partition").exists()]
    if len(disks) != 1 or disks[0].name != "applesftl0":
        raise ValueError("Expected the boot-fenced applesftl0 disk in recovery.")
    disk = disks[0]
    pattern = re.compile(re.escape(disk.name) + r"p[0-9]+")
    children = [p for p in devices if pattern.fullmatch(p.name) and (p / "partition").is_file()]
    if len(children) < 2 or len(devices) != len(children) + 1:
        raise ValueError("The applesftl partition children are incomplete or ambiguous.")
    nodes = [disk, *children]
    node_inventory(nodes)
    return disk, nodes


def storage(marker=FENCE_MARKER, sys_block=SYS_BLOCK, marker_uid=0,
            fence_asset=FENCE_ASSET, asset_uid=0, fence_sha256=STORAGE_FENCE_SHA256):
    """Return the live SFTL disk after admitting Orchard's protected fence."""
    checked_fence_asset(fence_asset, asset_uid, fence_sha256)
    checked_marker(marker, marker_uid)
    return enumerate_storage(sys_block)


def require_live_nodes(disk, nodes, expected_inventory):
    current_disk, current_nodes = enumerate_storage(disk.parent)
    if (current_disk.name != disk.name or node_inventory(current_nodes) != expected_inventory):
        raise ValueError("The live applesftl nodes changed after storage admission.")
    return current_disk, current_nodes


def inventory_evidence(nodes):
    result = []
    for node, (name, dev, partition) in zip(nodes, node_inventory(nodes)):
        start = size = None
        if partition is not None:
            try:
                raw_start = (node / "start").read_text().strip()
                raw_size = (node / "size").read_text().strip()
            except (OSError, UnicodeDecodeError) as error:
                raise ValueError("Could not record the live partition geometry.") from error
            if not re.fullmatch(r"[0-9]+", raw_start) or not re.fullmatch(r"[0-9]+", raw_size):
                raise ValueError("The live partition geometry is invalid.")
            start, size = int(raw_start), int(raw_size)
        result.append({"name": name, "dev": dev,
                       "partition": int(partition) if partition else None,
                       "start": start, "size": size})
    return result


def require_inventory_shape(nodes, updated):
    expected = [("applesftl0", None), ("applesftl0p1", "1"),
                ("applesftl0p2", "2")]
    if updated:
        expected.append(("applesftl0p3", "3"))
    observed = [(name, partition) for name, _dev, partition in node_inventory(nodes)]
    if observed != expected:
        state = "updated" if updated else "original"
        raise ValueError(f"The live applesftl inventory is not the exact {state} P105 layout.")


def require_partition_geometry(nodes, updated):
    expected = {
        "applesftl0p1": (48, 5_305_000),
        "applesftl0p2": (5_305_048, 83_886_080 if updated else 118_558_040),
    }
    if updated:
        expected["applesftl0p3"] = (89_191_128, 34_671_960)
    for node in nodes[1:]:
        if node.name not in expected:
            raise ValueError("The live P105 partition geometry is ambiguous.")
        try:
            start = (node / "start").read_text().strip()
            size = (node / "size").read_text().strip()
        except (OSError, UnicodeDecodeError) as error:
            raise ValueError("Could not inspect the live P105 partition geometry.") from error
        if (not re.fullmatch(r"[0-9]+", start) or not re.fullmatch(r"[0-9]+", size) or
                (int(start), int(size)) != expected[node.name]):
            raise ValueError("The live P105 partition geometry differs from the reviewed table.")


def require_updated_inventory(disk, original_inventory):
    current_disk, current_nodes = enumerate_storage(disk.parent)
    current = node_inventory(current_nodes)
    if current_disk.name != "applesftl0":
        raise ValueError("The whole applesftl disk changed during update.")
    require_inventory_shape(current_nodes, True)
    require_partition_geometry(current_nodes, True)
    if len(original_inventory) != 3 or current[:3] != original_inventory:
        raise ValueError("An existing applesftl node changed during update.")
    devs = [entry[1] for entry in current]
    if len(set(devs)) != len(devs):
        raise ValueError("The updated applesftl device numbers are ambiguous.")
    return current_disk, current_nodes


def wait_updated_inventory(disk, original_inventory, dev_root=DEV_ROOT,
                           timeout_seconds=2.0, poll_seconds=0.02):
    """Wait only for the exact post-reread nodes and their device files."""
    expected_names = {"applesftl0", "applesftl0p1", "applesftl0p2", "applesftl0p3"}
    deadline = time.monotonic() + timeout_seconds
    while True:
        observed = {path.name for path in disk.parent.glob("applesftl*")
                    if (path / "dev").is_file()}
        if not observed.issubset(expected_names):
            raise ValueError("An unexpected applesftl node appeared after the table update.")
        if observed == expected_names:
            current_disk, current_nodes = require_updated_inventory(disk, original_inventory)
            if all((dev_root / node.name).exists() for node in current_nodes):
                return current_disk, current_nodes
        elif not {"applesftl0", "applesftl0p1", "applesftl0p2"}.issubset(observed):
            raise ValueError("An existing applesftl node disappeared after the table update.")
        if time.monotonic() >= deadline:
            raise ValueError("The exact post-update applesftl inventory was not published in time.")
        time.sleep(poll_seconds)


def require_idle(nodes, mountinfo=MOUNTINFO):
    try:
        rows = [line.split() for line in mountinfo.read_text().splitlines()]
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError("Could not inspect recovery mounts.") from error
    if not rows or any(len(row) < 10 or not re.fullmatch(r"[0-9]+:[0-9]+", row[2])
                       for row in rows):
        raise ValueError("The recovery mount table is invalid.")
    mounted = {row[2] for row in rows}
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


def update_request_sha256(before, after):
    return digest(b"resize-hfs/apple-sftl-lwvm-update/1\0" + before + after)


def capability_sha256(raw):
    return digest(b"resize-hfs/apple-sftl-lwvm-caps/1\0" + raw)


def raw_ioctl(fd, command, argument):
    """Issue one libc ioctl call. Mutation callers must never inherit EINTR retry."""
    libc = ctypes.CDLL(None, use_errno=True)
    ioctl = libc.ioctl
    ioctl.argtypes = (ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p)
    ioctl.restype = ctypes.c_int
    ctypes.set_errno(0)
    result = ioctl(fd, command, ctypes.c_void_p(argument))
    if result != 0:
        number = ctypes.get_errno() or errno.EIO
        raise OSError(number, os.strerror(number))
    return result


def relaxed_update_capabilities(fd):
    """Bind a structurally valid caps snapshot, including fault-state flags."""
    raw = bytearray(CAPS_STRUCT.size)
    returned = fcntl.ioctl(fd, APPLE_SFTL_IOC_GET_LWVM_UPDATE_CAPS, raw, True)
    if type(returned) is not int or returned != 0:
        raise ValueError("The apple-sftl capability query returned an invalid result.")
    values = CAPS_STRUCT.unpack(raw)
    (abi, struct_bytes, header_bytes, request_bytes, logical_block_bytes,
     primary_lba, backup_lba, transitions, flags, *reserved) = values
    if (abi != APPLE_SFTL_LWVM_UPDATE_ABI_VERSION or struct_bytes != CAPS_STRUCT.size or
            header_bytes != APPLE_SFTL_LWVM_HEADER_BYTES or
            request_bytes != APPLE_SFTL_LWVM_UPDATE_BYTES or logical_block_bytes != BLOCK or
            primary_lba != 0 or backup_lba != BACKUP // BLOCK or
            transitions != KNOWN_TRANSITIONS or flags & ~KNOWN_CAPABILITY_FLAGS or
            any(reserved)):
        raise ValueError("The apple-sftl LwVM updater capability is unavailable or incompatible.")
    record = {
        "abiVersion": abi,
        "structBytes": struct_bytes,
        "headerBytes": header_bytes,
        "requestBytes": request_bytes,
        "logicalBlockBytes": logical_block_bytes,
        "primaryLBA": primary_lba,
        "backupLBA": backup_lba,
        "supportedTransitions": transitions,
        "flags": flags,
    }
    issues = []
    if (flags & READY_FLAGS) != READY_FLAGS:
        issues.append("caps-not-ready")
    if bool(flags & APPLE_SFTL_LWVM_CAP_UPDATE_AVAILABLE) == bool(
            flags & APPLE_SFTL_LWVM_CAP_UPDATE_CONSUMED):
        issues.append("caps-state-ambiguous")
    return record, capability_sha256(bytes(raw)), issues


def update_capabilities(fd, state, require_identical):
    """Read and validate the fixed apple-sftl LwVM updater capability ABI."""
    record, record_sha256, issues = relaxed_update_capabilities(fd)
    flags = record["flags"]
    available = bool(flags & APPLE_SFTL_LWVM_CAP_UPDATE_AVAILABLE)
    consumed = bool(flags & APPLE_SFTL_LWVM_CAP_UPDATE_CONSUMED)
    if (state not in {"available", "consumed", "inspect"} or issues or
            (state == "available" and not available) or
            (state == "consumed" and not consumed) or
            (require_identical and not flags & APPLE_SFTL_LWVM_CAP_HEADERS_IDENTICAL)):
        raise ValueError("The apple-sftl LwVM updater capability is unavailable or incompatible.")
    return record, record_sha256


def dispatch_update(fd, before, after):
    """Issue the one allowed kernel mutation without retrying any outcome."""
    if len(before) != BLOCK or len(after) != BLOCK:
        raise ValueError("The apple-sftl LwVM update requires two exact headers.")
    expected = before + after
    payload = (ctypes.c_ubyte * len(expected)).from_buffer_copy(expected)
    envelope = bytearray(UPDATE_ENVELOPE_STRUCT.pack(
        ctypes.addressof(payload), len(expected), 0))
    envelope_buffer = (ctypes.c_ubyte * len(envelope)).from_buffer(envelope)
    admitted_envelope = bytes(envelope)
    try:
        returned = raw_ioctl(fd, APPLE_SFTL_IOC_UPDATE_LWVM,
                             ctypes.addressof(envelope_buffer))
    except OSError as error:
        number = error.errno if isinstance(error.errno, int) and error.errno > 0 else errno.EIO
        raise UpdateDispatchError(number, "ioctl-error") from error
    if (type(returned) is not int or returned != 0 or bytes(payload) != expected or
            bytes(envelope) != admitted_envelope):
        raise UpdateDispatchError(None, "reply-integrity")
    return update_request_sha256(before, after)


def set_read_only(fd, disk, value):
    fcntl.ioctl(fd, BLKROSET, struct.pack("=I", int(value)))
    observed = struct.unpack("=I", fcntl.ioctl(fd, BLKROGET, bytes(4)))[0]
    if observed != int(value) or (disk / "ro").read_text().strip() != str(int(value)):
        raise ValueError("The whole-disk storage fence did not change state.")


def latch_children_read_only(nodes):
    """Set every recreated child-local latch before reporting any failure."""
    failures = []
    for node in nodes[1:]:
        descriptor = None
        try:
            descriptor = open_node(node, os.O_RDONLY)
            set_read_only(descriptor, node, True)
        except Exception as error:
            failures.append(error)
        finally:
            if descriptor is not None:
                os.close(descriptor)
    try:
        require_fenced(nodes[1:])
    except Exception as error:
        failures.append(error)
    if failures:
        raise ValueError("The recovery could not latch every current partition read-only.") from failures[0]


def restore_fence(control, expected_disk, expected_inventory, marker=FENCE_MARKER,
                  marker_uid=0, fence_asset=FENCE_ASSET, asset_uid=0,
                  fence_sha256=STORAGE_FENCE_SHA256):
    """Fence each child while its local flag is visible, then fence the parent."""
    failures = []
    try:
        require_whole(control, expected_disk, False)
    except Exception as error:
        failures.append(error)
    nodes = sorted(p for p in expected_disk.parent.glob("applesftl*")
                   if (p / "dev").is_file())
    if not nodes:
        failures.append(ValueError("No live applesftl nodes remain for refence."))
    try:
        latch_children_read_only(nodes)
    except Exception as error:
        failures.append(error)
    try:
        disk, exact_nodes = enumerate_storage(expected_disk.parent)
        before_parent_inventory = node_inventory(exact_nodes)
        if before_parent_inventory[0] != expected_inventory[0]:
            raise ValueError("The whole applesftl disk changed during apply.")
        require_live_nodes(disk, exact_nodes, before_parent_inventory)
    except Exception as error:
        failures.append(error)
        before_parent_inventory = None
    try:
        set_read_only(control, expected_disk, True)
        require_whole(control, expected_disk, True)
    except Exception as error:
        failures.append(error)
    try:
        disk, final_nodes = enumerate_storage(expected_disk.parent)
        final_inventory = node_inventory(final_nodes)
        if (final_inventory[0] != expected_inventory[0] or
                before_parent_inventory is None or final_inventory != before_parent_inventory):
            raise ValueError("The applesftl inventory changed during refence.")
        require_fenced(final_nodes)
        require_idle(final_nodes)
        require_live_nodes(disk, final_nodes, final_inventory)
    except Exception as error:
        failures.append(error)
    try:
        checked_fence_asset(fence_asset, asset_uid, fence_sha256)
        checked_marker(marker, marker_uid)
    except Exception as error:
        failures.append(error)
    if failures:
        raise ValueError("The recovery could not refence every current storage node.") from failures[0]


def qualified(result, observed_fence_sha256, capabilities, capabilities_sha256,
              request_sha256, inventory, nodes):
    if not isinstance(result, dict):
        raise ValueError("The recovery result is invalid.")
    reserved = {"orchardRecoveryRevision", "storageFenceSHA256", "updateCapabilities",
                "updateCapabilitiesSHA256", "updateRequestSHA256", "provider",
                "inventory"}
    if reserved.intersection(result):
        raise ValueError("The recovery result contains reserved qualification fields.")
    if observed_fence_sha256 != STORAGE_FENCE_SHA256:
        raise ValueError("The observed storage-fence hash is unqualified.")
    return {**result, "orchardRecoveryRevision": ORCHARD_RECOVERY_REVISION,
            "storageFenceSHA256": observed_fence_sha256,
            "updateCapabilities": capabilities,
            "updateCapabilitiesSHA256": capabilities_sha256,
            "updateRequestSHA256": request_sha256,
            "provider": {"name": inventory[0][0], "dev": inventory[0][1]},
            "inventory": inventory_evidence(nodes)}


def update_failure_result(control, disk, nodes, before, after, error,
                          admitted_capabilities_sha256, observed_fence_sha256,
                          request_sha256, inventory, marker, marker_uid,
                          fence_asset, asset_uid, fence_sha256):
    """Capture bounded read-only evidence after one failed UPDATE dispatch."""
    issues = []
    capabilities = capabilities_sha256 = None
    try:
        capabilities, capabilities_sha256, capability_issues = relaxed_update_capabilities(control)
        issues.extend(capability_issues)
    except Exception:
        issues.append("caps-unavailable")
    copies = []
    hashes = []
    for offset, label in ((0, "primary"), (BACKUP, "backup")):
        try:
            value = read(control, offset)
        except Exception:
            value = None
            issues.append(label + "-unreadable")
        copies.append(value)
        hashes.append(digest(value) if value is not None else None)
    pair = "unreadable"
    if all(value is not None for value in copies):
        pair = ("original" if tuple(copies) == (before, before) else
                "proposed" if tuple(copies) == (after, after) else
                "before-after" if tuple(copies) == (before, after) else
                "after-before" if tuple(copies) == (after, before) else "other")
    part0_read_only = False
    try:
        require_whole(control, disk, True)
        part0_read_only = True
    except Exception:
        issues.append("part0-read-only-unverified")
    observed_inventory = None
    try:
        require_live_nodes(disk, nodes, inventory)
        require_fenced(nodes)
        require_idle(nodes)
        observed_inventory = inventory_evidence(nodes)
    except Exception:
        issues.append("storage-state-unverified")
    try:
        if checked_fence_asset(fence_asset, asset_uid, fence_sha256) != observed_fence_sha256:
            raise ValueError("changed fence")
    except Exception:
        issues.append("fence-asset-unverified")
    try:
        checked_marker(marker, marker_uid)
    except Exception:
        issues.append("storage-marker-unverified")
    flags = capabilities.get("flags") if isinstance(capabilities, dict) else None
    number = error.errno if isinstance(error.errno, int) and error.errno > 0 else None
    return {"pair": pair, "headerSHA256": hashes,
            "orchardRecoveryRevision": ORCHARD_RECOVERY_REVISION,
            "storageFenceSHA256": observed_fence_sha256,
            "updateCapabilities": capabilities,
            "updateCapabilitiesSHA256": capabilities_sha256,
            "updateRequestSHA256": request_sha256,
            "provider": {"name": inventory[0][0], "dev": inventory[0][1]},
            "inventory": observed_inventory,
            "kernelUpdate": {
                "ioctl": "APPLE_SFTL_IOC_UPDATE_LWVM",
                "ioctlNumber": APPLE_SFTL_IOC_UPDATE_LWVM,
                "dispatchCount": 1,
                "outcome": "inspection-required",
                "errno": number,
                "dispatchError": error.reason,
                "requestSHA256": request_sha256,
                "admittedCapabilitiesSHA256": admitted_capabilities_sha256,
                "postErrorCapabilitiesSHA256": capabilities_sha256,
                "available": (bool(flags & APPLE_SFTL_LWVM_CAP_UPDATE_AVAILABLE)
                              if isinstance(flags, int) else None),
                "consumed": (bool(flags & APPLE_SFTL_LWVM_CAP_UPDATE_CONSUMED)
                             if isinstance(flags, int) else None),
                "pair": pair,
                "headerSHA256": hashes,
                "part0ReadOnly": part0_read_only,
                "inspectionErrors": sorted(set(issues)),
            }}


def transaction(fd, request, action):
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
    if action != "preflight":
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
    return {"pair": "original", "headerSHA256": hashes, "witnessesMatch": True}


def execute(disk, nodes, request, action, marker=FENCE_MARKER, marker_uid=0,
            fence_asset=FENCE_ASSET, asset_uid=0, fence_sha256=STORAGE_FENCE_SHA256):
    """Run one checked action while the ordinary block interface stays fenced."""
    observed_fence_sha256 = checked_fence_asset(fence_asset, asset_uid, fence_sha256)
    checked_marker(marker, marker_uid)
    expected_inventory = node_inventory(nodes)
    require_live_nodes(disk, nodes, expected_inventory)
    require_idle(nodes)
    require_fenced(nodes)
    control = open_node(disk, os.O_RDONLY | os.O_EXCL)
    try:
        set_read_only(control, disk, True)
        require_whole(control, disk, True)
        before, after = header(request["before"]), header(request["after"])
        request_sha256 = update_request_sha256(before, after)
        capability_state = "inspect" if action == "inspect" else "available"
        capabilities, capabilities_sha = update_capabilities(
            control, capability_state, action != "inspect")
        if action != "apply":
            result = transaction(control, request, action)
            if result["pair"] == "original":
                require_inventory_shape(nodes, False)
                require_partition_geometry(nodes, False)
            elif result["pair"] == "proposed":
                require_inventory_shape(nodes, True)
                require_partition_geometry(nodes, True)
            require_live_nodes(disk, nodes, expected_inventory)
            require_fenced(nodes)
            require_idle(nodes)
            return qualified(result, observed_fence_sha256, capabilities,
                             capabilities_sha, request_sha256, expected_inventory, nodes)

        # Validate both copies, the exact original inventory and every HFS
        # witness before entering the kernel's one-shot update boundary.
        result = transaction(control, request, "preflight")
        require_inventory_shape(nodes, False)
        require_partition_geometry(nodes, False)
        current_fence_sha256 = checked_fence_asset(fence_asset, asset_uid, fence_sha256)
        if current_fence_sha256 != observed_fence_sha256:
            raise ValueError("The Orchard storage-fence asset changed before apply.")
        checked_marker(marker, marker_uid)
        require_live_nodes(disk, nodes, expected_inventory)
        require_fenced(nodes)
        require_idle(nodes)
        set_read_only(control, disk, True)
        require_whole(control, disk, True)
        final_capabilities, final_capabilities_sha = update_capabilities(
            control, "available", True)
        if (final_capabilities != capabilities or
                final_capabilities_sha != capabilities_sha):
            raise ValueError("The apple-sftl LwVM updater capability changed before dispatch.")
        expected_update = request.get("expectedUpdate")
        expected_provider = {"name": expected_inventory[0][0], "dev": expected_inventory[0][1]}
        if (not isinstance(expected_update, dict) or
                set(expected_update) != {"capabilitiesSHA256", "provider"} or
                expected_update.get("capabilitiesSHA256") != capabilities_sha or
                expected_update.get("provider") != expected_provider):
            raise ValueError("The live apple-sftl updater differs from the admitted preflight.")
        try:
            dispatched_sha = dispatch_update(control, before, after)
        except UpdateDispatchError as error:
            return update_failure_result(
                control, disk, nodes, before, after, error,
                final_capabilities_sha, observed_fence_sha256, request_sha256,
                expected_inventory, marker, marker_uid, fence_asset, asset_uid,
                fence_sha256)
        try:
            if dispatched_sha != request_sha256:
                raise ValueError("The dispatched LwVM request differs from the reviewed request.")
            pair = read(control, 0), read(control, BACKUP)
            if pair != (after, after):
                raise ValueError("The kernel update did not return the approved header pair.")
            completed_capabilities, completed_capabilities_sha = update_capabilities(
                control, "consumed", True)
            reread = fcntl.ioctl(control, BLKRRPART)
            if type(reread) is not int or reread != 0:
                raise ValueError("The kernel did not reread the updated LwVM table.")
            current_disk, current_nodes = wait_updated_inventory(disk, expected_inventory)
            latch_children_read_only(current_nodes)
            require_fenced(current_nodes)
            require_idle(current_nodes)
            require_live_nodes(current_disk, current_nodes, node_inventory(current_nodes))
            if checked_fence_asset(fence_asset, asset_uid, fence_sha256) != observed_fence_sha256:
                raise ValueError("The Orchard storage-fence asset changed after update.")
            checked_marker(marker, marker_uid)
            final_inventory = node_inventory(current_nodes)
            result = {"pair": "proposed", "headerSHA256": [digest(after)] * 2,
                      "witnessesMatch": True,
                      "kernelUpdate": {"ioctl": "APPLE_SFTL_IOC_UPDATE_LWVM",
                                       "ioctlNumber": APPLE_SFTL_IOC_UPDATE_LWVM,
                                       "dispatchCount": 1,
                                       "requestSHA256": request_sha256,
                                       "admittedCapabilitiesSHA256": final_capabilities_sha,
                                       "completedCapabilitiesSHA256": completed_capabilities_sha,
                                       "consumed": True,
                                       "partitionReread": True,
                                       "fenceVerified": True}}
            return qualified(result, observed_fence_sha256, completed_capabilities,
                             completed_capabilities_sha, request_sha256, final_inventory,
                             current_nodes)
        except Exception as error:
            number = (error.errno if isinstance(error, OSError) and
                      isinstance(error.errno, int) and error.errno > 0 else None)
            return update_failure_result(
                control, disk, nodes, before, after,
                UpdateDispatchError(number, "post-dispatch-error"),
                final_capabilities_sha, observed_fence_sha256, request_sha256,
                expected_inventory, marker, marker_uid, fence_asset, asset_uid,
                fence_sha256)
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
