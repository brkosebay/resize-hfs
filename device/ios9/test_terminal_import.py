# SPDX-License-Identifier: MIT
import json
from pathlib import Path
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest

from capture_headers import import_terminal
from test_capture_headers import BIN, Synthetic


NONCE = "0123456789abcdef" * 2
CAPTURE = Path(__file__).with_name("capture_headers.py")


def terminal_files(case="p105-allocated"):
    remote = Synthetic(case)
    p = remote.observed
    def node(medium):
        row = {"IOObjectClass": "IOMedia", "BSD Name": medium.bsd_name, "BSD Major": medium.bsd_major,
               "BSD Minor": medium.bsd_minor, "BSD Unit": medium.bsd_unit, "IORegistryEntryID": medium.registry_id,
               "Size": medium.provider_bytes, "Base": medium.base, "Preferred Block Size": 4096,
               "Whole": medium == p.whole}
        if medium.partition_id is not None:
            row.update({"Partition ID": medium.partition_id, "UUID": medium.uuid})
        return row
    whole, container = node(p.whole), node(p.container)
    whole["IORegistryEntryChildren"] = [container]
    container["IORegistryEntryChildren"] = [node(p.system), node(p.data)]
    registry = plistlib.dumps([whole])
    df = ("Filesystem 1024-blocks Used Available Capacity Mounted on\n"
          f"/dev/{p.system.bsd_name} {p.system.filesystem_bytes // 1024} 0 0 0% /\n"
          f"/dev/{p.data.bsd_name} {p.data.filesystem_bytes // 1024} 0 0 0% /private/var\n")
    result = {"nonce.txt": (NONCE + "\n").encode(), "status.txt": b"complete\n",
              "devices.txt": b"whole disk0 6:6:0\ndata disk0s1s2 6:6:3\n"}
    for epoch in ["before", "after"]:
        result.update({f"identity-{epoch}.txt": b"iPad2,5\n13G36\n", f"df-{epoch}.txt": df.encode(),
                       f"ioreg-{epoch}.plist": registry})
    for key in ["lwvm-primary", "lwvm-backup", "lwvm-primary-after", "lwvm-backup-after"]:
        result[key + ".bin"] = remote.header
    for key in ["hfs-primary", "hfs-primary-after", "hfs-alternate", "hfs-provider-alternate"]:
        result[key + ".bin"] = remote.hfs
    return result


class TerminalImportTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.staged, self.output = Path(root.name) / "result", Path(root.name) / "published"
        self.staged.mkdir(mode=0o700)
        self.output.mkdir(mode=0o700)

    def stage(self, files):
        for name, content in files.items():
            (self.staged / name).write_bytes(content)

    def refuse(self, error, nonce=NONCE):
        with self.assertRaisesRegex((OSError, ValueError), error):
            import_terminal(self.staged, nonce, BIN, self.output)
        self.assertEqual(list(self.output.iterdir()), [])

    @unittest.skipUnless(BIN.is_file(), "build the Swift CLI for terminal capture import")
    def test_offline_cli_publishes_only_validated_extracts(self):
        self.stage(terminal_files())
        directory = Path(subprocess.check_output(
            [sys.executable, "-B", CAPTURE, "--terminal-capture", self.staged, "--nonce", NONCE,
             "--output-parent", self.output, "--resize-hfs", BIN], text=True).strip())
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual({p.name for p in directory.iterdir()},
                         {"lwvm-primary.bin", "lwvm-backup.bin", "hfs-primary.bin", "hfs-alternate.bin",
                          "hfs-provider-alternate.bin", "capture.json"})
        record = json.loads((directory / "capture.json").read_bytes())
        self.assertEqual(record["source"], "local_terminal")
        self.assertEqual(record["requestNonce"], NONCE)
        self.assertIn("importedAt", record)
        observed = json.loads(subprocess.check_output([BIN, "plan", "--fixture", directory,
                              "--data-size", "40GiB", "--json"]))["observed"]
        self.assertTrue(observed["providerEndAlternateChecked"])
        self.assertNotIn("newlyReleasedBytes", observed)
        self.assertEqual(observed["orchard"]["largestInstallableRunBytes"], 0)
        self.assertEqual(observed["orchard"]["existingRootCandidates"][0]["bytes"], 17_752_043_520)

    def test_status_issuer_and_open_descriptors(self):
        files = terminal_files()
        self.stage(files)
        self.refuse("different request", "f" * 32)
        self.refuse("lowercase", "not-a-nonce")
        for name, content, error in [("status.txt", b"running\n", "did not complete"),
                                    ("identity-after.txt", b"iPad2,5\n13G35\n", "build 13G36"),
                                    ("devices.txt", b"whole disk0 6:6:0\ndata disk0s1s2 6:6:4\n", "descriptors"),
                                    ("df-after.txt", files["df-after.txt"].replace(b"41943040", b"41943036"), "changed"),
                                    ("hfs-primary-after.bin", bytes(512), "HFS.*changed"),
                                    ("hfs-provider-alternate.bin", bytes(512), "alternate header differ"),
                                    ("lwvm-backup-after.bin", bytes(4096), "LwVM changed")]:
            with self.subTest(name=name):
                path = self.staged / name
                path.write_bytes(content)
                self.refuse(error)
                path.write_bytes(files[name])
        self.stage(terminal_files("p105-40gib"))
        self.refuse("capture windows")

    def test_refuses_unbounded_or_shared_inputs(self):
        files = terminal_files()
        self.stage(files)
        name = "hfs-primary-after.bin"
        path = self.staged / name
        path.write_bytes(bytes(513))
        self.refuse("size")
        path.write_bytes(bytes(511))
        self.refuse("Short metadata")
        path.unlink()
        self.refuse("No such file")
        path.symlink_to(self.staged / "hfs-primary.bin")
        self.refuse("type")
        path.unlink()
        os.link(self.staged / "hfs-primary.bin", path)
        self.refuse("type")
        path.unlink()
        path.write_bytes(files[name])
        self.staged.chmod(0o755)
        self.refuse("owner-only")
        self.staged.chmod(0o700)
        (self.staged / "extra").touch()
        self.refuse("Unexpected file")

    @unittest.skipUnless(BIN.is_file(), "build the Swift CLI for terminal header validation")
    def test_invalid_matching_alternate_extracts_are_never_published(self):
        files = terminal_files()
        files["hfs-alternate.bin"] = bytes(512)
        files["hfs-provider-alternate.bin"] = bytes(512)
        self.stage(files)
        self.refuse("Swift header validation")
