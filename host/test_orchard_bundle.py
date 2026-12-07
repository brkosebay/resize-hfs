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
        ("usr/libexec/resize-hfs-cli", b"test-ios-worker start-bound identity-bound\n", 0o700),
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
        cls.revision = subprocess.check_output(
            ["git", "-C", ROOT, "rev-parse", "--verify", "HEAD"], text=True,
        ).strip()
        system = platform.system().lower()
        machine = {"aarch64": "arm64", "amd64": "x86_64"}.get(
            platform.machine().lower(), platform.machine().lower(),
        )
        cls.platform = f"{system}-{machine}"
        cls.archive_name = f"resize-hfs-driver-{cls.platform}.tar.gz"
        cls.archive_url = (
            f"https://example.invalid/resize-hfs/{cls.revision}/{cls.archive_name}"
        )
        cls.release_roots = [cls.directory / "release-a", cls.directory / "release-b"]
        cls.releases = []
        for release_root in cls.release_roots:
            subprocess.run([
                sys.executable, "-B", PACKAGER, "--release-root", release_root,
                "--archive-url", cls.archive_url, "--ios-package", cls.package,
            ], check=True, cwd=cls.directory, timeout=30)
            cls.releases.append(release_root / "orchard-driver" / cls.revision)
        cls.first = cls.releases[0] / cls.archive_name
        cls.second = cls.releases[1] / cls.archive_name

    def extract(self, name):
        destination = self.directory / name
        destination.mkdir()
        with tarfile.open(self.first, "r:gz") as archive:
            archive.extractall(destination)
        return destination / "resize-hfs-driver"

    def request(self, root, environment=None, payload=b"{}\n"):
        if environment is None:
            environment = dict(os.environ)
            environment.pop("PYTHONPATH", None)
            environment["PYTHONNOUSERSITE"] = "1"
        return subprocess.run([root / "driver/resize-hfs", "driver", "--protocol", "1", "--request", "-"],
                              input=payload, capture_output=True, env=environment,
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
        self.assertEqual(attestation["source_revision"], self.revision)
        self.assertEqual(document["source"]["revision"], self.revision)
        self.assertEqual(document["source"]["driver_revision"],
                         "65128d43e85e622dda94ee95b85d7f1250dfd1e4")
        self.assertEqual(stat.S_IMODE(self.first.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o644)

    def test_controlled_release_inventory_index_manifest_and_checksums(self):
        expected = {
            "MANIFEST.json", "SHA256SUMS", "index.json", self.archive_name,
            self.archive_name + ".attestation.json",
        }
        first_files = {path.name: path for path in self.releases[0].iterdir()}
        second_files = {path.name: path for path in self.releases[1].iterdir()}
        self.assertEqual(set(first_files), expected)
        self.assertEqual(set(second_files), expected)
        for name in expected:
            self.assertEqual(first_files[name].read_bytes(), second_files[name].read_bytes())
            self.assertEqual(stat.S_IMODE(first_files[name].stat().st_mode), 0o644)

        with tarfile.open(self.first, "r:gz") as archive:
            bundled_manifest = archive.extractfile("resize-hfs-driver/MANIFEST.json").read()
        self.assertEqual(first_files["MANIFEST.json"].read_bytes(), bundled_manifest)
        index = json.loads(first_files["index.json"].read_bytes())
        self.assertEqual(index, {
            "kind": "resize-hfs.orchard-driver-index.v1",
            "schema": 1,
            "drivers": {
                self.platform: {
                    "url": self.archive_url,
                    "bytes": self.first.stat().st_size,
                    "sha256": hashlib.sha256(self.first.read_bytes()).hexdigest(),
                },
            },
        })
        lines = first_files["SHA256SUMS"].read_text().splitlines()
        names = sorted(expected - {"SHA256SUMS"})
        self.assertEqual([line.split("  ", 1)[1] for line in lines], names)
        for line, name in zip(lines, names):
            self.assertEqual(line, f"{hashlib.sha256(first_files[name].read_bytes()).hexdigest()}  {name}")

    def test_controlled_release_refuses_existing_revision_directory(self):
        result = subprocess.run([
            sys.executable, "-B", PACKAGER, "--release-root", self.release_roots[0],
            "--archive-url", self.archive_url, "--ios-package", self.package,
        ], capture_output=True, cwd=self.directory, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"release directory already exists", result.stderr)
        self.assertEqual(len(list(self.release_roots[0].rglob(".incomplete-*"))), 0)

    def test_controlled_release_failure_leaves_no_partial_revision(self):
        release_root = self.directory / "failed-release"
        invalid = self.directory / "invalid.deb"
        invalid.write_bytes(b"not a Debian package")
        result = subprocess.run([
            sys.executable, "-B", PACKAGER, "--release-root", release_root,
            "--archive-url", self.archive_url, "--ios-package", invalid,
        ], capture_output=True, cwd=self.directory, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        parent = release_root / "orchard-driver"
        self.assertFalse(parent.exists() and any(parent.iterdir()))
        invalid_url_root = self.directory / "invalid-url-release"
        result = subprocess.run([
            sys.executable, "-B", PACKAGER, "--release-root", invalid_url_root,
            "--archive-url", "relative/archive.tar.gz", "--ios-package", self.package,
        ], capture_output=True, cwd=self.directory, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(invalid_url_root.exists())

    def test_bundle_sources_are_read_from_the_recorded_commit(self):
        root = self.extract("committed")
        expected = subprocess.check_output([
            "git", "-C", ROOT, "show", self.revision + ":scripts/orchard-driver-launcher.py",
        ])
        self.assertEqual((root / "driver/resize-hfs").read_bytes(), expected)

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
        self.assertEqual(manifest["artifacts"]["ios_package"]["identity_command"],
                         "identity-bound")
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

    def test_isolated_entrypoint_ignores_pythonpath_and_sitecustomize(self):
        root = self.extract("isolated")
        hostile = self.directory / "hostile-pythonpath"
        hostile.mkdir()
        hashlib_marker = self.directory / "hostile-hashlib-loaded"
        site_marker = self.directory / "hostile-sitecustomize-loaded"
        (hostile / "hashlib.py").write_text(
            f"open({str(hashlib_marker)!r}, 'w').write('loaded')\nraise RuntimeError('hostile hashlib')\n"
        )
        (hostile / "sitecustomize.py").write_text(
            f"open({str(site_marker)!r}, 'w').write('loaded')\nraise RuntimeError('hostile site')\n"
        )
        environment = {**os.environ, "PYTHONPATH": str(hostile), "PYTHONNOUSERSITE": "0"}
        result = self.request(root, environment)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(hashlib_marker.exists())
        self.assertFalse(site_marker.exists())
        self.assertNotIn(b"RuntimeError", result.stderr)
        self.assertIn(b"request and command must select protocol 1", result.stderr)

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
        environment = dict(os.environ)
        environment.pop("PYTHONPATH", None)
        environment.update({
            "PYTHONNOUSERSITE": "1",
            "RESIZE_HFS_STATE_DIRECTORY": str(state),
        })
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
