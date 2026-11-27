# SPDX-License-Identifier: MIT
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

from capture_headers import import_terminal
from test_capture_headers import BIN
from test_terminal_import import NONCE, terminal_files


SCRIPT = Path(__file__).with_name("capture-terminal.sh")


class TerminalCaptureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.nodes = self.root / "nodes"
        self.stage = self.root / ("resize-hfs-" + NONCE)
        self.tools = self.root / "tools"
        for path in [self.nodes, self.stage, self.tools]:
            path.mkdir()
        self.result = self.stage / "result"
        self.script = self.stage / "capture.sh"
        self.source = SCRIPT.read_text().replace("media=/var/mobile/Media", f'media="{self.root}"')
        self.source = self.source.replace("nodes=/dev", f'nodes="{self.nodes}"')
        self.source = self.source.replace("PATH=/usr/bin:", f'PATH="{self.tools}":/usr/bin:')
        self.source = self.source.replace('[ -b "$1" ]', '[ -f "$1" ]')
        self.script.write_text(self.source)
        self.expected = {name: data if name.endswith(".bin") else data.replace(b"disk0", b"disk7")
                         for name, data in terminal_files().items()}
        for command, filename in [("ioreg", "ioreg-before.plist"), ("df", "df-before.txt"),
                                  ("sysctl", "identity-before.txt")]:
            (self.root / filename).write_bytes(self.expected[filename])
            self.command(command, f'cat "{self.root / filename}"')
        # Darwin /dev/fd/0 can stat as a devfs entry. The real BSD stat fstats stdin.
        stat_mock = """
import os, sys
from pathlib import Path
root, args = Path(sys.argv[1]), sys.argv[2:]
if args[:2] == ['-f', '%z']:
    print(os.stat(args[2]).st_size)
elif args == ['-f', '%Hp:%Hr:%Lr']:
    for name, number in [('disk7', '6:6:0'), ('disk7s1s2', '6:6:3')]:
        if os.path.samestat(os.fstat(0), (root / name).stat()):
            print(number)
            break
    else:
        sys.exit(1)
else:
    sys.exit(1)
"""
        self.command("stat", "exec " + shlex.join([sys.executable, "-c", stat_mock, str(self.nodes)]) + ' "$@"')
        with (self.nodes / "disk7").open("wb") as whole:
            whole.write(self.expected["lwvm-primary.bin"])
            whole.seek(64 * 1024 * 1024 - 4096)
            whole.write(self.expected["lwvm-backup.bin"])
        with (self.nodes / "disk7s1s2").open("wb") as data:
            data.truncate(40 << 30)
            data.seek(1024)
            data.write(self.expected["hfs-primary.bin"])
            data.seek((40 << 30) - 1024)
            data.write(self.expected["hfs-alternate.bin"])

    def command(self, name, body):
        path = self.tools / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o700)

    def run_script(self):
        return subprocess.run(["sh", self.script], capture_output=True, timeout=10)

    def test_fixed_windows_and_mounted_device_selection(self):
        run = self.run_script()
        self.assertEqual(run.returncode, 0, run.stderr.decode())
        self.assertEqual(self.result.stat().st_mode & 0o777, 0o700)
        self.assertEqual({p.name: p.read_bytes() for p in self.result.iterdir()}, self.expected)
        if BIN.is_file():
            published = import_terminal(self.result, NONCE, BIN, self.root)
            self.assertTrue((published / "capture.json").is_file())
        previous = (self.result / "status.txt").stat().st_mtime_ns
        self.assertNotEqual(self.run_script().returncode, 0)
        self.assertEqual((self.result / "status.txt").stat().st_mtime_ns, previous)

    def test_refuses_symlinks_before_registry_query(self):
        self.command("ioreg", "exit 88")
        data = self.nodes / "disk7s1s2"
        data.rename(self.nodes / "other")
        data.symlink_to(self.nodes / "other")
        self.assertNotEqual(self.run_script().returncode, 0)
        self.assertIn("Expected a block device", (self.result / "status.txt").read_text())
        self.assertFalse((self.result / "ioreg-before.plist").exists())

    @unittest.skipIf(os.geteuid() == 0, "read permission mode cannot deny this test to root")
    def test_disk0_open_denial_precedes_df(self):
        whole = self.nodes / "disk0"
        whole.touch(mode=0)
        self.command("df", "exit 99")
        self.assertNotEqual(self.run_script().returncode, 0)
        self.assertIn("cannot open", (self.result / "status.txt").read_text())
        self.assertFalse((self.result / "df-before.txt").exists())

    def test_unsupported_mount_size_prevents_reads(self):
        df = self.root / "df-before.txt"
        df.write_bytes(df.read_bytes().replace(b"41943040", b"41943044"))
        self.assertNotEqual(self.run_script().returncode, 0)
        self.assertIn("Expected mounted System", (self.result / "status.txt").read_text())
        self.assertFalse((self.result / "lwvm-primary.bin").exists())

    def test_unexpected_medium_has_no_backup_read(self):
        with (self.nodes / "disk7").open("r+b") as whole:
            whole.seek(32)
            whole.write(bytes(8))
        self.assertNotEqual(self.run_script().returncode, 0)
        self.assertIn("64,000,000,000-byte", (self.result / "status.txt").read_text())
        self.assertFalse((self.result / "lwvm-backup.bin").exists())

    def test_wrong_hfs_geometry_prevents_alternate_read(self):
        with (self.nodes / "disk7s1s2").open("r+b") as data:
            data.seek(1024 + 40)
            data.write(bytes(8))
        self.assertNotEqual(self.run_script().returncode, 0)
        self.assertIn("40 GiB HFSX", (self.result / "status.txt").read_text())
        self.assertFalse((self.result / "hfs-alternate.bin").exists())


if __name__ == "__main__":
    unittest.main()
