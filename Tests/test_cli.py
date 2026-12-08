# SPDX-License-Identifier: MIT
"""Run against the built resize-hfs executable on both supported hosts."""

import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
BINARY = Path(os.environ.get("RESIZE_HFS_BIN", ROOT / ".build/debug/resize-hfs")).resolve()
CHUNK_BYTES = 64 << 20


class CLIContractTests(unittest.TestCase):
    def invoke(self, *args, success=True):
        result = subprocess.run([BINARY, *args], capture_output=True, text=True, timeout=10)
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertGreater(result.returncode, 0, result.stdout)
            self.assertTrue(result.stderr.strip(), "expected a diagnostic on stderr")
        return result.stdout

    def test_inspect_distinguishes_owned_tail_from_usable_space(self):
        cases = [
            ("p105-40gib", 60_701_716_480, 17_752_043_520, 0, 0),
            # 271 chunks are free, but iOS lets only 264 whole chunks end by its limit.
            ("p105-released", 40 << 30, 0, 265 * CHUNK_BYTES, 264 * CHUNK_BYTES),
        ]
        for name, partition, tail, newly_free, installable in cases:
            with self.subTest(layout=name):
                args = ["inspect", "--fixture", ROOT / "Fixtures" / name]
                report = json.loads(self.invoke(*args, "--json"))
                self.assertEqual(report["filesystemBytes"], 40 << 30)
                self.assertEqual(report["dataPartitionBytes"], partition)
                self.assertEqual(report["bytesInsideDataBeyondFilesystem"], tail)
                self.assertEqual(report["newlyReleasedBytes"], newly_free)
                self.assertEqual(report["orchard"]["largestInstallableRunBytes"], installable)
                self.assertTrue(report["layoutRevision"])
                human = self.invoke(*args)
                self.assertIn("Data", human)
                self.assertIn("Orchard", human)
                self.assertNotIn("Existing Linux root candidate", human)

    def test_existing_linux_report_distinguishes_replacement_from_free_space(self):
        fixture = ROOT / "Fixtures/p105-allocated"
        for command, extra in [("inspect", []), ("plan", ["--data-size", "40GiB"])]:
            with self.subTest(command=command):
                human = self.invoke(command, "--fixture", fixture, *extra)
                self.assertIn("Largest free run eligible for Orchard root: 0 B", human)
                self.assertIn("Existing Linux root candidate in partition 3 "
                              "(17752043520 B starting at physical byte 45768245248)", human)
                self.assertIn("replaces its contents in place", human)
                self.assertIn("confirm the partition number, physical start and length with the Linux kernel", human)

    def test_plan_projects_release_without_modifying_input(self):
        with tempfile.TemporaryDirectory() as scratch:
            fixture = Path(scratch) / "fixture"
            shutil.copytree(ROOT / "Fixtures/p105-40gib", fixture)

            def contents():
                return {p.name: p.read_bytes() for p in fixture.iterdir()}

            before = contents()
            args = ["plan", "--fixture", fixture, "--data-size", "40GiB"]
            human = self.invoke(*args)
            self.assertIn("Data", human)
            self.assertIn("Orchard", human)
            report = json.loads(self.invoke(*args, "--json"))
            self.assertEqual(report["requestedBytes"], 40 << 30)
            self.assertEqual(report["alignedFilesystemBytes"], 40 << 30)
            self.assertEqual(report["observed"]["newlyReleasedBytes"], 0)
            self.assertEqual(report["proposedChunkReleaseBytes"], 265 * CHUNK_BYTES)
            self.assertEqual(report["projectedOrchard"]["largestInstallableRunBytes"], 264 * CHUNK_BYTES)
            self.assertEqual(report["projectedVirtualRoomBytes"], 945 * CHUNK_BYTES + 0x6000 - (2_716_164_096 + (40 << 30)))
            self.assertNotIn("shrink_filesystem", report["steps"])
            self.assertFalse(report["applyAvailable"])
            self.assertTrue(report["limitation"])
            self.assertEqual(contents(), before)

    def test_same_size_plan_on_released_layout_has_nothing_to_release(self):
        report = json.loads(self.invoke("plan", "--fixture", ROOT / "Fixtures/p105-released",
                                        "--data-size", "40GiB", "--json"))
        self.assertEqual(report["steps"], [])
        self.assertEqual(report["proposedChunkReleaseBytes"], 0)
        self.assertEqual(report["projectedOrchard"], report["observed"]["orchard"])

    def test_malformed_commands_fail(self):
        fixture = ROOT / "Fixtures/p105-40gib"
        cases = [
            ["inspect"],
            ["inspect", "--fixture"],
            ["inspect", "--fixture", fixture, "--data-size", "40GiB"],
            ["inspect", "--fixture", fixture, "--fixture", fixture],
            ["inspect", "--device", "--fixture", fixture],
            ["inspect", "--udid", "test-device", "--fixture", fixture],
            ["plan", "--device"],
            ["plan", "--fixture", fixture],
            ["plan", "--fixture", fixture, "--data-size", "40GiB", "--unknown"],
            ["apply", "--fixture", fixture],
        ]
        for args in cases:
            with self.subTest(arguments=args):
                self.invoke(*args, success=False)

    def test_inspect_usb_uses_keyed_queries_and_keeps_ids_private(self):
        with tempfile.TemporaryDirectory() as scratch:
            prefix = Path(scratch)
            udid = "a" * 40
            # Keep fixture USB commands together, even if a real companion is
            # installed beside the developer's CLI.
            binary = shutil.copy2(BINARY, prefix / "resize-hfs")
            replies = {"ProductType": "iPad2,5", "HardwareModel": "P105AP", "ProductVersion": "9.3.5",
                       "BuildVersion": "13G36", "TotalDataCapacity": str(40 << 30)}
            afc = plistlib.dumps({"FSTotalBytes": str(40 << 30), "FSFreeBytes": "8192", "FSBlockSize": "4096"})
            scripts = {
                "idevice_id": f"print({udid!r})",
                "idevicepair": "print('11111111-2222-3333-4444-555555555555')",
                "ideviceinfo": f"import sys\nprint({replies!r}.get(sys.argv[-1], ''))",
                "idevicediagnostics": "import sys\nsys.exit(1)",
                "resize-hfs-iomedia": (f"import sys\nif sys.argv[1:] != ['--afc-storage', {udid!r}]: sys.exit(1)\n"
                                       f"sys.stdout.buffer.write({afc!r})"),
            }
            for name, script in scripts.items():
                executable = prefix / name
                executable.write_text(f"#!{sys.executable}\n{script}\n")
                executable.chmod(0o700)
            result = subprocess.run([binary, "inspect", "--device", "--udid", udid, "--json"],
                                    env=dict(os.environ, PATH=scratch), capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn(udid, result.stdout + result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["scope"], "paired_usb_device")
            self.assertEqual(report["diskUsage"]["totalDataCapacityBytes"], 40 << 30)
            self.assertEqual(report["afcMediaFilesystem"]["totalBytes"], 40 << 30)
            self.assertEqual(report["afcMediaFilesystem"]["source"], "com.apple.afc")
            self.assertTrue(report["orchardSpaceUnavailableReason"])
            plan_result = subprocess.run([binary, "plan", "--device", "--data-size", "40GiB", "--json"],
                                         env=dict(os.environ, PATH=scratch), capture_output=True, text=True,
                                         check=True, timeout=15)
            plan = json.loads(plan_result.stdout)
            self.assertEqual(plan["assessment"], "incomplete_layout")
            self.assertTrue(plan["reportedDataCapacityMatchesRequest"])
            self.assertTrue(plan["afcMediaTotalMatchesRequest"])
            self.assertFalse(plan["applyAvailable"])
            self.assertNotIn("projectedOrchard", plan)

    def test_invalid_or_overflowing_sizes_fail(self):
        for size in ["0", "-1GiB", "40GiBB", "18446744073709551616", "18446744073709551615GiB"]:
            with self.subTest(size=size):
                self.invoke("plan", "--fixture", ROOT / "Fixtures/p105-40gib",
                            "--data-size", size, success=False)

    def test_missing_header_is_reported_as_an_error(self):
        with tempfile.TemporaryDirectory() as scratch:
            self.invoke("inspect", "--fixture", scratch, "--json", success=False)


if __name__ == "__main__":
    unittest.main()
