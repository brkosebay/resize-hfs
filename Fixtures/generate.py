# SPDX-License-Identifier: MIT
"""Generate the synthetic P105 bundles in a new output directory."""
import argparse
from pathlib import Path
import struct
from uuid import UUID
import zlib


MEDIA_BYTES = 64_000_000_000
CHUNK_BYTES = 64 << 20
SYSTEM_BYTES = 2_716_160_000
ORIGINAL_DATA_BYTES = 60_701_716_480
HFS_BYTES = 40 << 30
HFS_TYPE = UUID("48465300-0000-11aa-aa11-00306543ecac")
LINUX_TYPE = UUID("0fc63daf-8483-4772-8e79-3d69d8477de4")
DISK_ID = UUID("00000000-0000-4000-8000-000000000001")
SYSTEM_ID = UUID("00000000-0000-4000-8000-000000000002")
DATA_ID = UUID("00000000-0000-4000-8000-000000000003")
LINUX_ID = UUID("00000000-0000-4000-8000-000000000004")


def lwvm_header(data_bytes, linux_bytes=0):
    result = bytearray(4096)
    result[:16] = bytes.fromhex("6a9088cf8afd630ae351e24887e0b98b")
    result[16:32] = DISK_ID.bytes

    whole_chunks = MEDIA_BYTES // CHUNK_BYTES
    words = [0xf000] + [0xf111] * (whole_chunks - 1) + [0xf3ff] * (1024 - whole_chunks)
    parts = [
        ("System", HFS_TYPE, SYSTEM_ID, SYSTEM_BYTES, 1, 0),
        ("Data", HFS_TYPE, DATA_ID, data_bytes, 42, 0x3000000000000),
    ]
    if linux_bytes:
        parts.append(("Linux", LINUX_TYPE, LINUX_ID, linux_bytes, 682, 0))
    struct.pack_into("<QI", result, 0x20, MEDIA_BYTES, len(parts))
    virtual_start = 4096
    for owner, (name, kind, identity, size, first_chunk, flags) in enumerate(parts):
        offset = 0x200 + 128 * owner
        struct.pack_into("<16s16sQQQ72s", result, offset,
                         kind.bytes, identity.bytes, virtual_start, virtual_start + size,
                         flags, name.encode("utf-16-le"))
        for logical in range((size + CHUNK_BYTES - 1) // CHUNK_BYTES):
            words[first_chunk + logical] = (owner << 12) | logical
        virtual_start += size

    struct.pack_into("<1024H", result, 0x800, *words)
    struct.pack_into("<I", result, 0x2c, zlib.crc32(result))
    return result


def hfs_header():
    result = bytearray(512)
    # HFSX, version 5, clean unmount, journal and content protection.
    struct.pack_into(">HHI", result, 0, 0x4858, 5, 0x40002100)
    block_bytes = 4096
    total_blocks = HFS_BYTES // block_bytes
    struct.pack_into(">III", result, 40, block_bytes, total_blocks, total_blocks // 4)
    result[104:112] = b"P105DATA"
    return result


def generate(directory):
    before = lwvm_header(ORIGINAL_DATA_BYTES)
    for name, size, linux_bytes in (
        ("p105-40gib", ORIGINAL_DATA_BYTES, 0),
        ("p105-released", HFS_BYTES, 0),
        ("p105-allocated", HFS_BYTES, ORIGINAL_DATA_BYTES - HFS_BYTES),
    ):
        bundle = directory / name
        bundle.mkdir(parents=True, exist_ok=False)
        pair = lwvm_header(size, linux_bytes)
        hfs = hfs_header()
        for copy in ("lwvm-primary.bin", "lwvm-backup.bin"):
            (bundle / copy).write_bytes(pair)
        for copy in ("lwvm-before-primary.bin", "lwvm-before-backup.bin"):
            (bundle / copy).write_bytes(before)
        for copy in ("hfs-primary.bin", "hfs-alternate.bin"):
            (bundle / copy).write_bytes(hfs)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="parent for the new fixture directories")
    generate(parser.parse_args().output)
