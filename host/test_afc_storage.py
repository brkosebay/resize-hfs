# SPDX-License-Identifier: MIT
"""Test the AFC key/value decoder with synthetic replies and the host development libraries."""
import pathlib
import plistlib
import shlex
import subprocess
import tempfile
import unittest


class AFCStorageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.reader = pathlib.Path(tmp.name) / "afc-storage-test"
        source = cls.reader.with_suffix(".c")
        source.write_text('#define main companion_main\n#include "resize-hfs-iomedia.c"\n'
                          '#undef main\nint main(int argc, char **argv) { (void)argc; return write_afc_storage(argv + 1); }\n')
        flags = subprocess.check_output(["pkg-config", "--cflags", "--libs", "libimobiledevice-1.0",
                                         "libplist-2.0"], text=True)
        subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(pathlib.Path(__file__).parent),
                        str(source), "-o", str(cls.reader), *shlex.split(flags)], check=True)

    def test_returns_only_three_original_decimal_strings(self):
        reply = subprocess.check_output([self.reader, "FSBlockSize", "4096", "Model", "PRIVATE", "FSFreeBytes", "000",
                                         "FSTotalBytes", "42949672960"])
        self.assertEqual(plistlib.loads(reply), {"FSBlockSize": "4096", "FSFreeBytes": "000",
                                                 "FSTotalBytes": "42949672960"})

    def test_refuses_incomplete_ambiguous_and_invalid_counts(self):
        fields = ["FSTotalBytes", "42949672960", "FSBlockSize", "4096"]
        for free in [[], ["FSFreeBytes"], ["FSFreeBytes", ""], ["FSFreeBytes", "-1"],
                     ["FSFreeBytes", "0.5"], ["FSFreeBytes", "18446744073709551616"],
                     ["FSFreeBytes", "5", "FSFreeBytes", "5"]]:
            with self.subTest(free=free):
                result = subprocess.run([self.reader, *fields, *free], capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")


if __name__ == "__main__":
    unittest.main()
