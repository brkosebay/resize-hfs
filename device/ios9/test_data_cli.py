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


def table(qualified=True):
    value = bytearray((FIXTURE / "lwvm-primary.bin").read_bytes())
    if qualified:
        for descriptor in (0x200, 0x280):
            begin, end = struct.unpack_from("<QQ", value, descriptor + 32)
            struct.pack_into("<QQ", value, descriptor + 32, begin + 20480, end + 20480)
        value[44:48] = bytes(4)
        struct.pack_into("<I", value, 44, zlib.crc32(value))
    return bytes(value)


def bundle(size, qualified=True):
    layout = table(qualified)
    hfs = bytearray((FIXTURE / "hfs-primary.bin").read_bytes())
    struct.pack_into(">I", hfs, 44, size // 4096)
    return layout * 2 + hfs * 3


class DataCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.work.cleanup)
        cls.binary = Path(cls.work.name) / "resize-hfs"
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", HERE / "data_cli.c",
                        HERE / "data_layout.c", HERE / "operation.c", HERE / "layout.c",
                        HERE / "shrink_steps.c", HERE / "test_data_platform.c", "-o", cls.binary], check=True)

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
        self.assertEqual(self.invoke("layout-headers", mode="outside-profile").stdout, bundle(SOURCE))
        self.invoke("headers", mode="outside-profile", success=False)
        self.invoke("session", "plan", str(TARGET), mode="outside-profile", success=False)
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

    def session(self, action, *args, mode="", success=True):
        result = self.invoke("session", action, *map(str, args), mode=mode, success=success)
        return json.loads(result.stdout) if result.stdout else {}

    def test_shrink_checks_the_current_reserve_and_leaves_one_available_block(self):
        reviewed = self.session("plan", TARGET)["planID"]
        legacy = self.plan()["planID"]
        limited = self.session("plan", TARGET, mode="reserved")
        self.assertEqual(limited["filesystemAvailableBytes"], SOURCE - TARGET)
        self.assertEqual(limited["minimumTargetBytes"], TARGET + 4096)
        self.assertFalse(limited["applyAvailable"])
        self.session("apply", TARGET, reviewed, mode="reserved", success=False)
        self.assertFalse(self.plan(mode="reserved")["applyAvailable"])
        self.invoke("apply", legacy, mode="reserved", success=False)
        self.session("plan", TARGET, mode="invalid-available", success=False)
        self.assertEqual(self.session("plan", TARGET, mode="reserve-all")["minimumTargetBytes"], SOURCE)
        self.assertFalse((self.work / "calls").exists())
        self.assertFalse((self.work / ".resize-hfs-data-v1").exists())
        self.assertFalse((self.work / ".resize-hfs-session-v2").exists())
        boundary = self.session("plan", TARGET + 4096, mode="reserved")
        self.assertTrue(boundary["applyAvailable"])
        result = self.session("apply", TARGET + 4096, boundary["planID"], mode="reserved")
        self.assertEqual(result["observedBytes"], TARGET + 4096)
        self.session("done", boundary["planID"])
        self.assertTrue(self.session("plan", SOURCE, mode="reserve-all")["applyAvailable"])

    def test_new_reservations_stop_the_worker_at_its_last_verified_size(self):
        token = self.session("plan", TARGET)["planID"]
        result = self.session("apply", TARGET, token, mode="reserve-after-step")
        self.assertEqual(result["state"], "stopped")
        self.assertEqual(result["stopReason"], "available_space_changed")
        self.assertEqual(result["kernelErrno"], 0)
        self.assertLess(TARGET, result["observedBytes"])
        self.assertLess(result["observedBytes"], SOURCE)
        self.assertEqual((self.work / "calls").read_text(), "call\n")
        self.assertEqual(self.session("verify", token)["filesystemBytes"], result["observedBytes"])
        self.assertTrue(self.session("done", token)["acknowledged"])

    def test_review_shrink_verify_done_grow_and_reject_replay(self):
        plan = self.session("plan", TARGET)
        token = plan["planID"]
        self.assertTrue(plan["applyAvailable"])
        self.assertFalse(self.session("plan", TARGET-4096)["applyAvailable"])
        self.assertFalse(self.session("plan", SOURCE+4096)["applyAvailable"])
        self.session("apply", TARGET+4096, token, success=False)
        self.assertEqual(self.session("apply", TARGET, token)["state"], "mounted_resize_verified")
        self.assertEqual(self.session("verify", token)["filesystemBytes"], TARGET)
        self.assertFalse(self.session("plan", SOURCE)["applyAvailable"])
        self.assertTrue(self.session("done", token)["acknowledged"])
        grow = self.session("plan", SOURCE)
        self.assertTrue(grow["applyAvailable"])
        self.assertEqual(self.session("apply", SOURCE, grow["planID"])["observedBytes"], SOURCE)
        self.session("done", grow["planID"])
        self.assertNotEqual(self.session("plan", TARGET)["planID"], token)
        self.session("apply", TARGET, token, success=False)
        self.assertEqual((self.work / "calls").read_text().count("call"), 6)
        self.assertFalse(self.plan()["applyAvailable"])

    def test_expanded_provider_requires_the_current_reviewed_grow_identity(self):
        (self.work / "did-resize").touch()
        plan = self.session("plan", SOURCE)["planID"]
        self.session("plan", SOURCE, mode="expanded-tail", success=False)
        marker = self.work / ".resize-hfs-expanded-v1"
        marker.write_text("0"*64)
        marker.chmod(0o600)
        self.session("plan", SOURCE, mode="expanded-tail", success=False)
        marker.write_text(plan)
        self.session("plan", SOURCE-4096, mode="expanded-tail", success=False)
        self.assertTrue(self.session("plan", SOURCE, mode="expanded-tail")["applyAvailable"])
        self.assertEqual(self.session("apply", SOURCE, plan, mode="expanded-tail")["observedBytes"], SOURCE)
        self.assertEqual(self.session("verify", plan)["filesystemBytes"], SOURCE)

    def test_session_stop_between_steps_after_client_exits(self):
        token = self.session("plan", TARGET)["planID"]
        self.assertEqual(self.session("start", TARGET, token, mode="slow")["state"], "submitted")
        deadline = time.monotonic() + 4
        while not (self.work / "calls").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(self.session("status")["canStop"])
        self.assertNotIn("stepRelocatedPercent", self.session("status"))
        self.assertEqual(self.session("status", mode="progress")["stepRelocatedPercent"], 37)
        self.assertTrue(self.session("stop", token)["stopRequested"])
        self.session("start", TARGET, token)
        while time.monotonic() < deadline:
            if self.session("status")["state"] == "stopped":
                break
            time.sleep(.015)
        self.assertEqual(self.session("verify", token)["filesystemBytes"], SOURCE-(2 << 30))
        self.assertNotIn("stepRelocatedPercent", self.session("status", mode="progress"))
        self.assertEqual(self.session("done", token)["state"], "stopped")
        self.assertEqual((self.work / "calls").read_text(), "call\n")

    def test_bound_start_checks_ecid_in_the_mutating_process(self):
        token = self.session("plan", TARGET)["planID"]
        for ecid, mode in (("123456789abd", ""), ("123456789abc", "wrong-ecid"),
                           ("123456789abc", "missing-ecid")):
            with self.subTest(ecid=ecid, mode=mode):
                self.session("start-bound", TARGET, token, ecid, mode=mode, success=False)
                self.assertFalse((self.work / "calls").exists())
                self.assertFalse((self.work / ".resize-hfs-session-v2").exists())
        result = self.session("start-bound", TARGET, token, "123456789abc")
        self.assertEqual(result["state"], "submitted")
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if self.session("status")["state"] == "complete":
                break
            time.sleep(.015)
        self.assertGreaterEqual((self.work / "calls").read_text().count("call\n"), 1)

    def test_bound_recovery_ticket_is_allocated_stable_and_policy_exact(self):
        token = self.session("plan", TARGET)["planID"]
        self.session("apply", TARGET, token)
        args = ("recovery-ticket-bound", token, "123456789abc", "linux", "0", str(TARGET))
        first = self.invoke(*args).stdout
        self.assertEqual(self.invoke(*args, mode="full").stdout, first)
        verified_raw, material_raw = first.splitlines()
        verified, material = json.loads(verified_raw), json.loads(material_raw)
        self.assertEqual(verified["planID"], token)
        self.assertEqual(material["scope"], "recovery_ticket_material")
        self.assertEqual((material["product"], material["build"], material["ecid"]),
                         ("iPad2,5", "13G36", "0x123456789abc"))
        self.assertEqual((material["resizePlanID"], material["space"],
                          material["replaceFollowing"]), (token, "linux", False))
        self.assertEqual((material["linuxBytes"], material["mappedChunks"]),
                         (17_752_043_520, 265))
        before, after = bytes.fromhex(material["beforeHex"]), bytes.fromhex(material["afterHex"])
        self.assertEqual(before, bundle(TARGET)[:4096])
        self.assertEqual(struct.unpack_from("<I", after, 40)[0], 3)
        linux_begin, linux_end = struct.unpack_from("<QQ", after, 0x200 + 2 * 128 + 32)
        old_data_end = struct.unpack_from("<Q", before, 0x200 + 128 + 40)[0]
        self.assertEqual((linux_begin, linux_end),
                         (struct.unpack_from("<Q", after, 0x200 + 128 + 40)[0],
                          old_data_end))
        words = struct.unpack_from("<1024H", after, 0x800)
        self.assertEqual(sum(word >> 12 == 2 for word in words), 265)
        calls = (self.work / "calls").read_text()
        for rejected in (("123456789abd", "linux", "0"),
                         ("123456789abc", "free", "0"),
                         ("123456789abc", "linux", "1")):
            with self.subTest(rejected=rejected):
                self.invoke("recovery-ticket-bound", token, *rejected, str(TARGET), success=False)
        self.invoke("recovery-ticket-bound", "0" * 64, "123456789abc", "linux", "0",
                    str(TARGET), success=False)
        qualified = (self.work / "source").read_bytes()
        (self.work / "source").write_bytes(bundle(SOURCE, qualified=False))
        self.invoke(*args, success=False)
        (self.work / "source").write_bytes(qualified)
        self.assertEqual((self.work / "calls").read_text(), calls)

    def test_identity_command_binds_ecid_before_opening_data(self):
        identity = json.loads(self.invoke("identity").stdout)
        self.assertEqual(identity, {"schemaVersion": 1, "scope": "device_identity",
                                   "productType": "iPad2,5", "buildVersion": "13G36",
                                   "ecid": "0x123456789abc"})
        self.assertEqual(json.loads(self.invoke(
            "identity-bound", "123456789abc").stdout), identity)
        for ecid, mode in (("123456789abd", ""), ("123456789abc", "wrong-ecid"),
                           ("123456789abc", "missing-ecid")):
            with self.subTest(ecid=ecid, mode=mode):
                self.invoke("identity-bound", ecid, mode=mode, success=False)
        self.assertFalse((self.work / "calls").exists())
        self.assertEqual(sorted(path.name for path in self.work.iterdir()), ["source", "target"])

    def test_session_crash_after_kernel_call_recovers_observed_boundary(self):
        token = self.session("plan", TARGET)["planID"]
        self.session("apply", TARGET, token, mode="crash-after", success=False)
        self.assertEqual(self.session("status")["state"], "outcome_unknown")
        readback = self.session("verify", token)
        self.assertTrue(readback["stopped"])
        self.assertEqual(readback["filesystemBytes"], SOURCE-(2 << 30))
        self.session("start", TARGET, token)
        self.assertEqual((self.work / "calls").read_text(), "call\n")

    def test_dense_allocation_bitmap_controls_the_first_durable_checkpoint(self):
        blocks = SOURCE // 4096
        bitmap_bytes = (blocks+7)//8
        pages = (bitmap_bytes+4095)//4096
        source = bytearray(bundle(SOURCE))
        for vh in (8192, 8704, 9216):
            struct.pack_into(">QIIII", source, vh+112, bitmap_bytes, 4096, pages, 4, pages)
        (self.work/"source").write_bytes(source)
        with (self.work/"bitmap-volume").open("wb") as volume:
            volume.seek(4*4096)
            volume.write(b"\xff" * (pages*4096))
        token = self.session("plan",TARGET)["planID"]
        self.session("apply",TARGET,token,mode="crash-after",success=False)
        record = self.session("status")
        self.assertEqual((record["stepNumber"],record["stepDataBudgetBytes"]), (1,256 << 20))
        self.assertEqual(record["stepBytes"],SOURCE-(256 << 20))
        self.assertEqual(self.session("verify",token)["filesystemBytes"],record["stepBytes"])

    def test_session_error_at_original_size_stays_unknown(self):
        token = self.session("plan", TARGET)["planID"]
        self.session("apply", TARGET, token, mode="error", success=False)
        self.assertEqual(self.session("status")["state"], "kernel_error_outcome_unknown")
        self.session("verify", token, success=False)
        self.session("result", token, success=False)
        self.session("done", token, success=False)
        self.assertFalse(self.session("plan", TARGET)["applyAvailable"])
        self.assertEqual((self.work / "calls").read_text(), "call\n")

    def test_existing_one_step_receipt_reopens_before_first_growth(self):
        old = self.plan()["planID"]
        self.invoke("apply", old)
        self.assertEqual(self.session("status")["planID"], old)
        self.assertEqual(self.session("verify", old)["filesystemBytes"], TARGET)
        self.assertFalse(self.session("plan", SOURCE)["applyAvailable"])
        self.assertTrue(self.session("done", old)["acknowledged"])
        grow = self.session("plan", SOURCE)
        self.assertTrue(grow["applyAvailable"])
        self.assertEqual(self.session("apply", SOURCE, grow["planID"])["observedBytes"], SOURCE)

    def test_40_to_41_gib_round_trip_inside_original_partition(self):
        legacy_id = self.plan()["planID"]
        self.invoke("apply", legacy_id)
        self.session("done", legacy_id)
        baseline = self.invoke("layout-headers").stdout
        previous = legacy_id
        for before, target in ((TARGET, 41 << 30), (41 << 30, TARGET)):
            with self.subTest(before=before, target=target):
                plan = self.session("plan", target)
                self.assertTrue(plan["applyAvailable"])
                self.assertEqual(plan["filesystemBytes"], before)
                self.assertEqual(plan["providerBytes"], SOURCE)
                token = plan["planID"]
                self.assertNotEqual(token, previous)
                self.session("apply", target, token)
                verified = self.session("verify", token)
                self.assertEqual(verified["filesystemBytes"], target)
                self.assertEqual(verified["providerBytes"], SOURCE)
                self.assertEqual(verified["newlyReleasedBytes"], 0)
                headers = self.invoke("layout-headers").stdout
                self.assertEqual(len(headers), 2 * 4096 + 3 * 512)
                self.assertEqual(headers[:8192], baseline[:8192])
                for offset in (8192, 8704, 9216):
                    block_size, blocks = struct.unpack_from(">II", headers, offset + 40)
                    self.assertEqual(block_size * blocks, target)
                self.assertTrue(self.session("done", token)["acknowledged"])
                previous = token
        self.assertEqual(self.invoke("layout-headers").stdout, baseline)
        self.assertEqual((self.work / "calls").read_text().splitlines(), ["call"] * 3)

    def check_history_after_external_change(self, token):
        # A different client subsequently grew this mounted volume.
        size = TARGET+(1 << 30)
        (self.work/"session-size").write_bytes(struct.pack("=Q",size))
        self.session("verify",token,success=False)
        history = self.session("result",token)
        self.assertEqual((history["scope"],history["recordedFilesystemBytes"],history["filesystemBytes"]),
                         ("completed_history",TARGET,size))
        self.assertFalse(self.session("plan",SOURCE)["applyAvailable"])
        self.assertTrue(self.session("done",token)["acknowledged"])
        self.assertTrue(self.session("plan",SOURCE)["applyAvailable"])

    def test_completed_session_survives_an_external_change(self):
        token = self.session("plan",TARGET)["planID"]
        self.session("apply",TARGET,token)
        self.check_history_after_external_change(token)

    def test_verified_single_step_receipt_remains_history_after_a_later_grow(self):
        token = self.plan()["planID"]
        self.invoke("apply",token)
        self.check_history_after_external_change(token)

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
