# SPDX-License-Identifier: MIT
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from capture_headers import BLOCK, CaptureError, Remote, bind_pair, bounded_output, capture
from mounted_providers import Media, Providers


ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ.get("RESIZE_HFS_BIN", ROOT / ".build/debug/resize-hfs"))
FULL_SIZE = 60_701_716_480
FS_SIZE = 40 << 30


class Synthetic:
    def __init__(self, name="p105-40gib"):
        fixtures = ROOT / "Fixtures" / name
        self.header = (fixtures / "lwvm-primary.bin").read_bytes()
        self.hfs = (fixtures / "hfs-primary.bin").read_bytes()
        whole = Media("disk0", 6, 0, 0, 100, 0, 64_000_000_000, None, None, None)
        container = replace(whole, bsd_name="disk0s1", bsd_minor=1, registry_id=101)
        system = Media("disk0s1s1", 6, 4, 0, 102, 4096, 2_716_160_000, 1,
                       "00000000-0000-4000-8000-000000000002", 2_716_160_000)
        data = Media("disk0s1s2", 6, 3, 0, 103, 2_716_164_096, FULL_SIZE if name == "p105-40gib" else FS_SIZE,
                     2, "00000000-0000-4000-8000-000000000003", FS_SIZE)
        self.observed = Providers(whole, container, system, data)
        self.reads = []

    def providers(self):
        return self.observed

    def block(self, media, offset):
        self.reads.append((media.bsd_name, offset))
        if media == self.observed.whole and offset in (0, (64 << 20) - BLOCK):
            return self.header
        if media == self.observed.data:
            if offset == 0:
                return bytes(1024) + self.hfs + bytes(BLOCK - 1536)
            if offset in (FS_SIZE - BLOCK, media.provider_bytes - BLOCK):
                return bytes(BLOCK - 1024) + self.hfs + bytes(512)
        raise AssertionError(self.reads)


class HeaderCapture(unittest.TestCase):
    @unittest.skipUnless(BIN.is_file(), "build the Swift CLI to exercise the actual host validator")
    def test_both_p105_layouts_with_real_planner(self):
        for case, free, blocks in [("p105-40gib", 0, 8), ("p105-allocated", 0, 7),
                                   ("p105-released", 18_186_502_144, 7)]:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as parent:
                remote = Synthetic(case)
                out = capture(remote, BIN, parent)
                self.assertEqual(len(remote.reads), blocks)
                self.assertEqual(out.stat().st_mode & 0o777, 0o700)
                plan = json.loads(subprocess.check_output([BIN, "plan", "--fixture", out,
                                                          "--data-size", "40GiB", "--json"]))
                self.assertTrue(plan["observed"]["providerEndAlternateChecked"])
                self.assertEqual(plan["observed"]["filesystemBytes"], FS_SIZE)
                self.assertEqual(plan["observed"]["orchard"]["largestInstallableRunBytes"], free)
                self.assertNotIn("newlyReleasedBytes", plan["observed"])

    def test_copy_geometry_or_changed_provider_refuses_capture(self):
        remote = Synthetic()
        with tempfile.TemporaryDirectory() as parent:
            with patch.object(remote, "providers", side_effect=[
                remote.observed, replace(remote.observed, data=replace(remote.observed.data, bsd_minor=2))
            ]), self.assertRaisesRegex(CaptureError, "changed"):
                capture(remote, BIN, parent)
            self.assertEqual(list(Path(parent).iterdir()), [])
        for changed in [replace(remote.observed.data, uuid=remote.observed.system.uuid),
                        replace(remote.observed.data, base=0), replace(remote.observed.data, provider_bytes=FS_SIZE)]:
            with self.assertRaises(CaptureError):
                bind_pair(remote.header, remote.header, replace(remote.observed, data=changed))
        corrupted = bytearray(remote.header)
        corrupted[-1] ^= 1
        for backup in (remote.header, corrupted):
            with self.assertRaises(CaptureError):
                bind_pair(corrupted, backup, remote.observed)

    def test_changed_hfs_or_lwvm_on_reread_refuses_capture(self):
        for role, offset, index, error in [("data", 0, 1024 + 111, "Mounted HFS"),
                                          ("whole", 0, 48, "LwVM"),
                                          ("whole", (64 << 20) - BLOCK, 48, "LwVM")]:
            with self.subTest(role=role, offset=offset), tempfile.TemporaryDirectory() as parent:
                remote = Synthetic()
                read = remote.block
                target = getattr(remote.observed, role)
                seen = False

                def unstable(media, position):
                    nonlocal seen
                    sample = bytearray(read(media, position))
                    if media == target and position == offset:
                        if seen:
                            sample[index] ^= 1
                        seen = True
                    return sample

                with patch.object(remote, "block", side_effect=unstable):
                    with self.assertRaisesRegex(CaptureError, error + ".*changed"):
                        capture(remote, BIN, parent)
                self.assertEqual(list(Path(parent).iterdir()), [])

    @unittest.skipUnless(BIN.is_file(), "build the Swift CLI for provider-end HFS verification")
    def test_mismatched_provider_end_refuses_fixture(self):
        remote = Synthetic()
        read = remote.block
        def stale(media, offset):
            result = bytearray(read(media, offset))
            if offset == FULL_SIZE - BLOCK:
                result[-1024 + 111] ^= 1
            return result
        with tempfile.TemporaryDirectory() as parent, patch.object(remote, "block", side_effect=stale):
            with self.assertRaisesRegex(CaptureError, "Swift header validation"):
                capture(remote, BIN, parent)
            self.assertEqual(list(Path(parent).iterdir()), [])

    def test_ssh_boundary(self):
        media = Synthetic().observed.data
        endpoint = Remote("owner@usb-ipad", "/private/ssh-config", 1234)
        self.assertIn("StrictHostKeyChecking=yes", endpoint.ssh)
        for offset in (-1, 200, FULL_SIZE):
            with self.assertRaises(CaptureError):
                endpoint.block(media, offset)
        with self.assertRaises(CaptureError):
            Remote("-oProxyCommand=anything")
        with patch.object(endpoint, "command", return_value=b"x"):
            with self.assertRaisesRegex(CaptureError, "short"):
                endpoint.block(media, 0)
        with self.assertRaisesRegex(CaptureError, "limit"):
            bounded_output([sys.executable, "-c", "print('x'*99999)"], 512, "test")
