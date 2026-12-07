#!/usr/bin/env -S python3 -I -S -B
# SPDX-License-Identifier: MIT
"""Verified release-bundle entry point for the Orchard Resize HFS driver."""
import sys

if sys.version_info < (3, 9):
    sys.exit("resize-hfs driver: Python 3.9 or newer is required")
if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
    sys.exit("resize-hfs driver: invoke the executable isolated entry point")

import hashlib
import json
import os
from pathlib import Path
import re
import stat

ROOT = Path(__file__).resolve().parents[1]


def verify_tree(expected_files):
    expected_paths = {Path(name) for name in expected_files}
    expected_directories = {Path(".")}
    for path in expected_paths:
        expected_directories.update(path.parents)

    def inspect(directory, relative):
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise ValueError(f"{relative} is not a bundle directory")
        with os.scandir(directory) as entries:
            for entry in entries:
                child = relative / entry.name
                name = child.as_posix()
                if child in expected_directories:
                    if not entry.is_dir(follow_symlinks=False):
                        raise ValueError(f"{name} is not a bundle directory")
                    inspect(Path(entry.path), child)
                elif child in expected_paths:
                    if not entry.is_file(follow_symlinks=False):
                        raise ValueError(f"{name} is not a regular bundle file")
                else:
                    raise ValueError(f"unexpected bundle path: {name}")

    inspect(ROOT, Path("."))


def verify_bundle():
    manifest_path = ROOT / "MANIFEST.json"
    if not manifest_path.is_file():
        raise ValueError("MANIFEST.json is missing")
    if not stat.S_ISREG(manifest_path.lstat().st_mode):
        raise ValueError("MANIFEST.json is not a regular file")
    manifest = json.loads(manifest_path.read_bytes())
    if not isinstance(manifest, dict):
        raise ValueError("MANIFEST.json has an unsupported format")
    driver = manifest.get("driver")
    if (type(manifest.get("schema")) is not int or not isinstance(driver, dict) or
            type(driver.get("protocol")) is not int or
            (manifest.get("kind"), manifest.get("schema"), driver.get("entrypoint"),
             driver.get("protocol"), driver.get("python_minimum")) !=
            ("resize-hfs.orchard-driver-bundle.v1", 1, "driver/resize-hfs", 1, "3.9")):
        raise ValueError("MANIFEST.json has an unsupported format")
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries:
        raise ValueError("MANIFEST.json has no file inventory")
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"bytes", "mode", "path", "sha256"}:
            raise ValueError("MANIFEST.json has an invalid file entry")
        relative = entry["path"]
        if not isinstance(relative, str):
            raise ValueError("MANIFEST.json has an invalid file binding")
        path = Path(relative)
        if (not relative or path.is_absolute() or path.as_posix() != relative or
                ".." in path.parts or relative in seen or
                type(entry["bytes"]) is not int or entry["bytes"] < 0 or
                not isinstance(entry["mode"], str) or
                not re.fullmatch(r"0[0-7]{3}", entry["mode"]) or
                not isinstance(entry["sha256"], str) or
                not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])):
            raise ValueError("MANIFEST.json has an invalid file binding")
        seen.add(relative)
        bundled = ROOT / path
        info = bundled.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size != entry["bytes"] or
                stat.S_IMODE(info.st_mode) != int(entry["mode"], 8) or
                hashlib.sha256(bundled.read_bytes()).hexdigest() != entry["sha256"]):
            raise ValueError(f"{relative} differs from MANIFEST.json")
    verify_tree({*seen, "MANIFEST.json"})


try:
    verify_bundle()
except (OSError, ValueError, json.JSONDecodeError) as error:
    sys.exit(f"resize-hfs driver: bundle verification failed: {error}")

sys.path.insert(0, str(ROOT / "host"))

from orchard_driver import main

sys.exit(main())
