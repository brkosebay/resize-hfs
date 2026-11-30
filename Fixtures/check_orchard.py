# SPDX-License-Identifier: MIT
"""Cross-check resize-hfs reports with Orchard's read-only install planners."""
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest

from orchard import install_layout, lwvm


FIXTURES = Path(__file__).resolve().parent
RESIZER = Path(os.environ.get("RESIZE_HFS_BIN", FIXTURES.parent / ".build/debug/resize-hfs")).resolve()
TOOLS_FIXTURES = Path(os.environ.get("ORCHARD_TOOLS_FIXTURES",
                                    FIXTURES.parents[1] / "tools/crates/formats/tests/data"))
RUST_PLANNER = os.environ.get("ORCHARD_RUST_PLANNER")
MEDIA_BYTES = 64_000_000_000
SECTOR = 4096
ROOT_MINIMUM = 8 << 30


def ios_limit(chunk_bytes):
    # iOS 8.4.1 LwVM (N42 kernelcache: geometry 0x80a71afc, header check
    # 0x80a71f30): partitions end by the medium's whole chunks less eight,
    # after a header reserve of two blocks and 16 KiB.
    return (MEDIA_BYTES // chunk_bytes - 8) * chunk_bytes + 2 * SECTOR + 0x4000


def last_end(header):
    count = struct.unpack_from("<I", header, 0x28)[0]
    return max(struct.unpack_from("<Q", header, 0x200 + 128 * i + 40)[0] for i in range(count))


def ios_capped(offer, header, chunk_bytes):
    # The pinned Orchard allocator offers whole physical runs. iOS allows a new
    # entry only the whole chunks between the last partition and its limit.
    room = max(ios_limit(chunk_bytes) - last_end(header), 0) // chunk_bytes * chunk_bytes
    capped = min(offer, room)
    return capped if capped >= ROOT_MINIMUM else 0


def resize(command, directory, *args):
    output = subprocess.check_output([RESIZER, command, "--fixture", directory, *args, "--json"])
    return json.loads(output)


def orchard_layout(directory):
    primary = (directory / "lwvm-primary.bin").read_bytes()
    backup = (directory / "lwvm-backup.bin").read_bytes()
    snap = lwvm.parse(primary, backup, MEDIA_BYTES)
    runs = lwvm.free_space(primary, snap)
    blocks_per_chunk = snap["chunk_bytes"] // SECTOR
    partitions = [dict(p, start=p["extents"][0]["physical"] // SECTOR, blocks=p["bytes"] // SECTOR)
                  for p in snap["partitions"] if len(p["extents"]) == 1]
    return {
        "disk": {"path": "fixture", "sector": SECTOR, "table": "lwvm",
                 "chunk_bytes": snap["chunk_bytes"],
                 "table_sha256": snap["header_sha256"], "entries": len(snap["partitions"])},
        "partitions": partitions,
        "free": [{"start": first * blocks_per_chunk, "blocks": count * blocks_per_chunk}
                 for first, count in runs],
    }


def largest_free_offer(layout):
    return max((option.bytes(SECTOR) for option in install_layout.options(layout)
                if option.kind == "free"), default=0)


def rust_inspect(directory, layout):
    # Model the receiver's Inspect message. Tools parses the raw header again
    # and matches each partition to the geometry in the kernel's 512-B units.
    header = (directory / "lwvm-primary.bin").read_bytes()
    return {"disk": dict(layout["disk"], header=header.hex(), bytes=MEDIA_BYTES),
            "kernel": [{"number": p["number"], "start": p["start"] * SECTOR // 512,
                        "sectors": p["blocks"] * SECTOR // 512} for p in layout["partitions"]]}


def run_rust_planner(inspect, check=True):
    return subprocess.run([RUST_PLANNER, '{"expanded_bytes":1073741824}',
                           '{"expanded_bytes":1048576}', '{"id":"fixture"}'],
                          input=json.dumps(inspect), text=True, capture_output=True, check=check)


class P105OrchardTests(unittest.TestCase):
    def assert_existing_root_candidates(self, report, layout):
        expected = []
        for option in install_layout.options(layout):
            if option.kind != "replace":
                continue
            root = install_layout.plan(layout, option, {"expanded_bytes": 1 << 30},
                                       {"id": "fixture"}, {"expanded_bytes": 1 << 20})["root"]
            self.assertFalse(root["create"])
            expected.append({"partitionNumber": root["number"], "physicalStartBytes": root["start"] * SECTOR,
                             "bytes": root["blocks"] * SECTOR, "replacesContents": True,
                             "requiresKernelGeometryConfirmation": True})
        self.assertEqual(report["orchard"]["existingRootCandidates"], expected)

    def test_filesystem_only_shrink(self):
        directory = FIXTURES / "p105-40gib"
        layout = orchard_layout(directory)
        self.assertEqual(install_layout.options(layout), [])
        report = resize("inspect", directory)
        self.assert_existing_root_candidates(report, layout)
        self.assertEqual(report["newlyReleasedBytes"], 0)
        self.assertEqual(report["bytesInsideDataBeyondFilesystem"], 17_752_043_520)
        header = (directory / "lwvm-primary.bin").read_bytes()
        self.assertEqual(report["orchard"]["largestInstallableRunBytes"],
                         ios_capped(largest_free_offer(layout), header, report["chunkBytes"]))
        projected = resize("plan", directory, "--data-size", "40GiB")["projectedOrchard"]
        self.assertEqual(projected, resize("inspect", FIXTURES / "p105-released")["orchard"])

    def test_released_space(self):
        directory = FIXTURES / "p105-released"
        layout = orchard_layout(directory)
        (target,) = install_layout.options(layout)
        self.assertEqual(target.kind, "free")
        plan = install_layout.plan(layout, target, {"expanded_bytes": 1 << 30},
                                   {"id": "fixture"}, {"expanded_bytes": 1 << 20})
        root = plan["root"]
        self.assertTrue(root["create"])
        self.assertEqual(root["start"] * SECTOR, 45_768_245_248)
        # The pinned Orchard planner offers the whole 271-chunk physical run.
        self.assertEqual(root["blocks"] * SECTOR, 18_186_502_144)
        report = resize("inspect", directory)
        self.assert_existing_root_candidates(report, layout)
        offered = report["orchard"]["installableRun"]
        header = (directory / "lwvm-primary.bin").read_bytes()
        self.assertEqual(offered["firstChunk"] * report["chunkBytes"], target.start * SECTOR)
        self.assertEqual(offered["chunkCount"] * report["chunkBytes"],
                         ios_capped(target.bytes(SECTOR), header, report["chunkBytes"]))
        self.assertEqual(report["virtualRoomBytes"], ios_limit(report["chunkBytes"]) - last_end(header))

    def test_historical_linux_proposal(self):
        directory = FIXTURES / "p105-allocated"
        report = resize("inspect", directory)
        layout = orchard_layout(directory)
        (target,) = install_layout.options(layout)
        self.assert_existing_root_candidates(report, layout)
        self.assertEqual(target.kind, "replace")
        self.assertEqual(target.bytes(SECTOR), 17_752_043_520)
        self.assertEqual(report["newlyReleasedBytes"], 0)
        self.assertEqual(report["orchard"]["largestInstallableRunBytes"], 0)

    def test_orchard_cross_language_headers(self):
        # Supply each upstream header as both saved copies, with HFS extracts
        # sized to that fixture's Data geometry. The binary LwVM input is exact.
        for name in ("full", "shrunk", "allocated"):
            with self.subTest(layout=name), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                header = (TOOLS_FIXTURES / f"lwvm-{name}.bin").read_bytes()
                for copy in ("primary", "backup"):
                    (directory / f"lwvm-{copy}.bin").write_bytes(header)
                snap = lwvm.parse(header, header, MEDIA_BYTES)
                data = next(p for p in snap["partitions"] if p["name"] == "Data")
                hfs = bytearray((FIXTURES / "p105-released/hfs-primary.bin").read_bytes())
                struct.pack_into(">II", hfs, 44, data["bytes"] // SECTOR, 0)
                for copy in ("primary", "alternate"):
                    (directory / f"hfs-{copy}.bin").write_bytes(hfs)
                if last_end(header) > ios_limit(snap["chunk_bytes"]):
                    # iOS would refuse this header; so does resize-hfs.
                    refused = subprocess.run([RESIZER, "inspect", "--fixture", directory, "--json"],
                                             capture_output=True, text=True)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn("past the virtual space iOS allows", refused.stderr)
                    continue
                report = resize("inspect", directory)
                self.assertEqual(report["dataPartitionBytes"], data["bytes"])
                self.assertEqual(report["chunkBytes"], snap["chunk_bytes"])
                self.assertEqual(report["physicallyFreeBytes"],
                                 sum(n for _, n in lwvm.free_runs(header, snap)) * snap["chunk_bytes"])
                self.assertEqual([(p["name"], p["bytes"]) for p in report["partitions"]],
                                 [(p["name"], p["bytes"]) for p in snap["partitions"]])
                layout = orchard_layout(directory)
                self.assert_existing_root_candidates(report, layout)
                expected = ios_capped(largest_free_offer(layout), header, snap["chunk_bytes"])
                self.assertEqual(report["orchard"]["largestInstallableRunBytes"], expected)
                plan = resize("plan", directory, "--data-size", str(data["bytes"]))
                self.assertEqual(plan["projectedOrchard"], report["orchard"])

    @unittest.skipUnless(RUST_PLANNER, "set ORCHARD_RUST_PLANNER to Tools' install_plan example")
    def test_rust_boot_and_root_preview(self):
        directory = FIXTURES / "p105-released"
        layout = orchard_layout(directory)
        rust = json.loads(run_rust_planner(rust_inspect(directory, layout)).stdout)
        swift = resize("inspect", directory)["orchard"]["bootAndRoot"]
        chunk = layout["disk"]["chunk_bytes"]
        for key in ("boot", "root"):
            self.assertTrue(rust[key]["create"])
            self.assertEqual(swift[key + "FirstChunk"] * chunk, rust[key]["start"] * SECTOR)
            self.assertEqual(swift[key + "Bytes"], rust[key]["blocks"] * SECTOR)
        self.assertEqual(swift["bootBytes"], 512 << 20)
        allocated = bytes.fromhex(rust["disk"]["header"])
        proposed = lwvm.parse(allocated, allocated, MEDIA_BYTES)
        self.assertEqual([p["type"] for p in proposed["partitions"][-2:]],
                         [install_layout.XBOOTLDR, install_layout.LINUX_DATA])
        self.assertEqual(lwvm.free_space(allocated, proposed), [])

    @unittest.skipUnless(RUST_PLANNER, "set ORCHARD_RUST_PLANNER to Tools' install_plan example")
    def test_rust_existing_root_and_kernel_geometry(self):
        directory = FIXTURES / "p105-allocated"
        inspect = rust_inspect(directory, orchard_layout(directory))
        root = json.loads(run_rust_planner(inspect).stdout)["root"]
        self.assertFalse(root["create"])
        candidate, = resize("inspect", directory)["orchard"]["existingRootCandidates"]
        self.assertTrue(candidate["replacesContents"])
        self.assertTrue(candidate["requiresKernelGeometryConfirmation"])
        self.assertEqual(candidate["partitionNumber"], root["number"])
        self.assertEqual(candidate["physicalStartBytes"], root["start"] * SECTOR)
        self.assertEqual(candidate["bytes"], root["blocks"] * SECTOR)
        kernel_root = next(p for p in inspect["kernel"] if p["number"] == root["number"])
        kernel_root["start"] += 1
        refused = run_rust_planner(inspect, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("lies elsewhere than its LwVM entry says", refused.stderr)


if __name__ == "__main__":
    unittest.main()
