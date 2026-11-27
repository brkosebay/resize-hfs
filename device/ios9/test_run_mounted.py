# SPDX-License-Identifier: MIT
"""Exercise the MTerminal launcher with a synthetic reader in the Media directory."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


LAUNCHER = Path(__file__).with_name('run-mounted.sh')


class MountedLauncher(unittest.TestCase):
    def test_reports_reader_output_and_exit_status(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            media = home / 'Media' / 'ResizeHFS'
            media.mkdir(parents=True)
            script = media / 'run'
            shutil.copyfile(LAUNCHER, script)
            reader = media / 'resize-hfs-device'
            for body, status, output in [
                    ('echo \'{"scope":"mounted_geometry"}\'', 0, '{"scope":"mounted_geometry"}\n'),
                    ('echo "provider unavailable" >&2; exit 17', 17, 'provider unavailable\n')]:
                with self.subTest(status=status):
                    reader.write_text('#!/bin/sh\n[ "$#" = 1 ] && [ "$1" = inspect ] || exit 2\n' + body + '\n')
                    reader.chmod(0o600)  # AFC transferred a data file.
                    run = subprocess.run(['sh', script], cwd=home, capture_output=True, text=True, timeout=5)
                    self.assertEqual(run.returncode, status, run.stderr)
                    self.assertEqual(run.stdout, output)
                    self.assertEqual((media / 'mounted-result.txt').read_text(), output)
                    self.assertEqual(list(media.glob('mounted-result.??????')), [])


if __name__ == '__main__':
    unittest.main()
