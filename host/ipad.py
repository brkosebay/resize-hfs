#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Install and run the native resize-hfs CLI over the iPad's existing USB SSH service."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "device/ios9"))
import usbmux
from capture_headers import bounded_output

NATIVE = ROOT / "device/ios9"
INSTALLED = "/private/var/root/resize-hfs"
UI_CLI = "/usr/libexec/resize-hfs-cli"
UI_PACKAGE = ROOT / ".build/ui/device/resize-hfs_0.1_iphoneos-arm.deb"
UI_PACKAGE_NAME = "ca.resize-hfs.app"
UI_PACKAGE_VERSION = "0.1"
UI_PACKAGE_ARCHITECTURE = "iphoneos-arm"
UI_PACKAGE_MAX_BYTES = 32 << 20
UI_WORKER_MAX_BYTES = 4 << 20
READER_SHA256 = "f32d4d7f8bd998d88c38106c864976ac847d1437c2efd28af915a77e85bfee9a"
DATA_BINARY = NATIVE / ".build/resize-hfs"
QUALIFIED_DATA_SHA256 = "94c2dd8328049ad229154756e867cfb0548b6237025d8340a409656111b8468e"
HOST_CLI = ROOT / ".build/debug/resize-hfs"


def state_root():
    release = (ROOT / "MANIFEST.json").is_file()
    configured = os.environ.get("RESIZE_HFS_STATE_DIRECTORY")
    if configured:
        result = Path(configured)
    elif release:
        account_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        base = Path(os.environ.get("XDG_STATE_HOME", account_home / ".local/state"))
        result = base / "resize-hfs"
    else:
        result = ROOT / ".local"
    if not result.is_absolute():
        raise ValueError("The Resize HFS state directory must be absolute.")
    if release:
        resolved = result.resolve()
        if resolved == ROOT or ROOT in resolved.parents:
            raise ValueError("The Resize HFS state directory must stay outside the release bundle.")
    return result


STATE_ROOT = state_root()
CAPTURES = STATE_ROOT / "p105"
TARGET = 40 << 30
SOURCE = 60_701_716_480
EXTRACTS = (("lwvm-primary.bin", 4096), ("lwvm-backup.bin", 4096), ("hfs-primary.bin", 512),
            ("hfs-alternate.bin", 512), ("hfs-provider-alternate.bin", 512))


def run(argv, **options):
    return subprocess.run(argv, check=True, **options)


def data_binary():
    if DATA_BINARY.is_file():
        return DATA_BINARY
    archived = NATIVE / "qualified/resize-hfs"
    if hashlib.sha256(archived.read_bytes()).hexdigest() != QUALIFIED_DATA_SHA256:
        raise ValueError("The archived Data CLI differs from the hardware-verified build.")
    return archived


def mounted_reader():
    reader = NATIVE / "qualified/resize-hfs-device"
    if hashlib.sha256(reader.read_bytes()).hexdigest() != READER_SHA256:
        raise ValueError("The archived mounted-volume reader has changed.")
    return reader


class Session:
    def __init__(self, options, peer, directory):
        self.options, self.peer, self.directory = options, peer, directory

    def command(self, command, **kwargs):
        return run(["ssh", "-T", *self.options, self.peer, command], **kwargs)

    def bounded(self, command, limit, operation, timeout=20):
        return bounded_output(
            ["ssh", "-T", *self.options, self.peer, command], limit, operation, timeout=timeout)

    def sftp(self, commands, **options):
        run(["sftp", "-q", *self.options, "-b", "-", self.peer], input=commands.encode(),
            stdout=subprocess.DEVNULL, **options)


def select_device(udid):
    found = [serial for _, serial in usbmux.devices() if udid is None or serial == udid]
    if len(found) != 1 or not re.fullmatch(r"[A-Fa-f0-9-]{12,64}", found[0]):
        raise ValueError("Select one connected USB iPad, using --udid if needed.")
    return found[0]


def ssh_options(udid, socket):
    proxy = Path(__file__).with_name("usbmux.py").resolve()
    # OpenSSH expands percent tokens even in quoted ProxyCommand arguments.
    command = shlex.join([sys.executable, str(proxy), "proxy", "22", udid]).replace("%", "%%")
    return ["-F", "/dev/null", "-o", f"ProxyCommand={command}", "-o", "HostKeyAlgorithms=+ssh-rsa",
            "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=10",
            "-o", "ControlPath=" + str(socket)]


PEER = "root@resize-hfs-restored-p105"


def private_directory(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"The directory {directory} must belong to you and have mode 0700.")
    return directory


def control_socket(udid):
    directory = private_directory(STATE_ROOT / "ssh")
    return directory / hashlib.sha256(udid.encode()).hexdigest()[:12]


def login(udid):
    udid = select_device(udid)
    socket = control_socket(udid)
    opts = ssh_options(udid, socket)
    if subprocess.run(["ssh", *opts, "-O", "check", PEER], capture_output=True).returncode:
        run(["ssh", *opts, "-o", "ControlPersist=30m", "-MNf", PEER])
    print("USB login ready. OpenSSH closes the connection after 30 idle minutes.")
    log = socket.with_suffix(".exports.log")
    with log.open("ab") as output:
        subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()),
                          "--udid", udid, "receive-exports"], stdin=subprocess.DEVNULL,
                         stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
    print("The Mac is ready to receive recovery plans over USB.")


@contextmanager
def connection(udid):
    udid = select_device(udid)
    with tempfile.TemporaryDirectory(prefix="p105-", dir="/tmp") as directory:
        opts = ssh_options(udid, control_socket(udid))
        shared = subprocess.run(["ssh", *opts, "-O", "check", PEER], capture_output=True).returncode == 0
        if not shared:
            opts = ssh_options(udid, Path(directory) / "ssh")
            run(["ssh", *opts, "-MNf", PEER])
        try:
            yield Session(opts + ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes"],
                          PEER, Path(directory))
        finally:
            if not shared:
                subprocess.run(["ssh", *opts, "-O", "exit", PEER], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)


def sftp_path(path):
    value = str(path)
    if any(c in value for c in "\r\n\0"):
        raise ValueError("SFTP path contains a control character.")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def bounded_session_output(session, command, limit, operation, timeout=20):
    if callable(getattr(type(session), "bounded", None)):
        raw = session.bounded(command, limit, operation, timeout=timeout)
    else:
        raw = session.command(command, capture_output=True, timeout=timeout).stdout
    if len(raw) > limit:
        raise ValueError(f"{operation} exceeded its output limit.")
    return raw


def ar_members(data):
    if not data.startswith(b"!<arch>\n"):
        raise ValueError("The iOS package is not a Debian ar archive.")
    at, result = 8, {}
    while at < len(data):
        if at + 60 > len(data):
            raise ValueError("The iOS package has a truncated ar header.")
        header = data[at:at + 60]
        if header[58:60] != b"`\n":
            raise ValueError("The iOS package has an invalid ar header.")
        try:
            name = header[:16].decode("ascii").strip().rstrip("/")
            size = int(header[48:58].decode("ascii").strip())
        except (UnicodeDecodeError, ValueError) as error:
            raise ValueError("The iOS package has invalid ar metadata.") from error
        at += 60
        if not name or name in result or size < 0 or at + size > len(data):
            raise ValueError("The iOS package has invalid ar members.")
        result[name] = data[at:at + size]
        at += size
        if size % 2:
            if at >= len(data) or data[at:at + 1] != b"\n":
                raise ValueError("The iOS package has invalid ar padding.")
            at += 1
    if at != len(data):
        raise ValueError("The iOS package has invalid ar padding.")
    return result


def tar_member(archive, name, limit):
    candidates = {name, "./" + name}
    found = [member for member in archive.getmembers() if member.name in candidates]
    if len(found) != 1 or not found[0].isfile() or not 0 < found[0].size <= limit:
        raise ValueError(f"The iOS package does not contain a bounded {name} file.")
    opened = archive.extractfile(found[0])
    if opened is None:
        raise ValueError(f"The iOS package cannot read {name}.")
    data = opened.read(limit + 1)
    if len(data) != found[0].size:
        raise ValueError(f"The iOS package has an invalid {name} file.")
    return found[0], data


def validate_tar_members(archive):
    seen = set()
    for member in archive.getmembers():
        name = member.name[2:] if member.name.startswith("./") else member.name
        name = name.rstrip("/")
        parts = name.split("/") if name else []
        if (not name or name.startswith("/") or any(part in {"", ".", ".."} for part in parts) or
                name in seen or not (member.isfile() or member.isdir())):
            raise ValueError("The iOS package contains an unsafe or duplicate tar member.")
        seen.add(name)


def unique_json_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("The release manifest contains a duplicate JSON key.")
        result[name] = value
    return result


def control_fields(raw):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("The iOS package control file is not UTF-8.") from error
    if not text.endswith("\n") or "\r" in text or "\0" in text:
        raise ValueError("The iOS package control file has invalid text.")
    result, current = {}, None
    for line in text.splitlines():
        if line.startswith((" ", "\t")):
            if current is None:
                raise ValueError("The iOS package control file has an invalid continuation.")
            result[current] += "\n" + line[1:]
            continue
        matched = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9-]*): ([^\r\n]+)", line)
        if matched is None or matched.group(1) in result:
            raise ValueError("The iOS package control file has invalid or duplicate fields.")
        current = matched.group(1)
        result[current] = matched.group(2)
    return result


def protected_file_bytes(path, limit, description):
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError(f"The {description} must be a protected current-user regular file.")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
    finally:
        os.close(fd)
    if not 0 < len(data) <= limit:
        raise ValueError(f"The {description} size is invalid.")
    return data


def inspect_ui_package(data):
    if not 0 < len(data) <= UI_PACKAGE_MAX_BYTES:
        raise ValueError("The iOS package size is invalid.")
    members = ar_members(data)
    if (set(members) != {"debian-binary", "control.tar.gz", "data.tar.gz"} or
            members["debian-binary"] != b"2.0\n"):
        raise ValueError("The iOS package has invalid Debian members.")
    with tarfile.open(fileobj=io.BytesIO(members["control.tar.gz"]), mode="r:gz") as control:
        validate_tar_members(control)
        _, fields = tar_member(control, "control", 8192)
    document = control_fields(fields)
    metadata = {name: document.get(name) for name in ("Package", "Version", "Architecture")}
    if metadata != {"Package": UI_PACKAGE_NAME, "Version": UI_PACKAGE_VERSION,
                    "Architecture": UI_PACKAGE_ARCHITECTURE}:
        raise ValueError("The iOS package identity is not the qualified Resize HFS package.")
    with tarfile.open(fileobj=io.BytesIO(members["data.tar.gz"]), mode="r:gz") as payload:
        validate_tar_members(payload)
        worker, worker_data = tar_member(payload, "usr/libexec/resize-hfs-cli", UI_WORKER_MAX_BYTES)
        bridge, _ = tar_member(payload, "usr/libexec/resize-hfs-bridge", UI_WORKER_MAX_BYTES)
        tar_member(payload, "Library/LaunchDaemons/ca.resize-hfs.storage.plist", 65536)
    if (worker.mode & 0o111 == 0 or bridge.mode & 0o111 == 0 or
            b"start-bound" not in worker_data or b"identity-bound" not in worker_data):
        raise ValueError("The iOS package lacks its executable unit-bound protocol worker.")
    evidence = {"package": UI_PACKAGE_NAME, "version": UI_PACKAGE_VERSION,
                "architecture": UI_PACKAGE_ARCHITECTURE,
                "package_sha256": hashlib.sha256(data).hexdigest(),
                "worker_sha256": hashlib.sha256(worker_data).hexdigest(),
                "worker_bytes": len(worker_data)}
    return evidence, worker_data


def ui_package_evidence(path=UI_PACKAGE):
    path = Path(path)
    data = protected_file_bytes(path, UI_PACKAGE_MAX_BYTES, "bundled iOS package")
    evidence, worker = inspect_ui_package(data)
    manifest = ROOT / "MANIFEST.json"
    if manifest.exists() or manifest.is_symlink():
        try:
            raw_manifest = protected_file_bytes(manifest, 1 << 20, "release manifest")
            document = json.loads(raw_manifest, object_pairs_hook=unique_json_object)
            artifact = document["artifacts"]["ios_package"]
        except (KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("The release manifest has invalid iOS package evidence.") from error
        expected = {"path": ".build/ui/device/resize-hfs_0.1_iphoneos-arm.deb",
                    "package_version": evidence["version"],
                    "sha256": evidence["package_sha256"],
                    "worker_command": "session start-bound",
                    "identity_command": "identity-bound",
                    "worker_sha256": evidence["worker_sha256"]}
        if artifact != expected:
            raise ValueError("The bundled iOS package differs from the release manifest.")
    return data, evidence, worker


PACKAGE_STATUS_COMMAND = r'''if [ ! -x /usr/bin/dpkg-query ]; then
    printf 'unavailable\n'
else
    value=$(/usr/bin/dpkg-query -W -f='${Status}\n${Package}\n${Version}\n' ca.resize-hfs.app 2>/dev/null)
    code=$?
    case "$code" in
        0) printf 'present\n%s\n' "$value" ;;
        1) printf 'absent\n' ;;
        *) exit "$code" ;;
    esac
fi'''


def remote_package_status(session):
    raw = bounded_session_output(
        session, PACKAGE_STATUS_COMMAND, 512, "Installed Resize HFS package query")
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError as error:
        raise ValueError("The installed package query returned invalid text.") from error
    if lines == ["absent"]:
        return {"present": False}
    if lines == ["unavailable"]:
        raise ValueError("The iOS package database is unavailable.")
    if (len(lines) != 4 or lines[0] != "present" or lines[2] != UI_PACKAGE_NAME or
            not re.fullmatch(r"[A-Za-z0-9.+:~-]{1,64}", lines[3]) or
            not re.fullmatch(r"[a-z ]{3,64}", lines[1])):
        raise ValueError("The installed package query returned an invalid identity.")
    return {"present": True, "status": lines[1], "package": lines[2], "version": lines[3]}


def remote_path_state(session, path):
    quoted = shlex.quote(path)
    command = (f"if [ -L {quoted} ]; then printf 'unsafe\\n'; "
               f"elif [ -f {quoted} ] && [ -x {quoted} ]; then "
               f"/usr/bin/stat -f 'present %u %Lp %l %z' {quoted}; "
               f"elif [ -e {quoted} ]; then printf 'unsafe\\n'; else printf 'absent\\n'; fi")
    raw = bounded_session_output(session, command, 128, "Installed Resize HFS worker query")
    if raw == b"absent\n":
        return {"state": "absent"}
    if raw == b"unsafe\n":
        raise ValueError("The installed Resize HFS worker path is unsafe.")
    try:
        lines = raw.decode("ascii").splitlines()
        words = lines[0].split() if len(lines) == 1 else []
        values = [int(value) for value in words[1:]]
    except (UnicodeDecodeError, ValueError) as error:
        raise ValueError("The installed Resize HFS worker query returned invalid data.") from error
    if len(words) != 5 or words[0] != "present" or len(values) != 4:
        raise ValueError("The installed Resize HFS worker query returned invalid data.")
    return {"state": "present", "uid": values[0], "mode": values[1],
            "links": values[2], "bytes": values[3]}


def remote_file_bytes(session, path, expected_bytes, operation):
    if not 0 < expected_bytes <= UI_PACKAGE_MAX_BYTES:
        raise ValueError("The expected remote file size is invalid.")
    quoted = shlex.quote(path)
    command = (f"test ! -L {quoted} && test -f {quoted} && "
               f"exec /bin/dd if={quoted} bs={expected_bytes + 1} count=1 2>/dev/null")
    return bounded_session_output(session, command, expected_bytes + 1, operation, timeout=30)


def installed_ui_state(session, evidence):
    package = remote_package_status(session)
    worker = remote_path_state(session, UI_CLI)
    worker_sha = None
    if worker["state"] == "present":
        raw = remote_file_bytes(
            session, UI_CLI, evidence["worker_bytes"], "Installed Resize HFS worker readback")
        worker_sha = hashlib.sha256(raw).hexdigest()
    return {"package": package, "worker": worker, "worker_sha256": worker_sha}


def exact_ui_state(state, evidence):
    return (state["package"] == {"present": True, "status": "install ok installed",
                                  "package": evidence["package"], "version": evidence["version"]} and
            state["worker"] == {"state": "present", "uid": 0, "mode": 700, "links": 1,
                                "bytes": evidence["worker_bytes"]} and
            state["worker_sha256"] == evidence["worker_sha256"])


def prepare_ui_package(session, ecid, package_path=UI_PACKAGE, snapshot=None):
    if not isinstance(ecid, str) or not re.fullmatch(r"0x[0-9a-f]{8,16}", ecid):
        raise ValueError("The installation ECID is invalid.")
    package_data, evidence, worker_data = snapshot or ui_package_evidence(package_path)
    state = installed_ui_state(session, evidence)
    installed = False
    if not exact_ui_state(state, evidence):
        token = secrets.token_hex(12)
        staged = "/private/var/root/resize-hfs-orchard-" + token + ".deb"
        identity_worker = "/private/var/root/resize-hfs-identity-" + token
        local_package = session.directory / ("ios-package-" + token + ".deb")
        local_worker = session.directory / ("identity-worker-" + token)
        local_package.write_bytes(package_data)
        local_package.chmod(0o600)
        local_worker.write_bytes(worker_data)
        local_worker.chmod(0o700)
        try:
            session.sftp(
                f"put {sftp_path(local_package)} {staged}\nchmod 600 {staged}\n"
                f"put {sftp_path(local_worker)} {identity_worker}\nchmod 700 {identity_worker}\n",
                timeout=30)
            if remote_file_bytes(
                    session, staged, len(package_data), "Staged Resize HFS package readback") != package_data:
                raise ValueError("The staged iOS package differs from the bundled package.")
            if remote_file_bytes(
                    session, identity_worker, len(worker_data),
                    "Staged Resize HFS identity worker readback") != worker_data:
                raise ValueError("The staged identity worker differs from the bundled protocol worker.")
            command = (identity_worker + " identity-bound " + ecid.removeprefix("0x") +
                       " >/dev/null && exec /usr/bin/dpkg -i " + staged)
            bounded_session_output(
                session, command, 256 << 10, "Resize HFS package installation", timeout=120)
            installed = True
        finally:
            try:
                session.sftp(f"-rm {staged}\n-rm {identity_worker}\n", timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
        state = installed_ui_state(session, evidence)
    if not exact_ui_state(state, evidence):
        raise ValueError("The installed iOS package failed identity or worker verification.")
    return {"kind": "resize-hfs.ios-prepare.v1", "schema": 1,
            "action": "installed" if installed else "already-current",
            "package": evidence["package"], "version": evidence["version"],
            "architecture": evidence["architecture"], "workerBytes": evidence["worker_bytes"],
            "packageSHA256": evidence["package_sha256"],
            "installedNativeHelperSHA256": state["worker_sha256"],
            "protocolWorkerSHA256": evidence["worker_sha256"]}


def install(session, binary):
    expected = hashlib.sha256(binary.read_bytes()).hexdigest()
    staged = INSTALLED + ".new-" + secrets.token_hex(12)
    received = session.directory / "received"
    try:
        session.sftp(f"put {sftp_path(binary)} {staged}\nchmod 700 {staged}\nget {staged} {received}\n")
        if hashlib.sha256(received.read_bytes()).hexdigest() != expected:
            raise ValueError("The executable read back from the iPad differs from the local build.")
        report = json.loads(session.command(staged + " inspect", capture_output=True).stdout)
        if (report.get("scope"), report.get("productType"), report.get("buildVersion")) != (
                "mounted_geometry", "iPad2,5", "13G36"):
            raise ValueError("The staged binary did not identify an iPad2,5 on 13G36.")
        session.sftp(f"rename {staged} {INSTALLED}\n")
    except BaseException:
        try:
            session.sftp(f"-rm {staged}\n")
        except (OSError, subprocess.SubprocessError):
            pass
        raise
    final = json.loads(session.command(INSTALLED + " inspect", capture_output=True).stdout)
    if (final.get("productType"), final.get("buildVersion")) != ("iPad2,5", "13G36"):
        raise ValueError("The installed CLI did not identify the expected iPad on readback.")
    print(json.dumps({"installed": INSTALLED, "sha256": expected, "inspection": final}, indent=2), flush=True)


def install_ui(session):
    package = UI_PACKAGE
    if not package.is_file():
        raise ValueError("Build the ARMv7 package with python3 App/package.py first.")
    # The mounted-only probe works on a fresh installation and leaves any
    # earlier command-line helper at its existing path.
    base = "/private/var/root/resize-hfs-ui-" + secrets.token_hex(12)
    reader, staged = base + ".probe", base + ".deb"
    received = session.directory / "received"
    cleanup_pending = False
    try:
        local_reader = mounted_reader()
        session.sftp(f"put {sftp_path(local_reader)} {reader}\nchmod 700 {reader}\nget {reader} {received}\n")
        if hashlib.sha256(received.read_bytes()).hexdigest() != READER_SHA256:
            raise ValueError("The mounted-volume probe differs on USB readback.")
        report = json.loads(session.command(reader + " inspect", capture_output=True).stdout)
        if (report.get("scope") != "mounted_geometry" or
                any(report.get(name, {}).get("filesystemType") != "hfs" for name in ("system", "data"))):
            raise ValueError("Resize HFS needs mounted HFS System and Data volumes.")
        if (report.get("productType"), report.get("buildVersion")) != ("iPad2,5", "13G36"):
            # The UIKit package can also inspect older ARM devices. The installed worker
            # independently checks its P105 write profile on every resize request.
            cpu = session.command("/usr/sbin/sysctl -n hw.cputype kern.osrelease",
                                  capture_output=True).stdout.decode("ascii").splitlines()
            if len(cpu) != 2 or cpu[0] != "12" or not re.fullmatch(r"(15|16)\.[0-9]+\.[0-9]+", cpu[1]):
                raise ValueError("The UI package requires a 32-bit ARM device running iOS 9 or 10.")
        session.sftp(f"put {sftp_path(package)} {staged}\nget {staged} {received}\n")
        if hashlib.sha256(received.read_bytes()).digest() != hashlib.sha256(package.read_bytes()).digest():
            raise ValueError("Package readback differs from the signed local build.")
        session.command("/usr/bin/dpkg -i " + staged)
        installed = json.loads(session.command(UI_CLI + " inspect", capture_output=True).stdout)
        if any(installed.get(k) != report[k] for k in ("scope", "productType", "buildVersion")) or any(
                installed.get("data", {}).get(k) != report["data"][k] for k in ("bsdName", "filesystemBytes", "providerBytes")):
            raise ValueError("Storage inspection after installation differs from the mounted-volume probe.")
        data = installed["data"]
        free, available = data.get("filesystemFreeBytes"), data.get("filesystemAvailableBytes")
        if type(free) is not int or type(available) is not int or not 0 <= available <= free <= data["filesystemBytes"]:
            raise ValueError("The installed helper did not report valid available HFS space.")
    finally:
        try:
            session.sftp(f"-rm {staged}\n-rm {reader}\n")
        except (OSError, subprocess.SubprocessError):
            cleanup_pending = True
            print(f"USB cleanup pending for {staged} and {reader}.", file=sys.stderr)
    result = {"app":"ca.resize-hfs.app", "packageSHA256":hashlib.sha256(package.read_bytes()).hexdigest(),
              "inspection":installed}
    if cleanup_pending:
        result["stagedFilesPendingCleanup"] = [staged, reader]
    print(json.dumps(result, indent=2))
    return result


def native_json(session, args):
    output = session.command(INSTALLED + " " + shlex.join(args), capture_output=True).stdout
    return json.loads(output)


def installed_hash(session):
    path = session.directory / "installed"
    session.sftp(f"get {INSTALLED} {path}\n")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def checked_capture(raw, directory, native):
    if len(raw) != sum(size for _, size in EXTRACTS):
        raise ValueError("The iPad returned an incomplete header capture.")
    cursor = 0
    for name, size in EXTRACTS:
        (directory / name).write_bytes(raw[cursor:cursor + size])
        cursor += size
    result = run([HOST_CLI, "plan", "--fixture", directory, "--data-size", "40GiB", "--json"],
                 stdout=subprocess.PIPE)
    plan = json.loads(result.stdout)
    observed = plan["observed"]
    hfs = raw[8192:8704]
    transition = b"resize-hfs/1/iPad2,5/13G36/Data/60701716480->42949672960\0"
    expected = hashlib.sha256(transition + raw[:4096] + hfs[16:20] + hfs[104:112]).hexdigest()
    if (native["planID"] != expected or observed["filesystemBytes"] != native["filesystemBytes"] or
            observed["dataPartitionBytes"] != native["providerBytes"] or native["providerBytes"] != SOURCE or
            native["targetBytes"] != TARGET or observed["providerEndAlternateChecked"] is not True):
        raise ValueError("The independent Mac plan and iPad measurements disagree.")
    return plan


def capture(session):
    native = native_json(session, ["plan", "--data-size", "40GiB"])
    raw = session.command(INSTALLED + " headers", capture_output=True).stdout
    CAPTURES.mkdir(mode=0o700, parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".incomplete-", dir=CAPTURES))
    try:
        plan = checked_capture(raw, work, native)
        (work / "host-plan.json").write_text(json.dumps(plan, indent=2) + "\n")
        (work / "native-plan.json").write_text(json.dumps(native, indent=2) + "\n")
        directory = work.with_name("headers-" + work.name.removeprefix(".incomplete-"))
        work.rename(directory)
        return native, directory, plan["observed"]
    except BaseException:
        shutil.rmtree(work)
        raise


def print_plan(session, show_command=True):
    native, directory, observed = capture(session)
    print(json.dumps({**native, "capture": str(directory),
                      "currentOrchardRunBytes": observed["orchard"]["largestInstallableRunBytes"]}, indent=2))
    if native["applyAvailable"] and show_command:
        print("To shrink this test iPad's Data filesystem to 40 GiB:")
        print(f"  python3 host/ipad.py apply {native['planID']}")
    return native


def find_intent(plan_id):
    """Find the newest host copy of the reviewed preimage for this device and transition."""
    if not CAPTURES.is_dir():
        return None
    candidates = sorted(CAPTURES.glob("headers-*/apply-intent.json"), key=lambda p: p.stat().st_mtime_ns,
                        reverse=True)
    for path in candidates:
        if json.loads(path.read_bytes()).get("planID") == plan_id:
            return path.parent
    return None


def verify(session, plan_id, before=None):
    result = native_json(session, ["verify", plan_id])
    plan, directory, observed = capture(session)
    if (plan["planID"] != plan_id or result["planID"] != plan_id or
            result["filesystemBytes"] != TARGET or observed["filesystemBytes"] != TARGET or
            observed["dataPartitionBytes"] != SOURCE):
        raise ValueError("The post-resize readback disagrees with the reviewed transition.")
    checked = {**result, "hostCheckedHeaders": True, "capture": str(directory),
               "bytesInsideDataBeyondFilesystem": observed["bytesInsideDataBeyondFilesystem"],
               "currentOrchardRunBytes": observed["orchard"]["largestInstallableRunBytes"]}
    before = before or find_intent(plan_id)
    if before is not None:
        for copy in ("primary", "backup"):
            name = f"lwvm-{copy}.bin"
            baseline = (before / name).read_bytes()
            if baseline != (directory / name).read_bytes():
                raise ValueError(f"The {copy} LwVM header differs from the reviewed preimage.")
            (directory / f"lwvm-before-{copy}.bin").write_bytes(baseline)
        pair = json.loads(run([HOST_CLI, "inspect", "--fixture", directory, "--json"],
                              stdout=subprocess.PIPE).stdout)
        if pair["newlyReleasedBytes"] != 0:
            raise ValueError("Partition ownership changed across the filesystem resize.")
        digest = installed_hash(session)
        if digest != json.loads((before / "apply-intent.json").read_bytes())["helperSHA256"]:
            raise ValueError("The installed CLI differs from the file measured before the resize.")
        checked.update(lwvmCopiesByteIdentical=True, newlyReleasedBytes=pair["newlyReleasedBytes"],
                       verifiedFileSHA256=digest)
        (before / "verified.json").write_text(json.dumps(checked, indent=2) + "\n")
    return checked


def apply_plan(session, plan_id):
    plan, directory, _ = capture(session)
    if plan["planID"] != plan_id:
        raise ValueError("The connected device or layout has changed since plan review.")
    if not plan["applyAvailable"]:
        print(json.dumps(native_json(session, ["status"]), indent=2))
        if plan["filesystemBytes"] == TARGET:
            print(json.dumps(verify(session, plan_id), indent=2))
            return
        raise ValueError(plan["reason"])
    expected = hashlib.sha256(data_binary().read_bytes()).hexdigest()
    if installed_hash(session) != expected:
        raise ValueError("The installed CLI differs from the current build. Run prepare and review its plan.")
    intent = {"planID": plan_id, "helperSHA256": expected, "targetBytes": TARGET,
              "requestedAt": datetime.now(timezone.utc).isoformat()}
    with (directory / "apply-intent.json").open("x") as f:
        json.dump(intent, f, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    # Flush the evidence and the intent directory entries before the device request.
    for path in [*directory.iterdir(), directory, directory.parent]:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    print(f"Saved the reviewed pre-resize headers and intent in {directory}", flush=True)
    try:
        result = native_json(session, ["apply", plan_id])
    except (subprocess.CalledProcessError, ValueError) as error:
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            sys.stderr.buffer.write(error.stderr)
        if isinstance(error, subprocess.CalledProcessError) and error.returncode == 255:
            print("USB SSH disconnected. Read status and verify using the same plan ID.", file=sys.stderr)
            raise
        print("The device command did not report success. Checking the journal and current geometry.",
              file=sys.stderr)
        print(json.dumps(native_json(session, ["status"]), indent=2), flush=True)
        print(json.dumps(verify(session, plan_id, directory), indent=2))
        raise
    print(json.dumps(result, indent=2), flush=True)
    print(json.dumps(verify(session, plan_id, directory), indent=2))


def test_resize(session):
    install(session, data_binary())
    plan = print_plan(session, show_command=False)
    if not plan["applyAvailable"]:
        if plan["filesystemBytes"] == TARGET:
            print(json.dumps(verify(session, plan["planID"]), indent=2))
            return
        raise ValueError(plan["reason"])
    print("This test changes Data from 60,701,716,480 to 42,949,672,960 bytes. "
          "Its partition keeps its current size. Use an unlocked test iPad with its passcode off.")
    try:
        answer = input("Type 40GiB to apply this plan, or press Return to finish after inspection: ")
    except EOFError:
        answer = ""
    if answer == "40GiB":
        apply_plan(session, plan["planID"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--udid", help="select among multiple USB devices")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("login", help="open a private, reusable USB SSH session from your terminal")
    sub.add_parser("install-ui", help="install the signed ARMv7 app and its local helper")
    sub.add_parser("receive-exports", help="receive recovery plans in this terminal using a USB login")
    interactive = sub.add_parser("session", help="read or control the same operation as the installed app")
    commands = interactive.add_subparsers(dest="command", required=True)
    for name in ("plan", "start", "status", "stop", "verify", "result", "done"):
        part = commands.add_parser(name)
        if name in ("plan", "start"):
            part.add_argument("size", type=int, metavar="BYTES")
        if name in ("start", "stop", "verify", "result", "done"):
            part.add_argument("plan_id", metavar="PLAN_ID")
    sub.add_parser("install-reader", help="install the archived device-tested inspection CLI")
    sub.add_parser("install", help="install the local build or archived hardware-tested resize CLI")
    sub.add_parser("prepare", help="install the resize CLI and save an independently checked Data plan")
    sub.add_parser("test-resize", help="install, review, apply on confirmation and verify in one USB session")
    sub.add_parser("inspect", help="read mounted System and Data geometry")
    sub.add_parser("plan", help="save and review the measured 40 GiB filesystem transition")
    sub.add_parser("status", help="read the persistent device operation journal")
    for action in ("apply", "verify"):
        sub.add_parser(action).add_argument("plan_id", metavar="PLAN_ID")
    args = parser.parse_args()
    if args.action == "login":
        login(args.udid)
        return
    if args.action == "receive-exports":
        from recovery_export import watch
        watch(args.udid)
        return
    if hasattr(args, "plan_id") and not re.fullmatch(r"[0-9a-f]{64}", args.plan_id):
        parser.error("PLAN_ID must be the 64-digit ID printed by plan.")
    if hasattr(args, "size") and not 0 < args.size <= 64_000_000_000:
        parser.error("BYTES must be a positive capacity within the P105 disk.")
    if args.action in ("prepare", "test-resize", "plan", "apply", "verify") and not HOST_CLI.is_file():
        parser.error("Build the host CLI with swift build --product resize-hfs first.")
    with connection(args.udid) as session:
        if args.action == "install-ui":
            install_ui(session)
        elif args.action == "session":
            argv = [UI_CLI, "session", args.command]
            if hasattr(args, "size"):
                argv.append(str(args.size))
            if hasattr(args, "plan_id"):
                argv.append(args.plan_id)
            session.command(shlex.join(argv))
        elif args.action == "install-reader":
            install(session, mounted_reader())
        elif args.action in ("install", "prepare"):
            install(session, data_binary())
            if args.action == "prepare":
                print_plan(session)
        elif args.action == "plan":
            print_plan(session)
        elif args.action == "test-resize":
            test_resize(session)
        elif args.action == "apply":
            apply_plan(session, args.plan_id)
        elif args.action == "verify":
            print(json.dumps(verify(session, args.plan_id), indent=2))
        else:
            session.command(INSTALLED + " " + args.action)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError, usbmux.UsbmuxError) as error:
        if isinstance(error, subprocess.CalledProcessError):
            if error.stderr:
                sys.stderr.buffer.write(error.stderr)
                if Path(error.cmd[0]).name == "ssh":
                    CAPTURES.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile(dir=CAPTURES, delete=False) as report:
                        report.write(error.stderr[-4096:])
                    os.replace(report.name, CAPTURES / "last-device-error.txt")
            sys.exit(f"resize-hfs: {Path(error.cmd[0]).name} exited with status {error.returncode}.")
        sys.exit(f"resize-hfs: {error}")
