# SPDX-License-Identifier: MIT
"""The Orchard release bundle works outside its source checkout."""
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PACKAGER = ROOT / "scripts/package-orchard-driver.py"


def tar_blob(files):
    data = io.BytesIO()
    with gzip.GzipFile(filename="", fileobj=data, mode="wb", mtime=0) as compressed, \
            tarfile.open(fileobj=compressed, mode="w|", format=tarfile.USTAR_FORMAT) as archive:
        for name, content, mode in files:
            entry = tarfile.TarInfo("./" + name)
            entry.mode, entry.size, entry.mtime = mode, len(content), 0
            entry.uid = entry.gid = 0
            archive.addfile(entry, io.BytesIO(content))
    return data.getvalue()


def ar_blob(members):
    result = bytearray(b"!<arch>\n")
    for name, content in members:
        result.extend(f"{name:<16}{0:<12}{0:<6}{0:<6}{100644:<8}{len(content):<10}`\n".encode("ascii"))
        result.extend(content)
        if len(content) % 2:
            result.extend(b"\n")
    return bytes(result)


def fake_ios_package():
    control = b"Package: ca.resize-hfs.app\nVersion: 0.1\nArchitecture: iphoneos-arm\n"
    control_tar = tar_blob([("control", control, 0o644)])
    data_tar = tar_blob([
        ("usr/libexec/resize-hfs-cli", b"test-ios-worker start-bound\n", 0o700),
        ("usr/libexec/resize-hfs-bridge", b"test-ios-bridge\n", 0o755),
        ("Library/LaunchDaemons/ca.resize-hfs.storage.plist", b"<plist/>\n", 0o644),
    ])
    return ar_blob([("debian-binary", b"2.0\n"), ("control.tar.gz", control_tar),
                    ("data.tar.gz", data_tar)])


class OrchardBundle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(build.cleanup)
        cls.directory = Path(build.name)
        cls.package = cls.directory / "resize-hfs.deb"
        cls.package.write_bytes(fake_ios_package())
        cls.first = cls.directory / "first.tar.gz"
        cls.second = cls.directory / "second.tar.gz"
        for output in (cls.first, cls.second):
            subprocess.run([sys.executable, "-B", PACKAGER, output, "--ios-package", cls.package],
                           check=True, cwd=cls.directory, timeout=30)

    def extract(self, name):
        destination = self.directory / name
        destination.mkdir()
        with tarfile.open(self.first, "r:gz") as archive:
            archive.extractall(destination)
        return destination / "resize-hfs-driver"

    def request(self, root):
        return subprocess.run([root / "driver/resize-hfs", "driver", "--protocol", "1", "--request", "-"],
                              input=b"{}\n", capture_output=True,
                              cwd=self.directory, timeout=20)

    def test_archive_is_reproducible(self):
        self.assertEqual(hashlib.sha256(self.first.read_bytes()).digest(),
                         hashlib.sha256(self.second.read_bytes()).digest())
        first = Path(str(self.first) + ".attestation.json")
        second = Path(str(self.second) + ".attestation.json")
        self.assertEqual(first.read_bytes(), second.read_bytes())
        attestation = json.loads(first.read_bytes())
        self.assertEqual(set(attestation), {
            "kind", "schema", "source_revision", "manifest_sha256", "archive_sha256",
        })
        self.assertEqual(attestation["archive_sha256"], hashlib.sha256(self.first.read_bytes()).hexdigest())
        with tarfile.open(self.first, "r:gz") as archive:
            manifest = archive.extractfile("resize-hfs-driver/MANIFEST.json").read()
        self.assertEqual(attestation["manifest_sha256"], hashlib.sha256(manifest).hexdigest())
        document = json.loads(manifest)
        revision = subprocess.check_output(
            ["git", "-C", ROOT, "rev-parse", "--verify", "HEAD"], text=True,
        ).strip()
        self.assertEqual(attestation["source_revision"], revision)
        self.assertEqual(document["source"]["revision"], revision)
        self.assertEqual(document["source"]["driver_revision"],
                         "65128d43e85e622dda94ee95b85d7f1250dfd1e4")
        self.assertEqual(stat.S_IMODE(self.first.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o644)

    def test_manifest_binds_the_complete_tree_and_modes(self):
        root = self.extract("manifest")
        manifest = json.loads((root / "MANIFEST.json").read_bytes())
        entries = {entry["path"]: entry for entry in manifest["files"]}
        present = {str(path.relative_to(root)) for path in root.rglob("*")
                   if path.is_file() and path.name != "MANIFEST.json"}
        self.assertEqual(set(entries), present)
        self.assertEqual(manifest["target"]["product"], "iPad2,5")
        self.assertEqual(manifest["driver"]["protocol"], 1)
        self.assertEqual(manifest["driver"]["python_minimum"], "3.9")
        self.assertEqual(manifest["artifacts"]["ios_package"]["package_version"], "0.1")
        self.assertEqual(manifest["artifacts"]["ios_package"]["worker_command"],
                         "session start-bound")
        system = platform.system().lower()
        machine = {"aarch64": "arm64", "amd64": "x86_64"}.get(
            platform.machine().lower(), platform.machine().lower(),
        )
        self.assertEqual(manifest["host"], {
            "platform": f"{system}-{machine}", "system": system, "machine": machine,
        })
        self.assertEqual(len(manifest["source"]["revision"]), 40)
        self.assertIn("check integrity", manifest["attestation"]["contract"])
        self.assertIn("host/recovery_export.py", entries)
        self.assertNotIn("recovery/p105_identity.py", entries)
        self.assertNotIn("recovery/p105_recovery_start.sh", entries)
        self.assertEqual(manifest["requirements"]["recovery_identity"], {
            "kind": "orchard.recovery-identity.v1",
            "provider": {
                "repository": "OrchardLinux/orchard",
                "qualified_revision": "6e2d551c309a65088da657dfd4afa150672cff07",
            },
            "record": "/run/orchard/identity.json",
            "exact_keys": ["profile", "ecid", "boot_id"],
            "profile": "p105ap",
            "ecid": {"type": "integer", "minimum": 1, "maximum": (1 << 64) - 1,
                     "binding": "tools-dfu-selected-unit"},
            "boot_id": {"format": "canonical-uuid", "binding": "current-boot"},
            "owner_uid": 0,
            "mode": "0600",
            "publication": "before-usb-gadget-bind",
            "p105_source": {
                "path": "/install/ecid",
                "selection": "orchard-tools-dfu-ecid",
                "format": "lowercase-hex-newline",
                "owner_uid": 0,
                "link_count": 1,
                "forbidden_mode_bits": "0022",
            },
            "bundle_role": "consumer",
        })
        self.assertEqual(manifest["requirements"]["recovery_storage_fence"], {
            "kind": "resize-hfs.p105-storage-fence.v1",
            "asset": "recovery/p105_storage_fence.sh",
            "marker": "/run/p105-storage-fence",
            "publication": "before-recovery-transport",
        })
        for name, entry in entries.items():
            path = root / name
            self.assertTrue(stat.S_ISREG(path.lstat().st_mode))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), int(entry["mode"], 8))
            self.assertEqual(path.stat().st_size, entry["bytes"])
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), entry["sha256"])
            self.assertNotIn(os.fsencode(str(ROOT)), path.read_bytes())

    def test_extracted_driver_runs_from_an_unrelated_directory(self):
        root = self.extract("run")
        result = self.request(root)
        self.assertEqual(result.returncode, 1)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([event["status"] for event in events], ["failed"])
        self.assertEqual(events[0]["mutation_count"], 0)
        self.assertIn(b"request and command must select protocol 1", result.stderr)
        replay = self.request(root)
        self.assertEqual(replay.returncode, 1)
        replay_events = [json.loads(line) for line in replay.stdout.splitlines()]
        self.assertEqual([event["status"] for event in replay_events], ["failed"])
        self.assertEqual(replay_events[0]["request_sha256"], events[0]["request_sha256"])

    def test_ticket_receiver_imports_from_the_unrelated_directory(self):
        root = self.extract("receiver")
        state = self.directory / "external-state"
        program = (
            "import pathlib, sys; "
            f"sys.path.insert(0, {str(root / 'host')!r}); "
            "import ipad, recovery_export; "
            f"assert ipad.STATE_ROOT == pathlib.Path({str(state)!r}); "
            f"assert recovery_export.EXPORTS == pathlib.Path({str(state / 'recovery-exports')!r}); "
            f"assert recovery_export.recovery.CHECKER == pathlib.Path({str(root / '.build/ui/check-layout')!r}).resolve(); "
            "assert recovery_export.MAX_REQUEST_BYTES == 49152; "
            "ipad.private_directory(recovery_export.EXPORTS)"
        )
        environment = {**os.environ, "RESIZE_HFS_STATE_DIRECTORY": str(state)}
        result = subprocess.run([sys.executable, "-B", "-c", program], capture_output=True, env=environment,
                                cwd=self.directory, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertFalse((root / ".local").exists())
        self.assertEqual(stat.S_IMODE((state / "recovery-exports").stat().st_mode), 0o700)
        self.assertEqual(self.request(root).returncode, 1)

    def test_bundle_refuses_runtime_state_inside_its_verified_tree(self):
        root = self.extract("internal-state")
        environment = {**os.environ, "RESIZE_HFS_STATE_DIRECTORY": str(root / ".local")}
        result = subprocess.run([sys.executable, "-B", root / "host/ipad.py", "--help"],
                                capture_output=True, env=environment, cwd=self.directory, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"must stay outside the release bundle", result.stderr)
        self.assertFalse((root / ".local").exists())

    def test_missing_dependency_is_rejected_before_import(self):
        root = self.extract("missing")
        (root / "device/ios9/mounted_providers.py").unlink()
        result = self.request(root)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"mounted_providers.py", result.stderr)
        self.assertIn(b"bundle verification failed", result.stderr)

    def test_tampered_dependency_is_rejected_before_import(self):
        root = self.extract("tampered")
        with (root / "host/recovery.py").open("ab") as file:
            file.write(b"# changed\n")
        result = self.request(root)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"host/recovery.py", result.stderr)
        self.assertIn(b"bundle verification failed", result.stderr)

    def test_unlisted_import_shadow_is_rejected(self):
        root = self.extract("unlisted")
        (root / "host/subprocess.py").write_text("raise RuntimeError('shadowed')\n")
        result = self.request(root)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"unexpected bundle path: host/subprocess.py", result.stderr)

    def test_launcher_directory_cannot_shadow_verifier_imports(self):
        root = self.extract("launcher-shadow")
        (root / "driver/hashlib.py").write_text("raise RuntimeError('shadowed')\n")
        result = self.request(root)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"unexpected bundle path: driver/hashlib.py", result.stderr)
        self.assertNotIn(b"RuntimeError", result.stderr)

    def test_symlinked_parent_directory_is_rejected(self):
        root = self.extract("symlink-parent")
        outside = self.directory / "outside-host"
        shutil.copytree(root / "host", outside)
        shutil.rmtree(root / "host")
        (root / "host").symlink_to(outside, target_is_directory=True)
        result = self.request(root)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"host is not a bundle directory", result.stderr)


if __name__ == "__main__":
    unittest.main()
