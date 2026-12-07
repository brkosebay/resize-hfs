#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Pack the signed ARMv7 application and local storage service for iOS 9 dpkg."""
import gzip
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / ".build/ui/device"
NATIVE = ROOT / "device/ios9"
PLIST = NATIVE / "ui/ca.resize-hfs.storage.plist"
PACKAGE = BUILD / "resize-hfs_0.1_iphoneos-arm.deb"
CONTROL = b"""Package: ca.resize-hfs.app
Name: Resize HFS
Version: 0.1
Architecture: iphoneos-arm
Maintainer: resize-hfs contributors
Section: Utilities
Description: Inspect HFS storage and resize Data on supported ARMv7 devices.
"""
POSTINST = b"""#!/bin/sh
set -e
/bin/launchctl load /Library/LaunchDaemons/ca.resize-hfs.storage.plist
if [ -x /usr/bin/uicache ]; then /usr/bin/uicache; fi
"""
PRERM = b"""#!/bin/sh
if [ -e /Library/LaunchDaemons/ca.resize-hfs.storage.plist ]; then
    /bin/launchctl unload /Library/LaunchDaemons/ca.resize-hfs.storage.plist || :
fi
"""
POSTRM = b"""#!/bin/sh
if [ "$1" = remove ] && [ -x /usr/bin/uicache ]; then /usr/bin/uicache; fi
"""


def tar(files):
    data = io.BytesIO()
    with gzip.GzipFile(fileobj=data, mode="wb", mtime=0, compresslevel=9) as compressed, \
            tarfile.open(fileobj=compressed, mode="w|", format=tarfile.USTAR_FORMAT) as archive:
        directories = {d for name, _, _ in files for d in Path(name).parents if d != Path(".")}
        for directory in sorted(directories):
            entry = tarfile.TarInfo("./" + str(directory))
            entry.type = tarfile.DIRTYPE
            entry.mode = 0o755
            entry.uname, entry.gname = "root", "wheel"
            archive.addfile(entry)
        for name, content, mode in files:
            entry = tarfile.TarInfo("./" + name)
            entry.mode, entry.size = mode, len(content)
            entry.uname, entry.gname = "root", "wheel"
            archive.addfile(entry, io.BytesIO(content))
    return data.getvalue()


def main():
    subprocess.run(["sh", NATIVE / "build-data.sh"], check=True)
    BUILD.mkdir(parents=True, exist_ok=True)
    # An old Simulator fixture or a local file in a development bundle must
    # never become part of the device package.
    with tempfile.TemporaryDirectory(dir=BUILD) as work:
        app = Path(work) / "ResizeHFS.app"
        subprocess.run(["sh", ROOT / "App/build.sh", "device", app], check=True)
        # On 13G36 dyld enters LC_MAIN in ARM mode with the current Xcode linker.
        for binary in (app / "ResizeHFS", BUILD / "resize-hfs-bridge", NATIVE / ".build/resize-hfs"):
            symbols = subprocess.check_output(["xcrun", "nm", "-m", binary], text=True)
            entry = [line for line in symbols.splitlines() if line.endswith(" _main")]
            if len(entry) != 1 or "[Thumb]" in entry[0] or "(__TEXT,__text)" not in entry[0]:
                raise ValueError(f"{binary.name} needs an ARM entry point for iOS 9.")
        files = [("Applications/ResizeHFS.app/" + str(p.relative_to(app)), p.read_bytes(),
                  0o755 if p.name == "ResizeHFS" else 0o644) for p in sorted(app.rglob("*")) if p.is_file()]
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-O2",
                    ROOT / "recovery/check_layout.c", NATIVE / "layout.c",
                    "-o", BUILD.parent / "check-layout"], check=True)
    files.extend([
        ("usr/libexec/resize-hfs-bridge", (BUILD / "resize-hfs-bridge").read_bytes(), 0o755),
        ("usr/libexec/resize-hfs-cli", (NATIVE / ".build/resize-hfs").read_bytes(), 0o700),
        ("Library/LaunchDaemons/" + PLIST.name, PLIST.read_bytes(), 0o644),
        ("usr/share/doc/ca.resize-hfs.app/LICENSE", (ROOT / "LICENSE").read_bytes(), 0o644),
        ("usr/share/doc/ca.resize-hfs.app/NOTICE", (ROOT / "NOTICE").read_bytes(), 0o644),
    ])
    control = tar([("control", CONTROL, 0o644), ("postinst", POSTINST, 0o755),
                   ("prerm", PRERM, 0o755), ("postrm", POSTRM, 0o755)])
    with tempfile.NamedTemporaryFile(dir=BUILD, delete=False) as f:
        f.write(b"!<arch>\n")
        for name, blob in (("debian-binary", b"2.0\n"), ("control.tar.gz", control), ("data.tar.gz", tar(files))):
            f.write(f"{name:16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(blob):<10}`\n".encode("ascii"))
            f.write(blob)
            if len(blob) % 2:
                f.write(b"\n")
        os.fchmod(f.fileno(), 0o644)
    os.replace(f.name, PACKAGE)
    print(PACKAGE)


if __name__ == "__main__":
    main()
