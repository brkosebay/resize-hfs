# SPDX-License-Identifier: MIT
"""Bind two mounted P105 slices to the media in an ioreg IOService archive."""

import plistlib
import re
from collections import Counter
from dataclasses import dataclass
from typing import Optional
from uuid import UUID
from xml.parsers.expat import ExpatError


BLOCK = 4096
MAX64 = (1 << 64) - 1
DISK = re.compile(r"disk[0-9]+(?:s[0-9]+)*", re.ASCII)
MOUNT_DEVICE = re.compile(r"/dev/(disk[0-9]+(?:s[0-9]+)+)", re.ASCII)


@dataclass(frozen=True)
class Media:
    bsd_name: str
    bsd_major: int
    bsd_minor: int
    bsd_unit: int
    registry_id: int
    base: int
    provider_bytes: int
    partition_id: Optional[int]
    uuid: Optional[str]
    filesystem_bytes: Optional[int]


@dataclass(frozen=True)
class Providers:
    whole: Media
    container: Media
    system: Media
    data: Media


def _integer(entry, key, low=0, high=MAX64):
    value = entry.get(key)
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"Invalid IOMedia {key}")
    return value


def _mounts(df):
    if len(df) > 65536:
        raise ValueError("Oversized mount listing")
    lines = df.decode("ascii").strip().splitlines()
    if not lines or not re.fullmatch(r"Filesystem\s+(?:1024-blocks|1K-blocks)\s+Used\s+"
                                     r"Avail(?:able)?\s+(?:Capacity|Use%)\s+Mounted on\s*", lines[0]):
        raise ValueError("Expected POSIX df output in 1024-byte units")
    mounts = {}
    for line in lines[1:]:
        fields = line.split()
        if len(fields) != 6 or fields[-1] not in ("/", "/private/var") or fields[-1] in mounts:
            raise ValueError("Missing, unexpected or ambiguous mount")
        device, total = fields[0:2]
        match = MOUNT_DEVICE.fullmatch(device)
        if match is None:
            raise ValueError("Expected a mounted disk slice")
        if not re.fullmatch(r"[0-9]{1,20}", total):
            raise ValueError("Invalid filesystem block count")
        size = int(total) * 1024
        if not 0 < size <= MAX64 or size % BLOCK:
            raise ValueError("Invalid P105 filesystem size")
        mounts[fields[-1]] = (match.group(1), size)
    if set(mounts) != {"/", "/private/var"} or mounts["/"][0] == mounts["/private/var"][0]:
        raise ValueError("Expected distinct System and Data mounts")
    return mounts


def _media_paths(archive, targets):
    if not isinstance(archive, list):
        raise ValueError("Expected an array of IOService roots")
    paths = {}
    names = Counter()
    numbers = Counter()
    stack = [(root, (), 0) for root in archive]
    visited = 0
    while stack:
        node, ancestors, depth = stack.pop()
        visited += 1
        if not isinstance(node, dict) or visited > 8192 or depth > 128:
            raise ValueError("Invalid or oversized IOService tree")
        name = node.get("BSD Name")
        inheritance = node.get("IOObjectInheritance", [])
        is_media = (node.get("IOObjectClass") == "IOMedia" or
                    isinstance(inheritance, list) and "IOMedia" in inheritance)
        if is_media:
            ancestors = (*ancestors, node)
            if isinstance(name, str):
                names[name] += 1
            major, minor = node.get("BSD Major"), node.get("BSD Minor")
            if type(major) is int and type(minor) is int:
                numbers[major, minor] += 1
            if isinstance(name, str) and name in targets:
                if name in paths:
                    raise ValueError("Ambiguous mounted IOMedia")
                paths[name] = ancestors
        children = node.get("IORegistryEntryChildren", [])
        if not isinstance(children, list):
            raise ValueError("Invalid IOService children")
        stack.extend((child, ancestors, depth + 1) for child in children)
    if set(paths) != set(targets):
        raise ValueError("Mounted slice is missing from the IOMedia tree")
    for path in paths.values():
        for node in path:
            name = node.get("BSD Name")
            major, minor = node.get("BSD Major"), node.get("BSD Minor")
            if (not isinstance(name, str) or type(major) is not int or type(minor) is not int
                    or names[name] != 1 or numbers[major, minor] != 1):
                raise ValueError("Missing or aliased BSD media identity")
    return paths


def _read_medium(node, role, filesystem_bytes=None):
    name = node.get("BSD Name")
    if not isinstance(name, str) or not DISK.fullmatch(name):
        raise ValueError("Invalid IOMedia BSD name")
    whole = role == "whole"
    if node.get("Whole") is not whole:
        raise ValueError(f"Unexpected Whole property on {role}")
    size = _integer(node, "Size", BLOCK)
    base = _integer(node, "Base")
    if (size % BLOCK or base % BLOCK or base + size > MAX64 or (whole and base != 0)
            or _integer(node, "Preferred Block Size") != BLOCK):
        raise ValueError(f"Invalid {role} geometry")
    if filesystem_bytes is not None and filesystem_bytes > size:
        raise ValueError(f"Mounted {role} filesystem exceeds its provider")
    partition = None
    if filesystem_bytes is not None or "Partition ID" in node:
        partition = _integer(node, "Partition ID", 1, (1 << 32) - 1)
    uid = None
    if filesystem_bytes is not None or "UUID" in node:
        uid = node.get("UUID")
        if not isinstance(uid, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", uid):
            raise ValueError(f"Missing or invalid {role} media UUID")
        identity = UUID(uid)
        if identity.int == 0 or str(identity) != uid.lower():
            raise ValueError(f"Invalid {role} media UUID")
        uid = str(identity)
    return Media(name, _integer(node, "BSD Major"), _integer(node, "BSD Minor"),
                 _integer(node, "BSD Unit"), _integer(node, "IORegistryEntryID", 1, MAX64 - 1),
                 base, size, partition, uid, filesystem_bytes)


def parse_providers(df_bytes, ioreg_bytes):
    """Consume df -kP / /private/var and ioreg -a -l -p IOService -r -c IOMedia.

    Base is relative to the supplying medium. Physical ownership is checked
    separately against the LwVM pair. All identifiers stay in the caller's
    private capture.
    """
    mounts = _mounts(df_bytes)
    if len(ioreg_bytes) > 16 * 1024 * 1024:
        raise ValueError("Oversized IOMedia archive")
    try:
        archive = plistlib.loads(ioreg_bytes)
    except (plistlib.InvalidFileException, ExpatError, ValueError, OverflowError, RecursionError) as error:
        raise ValueError("Unreadable IOMedia archive") from error
    system_name, system_bytes = mounts["/"]
    data_name, data_bytes = mounts["/private/var"]
    return _bind(archive, system_name, data_name, system_bytes, data_bytes)


def offline_providers(archive, system_uuid, data_uuid):
    """Resolve unmounted IOMedia by the two UUIDs from the reviewed header."""
    if not isinstance(archive, list) or len(archive) > 8192:
        raise ValueError("Invalid offline IOService archive")
    names = {}
    stack = list(archive)
    visited = 0
    while stack:
        node = stack.pop()
        visited += 1
        if not isinstance(node, dict) or visited > 8192:
            raise ValueError("Invalid offline IOService archive")
        uid = str(node.get("UUID", "")).lower()
        if uid in (system_uuid, data_uuid):
            if uid in names or not DISK.fullmatch(str(node.get("BSD Name", ""))):
                raise ValueError("Ambiguous offline media identity")
            names[uid] = node["BSD Name"]
        children = node.get("IORegistryEntryChildren", [])
        if not isinstance(children, list) or visited + len(stack) + len(children) > 8192:
            raise ValueError("Invalid offline IOService children")
        stack.extend(children)
    if set(names) != {system_uuid, data_uuid}:
        raise ValueError("The reviewed HFS slices are missing in recovery")
    return _bind(archive, names[system_uuid], names[data_uuid], None, None)


def _bind(archive, system_name, data_name, system_bytes, data_bytes):
    paths = _media_paths(archive, [system_name, data_name])
    system_path, data_path = paths[system_name], paths[data_name]
    # P105 exposes the physical medium, the virtual LwVM medium, and its slices.
    if (len(system_path) != 3 or len(data_path) != 3
            or system_path[0] is not data_path[0] or system_path[1] is not data_path[1]):
        raise ValueError("Expected a shared physical disk and LwVM provider")
    whole = _read_medium(system_path[0], "whole")
    container = _read_medium(system_path[1], "container")
    system = _read_medium(system_path[2], "System", system_bytes)
    data = _read_medium(data_path[2], "Data", data_bytes)
    providers = (whole, container, system, data)
    if len({p.registry_id for p in providers}) != len(providers):
        raise ValueError("Duplicate provider identity")
    if data.uuid == system.uuid or data.partition_id == system.partition_id:
        raise ValueError("Ambiguous partition identity")
    if any(p.bsd_unit != whole.bsd_unit for p in providers):
        raise ValueError("Inconsistent BSD disk units")
    # The LwVM medium is virtual, so its published capacity is checked against
    # the physical header by the caller. Slices use the container's coordinates.
    if max(system.base + system.provider_bytes, data.base + data.provider_bytes) > container.provider_bytes:
        raise ValueError("Mounted slice extends past its container")
    if system.base < data.base + data.provider_bytes and data.base < system.base + system.provider_bytes:
        raise ValueError("Overlapping System and Data provider ranges")
    return Providers(whole, container, system, data)
