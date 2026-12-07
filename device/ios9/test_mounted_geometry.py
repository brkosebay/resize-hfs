# SPDX-License-Identifier: MIT
"""Run the actual command with synthetic mounted-volume and sysctl results."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import audit

HERE = Path(__file__).resolve().parent


class MountedGeometry(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.binary = Path(cls.tmp.name) / 'reader'
        subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                        HERE / 'resize_hfs_device.c', HERE / 'test_mounted_platform.c',
                        '-o', cls.binary], check=True)

    def run_reader(self, *args, scenario=''):
        return subprocess.run([self.binary, *args], capture_output=True, text=True, timeout=5,
                              env={**os.environ, 'TEST_SCENARIO': scenario})

    def test_live_counters_and_64bit_sizes(self):
        result = self.run_reader('inspect')
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['scope'], 'mounted_geometry')
        self.assertEqual(report['schemaVersion'], 1)
        self.assertEqual(report['productType'], 'iPad2,5')
        self.assertEqual(report['buildVersion'], '13G36')
        self.assertEqual(report['data'], {
            'bsdName': 'disk0s1s2', 'filesystemType': 'hfs', 'blockBytes': 4096,
            'filesystemBytes': 40 << 30, 'filesystemFreeBytes': 20 * 4096, 'filesystemAvailableBytes': 19 * 4096,
            'providerBytes': 60_701_716_480,
        })
        self.assertEqual(report['system']['bsdName'], 'disk0s1s1')
        self.assertEqual(report['system']['filesystemBytes'], 2_716_160_000)

    def test_free_blocks_can_all_be_reserved(self):
        result = self.run_reader('inspect', scenario='unavailable')
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)['data']
        self.assertEqual(data['filesystemAvailableBytes'], 0)
        self.assertGreater(data['filesystemFreeBytes'], 0)

    def test_incomplete_or_mixed_observations_produce_no_report(self):
        for case in ['overflow', 'invalid_free', 'invalid_available', 'small_provider', 'not_partition', 'alias',
                     'reopened', 'resized', 'missing_data', 'invalid_build']:
            with self.subTest(case=case):
                result = self.run_reader('inspect', scenario=case)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, '')
                self.assertTrue(result.stderr)

    def test_command_accepts_only_inspect(self):
        for args in [[], ['apply'], ['inspect', '/dev/disk0']]:
            result = self.run_reader(*args)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, '')

    def test_mounted_profile_rejects_extra_storage_imports(self):
        symbols = '\n'.join(sorted(audit.MOUNTED_IMPORTS))
        self.assertEqual(set(audit.imports(symbols, audit.MOUNTED_IMPORTS)), audit.MOUNTED_IMPORTS)
        for extra in ['_open', '_ioctl', '_write', '_IOServiceOpen']:
            with self.subTest(symbol=extra), self.assertRaises(audit.AuditError):
                audit.imports(symbols + '\n' + extra, audit.MOUNTED_IMPORTS)
