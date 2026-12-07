# SPDX-License-Identifier: MIT
"""The Orchard release bundle works outside its source checkout."""
import gzip
import hashlib
import importlib.util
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
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
PACKAGER = ROOT / "scripts/package-orchard-driver.py"
FAKE_WORKER = b"test-ios-worker start-bound identity-bound recovery-ticket-bound\n"
FAKE_WORKER_SHA256 = hashlib.sha256(FAKE_WORKER).hexdigest()
TEST_PACKAGER = (
    "import importlib.util,pathlib,sys;"
    "source=pathlib.Path(sys.argv[1]);"
    "spec=importlib.util.spec_from_file_location('orchard_bundle_packager',source);"
    "module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);"
    "module.QUALIFIED_IOS_PACKAGE_SHA256=sys.argv[5];"
    "module.QUALIFIED_IOS_WORKER_SHA256=sys.argv[6];"
    "print(module.release_directory(pathlib.Path(sys.argv[2]),sys.argv[3],pathlib.Path(sys.argv[4])))"
)


def test_packager_command(release_root, archive_url, package):
    return [
        sys.executable, "-B", "-c", TEST_PACKAGER, str(PACKAGER), str(release_root),
        archive_url, str(package), hashlib.sha256(package.read_bytes()).hexdigest(),
        FAKE_WORKER_SHA256,
    ]


def tar_blob(files):
    data = io.BytesIO()
    with gzip.GzipFile(filename="", fileobj=data, mode="wb", mtime=0) as compressed, \
            tarfile.open(fileobj=compressed, mode="w|", format=tarfile.USTAR_FORMAT) as archive:
        directories = {directory for item in files for directory in Path(item[0]).parents
                       if directory != Path(".")}
        for directory in sorted(directories):
            entry = tarfile.TarInfo("./" + str(directory) + "/")
            entry.type = tarfile.DIRTYPE
            entry.mode = 0o755
            entry.uid = entry.gid = entry.mtime = 0
            entry.uname, entry.gname = "root", "wheel"
            archive.addfile(entry)
        for item in files:
            name, content, mode = item[:3]
            kind = item[3] if len(item) == 4 else "file"
            entry = tarfile.TarInfo("./" + name)
            entry.mode, entry.mtime = mode, 0
            entry.uid = entry.gid = 0
            entry.uname, entry.gname = "root", "wheel"
            if kind == "symlink":
                entry.type = tarfile.SYMTYPE
                entry.linkname = "../../outside"
                archive.addfile(entry)
            elif kind == "fifo":
                entry.type = tarfile.FIFOTYPE
                archive.addfile(entry)
            else:
                entry.size = len(content)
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


DATA_FILE_MODES = {
    "Applications/ResizeHFS.app/Fonts/JetBrainsMono-Regular.ttf": 0o644,
    "Applications/ResizeHFS.app/Fonts/JetBrainsMono-SemiBold.ttf": 0o644,
    "Applications/ResizeHFS.app/Fonts/OFL.txt": 0o644,
    "Applications/ResizeHFS.app/Icon-60@2x.png": 0o644,
    "Applications/ResizeHFS.app/Icon-76.png": 0o644,
    "Applications/ResizeHFS.app/Icon-76@2x.png": 0o644,
    "Applications/ResizeHFS.app/Icon.png": 0o644,
    "Applications/ResizeHFS.app/Info.plist": 0o644,
    "Applications/ResizeHFS.app/LaunchScreen.storyboardc/01J-lp-oVM-view-Ze5-6b-2t3.nib": 0o644,
    "Applications/ResizeHFS.app/LaunchScreen.storyboardc/Info.plist": 0o644,
    "Applications/ResizeHFS.app/LaunchScreen.storyboardc/UIViewController-01J-lp-oVM.nib": 0o644,
    "Applications/ResizeHFS.app/ResizeHFS": 0o755,
    "Applications/ResizeHFS.app/_CodeSignature/CodeResources": 0o644,
    "usr/libexec/resize-hfs-bridge": 0o755,
    "usr/libexec/resize-hfs-cli": 0o700,
    "Library/LaunchDaemons/ca.resize-hfs.storage.plist": 0o644,
    "usr/share/doc/ca.resize-hfs.app/LICENSE": 0o644,
    "usr/share/doc/ca.resize-hfs.app/NOTICE": 0o644,
}


def valid_data_files():
    result = []
    for name, mode in DATA_FILE_MODES.items():
        content = ("fixture:" + name).encode()
        if name == "usr/libexec/resize-hfs-cli":
            content = FAKE_WORKER
        result.append((name, content, mode))
    return result


def valid_control_files():
    control = b"Package: ca.resize-hfs.app\nVersion: 0.1\nArchitecture: iphoneos-arm\n"
    return [
        ("control", control, 0o644), ("postinst", b"#!/bin/sh\n", 0o755),
        ("prerm", b"#!/bin/sh\n", 0o755), ("postrm", b"#!/bin/sh\n", 0o755),
    ]


def fake_ios_package(data_files=None, control_files=None):
    control_tar = tar_blob(valid_control_files() if control_files is None else control_files)
    data_tar = tar_blob(valid_data_files() if data_files is None else data_files)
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
            subprocess.run(
                test_packager_command(release_root, cls.archive_url, cls.package),
                check=True, cwd=cls.directory, timeout=30,
            )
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

    def package_result(self, blob, name, archive_url=None, environment=None):
        package = self.directory / (name + ".deb")
        package.write_bytes(blob)
        release_root = self.directory / (name + "-release")
        result = subprocess.run(
            test_packager_command(release_root, archive_url or self.archive_url, package),
            capture_output=True, cwd=self.directory, env=environment, timeout=30,
        )
        return result, release_root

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
                         "c8d06ba5cddc7142844f50b5e556264c3f90e56b")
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
        result = subprocess.run(
            test_packager_command(self.release_roots[0], self.archive_url, self.package),
            capture_output=True, cwd=self.directory, timeout=30,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"release directory already exists", result.stderr)
        self.assertEqual(len(list(self.release_roots[0].rglob(".incomplete-*"))), 0)

    def test_controlled_release_failure_leaves_no_partial_revision(self):
        release_root = self.directory / "failed-release"
        invalid = self.directory / "invalid.deb"
        invalid.write_bytes(b"not a Debian package")
        result = subprocess.run(
            test_packager_command(release_root, self.archive_url, invalid),
            capture_output=True, cwd=self.directory, timeout=30,
        )
        self.assertNotEqual(result.returncode, 0)
        parent = release_root / "orchard-driver"
        self.assertFalse(parent.exists() and any(parent.iterdir()))
        invalid_url_root = self.directory / "invalid-url-release"
        result = subprocess.run(
            test_packager_command(invalid_url_root, "relative/archive.tar.gz", self.package),
            capture_output=True, cwd=self.directory, timeout=30,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(invalid_url_root.exists())

    def test_debian_tar_rejects_extra_traversal_symlink_duplicate_and_wrong_mode(self):
        cases = {}
        files = valid_data_files()
        cases["extra"] = files + [("usr/libexec/unexpected", b"x", 0o755)]
        cases["traversal"] = files + [("../escape", b"x", 0o644)]
        cases["duplicate"] = files + [files[0]]
        cases["wrong-mode"] = [
            (name, content, 0o777 if name == "usr/libexec/resize-hfs-cli" else mode)
            for name, content, mode in files
        ]
        cases["symlink"] = [
            (name, content, mode, "symlink") if name == "usr/libexec/resize-hfs-cli"
            else (name, content, mode)
            for name, content, mode in files
        ]
        cases["fifo"] = [
            (name, content, mode, "fifo") if name == "usr/libexec/resize-hfs-cli"
            else (name, content, mode)
            for name, content, mode in files
        ]
        for name, malicious in cases.items():
            with self.subTest(name=name):
                result, release_root = self.package_result(fake_ios_package(malicious), "bad-" + name)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"iOS package", result.stderr)
                parent = release_root / "orchard-driver"
                self.assertFalse(parent.exists() and any(
                    path.name != ".orchard-driver-release.lock" for path in parent.iterdir()))
        control = valid_control_files() + [("unexpected", b"x", 0o644)]
        result, release_root = self.package_result(
            fake_ios_package(control_files=control), "bad-control-extra")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"unexpected control path", result.stderr)

    def test_debian_worker_requires_the_bound_recovery_ticket_command(self):
        files = [
            (name, b"test-ios-worker start-bound identity-bound\n", mode)
            if name == "usr/libexec/resize-hfs-cli" else (name, content, mode)
            for name, content, mode in valid_data_files()
        ]
        result, release_root = self.package_result(
            fake_ios_package(data_files=files), "missing-recovery-ticket-bound")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"worker lacks its unit-bound commands", result.stderr)
        parent = release_root / "orchard-driver"
        self.assertFalse(parent.exists() and any(
            path.name != ".orchard-driver-release.lock" for path in parent.iterdir()))

    def test_cli_refuses_a_structurally_valid_package_without_the_r14_receipts(self):
        release_root = self.directory / "unqualified-cli-release"
        result = subprocess.run([
            sys.executable, "-B", PACKAGER, "--release-root", release_root,
            "--archive-url", self.archive_url, "--ios-package", self.package,
        ], capture_output=True, cwd=self.directory, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"differs from the qualified R1.4 receipts", result.stderr)
        parent = release_root / "orchard-driver"
        self.assertFalse(parent.exists() and any(
            path.name != ".orchard-driver-release.lock" for path in parent.iterdir()))

    def test_ci_inspection_reports_structure_without_admitting_a_release(self):
        result = subprocess.run([
            sys.executable, "-B", PACKAGER, "--inspect-ios-package",
            "--ios-package", self.package,
        ], capture_output=True, cwd=self.directory, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        evidence = json.loads(result.stdout)
        self.assertEqual(evidence, {
            "kind": "resize-hfs.ios-package-inspection.v1",
            "schema": 1,
            "bytes": self.package.stat().st_size,
            "sha256": hashlib.sha256(self.package.read_bytes()).hexdigest(),
            "package_version": "0.1",
            "worker_sha256": FAKE_WORKER_SHA256,
            "matches_qualified_release": False,
        })

        invalid = self.directory / "inspection-missing-command.deb"
        files = [
            (name, b"test-ios-worker start-bound identity-bound\n", mode)
            if name == "usr/libexec/resize-hfs-cli" else (name, content, mode)
            for name, content, mode in valid_data_files()
        ]
        invalid.write_bytes(fake_ios_package(data_files=files))
        rejected = subprocess.run([
            sys.executable, "-B", PACKAGER, "--inspect-ios-package",
            "--ios-package", invalid,
        ], capture_output=True, cwd=self.directory, timeout=30)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(b"worker lacks its unit-bound commands", rejected.stderr)

    def test_ci_inspection_cannot_be_combined_with_release_output(self):
        result = subprocess.run([
            sys.executable, "-B", PACKAGER, "--inspect-ios-package",
            "--ios-package", self.package, self.directory / "unexpected.tar.gz",
        ], capture_output=True, cwd=self.directory, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"cannot be combined with release output options", result.stderr)

    def test_packager_ignores_ambient_git_repository_and_object_environment(self):
        environment = dict(os.environ)
        environment.update({
            "GIT_DIR": "/does/not/exist",
            "GIT_WORK_TREE": "/private/tmp/not-the-resize-worktree",
            "GIT_OBJECT_DIRECTORY": "/does/not/exist/objects",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/does/not/exist/alternates",
            "GIT_CONFIG_GLOBAL": "/does/not/exist/config",
            "GIT_CONFIG_SYSTEM": "/does/not/exist/system-config",
        })
        result, release_root = self.package_result(
            fake_ios_package(), "ambient-git", environment=environment)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertTrue((release_root / "orchard-driver" / self.revision / self.archive_name).is_file())

    def test_archive_url_is_strict_and_local_url_names_the_final_archive(self):
        invalid = (
            "https://user@example.invalid/archive.tar.gz",
            "https://example.invalid/archive.tar.gz?download=1",
            "https://example.invalid/archive.tar.gz#fragment",
            "https:///missing-authority.tar.gz",
            "https://bad_host/archive.tar.gz",
            "https://example.invalid:/archive.tar.gz",
            "relative/archive.tar.gz",
            (self.directory / "wrong" / self.archive_name).resolve().as_uri(),
        )
        for index, url in enumerate(invalid):
            with self.subTest(url=url):
                result, release_root = self.package_result(
                    fake_ios_package(), f"bad-url-{index}", archive_url=url)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(release_root.exists())

        release_root = self.directory / "file-url-valid-release"
        accepted_archive = release_root.resolve() / "orchard-driver" / self.revision / self.archive_name
        result, returned_root = self.package_result(
            fake_ios_package(), "file-url-valid", archive_url=accepted_archive.as_uri())
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(returned_root, release_root)
        self.assertTrue(accepted_archive.is_file())

    def test_post_rename_directory_sync_failure_returns_published_result(self):
        spec = importlib.util.spec_from_file_location("orchard_bundle_packager", PACKAGER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        release_root = self.directory / "post-rename-sync"
        real_sync = module.sync_directory
        parent_syncs = 0

        def fail_parent(path):
            nonlocal parent_syncs
            if Path(path).name == "orchard-driver":
                parent_syncs += 1
                if parent_syncs == 2:
                    raise OSError("injected post-rename fsync failure")
            return real_sync(path)

        with patch.object(module, "QUALIFIED_IOS_PACKAGE_SHA256",
                          hashlib.sha256(self.package.read_bytes()).hexdigest()), \
                patch.object(module, "QUALIFIED_IOS_WORKER_SHA256", FAKE_WORKER_SHA256), \
                patch.object(module, "sync_directory", side_effect=fail_parent):
            final = module.release_directory(release_root, self.archive_url, self.package)
        self.assertEqual(final, release_root / "orchard-driver" / self.revision)
        self.assertTrue((final / self.archive_name).is_file())

    def test_bundle_sources_are_read_from_the_recorded_commit(self):
        root = self.extract("committed")
        wrapper = subprocess.check_output([
            "/usr/bin/git", "-C", ROOT, "show",
            self.revision + ":scripts/orchard-driver-entrypoint.sh",
        ])
        verifier = subprocess.check_output([
            "/usr/bin/git", "-C", ROOT, "show",
            self.revision + ":scripts/orchard-driver-launcher.py",
        ])
        self.assertEqual((root / "driver/resize-hfs").read_bytes(), wrapper)
        self.assertEqual((root / "libexec/orchard-driver-launcher.py").read_bytes(), verifier)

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
        self.assertNotIn("recovery/p105_storage_fence.sh", entries)
        self.assertFalse(any(name.startswith("native_provider/") for name in entries))
        self.assertEqual(manifest["requirements"]["driver_topics"], {
            "R1.1": "c108c09b23263d1373bb2bd8b7299944db24f757",
            "R1.2": "bd54c568d979c082c2fe829cd7cf8515118fb901",
            "R1.3": "c11b0999b4cdcc367cd4db099d9d540514059a09",
            "R1.4": "c8d06ba5cddc7142844f50b5e556264c3f90e56b",
        })
        self.assertEqual(manifest["requirements"]["recovery_identity"], {
            "kind": "orchard.recovery-identity.v1",
            "provider": {
                "repository": "OrchardLinux/orchard",
                "qualified_revision": "044a63c6caaa412f81be852394f746c73b0bfbec",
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
            "kind": "orchard.recovery-storage-fence.v1",
            "provider": {
                "repository": "OrchardLinux/orchard",
                "qualified_revision": "044a63c6caaa412f81be852394f746c73b0bfbec",
            },
            "source_path": "runtime/recovery/storage-fence",
            "deployed_path": "/install/storage-fence",
            "sha256": "8def6de97efdd687479b974ebe7998c6697a565d1de083cf21c3ae23a076f9a7",
            "owner_uid": 0,
            "mode": "0755",
            "link_count": 1,
            "maximum_bytes": 65_536,
            "marker": {
                "path": "/run/orchard/storage-ready",
                "sha256": "ed1a545bb85e55816bbf9566b028b2a0bc456b88f49f6f266c0401048824194b",
                "bytes": 6,
                "owner_uid": 0,
                "mode": "0644",
                "link_count": 1,
            },
            "publication": "before-recovery-transport",
            "bundle_role": "consumer",
        })
        for name, entry in entries.items():
            path = root / name
            self.assertTrue(stat.S_ISREG(path.lstat().st_mode))
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), int(entry["mode"], 8))
            self.assertEqual(path.stat().st_size, entry["bytes"])
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), entry["sha256"])
            self.assertNotIn(os.fsencode(str(ROOT)), path.read_bytes())
            for marker in (
                    b"-----BEGIN OPENSSH PRIVATE KEY-----", b"-----BEGIN PRIVATE KEY-----",
                    b"-----BEGIN RSA PRIVATE KEY-----", b"-----BEGIN EC PRIVATE KEY-----",
                    b"openssh-key-v1\0"):
                self.assertNotIn(marker, path.read_bytes())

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
        path_marker = self.directory / "hostile-path-loaded"
        for name in ("python3", "dirname"):
            executable = hostile / name
            executable.write_text(f"#!/bin/sh\nprintf loaded > {str(path_marker)!r}\nexit 91\n")
            executable.chmod(0o755)
        environment = {
            **os.environ, "PATH": str(hostile), "PYTHONPATH": str(hostile), "PYTHONNOUSERSITE": "0",
        }
        result = self.request(root, environment)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(hashlib_marker.exists())
        self.assertFalse(site_marker.exists())
        self.assertFalse(path_marker.exists())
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
