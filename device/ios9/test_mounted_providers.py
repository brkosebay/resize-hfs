# SPDX-License-Identifier: MIT
import copy
import plistlib
import unittest
from uuid import UUID

from mounted_providers import BLOCK, parse_providers


def media(name, minor, base, size, partition=None):
    item = {"IOObjectClass": "IOMedia", "IORegistryEntryID": 10 + minor, "BSD Name": name,
            "BSD Major": 6, "BSD Minor": minor, "BSD Unit": 8, "Base": base * BLOCK,
            "Size": size * BLOCK, "Whole": name == "disk8", "Preferred Block Size": BLOCK}
    if partition:
        item["Partition ID"] = partition
        item["UUID"] = str(UUID(int=(1 << 64) + partition))
    return item


def tree():
    whole = media("disk8", 0, 0, 2048)
    container = media("disk8s7", 7, 0, 2048)
    system = media("disk8s7s1", 4, 6, 50, 1)
    data = media("disk8s7s2", 2, 56, 1900, 2)
    other = media("disk8s7s3", 3, 1956, 70, 3)
    whole["IORegistryEntryChildren"] = [{"IOObjectClass": "Layer",
                                         "IORegistryEntryChildren": [container]}]
    container["IORegistryEntryChildren"] = [{"IOObjectClass": "Partitions",
                                             "IORegistryEntryChildren": [other, data, system]}]
    return [whole], whole, container, system, data


DF = b"""Filesystem 1024-blocks Used Available Capacity Mounted on
/dev/disk8s7s2 5000 1100 3900 22% /private/var
/dev/disk8s7s1 200 24 176 12% /
"""


def bind(roots, df=DF):
    return parse_providers(df, plistlib.dumps(roots))


class MountedProviderTests(unittest.TestCase):
    def test_mounts_with_swapped_minors_and_different_filesystem_size(self):
        roots, *_ = tree()
        result = bind(roots)
        self.assertEqual(result.data.bsd_name, "disk8s7s2")
        self.assertEqual(result.data.provider_bytes, 1900 * BLOCK)
        self.assertEqual(result.data.filesystem_bytes, 5000 * 1024)
        self.assertEqual(result.data.base, 56 * BLOCK)
        self.assertEqual(result.data.partition_id, 2)
        self.assertEqual(result.system.bsd_minor, 4)
        self.assertEqual(result.whole.bsd_name, "disk8")
        self.assertEqual(result.container.bsd_name, "disk8s7")

    def test_profiles_use_typed_ancestry(self):
        roots, _, _, _, data = tree()
        data["IOObjectClass"] = "DerivedMedia"
        with self.assertRaises(ValueError):
            bind(roots)
        data["IOObjectInheritance"] = ["IORegistryEntry", "IOService", "IOMedia", "DerivedMedia"]
        self.assertEqual(bind(roots).data.partition_id, 2)

    def test_missing_duplicate_reparented_or_unrelated_mount(self):
        roots, whole, container, system, data = tree()
        with self.assertRaises(ValueError):
            bind(roots + [copy.deepcopy(whole)])
        with self.assertRaises(ValueError):
            bind(roots + [media("disk8", 18, 0, 8)])
        with self.assertRaises(ValueError):
            bind(roots + [media("disk19", 7, 0, 8)])
        children = container["IORegistryEntryChildren"][0]["IORegistryEntryChildren"]
        children.remove(system)
        with self.assertRaises(ValueError):
            bind(roots)
        whole["IORegistryEntryChildren"].append(system)
        with self.assertRaises(ValueError):
            bind(roots)

    def test_bad_ranges_and_identity(self):
        for role, key, value in [
            ("data", "Size", True), ("data", "Base", 8 * BLOCK), ("data", "Size", BLOCK),
            ("data", "Base", 2048 * BLOCK), ("data", "Partition ID", 1),
            ("data", "UUID", str(UUID(int=0))), ("data", "BSD Minor", 4),
            ("data", "BSD Unit", 7), ("system", "Preferred Block Size", 512),
            ("system", "IORegistryEntryID", 12), ("whole", "Whole", 1),
            ("container", "Base", -4096)
        ]:
            with self.subTest(role=role, key=key):
                roots, whole, container, system, data = tree()
                {"data": data, "whole": whole, "container": container, "system": system}[role][key] = value
                with self.assertRaises(ValueError):
                    bind(roots)

    def test_invalid_df(self):
        for text in [DF.replace(b"1024-blocks", b"512-blocks"),
                     DF.replace(b"disk8s7s2", b"disk8s7s1"), DF.replace(b"disk8s7s1", b"disk8"),
                     DF.replace(b"/private/var", b"/"), DF.replace(b"5000", b"-1"),
                     DF.replace(b"5000", b"5001"), DF.replace(b"5000", b"9999999999999999999")]:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    bind(tree()[0], text)

    def test_ambiguous_missing_and_malformed_metadata(self):
        roots, _, _, _, data = tree()
        for key in ["Partition ID", "IORegistryEntryID", "UUID", "Size", "Whole", "BSD Major"]:
            with self.subTest(key=key):
                value = data.pop(key)
                with self.assertRaises(ValueError):
                    bind(roots)
                data[key] = value
        with self.assertRaises(ValueError):
            bind([{"IORegistryEntryChildren": "invalid"}])

    def test_malformed_archive_has_a_concise_diagnostic(self):
        for payload in [b"<?xml version='1.0'?><plist><array>", b"bplist00bad"]:
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, "Unreadable IOMedia archive"):
                parse_providers(DF, payload)


if __name__ == "__main__":
    unittest.main()
