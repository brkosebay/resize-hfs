# SPDX-License-Identifier: MIT
"""Execute the real native command, layout validator and journal with fixture-backed I/O."""
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import time
import unittest
import zlib

HERE = Path(__file__).resolve().parent
FIXTURE = HERE.parents[1] / "Fixtures/p105-40gib"
SOURCE = 60_701_716_480
TARGET = 40 << 30


def bundle(size):
    table = (FIXTURE / "lwvm-primary.bin").read_bytes()
    hfs = bytearray((FIXTURE / "hfs-primary.bin").read_bytes())
    struct.pack_into(">I", hfs, 44, size // 4096)
    return table * 2 + hfs * 3


class DataCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.work.cleanup)
        cls.binary = Path(cls.work.name) / "resize-hfs"
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", HERE / "data_cli.c",
                        HERE / "data_layout.c", HERE / "test_data_platform.c", "-o", cls.binary], check=True)

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        (self.work / "source").write_bytes(bundle(SOURCE))
        (self.work / "target").write_bytes(bundle(TARGET))

    def env(self, mode=""):
        return dict(os.environ, P105_TEST_DIR=str(self.work), P105_TEST_MODE=mode)

    def invoke(self, *args, mode="", success=True):
        run = subprocess.run([self.binary, *args], capture_output=True, env=self.env(mode), timeout=5)
        self.assertEqual(run.returncode == 0, success, (run.stdout, run.stderr))
        return run

    def plan(self, **kwargs):
        return json.loads(self.invoke("plan", "--data-size", "40GiB", **kwargs).stdout)

    def test_review_and_headers_are_read_only(self):
        plan = self.plan()
        self.assertTrue(plan["applyAvailable"])
        self.assertEqual((plan["filesystemBytes"], plan["targetBytes"]), (SOURCE, TARGET))
        self.assertEqual(self.invoke("headers").stdout, bundle(SOURCE))
        self.assertEqual(json.loads(self.invoke("status").stdout)["state"], "no_request")
        self.assertEqual(sorted(p.name for p in self.work.iterdir()), ["source", "target"])
        self.assertFalse(self.plan(mode="full")["applyAvailable"])
        self.invoke("apply", plan["planID"], mode="full", success=False)
        self.invoke("apply", "0" * 64, success=False)
        self.invoke("verify", plan["planID"], success=False)
        self.invoke("plan", "--data-size", "16GiB", success=False)
        self.assertFalse((self.work / "calls").exists())

    def test_success_verified_and_duplicate_never_reissued(self):
        token = self.plan()["planID"]
        self.assertEqual(json.loads(self.invoke("apply", token).stdout)["state"], "mounted_resize_verified")
        self.assertEqual(self.plan()["planID"], token)
        self.assertFalse(self.plan()["applyAvailable"])
        self.assertEqual(json.loads(self.invoke("verify", token).stdout)["newlyReleasedBytes"], 0)
        self.invoke("apply", token)
        self.invoke("status", "0" * 64, success=False)
        self.assertEqual((self.work / "calls").read_text(), "call\n")

    def test_error_crash_and_success_without_changed_geometry(self):
        token = self.plan()["planID"]
        for mode, expected in [("error", "kernel_error_outcome_unknown"), ("crash", "outcome_unknown"),
                               ("unchanged", "kernel_returned"), ("crash-after", "outcome_unknown")]:
            with self.subTest(mode=mode):
                result = json.loads(self.invoke("apply", token, mode=mode, success=False).stdout)
                self.assertEqual(result["state"], expected)
                self.invoke("apply", token, success=False)
                self.invoke("verify", token, success=mode == "crash-after")
                self.assertEqual((self.work / "calls").read_text(), "call\n")
                for name in ["calls", ".resize-hfs-data-v1", "did-resize"]:
                    (self.work / name).unlink(missing_ok=True)

    def test_client_loss_and_concurrent_duplicate(self):
        token = self.plan()["planID"]
        with subprocess.Popen([self.binary, "apply", token], env=self.env("slow"),
                              stdout=subprocess.DEVNULL) as client:
            deadline = time.monotonic() + 4
            while not (self.work / "calls").exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue((self.work / "calls").exists())
            self.invoke("apply", token, success=False)
            client.kill()
        while time.monotonic() < deadline:
            if json.loads(self.invoke("status", token).stdout)["state"] == "mounted_resize_verified":
                break
            time.sleep(.02)
        self.invoke("verify", token)
        self.assertEqual((self.work / "calls").read_text(), "call\n")

    def test_changed_layout_crc_coverage_or_hfs_alternate_refused(self):
        token = self.plan()["planID"]
        src = self.work / "source"
        for case in ("different-copies", "crc", "duplicate-mapping", "missing-mapping", "changed-volume",
                     "bad-alternate", "bad-provider-end", "changed-identity"):
            with self.subTest(case=case):
                blob = bytearray(bundle(SOURCE))
                if case in ("duplicate-mapping", "missing-mapping", "changed-identity"):
                    if case == "changed-identity":
                        blob[16] ^= 1
                    else:
                        struct.pack_into("<H", blob, 0x800 + 2*43, 0x1000 if case == "duplicate-mapping" else 0xf111)
                    blob[44:48] = bytes(4)
                    struct.pack_into("<I", blob, 44, zlib.crc32(blob[:4096]))
                    blob[4096:8192] = blob[:4096]
                elif case == "crc":
                    blob[44] ^= 1
                    blob[4096:8192] = blob[:4096]
                elif case == "different-copies":
                    blob[4096] ^= 1
                else:
                    index = {"changed-volume": 0, "bad-alternate": 1, "bad-provider-end": 2}[case]
                    blob[8192 + index*512 + 104] ^= 1
                src.write_bytes(blob)
                self.invoke("apply", token, success=False)
                self.assertFalse((self.work / "calls").exists())

    def test_torn_intent_and_symlink_are_never_retried(self):
        token = self.plan()["planID"]
        journal = self.work / ".resize-hfs-data-v1"
        journal.write_bytes(b"truncated")
        journal.chmod(0o600)
        self.invoke("apply", token, success=False)
        journal.unlink()
        journal.symlink_to(self.work / "source")
        self.invoke("apply", token, success=False)
        self.assertFalse((self.work / "calls").exists())
