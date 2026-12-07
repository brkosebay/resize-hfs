# SPDX-License-Identifier: MIT
"""Exercise the UIKit partition proposals, offline proof and real pair-write order using disposable files."""
import base64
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
FENCE_SCRIPT = recovery.ROOT / "recovery/p105_storage_fence.sh"


def plain_ticket(source="p105-40gib", dest="p105-released", target=TARGET, replace=False):
    before = (FIXTURES/source/"lwvm-primary.bin").read_bytes()
    after = (FIXTURES/dest/"lwvm-primary.bin").read_bytes()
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

    def test_pair_commit_requires_unmodified_native_witnesses_and_preserves_other_bytes(self):
        plan = plain_ticket()
        before, after = [base64.b64decode(plan[k]) for k in ("before","after")]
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
                linux_media.transaction(fd,{**req,"anchors":{**anchors,str(physical[1]):"0"*64}},"apply",lambda _:None)
            seen = []
            def flush(fd):
                seen.append((os.pread(fd,BLOCK,0),os.pread(fd,BLOCK,linux_media.BACKUP)))
            with patch.object(os, "pwrite") as writes:
                probe = linux_media.transaction(fd,req,"preflight",flush)
                writes.assert_not_called()
            self.assertTrue(probe["witnessesMatch"])
            self.assertEqual(probe["headerSHA256"],[recovery.sha(before)]*2)
            self.assertEqual(seen,[])
            result = linux_media.transaction(fd,req,"apply",flush)
            self.assertEqual(seen,[(before,after),(after,after)])
            self.assertEqual(result["headerSHA256"],[recovery.sha(after)]*2)
            self.assertTrue(all(os.pread(fd,BLOCK,p)==witness for p in physical))
            with self.assertRaisesRegex(ValueError,"preimage"):
                linux_media.transaction(fd,req,"apply",flush)

    def test_backup_flush_failure_preserves_primary_and_blocks_replay(self):
        plan = plain_ticket()
        before, after = (base64.b64decode(plan[key]) for key in ("before", "after"))
        physical = recovery.offsets(before, TARGET, SOURCE).values()
        # Unwritten witness blocks in the sparse file read as zeroes.
        request = {**plan, "anchors": {str(p): recovery.sha(bytes(BLOCK)) for p in physical}}
        image = self.dir / "disk"

        def fail_flush(fd):
            raise OSError("injected backup flush failure")

        with image.open("w+b") as disk:
            fd = disk.fileno()
            os.ftruncate(fd, linux_media.MEDIA)
            for offset in (0, linux_media.BACKUP):
                os.pwrite(fd, before, offset)
            with patch.object(os, "pwrite", wraps=os.pwrite) as writes:
                with self.assertRaisesRegex(OSError, "injected backup flush failure"):
                    linux_media.transaction(fd, request, "apply", fail_flush)
                writes.assert_called_once_with(fd, after, linux_media.BACKUP)

        with image.open("r+b") as reopened, patch.object(os, "pwrite") as writes:
            fd = reopened.fileno()
            status = linux_media.transaction(fd, request, "inspect", fail_flush)
            self.assertEqual(status, {"pair": "mixed", "headerSHA256": [recovery.sha(before), recovery.sha(after)]})
            for action in ("preflight", "apply"):
                with self.subTest(action=action), self.assertRaisesRegex(ValueError, "preimage"):
                    linux_media.transaction(fd, request, action, fail_flush)
            writes.assert_not_called()

    def fake_storage(self):
        sys_block = self.dir / "sys-class-block"
        dev_root = self.dir / "dev"
        sys_block.mkdir()
        dev_root.mkdir()
        for index, name in enumerate(("applesftl0", "applesftl0p1", "applesftl0p2")):
            node = sys_block / name
            (node / "holders").mkdir(parents=True)
            (node / "dev").write_text(f"8:{index}\n")
            (node / "ro").write_text("0\n")
            if name.startswith("applesftl0p"):
                (node / "partition").write_text(str(index))
            (dev_root / name).write_bytes(b"")
        mountinfo = self.dir / "mountinfo"
        mountinfo.write_text("1 0 0:1 / / rw - tmpfs tmpfs rw\n")
        marker = self.dir / "p105-storage-fence"
        return sys_block, dev_root, mountinfo, marker

    def test_boot_fence_rejects_ambiguity_and_fences_the_whole_disk_first(self):
        sys_block, dev_root, mountinfo, marker = self.fake_storage()
        log = self.dir / "blockdev.log"
        fake_blockdev = self.dir / "blockdev"
        fake_blockdev.write_text("""#!/bin/sh
set -eu
test "$1" = --setro
name=${2##*/}
printf '1\\n' > "$P105_SYS_BLOCK/$name/ro"
printf '%s\\n' "$name" >> "$P105_FENCE_LOG"
""")
        fake_blockdev.chmod(0o755)
        env = {**os.environ, "P105_SYS_BLOCK":str(sys_block), "P105_DEV_ROOT":str(dev_root),
               "P105_MOUNTINFO":str(mountinfo), "P105_FENCE_MARKER":str(marker),
               "P105_BLOCKDEV":str(fake_blockdev), "P105_FENCE_LOG":str(log),
               "P105_FENCE_TEST":"1", "P105_FENCE_WAIT":"4", "P105_FENCE_SLEEP":"true"}
        subprocess.run(["sh", FENCE_SCRIPT], env=env, check=True)
        self.assertEqual(log.read_text().splitlines(), ["applesftl0", "applesftl0p1", "applesftl0p2"])
        self.assertEqual(marker.read_text().splitlines(), ["resize-hfs.p105-storage-fence.v1",
            "whole=applesftl0", "node=applesftl0", "node=applesftl0p1", "node=applesftl0p2"])
        disk, nodes = linux_media.storage(marker, sys_block)
        self.assertEqual(disk.name, "applesftl0")
        linux_media.require_idle(nodes, mountinfo)
        linux_media.require_fenced(nodes)

        other = sys_block / "applesftl1"
        (other / "holders").mkdir(parents=True)
        (other / "dev").write_text("9:0\n")
        (other / "ro").write_text("0\n")
        (dev_root / "applesftl1").write_bytes(b"")
        log.unlink()
        failed = subprocess.run(["sh", FENCE_SCRIPT], env=env, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("more than one whole applesftl disk", failed.stderr)
        self.assertFalse(log.exists())
        with self.assertRaisesRegex(ValueError, "one whole"):
            linux_media.storage(marker, sys_block)

    def test_boot_fence_refuses_a_mounted_child_before_blockdev(self):
        sys_block, dev_root, mountinfo, marker = self.fake_storage()
        mountinfo.write_text("21 1 8:2 / /private/var rw - hfs hfs rw\n")
        log = self.dir / "blockdev.log"
        fake_blockdev = self.dir / "blockdev"
        fake_blockdev.write_text("#!/bin/sh\nprintf called >> \"$P105_FENCE_LOG\"\n")
        fake_blockdev.chmod(0o755)
        env = {**os.environ, "P105_SYS_BLOCK":str(sys_block), "P105_DEV_ROOT":str(dev_root),
               "P105_MOUNTINFO":str(mountinfo), "P105_FENCE_MARKER":str(marker),
               "P105_BLOCKDEV":str(fake_blockdev), "P105_FENCE_LOG":str(log),
               "P105_FENCE_TEST":"1", "P105_FENCE_WAIT":"4", "P105_FENCE_SLEEP":"true"}
        failed = subprocess.run(["sh", FENCE_SCRIPT], env=env, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("applesftl0p2 is mounted", failed.stderr)
        self.assertFalse(log.exists())

    def test_apply_lowers_fence_only_after_read_only_validation_and_always_restores_it(self):
        disk, nodes = object(), [object(), object(), object()]
        media = self.dir / "media"
        media.write_bytes(b"payload")
        events = []

        def opened(_node, flags):
            events.append("open-write" if flags & os.O_RDWR else "open-read")
            return os.open(media, os.O_RDWR if flags & os.O_RDWR else os.O_RDONLY)

        def checked(_fd, _disk, read_only):
            events.append("checked-ro" if read_only else "checked-rw")

        def changed(_fd, _disk, value):
            events.append("fence-up" if value else "fence-down")

        def transacted(_fd, _request, action, _flush):
            events.append("transaction-" + action)
            return {"pair":"proposed" if action == "apply" else "original"}

        with patch.object(linux_media, "require_idle"), \
             patch.object(linux_media, "require_fenced"), \
             patch.object(linux_media, "open_node", side_effect=opened), \
             patch.object(linux_media, "require_whole", side_effect=checked), \
             patch.object(linux_media, "set_read_only", side_effect=changed), \
             patch.object(linux_media, "restore_fence", side_effect=lambda *_: events.append("restore")), \
             patch.object(linux_media, "transaction", side_effect=transacted), \
             patch.object(linux_media.fcntl, "ioctl"):
            result = linux_media.execute(disk, nodes, {}, "apply")
        self.assertEqual(result, {"pair":"proposed"})
        self.assertLess(events.index("transaction-preflight"), events.index("fence-down"))
        self.assertLess(events.index("fence-down"), events.index("open-write"))
        self.assertLess(events.index("checked-rw"), events.index("transaction-apply"))
        self.assertEqual(events[-1], "restore")

        events.clear()
        def failed_transaction(_fd, _request, action, _flush):
            events.append("transaction-" + action)
            if action == "apply":
                raise OSError("injected write failure")
            return {"pair":"original"}
        with patch.object(linux_media, "require_idle"), \
             patch.object(linux_media, "require_fenced"), \
             patch.object(linux_media, "open_node", side_effect=opened), \
             patch.object(linux_media, "require_whole", side_effect=checked), \
             patch.object(linux_media, "set_read_only", side_effect=changed), \
             patch.object(linux_media, "restore_fence", side_effect=lambda *_: events.append("restore")), \
             patch.object(linux_media, "transaction", side_effect=failed_transaction):
            with self.assertRaisesRegex(OSError, "injected write failure"):
                linux_media.execute(disk, nodes, {}, "apply")
        self.assertEqual(events[-1], "restore")

    def test_preflight_failure_never_lowers_the_storage_fence(self):
        media = self.dir / "media"
        media.write_bytes(b"payload")
        disk, nodes = object(), [object(), object(), object()]
        def opened(_node, _flags):
            return os.open(media, os.O_RDONLY)
        with patch.object(linux_media, "require_idle"), \
             patch.object(linux_media, "require_fenced"), \
             patch.object(linux_media, "open_node", side_effect=opened), \
             patch.object(linux_media, "require_whole"), \
             patch.object(linux_media, "transaction", side_effect=ValueError("changed witness")), \
             patch.object(linux_media, "set_read_only") as changed, \
             patch.object(linux_media, "restore_fence") as restored:
            with self.assertRaisesRegex(ValueError, "changed witness"):
                linux_media.execute(disk, nodes, {}, "apply")
            changed.assert_not_called()
            restored.assert_not_called()

    def test_lost_reply_leaves_host_intent_and_refuses_second_apply(self):
        plan = plain_ticket()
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
        preflight = {"pair":"original", "witnessesMatch":True, "headerSHA256":[before_hash]*2}
        with patch.object(recovery,"run_linux",return_value=preflight):
            receipt = recovery.preflight(None,plan,checked,self.dir)
        self.assertEqual(receipt["kind"], "resize-hfs.linux-preflight.v1")
        self.assertFalse((self.dir/"write-intent.json").exists())
        with patch.object(recovery,"run_linux",side_effect=TimeoutError("disconnected")) as calls:
            with self.assertRaises(TimeoutError):
                recovery.apply(None,plan,checked,self.dir,checked["planID"])
            with self.assertRaises(FileExistsError):
                recovery.apply(None,plan,checked,self.dir,checked["planID"])
            self.assertEqual([call.args[3] for call in calls.call_args_list], ["apply"])
        self.assertEqual(json.loads((self.dir/"write-intent.json").read_text())["plan"],plan)

    def test_apply_requires_a_fresh_plan_proof_and_worker_bound_preflight(self):
        plan = plain_ticket()
        checked = self.review(plan)
        anchors = {str(p):"f"*64 for p in recovery.offsets(
            base64.b64decode(plan["before"]), TARGET, SOURCE).values()}
        proof = dict(kind="resize-hfs.offline-proof.v1", planID=checked["planID"],
                     filesystemBytes=TARGET, fsckExit=0, anchors=anchors)
        recovery.persist(self.dir/"offline-proof.json", proof)
        before_hash = recovery.sha(base64.b64decode(plan["before"]))
        result = {"pair":"original", "witnessesMatch":True, "headerSHA256":[before_hash]*2}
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
        plan = plain_ticket()
        checked = self.review(plan)
        anchors = {str(p): "f" * 64 for p in recovery.offsets(
            base64.b64decode(plan["before"]), TARGET, SOURCE).values()}
        proof = dict(kind="resize-hfs.offline-proof.v1", planID=checked["planID"],
                     filesystemBytes=TARGET, fsckExit=0, anchors=anchors)
        recovery.persist(self.dir / "offline-proof.json", proof)
        before_hash = recovery.sha(base64.b64decode(plan["before"]))
        preflight_result = {"pair": "original", "witnessesMatch": True,
                            "headerSHA256": [before_hash] * 2}
        first = b'print("first")\n'
        second = b'print("second")\n'
        worker_path = self.dir / "linux-worker.py"
        worker_path.write_bytes(first)
        captured = []

        def preflight_call(_remote, _plan, _proof, action, worker, expected_identity=None):
            self.assertEqual(action, "preflight")
            self.assertIsNone(expected_identity)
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
        applied = {"pair": "proposed", "headerSHA256": [after_hash] * 2}

        def apply_call(_remote, _plan, _proof, action, worker, expected_identity=None):
            self.assertEqual(action, "apply")
            self.assertEqual(worker, first)
            self.assertIsNone(expected_identity)
            return applied

        with patch.object(recovery, "WORKER", worker_path), \
                patch.object(recovery, "run_linux", side_effect=apply_call):
            result = recovery.dispatch_apply(
                None, plan, checked, self.dir, checked["planID"], admitted_proof,
                admitted_receipt, frozen)
        self.assertEqual(result, applied)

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
