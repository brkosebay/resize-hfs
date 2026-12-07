# SPDX-License-Identifier: MIT
"""Exercise partition proposals, offline proof and the fenced kernel updater."""
import base64
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shlex
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from unittest.mock import patch

import recovery
import recovery_export
from mounted_providers import Media, Providers
sys.path.insert(0, str(recovery.ROOT/"recovery"))
import linux_media

BLOCK = 4096
CHUNK = 64 << 20
SOURCE = 60_701_716_480
TARGET = 40 << 30
FIXTURES = recovery.ROOT / "Fixtures"


def updater_evidence(plan, updated=False, flags=0x7f):
    values = (1, 64, BLOCK, 2 * BLOCK, BLOCK, 0, linux_media.BACKUP // BLOCK,
              3, flags, *([0] * 7))
    raw = struct.pack("=16I", *values)
    inventory = [
        {"name": "applesftl0", "dev": "8:0", "partition": None,
         "start": None, "size": None},
        {"name": "applesftl0p1", "dev": "8:1", "partition": 1,
         "start": 48, "size": 5_305_000},
        {"name": "applesftl0p2", "dev": "8:2", "partition": 2,
         "start": 5_305_048, "size": 83_886_080 if updated else 118_558_040},
    ]
    if updated:
        inventory.append({"name": "applesftl0p3", "dev": "8:3", "partition": 3,
                          "start": 89_191_128, "size": 34_671_960})
    return {
        "updateCapabilities": {"abiVersion": 1, "structBytes": 64,
            "headerBytes": BLOCK, "requestBytes": 2 * BLOCK,
            "logicalBlockBytes": BLOCK, "primaryLBA": 0,
            "backupLBA": linux_media.BACKUP // BLOCK, "supportedTransitions": 3,
            "flags": flags},
        "updateCapabilitiesSHA256": hashlib.sha256(
            b"resize-hfs/apple-sftl-lwvm-caps/1\0" + raw).hexdigest(),
        "updateRequestSHA256": recovery.update_request_sha256(plan),
        "provider": {"name": "applesftl0", "dev": "8:0"},
        "inventory": inventory,
    }


def qualified_result(result, plan=None, updated=False, flags=0x7f):
    plan = plan or plain_ticket(dest="p105-allocated")
    return {**result, **updater_evidence(plan, updated, flags),
            "orchardRecoveryRevision": recovery.ORCHARD_RECOVERY_REVISION,
            "storageFenceSHA256": recovery.STORAGE_FENCE_SHA256}


def failed_update_result(plan, *, flags=0xd7, pair="before-after", issues=None):
    evidence = updater_evidence(plan, updated=False, flags=flags)
    admitted = updater_evidence(plan)
    before = recovery.sha(base64.b64decode(plan["before"]))
    after = recovery.sha(base64.b64decode(plan["after"]))
    hashes = {"original": [before, before], "proposed": [after, after],
              "before-after": [before, after], "after-before": [after, before]}[pair]
    return {"pair": pair, "headerSHA256": hashes, **evidence,
            "orchardRecoveryRevision": recovery.ORCHARD_RECOVERY_REVISION,
            "storageFenceSHA256": recovery.STORAGE_FENCE_SHA256,
            "kernelUpdate": {"ioctl": "APPLE_SFTL_IOC_UPDATE_LWVM",
                             "ioctlNumber": recovery.APPLE_SFTL_IOC_UPDATE_LWVM,
                             "dispatchCount": 1, "outcome": "inspection-required",
                             "errno": errno.EIO, "dispatchError": "ioctl-error",
                             "requestSHA256": evidence["updateRequestSHA256"],
                             "admittedCapabilitiesSHA256":
                                 admitted["updateCapabilitiesSHA256"],
                             "postErrorCapabilitiesSHA256":
                                 evidence["updateCapabilitiesSHA256"],
                             "available": bool(flags & (1 << 5)),
                             "consumed": bool(flags & (1 << 7)),
                             "pair": pair, "headerSHA256": hashes,
                             "part0ReadOnly": True,
                             "inspectionErrors": sorted(issues or [])}}


def qualified_header(path):
    value = bytearray(path.read_bytes())
    count = struct.unpack_from("<I", value, 40)[0]
    for index in range(count):
        descriptor = 0x200 + 128 * index
        begin, end = struct.unpack_from("<QQ", value, descriptor + 32)
        struct.pack_into("<QQ", value, descriptor + 32, begin + 20480, end + 20480)
    value[44:48] = bytes(4)
    struct.pack_into("<I", value, 44, zlib.crc32(value))
    return bytes(value)


def plain_ticket(source="p105-40gib", dest="p105-released", target=TARGET, replace=False):
    physical = "p105-allocated" in {source, dest}
    load = qualified_header if physical else Path.read_bytes
    before = load(FIXTURES/source/"lwvm-primary.bin")
    after = load(FIXTURES/dest/"lwvm-primary.bin")
    hfs = (FIXTURES/source/"hfs-primary.bin").read_bytes()
    def b64(data):
        return base64.b64encode(data).decode()
    return dict(kind="resize-hfs.recovery.v1", product="iPad2,5", build="13G36",
                before=b64(before), after=b64(after), volumeIdentity=b64(hfs[16:20]+hfs[104:112]),
                filesystemBytes=TARGET, usedBytes=30 << 30, blockBytes=BLOCK, requestedBytes=target,
                targetBytes=target, space="linux" if dest == "p105-allocated" else "free", replaceFollowing=replace)


class Recovery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(work.cleanup)
        cls.checker = Path(work.name)/"check-layout"
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", recovery.ROOT/"recovery/check_layout.c",
                        recovery.ROOT/"device/ios9/layout.c", "-o", cls.checker], check=True)

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.dir = Path(work.name)

    def review(self, plan):
        path = self.dir/"review.json"
        path.write_text(json.dumps(plan))
        return recovery.ticket(path, self.checker)[1]

    def kernel_apply_request(self):
        plan = plain_ticket(dest="p105-allocated")
        evidence = updater_evidence(plan)
        return ({**plan, "anchors": {},
                 "expectedUpdate": {"capabilitiesSHA256":
                                    evidence["updateCapabilitiesSHA256"],
                                    "provider": evidence["provider"]}}, evidence)

    def test_linux_worker_and_host_share_the_recovery_qualification(self):
        self.assertEqual(linux_media.ORCHARD_RECOVERY_REVISION,
                         recovery.ORCHARD_RECOVERY_REVISION)
        self.assertEqual(linux_media.STORAGE_FENCE_SHA256,
                         recovery.STORAGE_FENCE_SHA256)
        self.assertEqual(recovery.STORAGE_FENCE_SHA256,
                         "8def6de97efdd687479b974ebe7998c6697a565d1de083cf21c3ae23a076f9a7")

    def test_usb_export_preserves_the_plan_through_retry_and_receipt(self):
        identity = "b281f257-42fe-405c-b9b9-bb597a35c5a0"
        plan = json.dumps(plain_ticket()).encode()
        def request(data):
            return json.dumps({"requestID":identity, "plan":base64.b64encode(data).decode()}).encode()

        directory = self.dir / "exports"
        saved_id, saved = recovery_export.save_export(request(plan), directory, self.checker)
        self.assertEqual(saved_id, identity)
        self.assertEqual(saved, directory / identity / "ResizeHFS-Recovery.json")
        self.assertEqual(saved.read_bytes(), plan)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(recovery_export.save_export(request(plan), directory, self.checker), (identity, saved))
        with self.assertRaisesRegex(ValueError, "same request ID and different contents"):
            recovery_export.save_export(request(plan + b"\n"), directory, self.checker)
        self.assertEqual(saved.read_bytes(), plan)

        from unittest.mock import Mock
        usb = Mock(directory=self.dir)
        recovery_export.acknowledge(usb, saved_id, saved)
        batch = usb.sftp.call_args.args[0].splitlines()
        put, local, staged = shlex.split(batch[0])
        self.assertEqual(put, "put")
        self.assertEqual(json.loads(Path(local).read_bytes()), {"requestID":identity, "path":str(saved)})
        self.assertEqual(batch[-1], f"rename {staged} {recovery_export.RECEIPT}")

    def test_usb_export_rejects_an_invalid_id_or_recovery_plan(self):
        directory = self.dir / "exports"
        plan = base64.b64encode(json.dumps(plain_ticket(), sort_keys=True).encode()).decode()
        raw = json.dumps({"requestID":"../unexpected", "plan":plan}).encode()
        with self.assertRaisesRegex(ValueError, "ID is invalid"):
            recovery_export.save_export(raw, directory, self.checker)
        self.assertFalse(directory.exists())
        invalid = base64.b64encode(json.dumps({**plain_ticket(), "targetBytes":TARGET-4096}).encode()).decode()
        raw = json.dumps({"requestID":"b281f257-42fe-405c-b9b9-bb597a35c5a0", "plan":invalid}).encode()
        with self.assertRaisesRegex(ValueError, "aligned"):
            recovery_export.save_export(raw, directory, self.checker)
        self.assertEqual(list(directory.iterdir()), [])

    def driver_export(self, plan=None, **changes):
        plan = plan or json.dumps(plain_ticket(), sort_keys=True, separators=(",", ":")).encode()
        envelope = {"kind": recovery_export.EXPORT_KIND, "schemaVersion": 1,
                    "requestID": "b281f257-42fe-405c-b9b9-bb597a35c5a0",
                    "product": "iPad2,5", "build": "13G36", "ecid": "0x123456789abc",
                    "targetBytes": TARGET, "plan": base64.b64encode(plan).decode()}
        envelope.update(changes)
        return json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode(), plan

    def test_driver_export_validates_and_persists_immutable_ticket(self):
        raw, plan = self.driver_export()
        target = {"product": "iPad2,5", "build": "13G36", "ecid": "0x123456789abc"}
        saved = recovery_export.save_driver_export(raw, self.dir / "records", target, TARGET, self.checker)
        plan_id = saved["layout"]["planID"]
        self.assertEqual(saved["path"], self.dir / "records" / plan_id / "ResizeHFS-Recovery.json")
        self.assertEqual(saved["path"].read_bytes(), plan)
        self.assertEqual(saved["path"].stat().st_mode & 0o777, 0o400)
        self.assertEqual(saved["ticket_sha256"], hashlib.sha256(plan).hexdigest())
        again = recovery_export.save_driver_export(raw, self.dir / "records", target, TARGET, self.checker)
        self.assertEqual(again["path"], saved["path"])
        altered_plan = json.dumps(plain_ticket(), indent=2).encode()
        altered, _ = self.driver_export(altered_plan)
        with self.assertRaisesRegex(ValueError, "same ID and different contents"):
            recovery_export.save_driver_export(
                altered, self.dir / "records", target, TARGET, self.checker)

    def test_driver_export_rejects_hostile_envelopes_and_tickets(self):
        target = {"product": "iPad2,5", "build": "13G36", "ecid": "0x123456789abc"}
        for change in ({"kind": "other"}, {"schemaVersion": True}, {"ecid": "0x123456789abd"},
                       {"product": "iPad3,1"}, {"build": "13G37"}, {"targetBytes": TARGET - 4096}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                recovery_export.parse_driver_export(
                    self.driver_export(**change)[0], target, TARGET, self.checker)
        invalid = {**plain_ticket(), "product": "iPad3,1"}
        with self.assertRaisesRegex(ValueError, "identity differs"):
            recovery_export.parse_driver_export(
                self.driver_export(json.dumps(invalid).encode())[0], target, TARGET, self.checker)
        duplicate = self.driver_export()[0].replace(
            b'{"build":"13G36",', b'{"build":"13G36","build":"13G36",', 1)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            recovery_export.parse_driver_export(duplicate, target, TARGET, self.checker)
        with self.assertRaisesRegex(ValueError, "size"):
            recovery_export.parse_driver_export(
                b"x" * (recovery_export.MAX_REQUEST_BYTES + 1), target, TARGET, self.checker)

    def test_bound_receiver_uses_one_session_and_enforces_size(self):
        raw, _ = self.driver_export()
        identity = {"schemaVersion": 1, "scope": "device_identity", "productType": "iPad2,5",
                    "buildVersion": "13G36", "ecid": "0x123456789abc"}
        operation = {"schemaVersion": 1, "protocol": 2, "state": "mounted_resize_verified",
                     "planID": "1" * 64, "workerPID": 0, "beforeBytes": SOURCE,
                     "targetBytes": TARGET, "observedBytes": TARGET, "stepBytes": TARGET,
                     "recordTime": 123, "kernelErrno": 0, "canStop": False,
                     "stopRequested": False, "acknowledged": False}

        class Session:
            def __init__(self, export):
                self.export = export
                self.commands = []
            def bounded(self, command, limit, label, timeout=20):
                self.commands.append((command, limit, label, timeout))
                return json.dumps(identity).encode() + b"\n" + json.dumps(operation).encode() + b"\n" + self.export

        session = Session(raw)
        exported, observed, status = recovery_export.receive_export(
            session, {"product": "iPad2,5", "build": "13G36", "ecid": "0x123456789abc"},
            "1" * 64, TARGET)
        self.assertEqual((exported, observed, status), (raw, identity, operation))
        command = session.commands[0][0]
        self.assertIn("identity-bound 123456789abc", command)
        self.assertIn("session status " + "1" * 64, command)
        with self.assertRaisesRegex(ValueError, "maximum size"):
            recovery_export.receive_export(
                Session(b"x" * (recovery_export.MAX_REQUEST_BYTES + 1)),
                {"product": "iPad2,5", "build": "13G36", "ecid": "0x123456789abc"},
                "1" * 64, TARGET)
        for state in ("running", "outcome_unknown"):
            operation["state"] = state
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, "not the completed"):
                recovery_export.receive_export(
                    Session(raw),
                    {"product": "iPad2,5", "build": "13G36", "ecid": "0x123456789abc"},
                    "1" * 64, TARGET)

    def policy_ticket_wire(self, material_changes=None, operation_changes=None):
        resize_plan_id = "1" * 64
        target = {"product": "iPad2,5", "build": "13G36", "ecid": "0x123456789abc"}
        plan = plain_ticket(dest="p105-allocated")
        before = base64.b64decode(plan["before"])
        after = bytearray(base64.b64decode(plan["after"]))
        linux_id = bytearray(hashlib.sha256(
            f"resize-hfs/recovery-ticket/1/{resize_plan_id}/123456789abc".encode()
        ).digest()[:16])
        linux_id[6] = (linux_id[6] & 0x0f) | 0x40
        linux_id[8] = (linux_id[8] & 0x3f) | 0x80
        after[0x310:0x320] = linux_id
        after[44:48] = bytes(4)
        struct.pack_into("<I", after, 44, zlib.crc32(after))
        identity = (FIXTURES / "p105-40gib/hfs-primary.bin").read_bytes()
        material = {"schemaVersion": 1, "scope": "recovery_ticket_material",
                    "product": "iPad2,5", "build": "13G36", "ecid": target["ecid"],
                    "resizePlanID": resize_plan_id, "filesystemBytes": TARGET,
                    "usedBytes": TARGET, "blockBytes": BLOCK, "requestedBytes": TARGET,
                    "targetBytes": TARGET, "space": "linux", "replaceFollowing": False,
                    "linuxBytes": 17_752_043_520, "mappedChunks": 265,
                    "beforeHex": before.hex(), "afterHex": bytes(after).hex(),
                    "volumeIdentityHex": (identity[16:20] + identity[104:112]).hex()}
        material.update(material_changes or {})
        operation = {"schemaVersion": 1, "protocol": 2,
                     "state": "mounted_resize_verified", "planID": resize_plan_id,
                     "workerPID": 0, "beforeBytes": SOURCE, "targetBytes": TARGET,
                     "observedBytes": TARGET, "stepBytes": TARGET, "recordTime": 123,
                     "kernelErrno": 0, "canStop": False, "stopRequested": False,
                     "acknowledged": False}
        operation.update(operation_changes or {})
        wire = (json.dumps(operation, sort_keys=True, separators=(",", ":")).encode() + b"\n" +
                json.dumps(material, sort_keys=True, separators=(",", ":")).encode() + b"\n")
        return wire, target, resize_plan_id, material, operation

    def test_native_policy_ticket_receiver_persists_and_acknowledges_exact_material(self):
        wire, target, resize_plan_id, _material, operation = self.policy_ticket_wire()

        class Session:
            directory = self.dir
            def __init__(self, response):
                self.response = response
                self.commands = []
            def bounded(self, command, limit, label, timeout=20):
                self.commands.append((command, limit, label, timeout))
                return self.response

        session = Session(wire)
        raw, parsed, layout, identity, observed, material = recovery_export.receive_policy_ticket(
            session, target, resize_plan_id, TARGET, {"space": "linux",
                                                      "replace_following": False}, self.checker)
        self.assertEqual(observed, operation)
        self.assertEqual(identity["ecid"], target["ecid"])
        self.assertEqual((material["linuxBytes"], material["mappedChunks"]),
                         (17_752_043_520, 265))
        recovery.checked_p105_linux_headers(parsed)
        command, limit, _label, _timeout = session.commands[0]
        self.assertIn("recovery-ticket-bound", command)
        self.assertIn(resize_plan_id, command)
        self.assertEqual(limit, 32768)

        saved = recovery_export.save_policy_ticket(
            raw, parsed, layout, self.dir / "policy-records")
        self.assertEqual(saved["path"].read_bytes(), raw)
        self.assertEqual(saved["path"].stat().st_mode & 0o777, 0o400)
        again = recovery_export.save_policy_ticket(
            raw, parsed, layout, self.dir / "policy-records")
        self.assertEqual(again["path"], saved["path"])
        with self.assertRaisesRegex(ValueError, "same ID and different contents"):
            recovery_export.save_policy_ticket(
                raw + b" ", parsed, layout, self.dir / "policy-records")

        acknowledged = {**operation, "acknowledged": True}
        ack_session = Session(json.dumps(acknowledged).encode() + b"\n")
        result = recovery_export.acknowledge_policy_ticket(
            ack_session, target, resize_plan_id, TARGET)
        self.assertTrue(result["acknowledged"])
        self.assertIn("identity-bound 123456789abc", ack_session.commands[0][0])
        self.assertIn("session done " + resize_plan_id, ack_session.commands[0][0])

    def test_native_policy_ticket_receiver_rejects_hostile_or_unbound_output(self):
        valid, target, resize_plan_id, material, operation = self.policy_ticket_wire()

        class Session:
            def __init__(self, response):
                self.response = response
            def bounded(self, _command, _limit, _label, timeout=20):
                return self.response

        def receive(wire):
            return recovery_export.receive_policy_ticket(
                Session(wire), target, resize_plan_id, TARGET,
                {"space": "linux", "replace_following": False}, self.checker)

        with self.assertRaisesRegex(ValueError, "output limit"):
            receive(b"x" * 32769)
        for changes in ({"product": "iPad3,1"}, {"build": "13G37"},
                        {"ecid": "0x123456789abd"}, {"resizePlanID": "2" * 64},
                        {"usedBytes": TARGET - BLOCK}, {"mappedChunks": 264},
                        {"extra": 1}):
            wire, *_ = self.policy_ticket_wire(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                receive(wire)
        missing = dict(material)
        del missing["space"]
        wire = (json.dumps(operation).encode() + b"\n" + json.dumps(missing).encode() + b"\n")
        with self.assertRaises(ValueError):
            receive(wire)
        duplicate = valid.replace(b'"scope":"recovery_ticket_material"',
                                  b'"scope":"recovery_ticket_material","scope":"other"')
        with self.assertRaisesRegex(ValueError, "duplicate"):
            receive(duplicate)
        running, *_ = self.policy_ticket_wire(operation_changes={"state": "running",
                                                                  "workerPID": 1})
        with self.assertRaisesRegex(ValueError, "not the completed"):
            receive(running)

        after = bytearray.fromhex(material["afterHex"])
        after[0x310] ^= 1
        after[44:48] = bytes(4)
        struct.pack_into("<I", after, 44, zlib.crc32(after))
        wrong_id, *_ = self.policy_ticket_wire({"afterHex": bytes(after).hex()})
        with self.assertRaisesRegex(ValueError, "identity differs"):
            receive(wrong_id)
        synthetic = (FIXTURES / "p105-40gib/lwvm-primary.bin").read_bytes().hex()
        shifted, *_ = self.policy_ticket_wire({"beforeHex": synthetic})
        with self.assertRaises(ValueError):
            receive(shifted)

    def test_driver_acknowledgement_rechecks_ecid_before_publish(self):
        evidence = {"ticket_sha256": "3" * 64, "layout": {"planID": "2" * 64}}

        class Session:
            directory = self.dir
            def __init__(self):
                self.batches = []
                self.commands = []
            def sftp(self, batch, **options):
                self.batches.append((batch, options))
            def bounded(self, command, limit, label, timeout=20):
                self.commands.append((command, limit, label, timeout))
                return b""

        session = Session()
        recovery_export.acknowledge(
            session, "b281f257-42fe-405c-b9b9-bb597a35c5a0", self.dir / "ticket.json",
            evidence=evidence, target_ecid="0x123456789abc")
        first = session.batches[0][0]
        self.assertIn("chmod 600", first)
        self.assertNotIn("rename", first)
        command = session.commands[0][0]
        self.assertIn("identity-bound 123456789abc", command)
        self.assertIn("exec /bin/mv -f", command)
        local = Path(shlex.split(first.splitlines()[0])[1])
        receipt = json.loads(local.read_bytes())
        self.assertEqual(receipt["ecid"], "0x123456789abc")
        self.assertEqual(receipt["ticketSHA256"], "3" * 64)
        self.assertEqual(receipt["recoveryPlanID"], "2" * 64)

    def test_release_allocate_and_grow_back_match_reference_headers(self):
        release = self.review(plain_ticket())
        self.assertEqual(release["orchardAfter"], 271 * CHUNK)
        linux = self.review(plain_ticket(dest="p105-allocated"))
        self.assertTrue(linux["createdLinux"])
        self.assertEqual(linux["dataAfter"], TARGET)
        allocated = qualified_header(FIXTURES / "p105-allocated/lwvm-primary.bin")
        original = qualified_header(FIXTURES / "p105-40gib/lwvm-primary.bin")
        linux_begin, linux_end = struct.unpack_from("<QQ", allocated, 0x200 + 2 * 128 + 32)
        original_data_end = struct.unpack_from("<Q", original, 0x200 + 128 + 40)[0]
        words = struct.unpack_from("<1024H", allocated, 0x800)
        self.assertEqual((linux_begin, linux_end, linux_end - linux_begin),
                         (2_716_184_576 + TARGET, original_data_end, 17_752_043_520))
        self.assertEqual(sum(word >> 12 == 2 for word in words), 265)
        restored = self.review(plain_ticket("p105-allocated","p105-40gib",SOURCE,True))
        self.assertEqual(restored["erased"], 1)
        self.assertEqual(restored["dataAfter"], SOURCE)
        kept = plain_ticket("p105-allocated","p105-40gib",SOURCE,False)
        with self.assertRaises(subprocess.CalledProcessError):
            self.review(kept)

    def test_tampered_replacement_crc_and_capacity_rejected(self):
        plan = plain_ticket(dest="p105-allocated")
        with self.assertRaises(subprocess.CalledProcessError):
            self.review({**plan, "space":"free"})
        with self.assertRaisesRegex(ValueError, "aligned"):
            self.review({**plan, "targetBytes":TARGET-4096})
        with self.assertRaises(ValueError):
            self.review({**plan,"replaceFollowing":"false"})

    def test_partial_chunk_keeps_its_map_cell_and_ends_at_the_hfs_header(self):
        plan = plain_ticket(target=TARGET+BLOCK)
        before, after = base64.b64decode(plan["before"]), bytearray(base64.b64decode(plan["after"]))
        word = 0x1000 | (TARGET // CHUNK)
        index = struct.unpack_from("<1024H", before, 0x800).index(word)
        struct.pack_into("<H", after, 0x800 + index*2, word)
        begin = struct.unpack_from("<Q", after, 0x280+32)[0]
        struct.pack_into("<Q", after, 0x280+40, begin+TARGET+BLOCK)
        after[44:48] = bytes(4)
        struct.pack_into("<I", after, 44, zlib.crc32(after))
        plan["after"] = base64.b64encode(after).decode()
        layout = self.review(plan)
        self.assertEqual(layout["dataAfter"], TARGET+BLOCK)
        self.assertEqual(recovery.size_before_table(plan, layout), TARGET+BLOCK)

    def test_mounted_expansion_matches_native_proof_and_authorizes_only_the_full_grow(self):
        from unittest.mock import Mock
        plan = plain_ticket("p105-allocated", "p105-40gib", SOURCE, True)
        layout = self.review(plan)
        after = base64.b64decode(plan["after"])
        hfs = (FIXTURES/"p105-40gib/hfs-primary.bin").read_bytes()
        proof = {"fsckExit":0, "kind":"resize-hfs.offline-proof.v1", "planID":layout["planID"],
                 "filesystemBytes":TARGET}
        recovery.persist(self.dir/"write-intent.json", {"plan":plan, "planID":layout["planID"], "proof":proof})
        usb = Mock(directory=self.dir)
        size = TARGET
        table = after
        def device(command, **kwargs):
            if command.endswith(" inspect"):
                out = json.dumps({"productType":"iPad2,5", "buildVersion":"13G36",
                                "data":{"filesystemBytes":size, "providerBytes":SOURCE, "blockBytes":BLOCK}}).encode()
            elif command.endswith(" layout-headers"):
                vh = bytearray(hfs)
                struct.pack_into(">I", vh, 44, size//BLOCK)
                out = table*2 + vh*2 + (bytes(512) if size < SOURCE else vh)
            elif command.endswith(" session status"):
                out = b'{"planID":"","state":"no_request"}'
            elif command.endswith(f" session plan {SOURCE}"):
                out = json.dumps({"planID":(self.dir/"expanded-plan").read_text(),"applyAvailable":True}).encode()
            elif command.startswith("/bin/mv -f "):
                out = b""
            else:
                raise AssertionError(command)
            return subprocess.CompletedProcess([],0,stdout=out)
        usb.command.side_effect = device
        checked = recovery.verify_mounted(usb, plan, layout, self.dir)
        self.assertIn("availableGrowPlanID", checked)
        self.assertFalse(checked["filesystemAtTarget"])
        self.assertEqual(usb.sftp.call_count, 2)
        size = SOURCE
        self.assertTrue(recovery.verify_mounted(usb,plan,layout,self.dir)["filesystemAtTarget"])
        self.assertEqual(usb.sftp.call_count, 2)
        table = base64.b64decode(plan["before"])
        with self.assertRaisesRegex(ValueError, "physical headers"):
            recovery.verify_mounted(usb,plan,layout,self.dir)

    def test_read_only_preflight_requires_unmodified_native_witnesses(self):
        plan = plain_ticket(dest="p105-allocated")
        before = base64.b64decode(plan["before"])
        witness = b"w"*BLOCK
        physical = list(recovery.offsets(before,TARGET,SOURCE).values())
        anchors = {str(p):recovery.sha(witness) for p in physical}
        with (self.dir/"disk").open("w+b") as disk:
            fd = disk.fileno()
            os.ftruncate(fd, linux_media.MEDIA)
            for off in (0,linux_media.BACKUP):
                os.pwrite(fd,before,off)
            for p in physical:
                os.pwrite(fd,witness,p)
            req = {**plan,"anchors":anchors}
            with self.assertRaisesRegex(ValueError,"changed"):
                linux_media.transaction(
                    fd, {**req, "anchors": {**anchors, str(physical[1]): "0" * 64}},
                    "preflight")
            with patch.object(os, "pwrite") as writes:
                probe = linux_media.transaction(fd, req, "preflight")
                writes.assert_not_called()
            self.assertTrue(probe["witnessesMatch"])
            self.assertEqual(probe["headerSHA256"],[recovery.sha(before)]*2)
            self.assertTrue(all(os.pread(fd,BLOCK,p)==witness for p in physical))

    def test_kernel_update_uses_one_exact_buffer_and_never_retries(self):
        plan = plain_ticket(dest="p105-allocated")
        before, after = (base64.b64decode(plan[key]) for key in ("before", "after"))
        expected = before + after
        def accepted(fd, code, argument):
            self.assertEqual((fd, code), (17, linux_media.APPLE_SFTL_IOC_UPDATE_LWVM))
            address, size, reserved = struct.unpack(
                "=QII", ctypes.string_at(argument, 16))
            self.assertNotEqual(address, 0)
            self.assertEqual((size, reserved), (2 * BLOCK, 0))
            self.assertEqual(ctypes.string_at(address, size), expected)
            return 0
        with patch.object(linux_media, "raw_ioctl", side_effect=accepted) as ioctl:
            request_sha = linux_media.dispatch_update(17, before, after)
        ioctl.assert_called_once()
        args = ioctl.call_args.args
        self.assertEqual(args[:2], (17, linux_media.APPLE_SFTL_IOC_UPDATE_LWVM))
        self.assertNotEqual(args[2], 0)
        self.assertEqual(request_sha, recovery.update_request_sha256(plan))

        def mutate_payload(_fd, _code, argument):
            address, size, _reserved = struct.unpack("=QII", ctypes.string_at(argument, 16))
            ctypes.memset(address, 0, size)
            return 0
        def mutate_envelope(_fd, _code, argument):
            ctypes.c_ubyte.from_address(argument + 15).value = 1
            return 0
        for effect in (mutate_payload, mutate_envelope, lambda *_args: 1):
            with self.subTest(effect=effect), \
                    patch.object(linux_media, "raw_ioctl", side_effect=effect) as ioctl, \
                    self.assertRaisesRegex(linux_media.UpdateDispatchError,
                                           "reply-integrity"):
                linux_media.dispatch_update(17, before, after)
            ioctl.assert_called_once()
        for error in (InterruptedError("injected EINTR"), OSError("injected EIO")):
            with self.subTest(error=error), \
                    patch.object(linux_media, "raw_ioctl", side_effect=error) as ioctl, \
                    self.assertRaisesRegex(linux_media.UpdateDispatchError, "ioctl-error"):
                linux_media.dispatch_update(17, before, after)
            ioctl.assert_called_once()

    def test_raw_update_ioctl_captures_errno_once_without_retry(self):
        for number in (errno.EINTR, errno.EIO):
            with self.subTest(number=number):
                class Ioctl:
                    argtypes = None
                    restype = None
                    calls = 0
                    def __call__(self, fd, command, argument):
                        self.calls += 1
                        self.last = (fd, command, argument.value)
                        ctypes.set_errno(number)
                        return -1
                operation = Ioctl()
                library = type("Library", (), {"ioctl": operation})()
                with patch.object(linux_media.ctypes, "CDLL", return_value=library), \
                        self.assertRaises(OSError) as raised:
                    linux_media.raw_ioctl(17, linux_media.APPLE_SFTL_IOC_UPDATE_LWVM, 1234)
                self.assertEqual(raised.exception.errno, number)
                self.assertEqual(operation.calls, 1)
                self.assertEqual(operation.last[:2],
                                 (17, linux_media.APPLE_SFTL_IOC_UPDATE_LWVM))
                self.assertEqual(operation.last[2], 1234)

    def test_inspect_reports_a_mixed_pair_without_mutating_it(self):
        plan = plain_ticket(dest="p105-allocated")
        before, after = (base64.b64decode(plan[key]) for key in ("before", "after"))
        image = self.dir / "disk"
        with image.open("w+b") as disk:
            os.ftruncate(disk.fileno(), linux_media.MEDIA)
            os.pwrite(disk.fileno(), before, 0)
            os.pwrite(disk.fileno(), after, linux_media.BACKUP)
            with patch.object(os, "pwrite") as writes:
                status = linux_media.transaction(disk.fileno(), plan, "inspect")
            writes.assert_not_called()
        self.assertEqual(status, {"pair": "mixed",
                                 "headerSHA256": [recovery.sha(before), recovery.sha(after)]})

    def fake_storage(self):
        sys_block = self.dir / "sys-class-block"
        dev_root = self.dir / "dev"
        sys_block.mkdir()
        dev_root.mkdir()
        for index, name in enumerate(("applesftl0", "applesftl0p1", "applesftl0p2")):
            node = sys_block / name
            (node / "holders").mkdir(parents=True)
            (node / "dev").write_text(f"8:{index}\n")
            (node / "ro").write_text("1\n")
            if name.startswith("applesftl0p"):
                (node / "partition").write_text(str(index))
                geometry = {1: (48, 5_305_000), 2: (5_305_048, 118_558_040)}[index]
                (node / "start").write_text(str(geometry[0]))
                (node / "size").write_text(str(geometry[1]))
            (dev_root / name).write_bytes(b"")
        mountinfo = self.dir / "mountinfo"
        mountinfo.write_text("1 0 0:1 / / rw - tmpfs tmpfs rw\n")
        marker = self.dir / "run" / "orchard" / "storage-ready"
        marker.parent.mkdir(parents=True)
        marker.write_bytes(b"ready\n")
        marker.chmod(0o644)
        asset = self.dir / "install" / "storage-fence"
        asset.parent.mkdir()
        asset.write_bytes(b"qualified fence fixture\n")
        asset.chmod(0o755)
        return sys_block, dev_root, mountinfo, marker, asset, hashlib.sha256(
            asset.read_bytes()).hexdigest()

    def test_storage_accepts_the_protected_orchard_marker_and_live_fenced_nodes(self):
        sys_block, _dev_root, mountinfo, marker, asset, asset_sha = self.fake_storage()
        disk, nodes = linux_media.storage(
            marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        self.assertEqual(disk.name, "applesftl0")
        self.assertEqual(linux_media.checked_marker(marker, os.getuid()),
                         hashlib.sha256(b"ready\n").hexdigest())
        self.assertEqual(linux_media.checked_fence_asset(asset, os.getuid(), asset_sha),
                         asset_sha)
        linux_media.require_idle(nodes, mountinfo)
        linux_media.require_fenced(nodes)

    def test_storage_rejects_unsafe_or_changed_orchard_markers(self):
        sys_block, _dev_root, _mountinfo, marker, asset, asset_sha = self.fake_storage()
        with self.assertRaisesRegex(ValueError, "metadata"):
            linux_media.storage(marker, sys_block, os.getuid() + 1,
                                asset, os.getuid(), asset_sha)
        marker.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "metadata"):
            linux_media.storage(marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        marker.chmod(0o644)
        marker.write_bytes(b"other\n")
        with self.assertRaisesRegex(ValueError, "changed"):
            linux_media.storage(marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        marker.write_bytes(b"ready\n")
        marker.chmod(0o644)
        linked = marker.with_name("linked-ready")
        os.link(marker, linked)
        with self.assertRaisesRegex(ValueError, "metadata"):
            linux_media.storage(marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        linked.unlink()
        target = marker.with_name("target-ready")
        marker.rename(target)
        marker.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "missing or unsafe"):
            linux_media.storage(marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        marker.unlink()
        marker.mkdir()
        with self.assertRaisesRegex(ValueError, "metadata"):
            linux_media.storage(marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)

    def test_storage_rejects_changed_or_unsafe_fence_assets(self):
        sys_block, _dev_root, _mountinfo, marker, asset, asset_sha = self.fake_storage()
        with self.assertRaisesRegex(ValueError, "metadata"):
            linux_media.storage(marker, sys_block, os.getuid(),
                                asset, os.getuid() + 1, asset_sha)
        asset.chmod(0o700)
        with self.assertRaisesRegex(ValueError, "metadata"):
            linux_media.storage(marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        asset.chmod(0o755)
        original = asset.read_bytes()
        asset.write_bytes(b"changed fence fixture\n")
        asset.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "changed"):
            linux_media.storage(marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        asset.write_bytes(original)
        asset.chmod(0o755)
        linked = asset.with_name("linked-storage-fence")
        os.link(asset, linked)
        with self.assertRaisesRegex(ValueError, "metadata"):
            linux_media.storage(marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        linked.unlink()
        target = asset.with_name("target-storage-fence")
        asset.rename(target)
        asset.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "missing or unsafe"):
            linux_media.storage(marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        asset.unlink()
        asset.mkdir()
        with self.assertRaisesRegex(ValueError, "metadata"):
            linux_media.storage(marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        asset.rmdir()
        asset.write_bytes(b"x" * 65537)
        asset.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "metadata"):
            linux_media.storage(marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)

    def test_live_node_drift_mounts_and_holders_fail_admission(self):
        sys_block, _dev_root, mountinfo, marker, asset, asset_sha = self.fake_storage()
        disk, nodes = linux_media.storage(
            marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        captured = linux_media.node_inventory(nodes)
        other = sys_block / "applesftl1"
        (other / "holders").mkdir(parents=True)
        (other / "dev").write_text("9:0\n")
        with self.assertRaisesRegex(ValueError, "boot-fenced applesftl0"):
            linux_media.require_live_nodes(disk, nodes, captured)
        for path in sorted(other.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            else:
                path.rmdir()
        other.rmdir()
        added = sys_block / "applesftl0p3"
        (added / "holders").mkdir(parents=True)
        (added / "dev").write_text("8:3\n")
        (added / "ro").write_text("1\n")
        (added / "partition").write_text("3\n")
        (added / "start").write_text("89191128\n")
        (added / "size").write_text("34671960\n")
        with self.assertRaisesRegex(ValueError, "changed"):
            linux_media.require_live_nodes(disk, nodes, captured)
        for path in sorted(added.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            else:
                path.rmdir()
        added.rmdir()
        (nodes[1] / "dev").write_text("8:9\n")
        with self.assertRaisesRegex(ValueError, "changed"):
            linux_media.require_live_nodes(disk, nodes, captured)
        (nodes[1] / "dev").write_text("8:1\n")
        mountinfo.write_text("21 1 8:2 / /private/var rw - hfs hfs rw\n")
        with self.assertRaisesRegex(ValueError, "unmounted"):
            linux_media.require_idle(nodes, mountinfo)
        mountinfo.write_text("1 0 0:1 / / rw - tmpfs tmpfs rw\n")
        (nodes[2] / "holders" / "dm-0").write_text("")
        with self.assertRaisesRegex(ValueError, "active holder"):
            linux_media.require_idle(nodes, mountinfo)
        mountinfo.write_text("malformed\n")
        with self.assertRaisesRegex(ValueError, "mount table"):
            linux_media.require_idle(nodes, mountinfo)

    def test_post_reread_wait_accepts_only_the_exact_p105_inventory(self):
        sys_block, dev_root, _mountinfo, marker, asset, asset_sha = self.fake_storage()
        disk, nodes = linux_media.storage(
            marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        original = linux_media.node_inventory(nodes)
        (nodes[2] / "size").write_text("83886080\n")

        def publish(_seconds):
            p3 = sys_block / "applesftl0p3"
            (p3 / "holders").mkdir(parents=True)
            (p3 / "dev").write_text("8:3\n")
            (p3 / "ro").write_text("1\n")
            (p3 / "partition").write_text("3\n")
            (p3 / "start").write_text("89191128\n")
            (p3 / "size").write_text("34671960\n")
            (dev_root / "applesftl0p3").write_bytes(b"")

        with patch.object(linux_media.time, "sleep", side_effect=publish):
            current_disk, current_nodes = linux_media.wait_updated_inventory(
                disk, original, dev_root, timeout_seconds=1, poll_seconds=0)
        self.assertEqual(current_disk.name, "applesftl0")
        self.assertEqual([node.name for node in current_nodes],
                         ["applesftl0", "applesftl0p1", "applesftl0p2", "applesftl0p3"])
        (sys_block / "applesftl9" / "holders").mkdir(parents=True)
        (sys_block / "applesftl9" / "dev").write_text("9:0\n")
        with self.assertRaisesRegex(ValueError, "unexpected"):
            linux_media.wait_updated_inventory(disk, original, dev_root,
                                               timeout_seconds=0, poll_seconds=0)

    def test_refence_fences_every_current_child_before_the_parent(self):
        sys_block, _dev_root, _mountinfo, marker, asset, asset_sha = self.fake_storage()
        disk, nodes = linux_media.storage(
            marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        expected = linux_media.node_inventory(nodes)
        added = sys_block / "applesftl0p3"
        (added / "holders").mkdir(parents=True)
        (added / "dev").write_text("8:3\n")
        (added / "ro").write_text("1\n")
        (added / "partition").write_text("3\n")
        (added / "start").write_text("89191128\n")
        (added / "size").write_text("34671960\n")
        media = self.dir / "refence-media"
        media.write_bytes(b"fixture")
        events = []
        parent = {"read_only": False}
        local = {"applesftl0p1": False, "applesftl0p2": False, "applesftl0p3": False}

        def opened(node, _flags):
            events.append(node.name)
            return os.open(media, os.O_RDONLY)

        def fenced(checked):
            names = [node.name for node in checked]
            if disk.name not in names:
                self.assertFalse(parent["read_only"])
                self.assertTrue(all(local[name] for name in names))
            else:
                self.assertTrue(parent["read_only"])
                self.assertTrue(all(parent["read_only"] or local.get(name, False)
                                    for name in names))

        def set_fence(_fd, selected, value):
            self.assertTrue(value)
            if selected.name == disk.name:
                self.assertTrue(all(local.values()))
                parent["read_only"] = True
                events.append("parent")
            else:
                self.assertFalse(parent["read_only"])
                local[selected.name] = True

        with patch.object(linux_media, "require_whole"), \
             patch.object(linux_media, "require_idle") as idle, \
             patch.object(linux_media, "require_fenced", side_effect=fenced), \
             patch.object(linux_media, "set_read_only", side_effect=set_fence), \
             patch.object(linux_media, "open_node", side_effect=opened):
            linux_media.restore_fence(
                object(), disk, expected, marker, os.getuid(), asset, os.getuid(), asset_sha)
        self.assertEqual(events, ["applesftl0p1", "applesftl0p2", "applesftl0p3", "parent"])
        idle.assert_called_once()

    def test_refence_failure_still_attempts_every_remaining_child(self):
        sys_block, _dev_root, _mountinfo, marker, asset, asset_sha = self.fake_storage()
        disk, nodes = linux_media.storage(
            marker, sys_block, os.getuid(), asset, os.getuid(), asset_sha)
        expected = linux_media.node_inventory(nodes)
        media = self.dir / "refence-failure-media"
        media.write_bytes(b"fixture")
        events = []

        def opened(node, _flags):
            events.append(node.name)
            if node.name.endswith("p1"):
                raise OSError("injected child refence failure")
            return os.open(media, os.O_RDONLY)

        def set_fence(_fd, selected, _value):
            if selected.name == disk.name:
                events.append("parent")

        with patch.object(linux_media, "require_whole"), \
             patch.object(linux_media, "require_idle"), \
             patch.object(linux_media, "set_read_only", side_effect=set_fence), \
             patch.object(linux_media, "open_node", side_effect=opened), \
             self.assertRaisesRegex(ValueError, "could not refence"):
            linux_media.restore_fence(
                object(), disk, expected, marker, os.getuid(), asset, os.getuid(), asset_sha)
        self.assertEqual(events, ["applesftl0p1", "applesftl0p2", "parent"])

    def test_apply_uses_one_read_only_kernel_update_and_fences_new_p3(self):
        disk = object()
        nodes = [object(), object(), object()]
        updated_nodes = [object(), object(), object(), object()]
        media = self.dir / "media"
        media.write_bytes(b"payload")
        events = []
        plan = plain_ticket(dest="p105-allocated")
        after = base64.b64decode(plan["after"])
        evidence = updater_evidence(plan)
        completed_evidence = updater_evidence(plan, updated=True, flags=0xdf)
        request = {**plan, "anchors": {},
                   "expectedUpdate": {"capabilitiesSHA256":
                                      evidence["updateCapabilitiesSHA256"],
                                      "provider": evidence["provider"]}}
        original_inventory = (("applesftl0", "8:0", None),
                              ("applesftl0p1", "8:1", "1"),
                              ("applesftl0p2", "8:2", "2"))
        updated_inventory = (*original_inventory, ("applesftl0p3", "8:3", "3"))

        def opened(_node, flags):
            self.assertFalse(flags & os.O_RDWR)
            events.append("open-read")
            return os.open(media, os.O_RDONLY)

        def checked(_fd, _disk, read_only):
            self.assertTrue(read_only)
            events.append("checked-ro")

        def transacted(_fd, _request, action):
            events.append("transaction-" + action)
            return {"pair": "original", "witnessesMatch": True}

        def dispatched(_fd, _before, _after):
            events.append("update")
            return evidence["updateRequestSHA256"]

        def reread(_fd, request_code, *args):
            self.assertEqual(request_code, linux_media.BLKRRPART)
            events.append("reread")
            return 0

        with patch.object(linux_media, "require_idle"), \
             patch.object(linux_media, "require_fenced"), \
             patch.object(linux_media, "checked_fence_asset",
                          return_value=linux_media.STORAGE_FENCE_SHA256), \
             patch.object(linux_media, "checked_marker"), \
             patch.object(linux_media, "node_inventory",
                          side_effect=[original_inventory, original_inventory,
                                       updated_inventory, updated_inventory]), \
             patch.object(linux_media, "require_inventory_shape"), \
             patch.object(linux_media, "require_partition_geometry"), \
             patch.object(linux_media, "require_live_nodes"), \
             patch.object(linux_media, "wait_updated_inventory",
                          return_value=(disk, updated_nodes)), \
             patch.object(linux_media, "open_node", side_effect=opened), \
             patch.object(linux_media, "require_whole", side_effect=checked), \
             patch.object(linux_media, "set_read_only") as set_read_only, \
             patch.object(linux_media, "latch_children_read_only") as latch_children, \
             patch.object(linux_media, "inventory_evidence",
                          return_value=completed_evidence["inventory"]), \
             patch.object(linux_media, "transaction", side_effect=transacted), \
             patch.object(linux_media, "update_capabilities",
                          side_effect=[(evidence["updateCapabilities"],
                                        evidence["updateCapabilitiesSHA256"]),
                                       (evidence["updateCapabilities"],
                                        evidence["updateCapabilitiesSHA256"]),
                                       (completed_evidence["updateCapabilities"],
                                        completed_evidence["updateCapabilitiesSHA256"])]), \
             patch.object(linux_media, "dispatch_update", side_effect=dispatched) as update, \
             patch.object(linux_media, "read", return_value=after), \
             patch.object(linux_media.fcntl, "ioctl", side_effect=reread):
            result = linux_media.execute(disk, nodes, request, "apply")
        expected = qualified_result(
            {"pair": "proposed", "headerSHA256": [recovery.sha(after)] * 2,
             "witnessesMatch": True,
             "kernelUpdate": {"ioctl": "APPLE_SFTL_IOC_UPDATE_LWVM",
                              "ioctlNumber": linux_media.APPLE_SFTL_IOC_UPDATE_LWVM,
                              "dispatchCount": 1,
                              "requestSHA256": evidence["updateRequestSHA256"],
                              "admittedCapabilitiesSHA256":
                                  evidence["updateCapabilitiesSHA256"],
                              "completedCapabilitiesSHA256":
                                  completed_evidence["updateCapabilitiesSHA256"],
                              "consumed": True,
                              "partitionReread": True, "fenceVerified": True}},
            plan, updated=True, flags=0xdf)
        self.assertEqual(result, expected)
        update.assert_called_once()
        self.assertEqual(set_read_only.call_count, 2)
        self.assertTrue(all(call.args[1] is disk and call.args[2] is True
                            for call in set_read_only.call_args_list))
        latch_children.assert_called_once_with(updated_nodes)
        self.assertLess(events.index("transaction-preflight"), events.index("update"))
        self.assertLess(events.index("update"), events.index("reread"))
        self.assertNotIn("open-write", events)

    def test_update_error_inspects_caps_then_both_headers_without_retry_or_reread(self):
        plan = plain_ticket(dest="p105-allocated")
        before, after = (base64.b64decode(plan[key]) for key in ("before", "after"))
        admitted = updater_evidence(plan)
        consumed = updater_evidence(plan, flags=0xd7)
        inventory = (("applesftl0", "8:0", None),
                     ("applesftl0p1", "8:1", "1"),
                     ("applesftl0p2", "8:2", "2"))
        nodes = [object(), object(), object()]
        order = []

        def caps(*_args):
            order.append("caps")
            return consumed["updateCapabilities"], consumed["updateCapabilitiesSHA256"], []
        def read_header(_fd, offset):
            order.append("primary" if offset == 0 else "backup")
            return before if offset == 0 else after

        with patch.object(linux_media, "relaxed_update_capabilities", side_effect=caps), \
             patch.object(linux_media, "read", side_effect=read_header), \
             patch.object(linux_media, "require_whole"), \
             patch.object(linux_media, "require_live_nodes"), \
             patch.object(linux_media, "require_fenced"), \
             patch.object(linux_media, "require_idle"), \
             patch.object(linux_media, "inventory_evidence",
                          return_value=consumed["inventory"]), \
             patch.object(linux_media, "checked_fence_asset",
                          return_value=linux_media.STORAGE_FENCE_SHA256), \
             patch.object(linux_media, "checked_marker"):
            result = linux_media.update_failure_result(
                17, object(), nodes, before, after,
                linux_media.UpdateDispatchError(errno.EIO, "ioctl-error"),
                admitted["updateCapabilitiesSHA256"],
                linux_media.STORAGE_FENCE_SHA256, admitted["updateRequestSHA256"],
                inventory, Path("/marker"), 0, Path("/asset"), 0,
                linux_media.STORAGE_FENCE_SHA256)
        self.assertEqual(order, ["caps", "primary", "backup"])
        self.assertEqual(result, failed_update_result(plan))
        recovery.checked_update_failure(plan, result, admitted)
        hostile = []
        for mutate in (
                lambda value: value.update(pair="other"),
                lambda value: value["headerSHA256"].__setitem__(0, None),
                lambda value: value.update(inventory=None),
                lambda value: value["kernelUpdate"].update(part0ReadOnly=False)):
            value = json.loads(json.dumps(result))
            mutate(value)
            if value.get("pair") != result["pair"]:
                value["kernelUpdate"]["pair"] = value["pair"]
            if value["headerSHA256"] != result["headerSHA256"]:
                value["kernelUpdate"]["headerSHA256"] = value["headerSHA256"]
            hostile.append(value)
        for value in hostile:
            with self.subTest(value=value), self.assertRaises(ValueError):
                recovery.checked_update_failure(plan, value, admitted)

    def test_execute_update_error_dispatches_once_then_inspects_without_partition_reread(self):
        plan = plain_ticket(dest="p105-allocated")
        before, after = (base64.b64decode(plan[key]) for key in ("before", "after"))
        admitted = updater_evidence(plan)
        consumed = updater_evidence(plan, flags=0xd7)
        request = {**plan, "anchors": {},
                   "expectedUpdate": {
                       "capabilitiesSHA256": admitted["updateCapabilitiesSHA256"],
                       "provider": admitted["provider"],
                   }}
        inventory = (("applesftl0", "8:0", None),
                     ("applesftl0p1", "8:1", "1"),
                     ("applesftl0p2", "8:2", "2"))
        disk, nodes = object(), [object(), object(), object()]
        media = self.dir / "failed-update-media"
        media.write_bytes(b"fixture")
        events = []

        def opened(_node, flags):
            self.assertFalse(flags & os.O_RDWR)
            return os.open(media, os.O_RDONLY)

        def dispatch(*_args):
            events.append("dispatch")
            raise linux_media.UpdateDispatchError(errno.EIO, "ioctl-error")

        def caps(*_args):
            events.append("caps")
            return consumed["updateCapabilities"], consumed["updateCapabilitiesSHA256"], []

        def read_header(_fd, offset):
            events.append("primary" if offset == 0 else "backup")
            return before if offset == 0 else after

        with patch.object(linux_media, "checked_fence_asset",
                          return_value=linux_media.STORAGE_FENCE_SHA256), \
             patch.object(linux_media, "checked_marker"), \
             patch.object(linux_media, "node_inventory", return_value=inventory), \
             patch.object(linux_media, "require_live_nodes"), \
             patch.object(linux_media, "require_idle"), \
             patch.object(linux_media, "require_fenced"), \
             patch.object(linux_media, "open_node", side_effect=opened), \
             patch.object(linux_media, "set_read_only"), \
             patch.object(linux_media, "require_whole"), \
             patch.object(linux_media, "require_inventory_shape"), \
             patch.object(linux_media, "require_partition_geometry"), \
             patch.object(linux_media, "transaction",
                          return_value={"pair": "original", "witnessesMatch": True}), \
             patch.object(linux_media, "update_capabilities",
                          return_value=(admitted["updateCapabilities"],
                                        admitted["updateCapabilitiesSHA256"])), \
             patch.object(linux_media, "dispatch_update", side_effect=dispatch) as update, \
             patch.object(linux_media, "relaxed_update_capabilities", side_effect=caps), \
             patch.object(linux_media, "read", side_effect=read_header), \
             patch.object(linux_media, "inventory_evidence",
                          return_value=consumed["inventory"]), \
             patch.object(linux_media.fcntl, "ioctl") as ioctl:
            result = linux_media.execute(disk, nodes, request, "apply")

        self.assertEqual(events, ["dispatch", "caps", "primary", "backup"])
        update.assert_called_once()
        ioctl.assert_not_called()
        self.assertEqual(result, failed_update_result(plan))
        recovery.checked_update_failure(plan, result, admitted)

    def test_post_dispatch_reread_error_returns_structured_inspection(self):
        plan = plain_ticket(dest="p105-allocated")
        before, after = (base64.b64decode(plan[key]) for key in ("before", "after"))
        admitted = updater_evidence(plan)
        consumed = updater_evidence(plan, flags=0xd7)
        request = {**plan, "anchors": {},
                   "expectedUpdate": {
                       "capabilitiesSHA256": admitted["updateCapabilitiesSHA256"],
                       "provider": admitted["provider"],
                   }}
        inventory = (("applesftl0", "8:0", None),
                     ("applesftl0p1", "8:1", "1"),
                     ("applesftl0p2", "8:2", "2"))
        disk, nodes = object(), [object(), object(), object()]
        media = self.dir / "post-dispatch-error-media"
        media.write_bytes(b"fixture")
        events = []

        def opened(_node, flags):
            self.assertFalse(flags & os.O_RDWR)
            return os.open(media, os.O_RDONLY)

        def dispatch(*_args):
            events.append("dispatch")
            return admitted["updateRequestSHA256"]

        def read_header(_fd, offset):
            events.append("primary" if offset == 0 else "backup")
            return after

        def caps(*_args):
            events.append("inspection-caps")
            return consumed["updateCapabilities"], consumed["updateCapabilitiesSHA256"], []

        def partition_reread(_fd, command, *_args):
            self.assertEqual(command, linux_media.BLKRRPART)
            events.append("partition-reread")
            raise OSError(errno.EIO, "injected partition reread error")

        with patch.object(linux_media, "checked_fence_asset",
                          return_value=linux_media.STORAGE_FENCE_SHA256), \
             patch.object(linux_media, "checked_marker"), \
             patch.object(linux_media, "node_inventory", return_value=inventory), \
             patch.object(linux_media, "require_live_nodes"), \
             patch.object(linux_media, "require_idle"), \
             patch.object(linux_media, "require_fenced"), \
             patch.object(linux_media, "open_node", side_effect=opened), \
             patch.object(linux_media, "set_read_only"), \
             patch.object(linux_media, "require_whole"), \
             patch.object(linux_media, "require_inventory_shape"), \
             patch.object(linux_media, "require_partition_geometry"), \
             patch.object(linux_media, "transaction",
                          return_value={"pair": "original", "witnessesMatch": True}), \
             patch.object(linux_media, "update_capabilities",
                          side_effect=[(admitted["updateCapabilities"],
                                        admitted["updateCapabilitiesSHA256"]),
                                       (admitted["updateCapabilities"],
                                        admitted["updateCapabilitiesSHA256"]),
                                       (consumed["updateCapabilities"],
                                        consumed["updateCapabilitiesSHA256"])]), \
             patch.object(linux_media, "dispatch_update", side_effect=dispatch) as update, \
             patch.object(linux_media, "relaxed_update_capabilities", side_effect=caps), \
             patch.object(linux_media, "read", side_effect=read_header), \
             patch.object(linux_media, "inventory_evidence",
                          return_value=consumed["inventory"]), \
             patch.object(linux_media.fcntl, "ioctl", side_effect=partition_reread) as ioctl:
            result = linux_media.execute(disk, nodes, request, "apply")

        self.assertEqual(events, ["dispatch", "primary", "backup",
                                  "partition-reread", "inspection-caps",
                                  "primary", "backup"])
        update.assert_called_once()
        ioctl.assert_called_once()
        self.assertEqual(result["pair"], "proposed")
        self.assertEqual(result["headerSHA256"], [recovery.sha(after)] * 2)
        self.assertEqual(result["kernelUpdate"]["dispatchError"], "post-dispatch-error")
        self.assertEqual(result["kernelUpdate"]["errno"], errno.EIO)
        recovery.checked_update_failure(plan, result, admitted)

    def test_dispatch_persists_structured_update_failure_for_inspection(self):
        plan = plain_ticket(dest="p105-allocated")
        layout = self.review(plan)
        fresh = qualified_result(
            {"pair": "original", "headerSHA256": [
                recovery.sha(base64.b64decode(plan["before"]))] * 2,
             "witnessesMatch": True}, plan)
        receipt = {"result": fresh}
        failure = failed_update_result(plan)
        with patch.object(recovery, "run_linux", return_value=failure), \
                self.assertRaises(recovery.UpdateInspectionRequired) as raised:
            recovery.dispatch_apply(
                None, plan, layout, self.dir, layout["planID"], {}, receipt, b"worker",
                fresh=fresh)
        self.assertEqual(raised.exception.result, failure)
        saved = self.dir / "recovery-failure-readback.json"
        self.assertEqual(json.loads(saved.read_bytes()), failure)
        self.assertFalse((self.dir / "recovery-readback.json").exists())

    def test_failure_readback_persistence_error_keeps_the_validated_worker_result(self):
        plan = plain_ticket(dest="p105-allocated")
        layout = self.review(plan)
        fresh = qualified_result(
            {"pair": "original", "headerSHA256": [
                recovery.sha(base64.b64decode(plan["before"]))] * 2,
             "witnessesMatch": True}, plan)
        receipt = {"result": fresh}
        failure = failed_update_result(plan)

        with patch.object(recovery, "run_linux", return_value=failure), \
             patch.object(recovery, "persist_idempotent",
                          side_effect=OSError("injected failure-readback persistence error")), \
             self.assertRaises(recovery.UpdateInspectionRequired) as raised:
            recovery.dispatch_apply(
                None, plan, layout, self.dir, layout["planID"], {}, receipt, b"worker",
                fresh=fresh)
        self.assertEqual(raised.exception.result, failure)
        self.assertIsInstance(raised.exception.__cause__, OSError)
        self.assertFalse((self.dir / "recovery-failure-readback.json").exists())

    def test_preflight_failure_never_lowers_the_storage_fence(self):
        media = self.dir / "media"
        media.write_bytes(b"payload")
        disk, nodes = object(), [object(), object(), object()]
        request, evidence = self.kernel_apply_request()
        def opened(_node, _flags):
            return os.open(media, os.O_RDONLY)
        with patch.object(linux_media, "require_idle"), \
             patch.object(linux_media, "require_fenced"), \
             patch.object(linux_media, "checked_fence_asset",
                          return_value=linux_media.STORAGE_FENCE_SHA256), \
             patch.object(linux_media, "checked_marker"), \
             patch.object(linux_media, "node_inventory", return_value=(("applesftl0", "8:0", None),)), \
             patch.object(linux_media, "require_live_nodes"), \
             patch.object(linux_media, "open_node", side_effect=opened), \
             patch.object(linux_media, "set_read_only"), \
             patch.object(linux_media, "require_whole"), \
             patch.object(linux_media, "update_capabilities",
                          return_value=(evidence["updateCapabilities"],
                                        evidence["updateCapabilitiesSHA256"])), \
             patch.object(linux_media, "transaction", side_effect=ValueError("changed witness")), \
             patch.object(linux_media, "dispatch_update") as update:
            with self.assertRaisesRegex(ValueError, "changed witness"):
                linux_media.execute(disk, nodes, request, "apply")
            update.assert_not_called()

    def test_marker_change_before_the_writable_window_stops_apply(self):
        media = self.dir / "media"
        media.write_bytes(b"payload")
        disk, nodes = object(), [object(), object(), object()]
        request, evidence = self.kernel_apply_request()

        def opened(_node, _flags):
            return os.open(media, os.O_RDONLY)

        with patch.object(linux_media, "require_idle"), \
             patch.object(linux_media, "require_fenced"), \
             patch.object(linux_media, "checked_fence_asset",
                          return_value=linux_media.STORAGE_FENCE_SHA256), \
             patch.object(linux_media, "checked_marker",
                          side_effect=["marker", ValueError("changed marker")]), \
             patch.object(linux_media, "node_inventory",
                          return_value=(("applesftl0", "8:0", None),)), \
             patch.object(linux_media, "require_live_nodes"), \
             patch.object(linux_media, "require_inventory_shape"), \
             patch.object(linux_media, "require_partition_geometry"), \
             patch.object(linux_media, "open_node", side_effect=opened), \
             patch.object(linux_media, "set_read_only"), \
             patch.object(linux_media, "require_whole"), \
             patch.object(linux_media, "update_capabilities",
                          return_value=(evidence["updateCapabilities"],
                                        evidence["updateCapabilitiesSHA256"])), \
             patch.object(linux_media, "transaction", return_value={"pair": "original"}), \
             patch.object(linux_media, "dispatch_update") as update:
            with self.assertRaisesRegex(ValueError, "changed marker"):
                linux_media.execute(disk, nodes, request, "apply")
            update.assert_not_called()

    def test_fence_asset_change_before_the_writable_window_stops_apply(self):
        media = self.dir / "media"
        media.write_bytes(b"payload")
        disk, nodes = object(), [object(), object(), object()]
        request, evidence = self.kernel_apply_request()

        def opened(_node, _flags):
            return os.open(media, os.O_RDONLY)

        with patch.object(linux_media, "require_idle"), \
             patch.object(linux_media, "require_fenced"), \
             patch.object(linux_media, "checked_fence_asset",
                          side_effect=[linux_media.STORAGE_FENCE_SHA256,
                                       ValueError("changed asset")]), \
             patch.object(linux_media, "checked_marker"), \
             patch.object(linux_media, "node_inventory",
                          return_value=(("applesftl0", "8:0", None),)), \
             patch.object(linux_media, "require_live_nodes"), \
             patch.object(linux_media, "require_inventory_shape"), \
             patch.object(linux_media, "require_partition_geometry"), \
             patch.object(linux_media, "open_node", side_effect=opened), \
             patch.object(linux_media, "set_read_only"), \
             patch.object(linux_media, "require_whole"), \
             patch.object(linux_media, "update_capabilities",
                          return_value=(evidence["updateCapabilities"],
                                        evidence["updateCapabilitiesSHA256"])), \
             patch.object(linux_media, "transaction", return_value={"pair": "original"}), \
             patch.object(linux_media, "dispatch_update") as update:
            with self.assertRaisesRegex(ValueError, "changed asset"):
                linux_media.execute(disk, nodes, request, "apply")
            update.assert_not_called()

    def test_lost_reply_leaves_host_intent_and_refuses_second_apply(self):
        plan = plain_ticket(dest="p105-allocated")
        checked = self.review(plan)
        anchors = {str(p):"f"*64 for p in recovery.offsets(base64.b64decode(plan["before"]),TARGET,SOURCE).values()}
        recovery.persist(self.dir/"offline-proof.json",dict(kind="resize-hfs.offline-proof.v1",
            planID=checked["planID"], filesystemBytes=TARGET, fsckExit=0, anchors=anchors))
        with patch.object(recovery,"run_linux",side_effect=TimeoutError("preflight disconnected")) as probe:
            with self.assertRaises(TimeoutError):
                recovery.preflight(None,plan,checked,self.dir)
            self.assertEqual(probe.call_args.args[3], "preflight")
            self.assertFalse((self.dir/"linux-preflight.json").exists())
            self.assertFalse((self.dir/"write-intent.json").exists())
        before_hash = recovery.sha(base64.b64decode(plan["before"]))
        preflight = qualified_result(
            {"pair":"original", "witnessesMatch":True, "headerSHA256":[before_hash]*2},
            plan)
        with patch.object(recovery,"run_linux",return_value=preflight):
            receipt = recovery.preflight(None,plan,checked,self.dir)
        self.assertEqual(receipt["kind"], "resize-hfs.linux-preflight.v1")
        self.assertEqual(receipt["orchardRecoveryRevision"], recovery.ORCHARD_RECOVERY_REVISION)
        self.assertEqual(receipt["storageFenceSHA256"], recovery.STORAGE_FENCE_SHA256)
        self.assertFalse((self.dir/"write-intent.json").exists())
        with patch.object(recovery,"run_linux",side_effect=TimeoutError("fresh disconnected")):
            with self.assertRaises(TimeoutError):
                recovery.apply(None,plan,checked,self.dir,checked["planID"])
        self.assertFalse((self.dir/"write-intent.json").exists())
        with patch.object(recovery,"run_linux",
                          side_effect=[preflight, TimeoutError("disconnected")]) as calls:
            with self.assertRaises(TimeoutError):
                recovery.apply(None,plan,checked,self.dir,checked["planID"])
            with self.assertRaises(FileExistsError):
                recovery.apply(None,plan,checked,self.dir,checked["planID"])
            self.assertEqual([call.args[3] for call in calls.call_args_list],
                             ["preflight", "apply"])
        intent = json.loads((self.dir/"write-intent.json").read_text())
        self.assertEqual(intent["plan"], plan)
        self.assertEqual(intent["orchardRecoveryRevision"], recovery.ORCHARD_RECOVERY_REVISION)
        self.assertEqual(intent["storageFenceSHA256"], recovery.STORAGE_FENCE_SHA256)

    def test_apply_requires_a_fresh_plan_proof_and_worker_bound_preflight(self):
        plan = plain_ticket(dest="p105-allocated")
        checked = self.review(plan)
        anchors = {str(p):"f"*64 for p in recovery.offsets(
            base64.b64decode(plan["before"]), TARGET, SOURCE).values()}
        proof = dict(kind="resize-hfs.offline-proof.v1", planID=checked["planID"],
                     filesystemBytes=TARGET, fsckExit=0, anchors=anchors)
        recovery.persist(self.dir/"offline-proof.json", proof)
        before_hash = recovery.sha(base64.b64decode(plan["before"]))
        result = qualified_result(
            {"pair":"original", "witnessesMatch":True, "headerSHA256":[before_hash]*2})
        now = 10_000

        with patch.object(recovery.time, "time", return_value=now):
            with self.assertRaisesRegex(ValueError, "fresh Linux recovery preflight"):
                recovery.apply(None, plan, checked, self.dir, "wrong")
            with patch.object(recovery, "run_linux", return_value=result):
                receipt = recovery.preflight(None, plan, checked, self.dir)
            self.assertFalse((self.dir/"write-intent.json").exists())
            with patch.object(recovery, "run_linux") as worker:
                with self.assertRaisesRegex(ValueError, "exact plan ID"):
                    recovery.apply(None, plan, checked, self.dir, "wrong")
                worker.assert_not_called()

        receipt_path = self.dir / "linux-preflight.json"
        mutations = (
            {**receipt, "planSHA256":"0"*64},
            {**receipt, "proofSHA256":"0"*64},
            {**receipt, "workerSHA256":"0"*64},
            {**receipt, "orchardRecoveryRevision":"0"*40},
            {**receipt, "storageFenceSHA256":"0"*64},
            {**receipt, "observedAt":now-recovery.PREFLIGHT_MAX_AGE-1,
                        "expiresAt":now-1},
            {**receipt, "expiresAt":receipt["expiresAt"]+1},
        )
        for changed in mutations:
            with self.subTest(changed=changed):
                receipt_path.write_text(json.dumps(changed))
                with patch.object(recovery.time, "time", return_value=now), \
                     patch.object(recovery, "run_linux") as worker:
                    with self.assertRaisesRegex(ValueError, "fresh Linux recovery preflight"):
                        recovery.apply(None, plan, checked, self.dir, checked["planID"])
                    worker.assert_not_called()

        receipt_path.write_text(json.dumps({**receipt, "result":{**result, "witnessesMatch":False}}))
        with patch.object(recovery.time, "time", return_value=now), \
             patch.object(recovery, "run_linux") as worker:
            with self.assertRaisesRegex(ValueError, "did not verify"):
                recovery.apply(None, plan, checked, self.dir, checked["planID"])
            worker.assert_not_called()

        receipt_path.write_text(json.dumps(receipt))
        (self.dir/"offline-proof.json").write_text(json.dumps({**proof, "fsckOutput":"changed"}))
        with patch.object(recovery.time, "time", return_value=now), \
             patch.object(recovery, "run_linux") as worker:
            with self.assertRaisesRegex(ValueError, "fresh Linux recovery preflight"):
                recovery.apply(None, plan, checked, self.dir, checked["planID"])
            worker.assert_not_called()

        (self.dir/"offline-proof.json").write_text(json.dumps(proof))
        changed_plan = {**plan, "usedBytes":plan["usedBytes"]+BLOCK}
        with patch.object(recovery.time, "time", return_value=now), \
             patch.object(recovery, "run_linux") as worker:
            with self.assertRaisesRegex(ValueError, "fresh Linux recovery preflight"):
                recovery.apply(None, changed_plan, checked, self.dir, checked["planID"])
            worker.assert_not_called()

    def test_worker_bytes_stay_frozen_from_admission_through_dispatch(self):
        plan = plain_ticket(dest="p105-allocated")
        checked = self.review(plan)
        anchors = {str(p): "f" * 64 for p in recovery.offsets(
            base64.b64decode(plan["before"]), TARGET, SOURCE).values()}
        proof = dict(kind="resize-hfs.offline-proof.v1", planID=checked["planID"],
                     filesystemBytes=TARGET, fsckExit=0, anchors=anchors)
        recovery.persist(self.dir / "offline-proof.json", proof)
        before_hash = recovery.sha(base64.b64decode(plan["before"]))
        preflight_result = qualified_result(
            {"pair": "original", "witnessesMatch": True,
             "headerSHA256": [before_hash] * 2})
        first = b'print("first")\n'
        second = b'print("second")\n'
        worker_path = self.dir / "linux-worker.py"
        worker_path.write_bytes(first)
        captured = []

        def preflight_call(_remote, _plan, _proof, action, worker, expected_identity=None,
                           expected_update=None):
            self.assertEqual(action, "preflight")
            self.assertIsNone(expected_identity)
            self.assertIsNone(expected_update)
            captured.append(worker)
            worker_path.write_bytes(second)
            return preflight_result

        with patch.object(recovery, "WORKER", worker_path), \
                patch.object(recovery, "run_linux", side_effect=preflight_call):
            receipt = recovery.preflight(None, plan, checked, self.dir)
        self.assertEqual(captured, [first])
        self.assertEqual(receipt["workerSHA256"], recovery.sha(first))

        with patch.object(recovery, "WORKER", worker_path), \
                self.assertRaisesRegex(ValueError, "fresh Linux recovery preflight"):
            recovery.admit_apply(plan, checked, self.dir, checked["planID"])

        worker_path.write_bytes(first)
        with patch.object(recovery, "WORKER", worker_path):
            admitted_proof, admitted_receipt, frozen = recovery.admit_apply(
                plan, checked, self.dir, checked["planID"])
        self.assertEqual(frozen, first)
        worker_path.write_bytes(second)
        after_hash = recovery.sha(base64.b64decode(plan["after"]))
        admitted_evidence = updater_evidence(plan)
        completed_evidence = updater_evidence(plan, updated=True, flags=0xdf)
        applied = qualified_result(
            {"pair": "proposed", "headerSHA256": [after_hash] * 2,
             "kernelUpdate": {"ioctl": "APPLE_SFTL_IOC_UPDATE_LWVM",
                              "ioctlNumber": linux_media.APPLE_SFTL_IOC_UPDATE_LWVM,
                              "dispatchCount": 1,
                              "requestSHA256": admitted_evidence["updateRequestSHA256"],
                              "admittedCapabilitiesSHA256":
                                  admitted_evidence["updateCapabilitiesSHA256"],
                              "completedCapabilitiesSHA256":
                                  completed_evidence["updateCapabilitiesSHA256"],
                              "consumed": True, "partitionReread": True,
                              "fenceVerified": True}},
            plan, updated=True, flags=0xdf)

        def apply_call(_remote, _plan, _proof, action, worker, expected_identity=None,
                       expected_update=None):
            self.assertEqual(action, "apply")
            self.assertEqual(worker, first)
            self.assertIsNone(expected_identity)
            self.assertEqual(expected_update,
                             {"capabilitiesSHA256":
                                  admitted_evidence["updateCapabilitiesSHA256"],
                              "provider": admitted_evidence["provider"]})
            return applied

        with patch.object(recovery, "WORKER", worker_path), \
                patch.object(recovery, "run_linux", side_effect=apply_call):
            result = recovery.dispatch_apply(
                None, plan, checked, self.dir, checked["planID"], admitted_proof,
                admitted_receipt, frozen, fresh=admitted_receipt["result"])
        self.assertEqual(result, applied)
        self.assertEqual(json.loads((self.dir / "recovery-readback.json").read_bytes()), applied)

    def test_linux_dispatch_guard_checks_identity_before_frozen_worker(self):
        identity_path = self.dir / "identity.json"
        sentinel = self.dir / "worker-ran"
        expected = {"profile": "p105ap", "ecid": 0x123456789ABC,
                    "boot_id": "12345678-1234-4234-8234-123456789abc"}
        worker = ("from pathlib import Path\n" +
                  f"Path({str(sentinel)!r}).write_text('ran')\n").encode()

        invalid = (
            {**expected, "ecid": expected["ecid"] + 1},
            {**expected, "profile": "p105"},
            {**expected, "boot_id": "12345678-1234-4234-8234-123456789abd"},
            {**expected, "extra": 1},
        )
        for record in invalid:
            with self.subTest(record=record):
                identity_path.write_text(json.dumps(record))
                identity_path.chmod(0o600)
                source = recovery.guarded_worker_source(
                    worker, expected, identity_path=str(identity_path), identity_uid=os.getuid())
                result = subprocess.run([sys.executable, "-c", source], capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(sentinel.exists())

        identity_path.write_text(json.dumps(expected))
        identity_path.chmod(0o600)
        source = recovery.guarded_worker_source(
            worker, expected, identity_path=str(identity_path), identity_uid=os.getuid())
        subprocess.run([sys.executable, "-c", source], check=True)
        self.assertEqual(sentinel.read_text(), "ran")

    def test_native_fsck_requires_unmounted_matching_identity_and_stable_raw_witnesses(self):
        from uuid import UUID
        plan = plain_ticket()
        checked = self.review(plan)
        before = base64.b64decode(plan["before"])
        hfs = (FIXTURES/"p105-40gib/hfs-primary.bin").read_bytes()
        def medium(name, size, part=None):
            base = 0x200 + 128*((part or 1)-1)
            uid = str(UUID(bytes=before[base+16:base+32])) if part else None
            begin = struct.unpack_from("<Q",before,base+32)[0] if part else 0
            return Media(name,1,part or 0,0,part or 0,begin,size,part,uid,None)
        system = medium("disk0s1s2",2_716_160_000,1)
        data = medium("disk0s1s1",SOURCE,2)
        providers = Providers(medium("disk0",linux_media.MEDIA),None,system,data)

        class Native:
            ssh = ["ssh","recovery"]
            mount = b"/dev/md0 on / (hfs, local)\n"
            marker = {"schema":1, "model":"iPad2,5", "build":"13G36",
                      "internal_volumes_expected_unmounted":True,
                      "root_device_expected":"/dev/md0", "ramdisk_bytes":33_554_432}
            def command(self, cmd, limit, label):
                if cmd.startswith("/bin/cat /private/etc/p105-recovery-build.json"):
                    return json.dumps(self.marker).encode()
                if "ioreg" in cmd:
                    return plistlib.dumps([])
                return self.mount
            def block(self, media, off):
                if media is providers.whole:
                    return before if off in (0,linux_media.BACKUP) else bytes(BLOCK)
                start = 1024 if off == 0 else BLOCK-1024
                return bytes(start)+hfs+bytes(BLOCK-start-512)
        live = Native()
        with patch.object(recovery,"offline_providers",return_value=providers), \
             patch.object(recovery,"bounded_output",return_value=b"Data appears to be OK") as fsck:
            proof = recovery.prove(live,plan,checked)
            self.assertEqual(len(proof["anchors"]),3)
            self.assertEqual(fsck.call_args.args[0][-1],"/sbin/fsck_hfs -f -n /dev/rdisk0s1s1")
            live.mount += b"/dev/disk0s1s1 on /private/var (hfs, local)\n"
            with self.assertRaisesRegex(ValueError, "unmounted"):
                recovery.prove(live,plan,checked)
            live.mount = b"/dev/md0 on / (hfs, local)\n"
            live.marker = {**live.marker, "build":"unexpected"}
            with self.assertRaisesRegex(ValueError, "identity differs"):
                recovery.prove(live,plan,checked)
            fsck.assert_called_once()


if __name__ == "__main__":
    unittest.main()
