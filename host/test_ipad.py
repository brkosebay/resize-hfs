# SPDX-License-Identifier: MIT
import contextlib
import hashlib
import io
import json
from pathlib import Path
import shlex
import struct
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import ipad


def archive_bytes(entries):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, data, mode, kind in entries:
            member = tarfile.TarInfo(name)
            member.mode = mode
            member.type = kind
            if kind == tarfile.REGTYPE:
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
            else:
                archive.addfile(member)
    return output.getvalue()


def ar_bytes(entries):
    output = bytearray(b"!<arch>\n")
    for name, data in entries:
        header = (f"{name + '/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(data):<10}`\n").encode()
        if len(header) != 60:
            raise AssertionError("invalid test ar header")
        output.extend(header)
        output.extend(data)
        if len(data) % 2:
            output.extend(b"\n")
    return bytes(output)


def ios_package(*, version="0.1", extra_payload=()):
    control = (f"Package: {ipad.UI_PACKAGE_NAME}\nVersion: {version}\n"
               f"Architecture: {ipad.UI_PACKAGE_ARCHITECTURE}\n").encode()
    control_tar = archive_bytes((("./control", control, 0o644, tarfile.REGTYPE),))
    worker = b"portable worker with session start-bound and identity-bound commands"
    payload = (("./usr/libexec/resize-hfs-cli", worker, 0o700, tarfile.REGTYPE),
               ("./usr/libexec/resize-hfs-bridge", b"bridge", 0o700, tarfile.REGTYPE),
               ("./Library/LaunchDaemons/ca.resize-hfs.storage.plist", b"plist", 0o644,
                tarfile.REGTYPE), *extra_payload)
    data_tar = archive_bytes(payload)
    package = ar_bytes((("debian-binary", b"2.0\n"), ("control.tar.gz", control_tar),
                        ("data.tar.gz", data_tar)))
    return package, worker


class DriverPackageTests(unittest.TestCase):
    def test_package_evidence_binds_deb_metadata_and_worker(self):
        package, worker = ios_package()
        evidence, extracted = ipad.inspect_ui_package(package)
        self.assertEqual(extracted, worker)
        self.assertEqual(evidence, {
            "package": ipad.UI_PACKAGE_NAME, "version": ipad.UI_PACKAGE_VERSION,
            "architecture": ipad.UI_PACKAGE_ARCHITECTURE,
            "package_sha256": hashlib.sha256(package).hexdigest(),
            "worker_sha256": hashlib.sha256(worker).hexdigest(),
            "worker_bytes": len(worker)})

    def test_package_parser_rejects_wrong_identity_and_unsafe_members(self):
        with self.assertRaisesRegex(ValueError, "identity"):
            ipad.inspect_ui_package(ios_package(version="0.2")[0])
        unsafe = ("./../escape", b"payload", 0o644, tarfile.REGTYPE)
        with self.assertRaisesRegex(ValueError, "unsafe"):
            ipad.inspect_ui_package(ios_package(extra_payload=(unsafe,))[0])
        symlink = ("./usr/libexec/other", b"", 0o700, tarfile.SYMTYPE)
        with self.assertRaisesRegex(ValueError, "unsafe"):
            ipad.inspect_ui_package(ios_package(extra_payload=(symlink,))[0])
        package, _ = ios_package()
        duplicate = package + package[8:]
        with self.assertRaises(ValueError):
            ipad.inspect_ui_package(duplicate)

    def test_release_manifest_must_bind_both_worker_commands(self):
        package, worker = ios_package()
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            path = root / ".build/ui/device/resize-hfs_0.1_iphoneos-arm.deb"
            path.parent.mkdir(parents=True)
            path.write_bytes(package)
            artifact = {
                "path": ".build/ui/device/resize-hfs_0.1_iphoneos-arm.deb",
                "package_version": "0.1", "sha256": hashlib.sha256(package).hexdigest(),
                "worker_command": "session start-bound", "identity_command": "identity-bound",
                "worker_sha256": hashlib.sha256(worker).hexdigest()}
            (root / "MANIFEST.json").write_text(json.dumps({"artifacts": {"ios_package": artifact}}))
            with patch.object(ipad, "ROOT", root):
                snapshot = ipad.ui_package_evidence(path)
                self.assertEqual(snapshot[0], package)
                artifact.pop("identity_command")
                (root / "MANIFEST.json").write_text(
                    json.dumps({"artifacts": {"ios_package": artifact}}))
                with self.assertRaisesRegex(ValueError, "differs"):
                    ipad.ui_package_evidence(path)

    def test_bounded_session_rejects_hostile_output(self):
        class Hostile:
            def bounded(self, _command, limit, _operation, timeout=20):
                return b"x" * (limit + 1)
        with self.assertRaisesRegex(ValueError, "output limit"):
            ipad.remote_package_status(Hostile())

    def test_prepare_installs_once_and_repairs_changed_helper(self):
        package, worker = ios_package()
        evidence, _ = ipad.inspect_ui_package(package)
        snapshot = package, evidence, worker
        with tempfile.TemporaryDirectory() as work:
            session = PackageSession(Path(work), worker)
            first = ipad.prepare_ui_package(session, "0x123456789abc", snapshot=snapshot)
            self.assertEqual(first["action"], "installed")
            self.assertEqual(session.installs, 1)
            second = ipad.prepare_ui_package(session, "0x123456789abc", snapshot=snapshot)
            self.assertEqual(second["action"], "already-current")
            self.assertEqual(session.installs, 1)
            session.installed_worker = b"changed" + worker[7:]
            repaired = ipad.prepare_ui_package(session, "0x123456789abc", snapshot=snapshot)
            self.assertEqual(repaired["action"], "installed")
            self.assertEqual(session.installs, 2)

    def test_prepare_stops_before_dpkg_on_readback_or_identity_failure(self):
        package, worker = ios_package()
        evidence, _ = ipad.inspect_ui_package(package)
        snapshot = package, evidence, worker
        with tempfile.TemporaryDirectory() as work:
            session = PackageSession(Path(work), worker)
            session.corrupt_readback = True
            with self.assertRaisesRegex(ValueError, "staged iOS package differs"):
                ipad.prepare_ui_package(session, "0x123456789abc", snapshot=snapshot)
            self.assertEqual(session.installs, 0)
        with tempfile.TemporaryDirectory() as work:
            session = PackageSession(Path(work), worker, ecid="0x123456789abd")
            with self.assertRaises(subprocess.CalledProcessError):
                ipad.prepare_ui_package(session, "0x123456789abc", snapshot=snapshot)
            self.assertEqual(session.installs, 0)


class PackageSession:
    def __init__(self, directory, worker, ecid="0x123456789abc"):
        self.directory = directory
        self.worker = worker
        self.ecid = ecid
        self.installed_worker = None
        self.package_installed = False
        self.remote = {}
        self.installs = 0
        self.corrupt_readback = False

    def sftp(self, batch, **_options):
        for line in batch.splitlines():
            action, *arguments = shlex.split(line)
            if action == "put":
                self.remote[arguments[1]] = Path(arguments[0]).read_bytes()
            elif action == "-rm":
                self.remote.pop(arguments[0], None)
            elif action != "chmod":
                raise AssertionError(line)

    def bounded(self, command, _limit, _operation, timeout=20):
        if command == ipad.PACKAGE_STATUS_COMMAND:
            if not self.package_installed:
                return b"absent\n"
            return b"present\ninstall ok installed\nca.resize-hfs.app\n0.1\n"
        if command.startswith("if [ -L "):
            if self.installed_worker is None:
                return b"absent\n"
            return f"present 0 700 1 {len(self.installed_worker)}\n".encode()
        if "exec /bin/dd if=" in command:
            path = command.split("exec /bin/dd if=", 1)[1].split(" ", 1)[0]
            content = self.installed_worker if path == ipad.UI_CLI else self.remote[path]
            if self.corrupt_readback and path.endswith(".deb"):
                return b"x" * len(content)
            return content
        if " identity-bound " in command and "exec /usr/bin/dpkg -i" in command:
            expected = "0x" + command.split(" identity-bound ", 1)[1].split(" ", 1)[0]
            if expected != self.ecid:
                raise subprocess.CalledProcessError(1, command)
            identity_path = command.split(" identity-bound ", 1)[0]
            if self.remote[identity_path] != self.worker:
                raise AssertionError("identity worker changed")
            self.installs += 1
            self.package_installed = True
            self.installed_worker = self.worker
            return b"installed\n"
        raise AssertionError(command)


class AppInstallerTests(unittest.TestCase):
    def test_fresh_device_uses_temporary_probe_before_dpkg(self):
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            package = directory / "ui.deb"
            package.write_bytes(b"fixture package")
            commands, staged = [], {}
            report = dict(scope="mounted_geometry", productType="iPad2,5", buildVersion="13G36",
                          system=dict(filesystemType="hfs"),
                          data=dict(filesystemType="hfs", bsdName="disk0s1s2", filesystemBytes=ipad.TARGET,
                                    providerBytes=ipad.SOURCE, filesystemFreeBytes=8192))
            class FreshDevice:
                platform = b"12\n15.6.0\n"
                available = 4096
                lose_cleanup = False
                def sftp(self, batch):
                    if self.lose_cleanup and batch.startswith("-rm "):
                        raise OSError("USB disconnected")
                    for line in batch.splitlines():
                        action, *args = shlex.split(line)
                        if action == "put":
                            staged[args[1]] = Path(args[0]).read_bytes()
                        elif action == "get":
                            Path(args[1]).write_bytes(staged[args[0]])
                        elif action == "-rm":
                            staged.pop(args[0], None)
                        elif action != "chmod":
                            raise AssertionError(line)
                def command(self, cmd, **kwargs):
                    commands.append(cmd)
                    observed = report
                    if cmd == ipad.UI_CLI + " inspect":
                        observed = {**report, "data":{**report["data"], "filesystemAvailableBytes":self.available}}
                    out = self.platform if cmd.startswith("/usr/sbin/sysctl ") else json.dumps(observed).encode()
                    return subprocess.CompletedProcess([], 0, stdout=out)
            usb = FreshDevice()
            usb.directory = directory
            with patch.object(ipad, "UI_PACKAGE", package), contextlib.redirect_stdout(io.StringIO()):
                ipad.install_ui(usb)
                self.assertTrue(commands[0].endswith(".probe inspect"))
                self.assertTrue(commands[1].startswith("/usr/bin/dpkg -i "))
                self.assertEqual(commands[2], ipad.UI_CLI + " inspect")
                self.assertEqual(staged, {})
                usb.lose_cleanup = True
                with contextlib.redirect_stderr(io.StringIO()):
                    result = ipad.install_ui(usb)
                    self.assertEqual(set(result["stagedFilesPendingCleanup"]), set(staged))
                    usb.available = None
                    with self.assertRaisesRegex(ValueError, "available HFS space"):
                        ipad.install_ui(usb)
                usb.lose_cleanup = False
                staged.clear()
                for available in (None, 8193):
                    usb.available = available
                    with self.assertRaisesRegex(ValueError, "available HFS space"):
                        ipad.install_ui(usb)
                    self.assertEqual(staged, {})
                usb.available = 4096
                report["productType"] = "iPad3,1"
                commands.clear()
                ipad.install_ui(usb)
                self.assertIn("hw.cputype",commands[1])
                self.assertTrue(commands[2].startswith("/usr/bin/dpkg -i "))
                for platform in (b"16777228\n15.6.0\n", b"12\n14.0.0\n"):
                    usb.platform = platform
                    commands.clear()
                    with self.assertRaisesRegex(ValueError,"32-bit ARM"):
                        ipad.install_ui(usb)
                    self.assertEqual(len(commands),2)
                    self.assertEqual(staged,{})
                commands.clear()
                report["data"]["filesystemType"] = "apfs"
                with self.assertRaisesRegex(ValueError,"mounted HFS"):
                    ipad.install_ui(usb)
                self.assertEqual(len(commands), 1)
                self.assertEqual(staged, {})


class FixtureSSH:
    def __init__(self, directory, binary):
        self.directory = directory
        self.directory.mkdir()
        self.binary = binary
        self.size = ipad.SOURCE
        self.commands = []
        self.writes = 0
        folder = ipad.ROOT / "Fixtures/p105-40gib"
        self.table = (folder / "lwvm-primary.bin").read_bytes()
        hfs = (folder / "hfs-primary.bin").read_bytes()
        self.hfs = bytearray(hfs)
        transition = b"resize-hfs/1/iPad2,5/13G36/Data/60701716480->42949672960\0"
        self.plan_id = hashlib.sha256(transition + self.table + hfs[16:20] + hfs[104:112]).hexdigest()

    def command(self, command, **kwargs):
        self.commands.append(command)
        _, action, *args = shlex.split(command)
        if action == "headers":
            struct.pack_into(">I", self.hfs, 44, self.size // 4096)
            output = self.table * 2 + self.hfs * 3
        elif action == "plan":
            output = json.dumps(dict(planID=self.plan_id, filesystemBytes=self.size,
                                     providerBytes=ipad.SOURCE, targetBytes=ipad.TARGET,
                                     applyAvailable=self.size == ipad.SOURCE)).encode()
        elif action == "apply":
            self.writes += 1
            self.size = ipad.TARGET
            output = b'{"state":"mounted_resize_verified"}'
        elif action == "verify":
            output = json.dumps(dict(planID=self.plan_id, filesystemBytes=self.size,
                                     providerBytes=ipad.SOURCE)).encode()
        elif action == "status":
            output = b'{"state":"mounted_resize_verified"}'
        else:
            raise AssertionError(command)
        return subprocess.CompletedProcess([], 0, stdout=output)

    def sftp(self, commands):
        action, source, target = shlex.split(commands)
        assert (action, source) == ("get", ipad.INSTALLED)
        Path(target).write_bytes(self.binary.read_bytes())


@unittest.skipUnless(ipad.HOST_CLI.exists(), "build the Swift CLI to cross-check host receipts")
class IPadHostTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.binary = self.root / "binary"
        self.binary.write_bytes(b"synthetic test CLI")
        self.session = FixtureSSH(self.root / "ssh", self.binary)
        for p in [patch.object(ipad, "CAPTURES", self.root / "captures"),
                  patch.object(ipad, "DATA_BINARY", self.binary)]:
            p.start()
            self.addCleanup(p.stop)

    def test_durable_preimage_and_independent_after_capture(self):
        with contextlib.redirect_stdout(io.StringIO()):
            ipad.apply_plan(self.session, self.session.plan_id)
            ipad.apply_plan(self.session, self.session.plan_id)
        self.assertEqual(self.session.writes, 1)
        before = ipad.find_intent(self.session.plan_id)
        receipt = json.loads((before / "verified.json").read_bytes())
        self.assertTrue(receipt["hostCheckedHeaders"])
        self.assertTrue(receipt["lwvmCopiesByteIdentical"])
        self.assertEqual(receipt["newlyReleasedBytes"], 0)
        self.assertEqual(receipt["bytesInsideDataBeyondFilesystem"], ipad.SOURCE - ipad.TARGET)
        self.assertEqual(receipt["verifiedFileSHA256"], hashlib.sha256(self.binary.read_bytes()).hexdigest())
        self.assertEqual(before.stat().st_mode & 0o777, 0o700)

    def test_stale_or_incomplete_capture_cannot_apply(self):
        with self.assertRaisesRegex(ValueError, "changed"):
            ipad.apply_plan(self.session, "0" * 64)
        self.assertEqual(self.session.writes, 0)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            ipad.checked_capture(bytes(6000), self.root, {})
        self.session.plan_id = "f" * 64
        with self.assertRaisesRegex(ValueError, "disagree"):
            ipad.capture(self.session)
        self.assertFalse(list(ipad.CAPTURES.glob(".incomplete-*")))
