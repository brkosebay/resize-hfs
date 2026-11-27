# SPDX-License-Identifier: MIT
import contextlib
import hashlib
import io
import json
from pathlib import Path
import shlex
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ipad


class FixtureSSH:
    def __init__(self, directory, binary):
        self.directory = directory
        self.directory.mkdir()
        self.binary = binary
        self.size = ipad.SOURCE
        self.commands = []
        self.writes = 0
        folder = ipad.ROOT / "Fixtures/p105-40gib"
        self.table = (folder / "lwvm-primary.bin").read_bytes()
        hfs = (folder / "hfs-primary.bin").read_bytes()
        self.hfs = bytearray(hfs)
        transition = b"resize-hfs/1/iPad2,5/13G36/Data/60701716480->42949672960\0"
        self.plan_id = hashlib.sha256(transition + self.table + hfs[16:20] + hfs[104:112]).hexdigest()

    def command(self, command, **kwargs):
        self.commands.append(command)
        _, action, *args = shlex.split(command)
        if action == "headers":
            struct.pack_into(">I", self.hfs, 44, self.size // 4096)
            output = self.table * 2 + self.hfs * 3
        elif action == "plan":
            output = json.dumps(dict(planID=self.plan_id, filesystemBytes=self.size,
                                     providerBytes=ipad.SOURCE, targetBytes=ipad.TARGET,
                                     applyAvailable=self.size == ipad.SOURCE)).encode()
        elif action == "apply":
            self.writes += 1
            self.size = ipad.TARGET
            output = b'{"state":"mounted_resize_verified"}'
        elif action == "verify":
            output = json.dumps(dict(planID=self.plan_id, filesystemBytes=self.size,
                                     providerBytes=ipad.SOURCE)).encode()
        elif action == "status":
            output = b'{"state":"mounted_resize_verified"}'
        else:
            raise AssertionError(command)
        return subprocess.CompletedProcess([], 0, stdout=output)

    def sftp(self, commands):
        action, source, target = shlex.split(commands)
        assert (action, source) == ("get", ipad.INSTALLED)
        Path(target).write_bytes(self.binary.read_bytes())


@unittest.skipUnless(ipad.HOST_CLI.exists(), "build the Swift CLI to cross-check host receipts")
class IPadHostTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.binary = self.root / "binary"
        self.binary.write_bytes(b"synthetic test CLI")
        self.session = FixtureSSH(self.root / "ssh", self.binary)
        for p in [patch.object(ipad, "CAPTURES", self.root / "captures"),
                  patch.object(ipad, "DATA_BINARY", self.binary)]:
            p.start()
            self.addCleanup(p.stop)

    def test_durable_preimage_and_independent_after_capture(self):
        with contextlib.redirect_stdout(io.StringIO()):
            ipad.apply_plan(self.session, self.session.plan_id)
            ipad.apply_plan(self.session, self.session.plan_id)
        self.assertEqual(self.session.writes, 1)
        before = ipad.find_intent(self.session.plan_id)
        receipt = json.loads((before / "verified.json").read_bytes())
        self.assertTrue(receipt["hostCheckedHeaders"])
        self.assertTrue(receipt["lwvmCopiesByteIdentical"])
        self.assertEqual(receipt["newlyReleasedBytes"], 0)
        self.assertEqual(receipt["bytesInsideDataBeyondFilesystem"], ipad.SOURCE - ipad.TARGET)
        self.assertEqual(receipt["verifiedFileSHA256"], hashlib.sha256(self.binary.read_bytes()).hexdigest())
        self.assertEqual(before.stat().st_mode & 0o777, 0o700)

    def test_stale_or_incomplete_capture_cannot_apply(self):
        with self.assertRaisesRegex(ValueError, "changed"):
            ipad.apply_plan(self.session, "0" * 64)
        self.assertEqual(self.session.writes, 0)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            ipad.checked_capture(bytes(6000), self.root, {})
        self.session.plan_id = "f" * 64
        with self.assertRaisesRegex(ValueError, "disagree"):
            ipad.capture(self.session)
        self.assertFalse(list(ipad.CAPTURES.glob(".incomplete-*")))
