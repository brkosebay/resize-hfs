#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Versioned machine protocol between Orchard and Resize HFS."""
from contextlib import contextmanager
from dataclasses import dataclass
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Optional
import uuid

import ipad
import recovery
import recovery_export
from capture_headers import Remote


PROTOCOL = 1
OPERATIONS = {"ios-prepare", "ios-plan", "ios-shrink", "ios-collect-ticket", "native-prove",
              "linux-preflight", "linux-apply", "ios-verify", "status"}
MUTATIONS = {"ios-shrink", "linux-apply"}
REFRESH_OPERATIONS = {"ios-collect-ticket", "status"}
QUALIFIED_TARGET = {"board": "p105", "product": "iPad2,5", "build": "13G36"}
QUALIFIED_DATA_BYTES = 40 << 30
QUALIFIED_CAPACITY_BYTES = 64_000_000_000
HEX64 = re.compile(r"[0-9a-f]{64}")
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SAFE_ALIAS = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@-]{0,127}")
FORBIDDEN_KEY = re.compile(r"password|passwd|passphrase|credential|private[_-]?key|secret|token", re.I)
COMMON_FIELDS = {"protocol", "operation", "run_id", "target", "records_directory"}
OPTIONAL_FIELDS = {"target_bytes", "plan_id", "ticket", "ssh", "environment",
                   "dispatch_intent_sha256", "ticket_policy"}
TERMINAL_STATUSES = {"ok", "needs-action", "blocked-inspection", "failed"}
DISPATCH_STATES = {"not-started", "possible", "reported", "replayed"}
STATE_ROOT = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/resize-hfs/driver-v1"
DARWIN_IDENTITY_COMMAND = "LC_ALL=C ioreg -p IODeviceTree -r -n chosen -k unique-chip-id -x"
LINUX_IDENTITY_SCRIPT = r'''import json
import os
import stat
path = "/run/orchard/identity.json"
flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
fd = os.open(path, flags)
with os.fdopen(fd, "rb") as stream:
    info = os.fstat(stream.fileno())
    raw = stream.read(4097)
result = {"uid": info.st_uid, "mode": stat.S_IMODE(info.st_mode),
          "regular": stat.S_ISREG(info.st_mode), "content_hex": raw.hex()}
print(json.dumps(result, sort_keys=True, separators=(",", ":")))'''
LINUX_IDENTITY_COMMAND = "python3 -c " + shlex.quote(LINUX_IDENTITY_SCRIPT)
UNSUPPORTED_SSH = {"include", "match"}
TICKET_POLICY = {"space": "linux", "replace_following": False}
POLICY_OPERATIONS = {"ios-plan", "ios-shrink", "ios-collect-ticket"}


class ProtocolError(ValueError):
    pass


class InspectionRequired(RuntimeError):
    pass


class IntentPersistenceError(RuntimeError):
    def __init__(self, message, *, possible=False):
        super().__init__(message)
        self.possible = possible


class ReplayAvailable(RuntimeError):
    def __init__(self, intent, terminal):
        super().__init__("A completed mutation is available for replay.")
        self.intent = intent
        self.terminal = terminal


@dataclass(frozen=True)
class Outcome:
    value: dict
    status: str = "ok"
    needs_action: Optional[str] = None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else canonical(value)).hexdigest()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("JSON contains a duplicate object key.")
        result[key] = value
    return result


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ProtocolError(f"The private directory {path} must belong to this user and have mode 0700.")
    return path


def fsync_directory(path):
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise ProtocolError(f"The durable state ancestor {path} is not a directory.")
        os.fsync(fd)
    finally:
        os.close(fd)


def durable_private_directory(path, anchor, private_from):
    path, anchor, private_from = Path(path), Path(anchor), Path(private_from)
    try:
        parts = path.relative_to(anchor).parts
    except ValueError as error:
        raise ProtocolError("The durable directory escaped its selected anchor.") from error
    if private_from != anchor:
        try:
            private_from.relative_to(anchor)
        except ValueError as error:
            raise ProtocolError("The private directory boundary escaped its selected anchor.") from error
    anchor_info = anchor.lstat()
    if not stat.S_ISDIR(anchor_info.st_mode):
        raise ProtocolError("The durable state anchor is not a directory.")
    if anchor == private_from and (anchor_info.st_uid != os.getuid() or
                                   stat.S_IMODE(anchor_info.st_mode) != 0o700):
        raise ProtocolError(
            f"The durable state directory {anchor} must belong to this user and have mode 0700.")
    chain = [anchor]
    current = anchor
    for part in parts:
        parent = current
        current = current / part
        created = False
        try:
            current.mkdir(mode=0o700)
            created = True
        except FileExistsError:
            pass
        info = current.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ProtocolError(f"The durable state directory {current} is unsafe.")
        private = current == private_from or private_from in current.parents
        if (created or private) and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
            raise ProtocolError(f"The durable state directory {current} must belong to this user and have mode 0700.")
        if created:
            fsync_directory(current)
            fsync_directory(parent)
        chain.append(current)
    for directory in reversed(chain):
        fsync_directory(directory)
    return path


def durable_ledger_directory(path):
    try:
        path.relative_to(STATE_ROOT)
    except ValueError as error:
        raise ProtocolError("The mutation ledger escaped its fixed state root.") from error
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    try:
        STATE_ROOT.relative_to(home)
        anchor = home
    except ValueError:
        # Tests replace STATE_ROOT with an isolated directory whose parent
        # already exists. Production state is anchored in the real home.
        anchor = STATE_ROOT.parent
    return durable_private_directory(path, anchor, STATE_ROOT)


def durable_records_directory(path):
    path = Path(path)
    anchor = path
    while not anchor.exists():
        if anchor == anchor.parent:
            raise ProtocolError("records_directory has no existing durable anchor.")
        anchor = anchor.parent
    return durable_private_directory(path, anchor, path)


@contextmanager
def exclusive_lock(path):
    flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    created = False
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
    except FileExistsError:
        fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ProtocolError(f"The transaction lock {path} is unsafe.")
        if created:
            os.fsync(fd)
            fsync_directory(path.parent)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def read_private_file(path, limit, label, *, safe_mode=False, required_mode=None):
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as error:
        raise ProtocolError(f"{label} must be an existing regular file.") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ProtocolError(f"{label} must be a current-user regular file.")
        if safe_mode and info.st_mode & 0o022:
            raise ProtocolError(f"{label} may not be group- or world-writable.")
        if required_mode is not None and stat.S_IMODE(info.st_mode) != required_mode:
            raise ProtocolError(f"{label} must have mode {required_mode:04o}.")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ProtocolError(f"{label} is too large.")
        return raw
    finally:
        os.close(fd)


def validate_ssh_config(raw):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ProtocolError("ssh.config must be UTF-8 text.") from error
    for line in text.splitlines():
        try:
            words = shlex.split(line, comments=True, posix=True)
        except ValueError as error:
            raise ProtocolError("ssh.config has invalid quoting.") from error
        directive = words[0].split("=", 1)[0].lower() if words else None
        if directive in UNSUPPORTED_SSH:
            raise ProtocolError(f"ssh.config may not use {directive}.")


def persist_bytes(path, raw, *, mode=0o600, replace=True):
    with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as file:
        os.fchmod(file.fileno(), mode)
        file.write(raw)
        file.flush()
        os.fsync(file.fileno())
    staged = Path(file.name)
    try:
        if replace:
            os.replace(staged, path)
        else:
            os.link(staged, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        staged.unlink(missing_ok=True)


def reject_secrets(value):
    if isinstance(value, dict):
        for key, nested in value.items():
            if FORBIDDEN_KEY.search(key):
                raise ProtocolError("The request may not contain credential fields.")
            reject_secrets(nested)
    elif isinstance(value, list):
        for nested in value:
            reject_secrets(nested)


def checked_target(value):
    if not isinstance(value, dict) or set(value) != {"ecid", "board", "product", "build", "capacity_bytes"}:
        raise ProtocolError("target must contain ecid, board, product, build and capacity_bytes.")
    if any(value.get(key) != expected for key, expected in QUALIFIED_TARGET.items()):
        raise ProtocolError("This release qualifies only the P105 iPad2,5 on iOS build 13G36.")
    ecid = value.get("ecid")
    if (not isinstance(ecid, str) or not re.fullmatch(r"0x[0-9a-f]{8,16}", ecid) or
            ecid != normalized_ecid(int(ecid, 16))):
        raise ProtocolError("target.ecid must be a normalized hexadecimal ECID.")
    capacity = value.get("capacity_bytes")
    if capacity != QUALIFIED_CAPACITY_BYTES:
        raise ProtocolError("target.capacity_bytes must identify the qualified 64,000,000,000-byte medium.")
    return value.copy()


def checked_ssh(value):
    if not isinstance(value, dict) or set(value) != {"alias", "config"}:
        raise ProtocolError("ssh must contain alias and config.")
    alias = value.get("alias")
    if not isinstance(alias, str) or not SAFE_ALIAS.fullmatch(alias):
        raise ProtocolError("ssh.alias is invalid.")
    config = value.get("config")
    if not isinstance(config, str) or not Path(config).is_absolute():
        raise ProtocolError("ssh.config must be an absolute path.")
    path = Path(config)
    raw = read_private_file(path, 1 << 20, "ssh.config", safe_mode=True)
    validate_ssh_config(raw)
    return {"alias": alias, "config": str(path)}, raw


def validate_request(raw, cli_protocol):
    if not isinstance(raw, dict):
        raise ProtocolError("Each request must be one JSON object.")
    reject_secrets(raw)
    unknown = set(raw) - COMMON_FIELDS - OPTIONAL_FIELDS
    if unknown:
        raise ProtocolError("The request contains unknown fields.")
    if raw.get("protocol") != cli_protocol or cli_protocol != PROTOCOL:
        raise ProtocolError("The request and command must select protocol 1.")
    operation = raw.get("operation")
    if operation not in OPERATIONS:
        raise ProtocolError("Unsupported driver operation.")
    run_id = raw.get("run_id")
    if not isinstance(run_id, str) or not SAFE_NAME.fullmatch(run_id):
        raise ProtocolError("run_id is invalid.")
    target = checked_target(raw.get("target"))
    records = raw.get("records_directory")
    if not isinstance(records, str) or not Path(records).is_absolute():
        raise ProtocolError("records_directory must be an absolute path.")
    records = durable_records_directory(Path(records))
    request = {**raw, "target": target, "records_directory": str(records)}
    target_bytes = raw.get("target_bytes")
    if operation in {"ios-plan", "ios-shrink", "ios-collect-ticket"}:
        if target_bytes != QUALIFIED_DATA_BYTES:
            raise ProtocolError("This P105 profile requires a 42,949,672,960-byte Data target.")
    elif target_bytes is not None and (type(target_bytes) is not int or target_bytes <= 0):
        raise ProtocolError("target_bytes must be a positive integer.")
    plan_id = raw.get("plan_id")
    if operation in {"ios-shrink", "ios-collect-ticket", "linux-apply", "status"} and (
            not isinstance(plan_id, str) or not HEX64.fullmatch(plan_id)):
        raise ProtocolError("This operation requires the reviewed 64-digit plan_id.")
    if plan_id is not None and (not isinstance(plan_id, str) or not HEX64.fullmatch(plan_id)):
        raise ProtocolError("plan_id must be a lowercase 64-digit SHA-256 value.")
    dispatch_intent_sha256 = raw.get("dispatch_intent_sha256")
    if operation == "status" or operation in MUTATIONS:
        if (not isinstance(dispatch_intent_sha256, str) or
                not HEX64.fullmatch(dispatch_intent_sha256)):
            raise ProtocolError(
                "Mutation and status requests require dispatch_intent_sha256 as lowercase SHA-256.")
    elif dispatch_intent_sha256 is not None:
        raise ProtocolError("dispatch_intent_sha256 is valid only for mutation and status requests.")
    ticket_policy = raw.get("ticket_policy")
    if operation in POLICY_OPERATIONS:
        if (not isinstance(ticket_policy, dict) or set(ticket_policy) != set(TICKET_POLICY) or
                ticket_policy != TICKET_POLICY):
            raise ProtocolError(
                "This P105 flow requires ticket_policy space linux and replace_following false.")
        request["ticket_policy"] = TICKET_POLICY.copy()
    elif ticket_policy is not None:
        raise ProtocolError("ticket_policy is valid only for the iOS plan, shrink and ticket operations.")
    ticket = raw.get("ticket")
    if operation in {"native-prove", "linux-preflight", "linux-apply", "ios-verify"}:
        if not isinstance(ticket, str):
            raise ProtocolError("This operation requires a recovery ticket path.")
    if ticket is not None:
        path = Path(ticket)
        if not path.is_absolute():
            raise ProtocolError("ticket must be an absolute path.")
        raw_ticket = read_private_file(path, 32768, "ticket")
        request["ticket"] = str(path)
        request["_ticket_bytes"] = raw_ticket
        request["_ticket_sha256"] = hashlib.sha256(raw_ticket).hexdigest()
    ssh = raw.get("ssh")
    if operation != "status" and ssh is None:
        raise ProtocolError("This operation requires an ephemeral SSH alias.")
    if ssh is not None:
        request["ssh"], raw_config = checked_ssh(ssh)
        request["_ssh_config_bytes"] = raw_config
        request["_ssh_config_sha256"] = hashlib.sha256(raw_config).hexdigest()
    environment = raw.get("environment", "local")
    if environment not in {"local", "ios", "native", "linux"}:
        raise ProtocolError("environment must be local, ios, native or linux.")
    request["environment"] = environment
    if operation in {"ios-prepare", "ios-collect-ticket"} and environment != "ios":
        raise ProtocolError(f"{operation} requires environment ios.")
    if operation == "ios-prepare":
        try:
            snapshot = ipad.ui_package_evidence()
        except (OSError, ValueError, tarfile.TarError) as error:
            raise ProtocolError(f"The bundled iOS package failed validation: {error}") from error
        request["_ios_package_snapshot"] = snapshot
        request["_ios_package_sha256"] = snapshot[1]["package_sha256"]
        request["_ios_worker_sha256"] = snapshot[1]["worker_sha256"]
    return request


def ticket_context(request):
    if request.get("_ticket_context") is not None:
        return request["_ticket_context"]
    plan, layout = recovery.ticket_bytes(request["_ticket_bytes"])
    plan_id = layout["planID"]
    supplied = request.get("plan_id")
    if supplied is not None and supplied != plan_id:
        raise ProtocolError("plan_id differs from the recovery ticket.")
    root = Path(request["records_directory"])
    directory = durable_private_directory(root / plan_id, root, root)
    context = (Path(request["ticket"]), plan, layout, directory)
    request["_ticket_context"] = context
    return context


def freeze_transport(request, directory):
    if request.get("ssh") is None:
        return
    raw = request["_ssh_config_bytes"]
    path = directory / ("ssh-config-" + request["_ssh_config_sha256"])
    try:
        persist_bytes(path, raw, mode=0o400, replace=False)
    except FileExistsError:
        frozen = read_private_file(path, 1 << 20, "frozen ssh.config", safe_mode=True)
        if frozen != raw:
            raise ProtocolError("The frozen SSH configuration differs from its digest.")
    request["_transport_config"] = str(path)
    verify_transport(request)


def verify_transport(request):
    path = Path(request["_transport_config"])
    raw = read_private_file(path, 1 << 20, "frozen ssh.config",
                            safe_mode=True, required_mode=0o400)
    if digest(raw) != request["_ssh_config_sha256"]:
        raise ProtocolError("The frozen SSH configuration changed after admission.")
    return path


def transport_config(request):
    if request.get("_transport_config") is not None:
        return str(verify_transport(request))
    return request["ssh"]["config"]


def remote_for(request):
    return Remote(request["ssh"]["alias"], config=transport_config(request))


@contextmanager
def ios_session(request):
    ssh = request["ssh"]
    options = ["-F", transport_config(request)]
    options += ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes"]
    with tempfile.TemporaryDirectory(prefix="resize-hfs-driver-") as directory:
        yield ipad.Session(options, ssh["alias"], Path(directory))


def json_command(session, command, limit=1 << 20, operation="iOS helper response"):
    raw = ipad.bounded_session_output(session, command, limit, operation)
    try:
        result = json.loads(raw, object_pairs_hook=unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProtocolError("The device returned invalid JSON.") from error
    if not isinstance(result, dict):
        raise ProtocolError("The device response must be a JSON object.")
    return result


def normalized_ecid(value):
    return "0x" + format(value, "x")


def checked_darwin_ecid(request, raw, environment):
    if len(raw) > 65536:
        raise ProtocolError(f"{environment} device-tree identity is too large.")
    if len(re.findall(rb'"unique-chip-id"', raw)) != 1:
        raise ProtocolError(f"{environment} did not expose one device-tree ECID property.")
    matches = re.findall(
        rb'(?m)^[ \t|]*"unique-chip-id"[ \t]*=[ \t]*<([0-9a-fA-F]{16})>[ \t]*$', raw)
    if len(matches) != 1:
        raise ProtocolError(f"{environment} did not expose one parseable device-tree ECID.")
    value = int.from_bytes(bytes.fromhex(matches[0].decode()), "little")
    identity = {"environment": environment, "source": "IODeviceTree:/chosen", "ecid": normalized_ecid(value)}
    request["_observed_identity"] = identity
    if not value or value != int(request["target"]["ecid"], 16):
        raise ProtocolError(f"{environment} ECID differs from the selected target.")
    return identity


def ios_identity(request, session):
    raw = ipad.bounded_session_output(
        session, DARWIN_IDENTITY_COMMAND, 65536, "iOS device-tree identity")
    return checked_darwin_ecid(request, raw, "ios")


def native_identity(request, remote):
    raw = remote.command(DARWIN_IDENTITY_COMMAND, 65536, "Native device-tree identity")
    return checked_darwin_ecid(request, raw, "native")


def linux_identity(request, remote):
    raw = remote.command(LINUX_IDENTITY_COMMAND, 16384, "Linux recovery identity")
    try:
        envelope = json.loads(raw, object_pairs_hook=unique_object)
        if (not isinstance(envelope, dict) or
                set(envelope) != {"uid", "mode", "regular", "content_hex"} or
                type(envelope["uid"]) is not int or envelope["uid"] != 0 or
                type(envelope["mode"]) is not int or envelope["mode"] != 0o600 or
                envelope["regular"] is not True or
                not isinstance(envelope["content_hex"], str) or
                len(envelope["content_hex"]) > 8194 or
                not re.fullmatch(r"(?:[0-9a-f]{2})+", envelope["content_hex"])):
            raise ValueError("identity envelope")
        content = bytes.fromhex(envelope["content_hex"])
        if not 0 < len(content) <= 4096:
            raise ValueError("identity length")
        record = json.loads(content, object_pairs_hook=unique_object)
        if not isinstance(record, dict) or set(record) != {"profile", "ecid", "boot_id"}:
            raise ValueError("identity shape")
        boot_id = str(uuid.UUID(record["boot_id"]))
    except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProtocolError("Linux recovery identity is invalid.") from error
    if (record["profile"] != "p105ap" or type(record["ecid"]) is not int or
            not 0 < record["ecid"] < 2**64 or record["boot_id"] != boot_id):
        raise ProtocolError("Linux recovery identity is invalid.")
    identity = {"environment": "linux", "source": "/run/orchard/identity.json",
                "profile": record["profile"], "ecid": normalized_ecid(record["ecid"]),
                "boot_id": boot_id}
    request["_observed_identity"] = identity
    if record["ecid"] != int(request["target"]["ecid"], 16):
        raise ProtocolError("Linux recovery ECID differs from the selected target.")
    return identity


def checked_ios_identity(request, session, inspection):
    ios_identity(request, session)
    if (inspection.get("productType"), inspection.get("buildVersion")) != (
            request["target"]["product"], request["target"]["build"]):
        raise ProtocolError("The mounted iOS identity differs from the selected target.")
    return inspection


def bind_admission(request, **evidence):
    request["_admission"] = {
        "identity": request.get("_observed_identity"),
        "ssh_config_sha256": request.get("_ssh_config_sha256"),
        "ticket_sha256": request.get("_ticket_sha256"),
        **evidence,
    }


def identity_matches_target(identity, target, environment):
    if not isinstance(identity, dict) or identity.get("environment") != environment:
        return False
    if identity.get("ecid") != target["ecid"]:
        return False
    if environment in {"ios", "native"}:
        return (set(identity) == {"environment", "source", "ecid"} and
                identity["source"] == "IODeviceTree:/chosen")
    if environment == "linux":
        try:
            boot_id = str(uuid.UUID(identity["boot_id"]))
        except (KeyError, TypeError, ValueError, AttributeError):
            return False
        return (set(identity) == {"environment", "source", "profile", "ecid", "boot_id"} and
                identity["source"] == "/run/orchard/identity.json" and
                identity["profile"] == "p105ap" and identity["boot_id"] == boot_id)
    return False


def checked_ios_platform(request, session):
    raw = ipad.bounded_session_output(
        session, "/usr/sbin/sysctl -n hw.machine kern.osversion", 256,
        "iOS product and build identity")
    expected = (request["target"]["product"] + "\n" + request["target"]["build"] + "\n").encode()
    if raw != expected:
        raise ProtocolError("The live iOS product or build differs from the selected target.")


def ios_prepare(request):
    with ios_session(request) as session:
        ios_identity(request, session)
        checked_ios_platform(request, session)
        result = ipad.prepare_ui_package(
            session, request["target"]["ecid"], snapshot=request["_ios_package_snapshot"])
        bound = json_command(
            session,
            f"{ipad.UI_CLI} identity-bound {request['target']['ecid'].removeprefix('0x')}",
            4096, "Installed Resize HFS identity")
        if (set(bound) != {"schemaVersion", "scope", "productType", "buildVersion", "ecid"} or
                bound.get("schemaVersion") != 1 or bound.get("scope") != "device_identity" or
                bound.get("productType") != request["target"]["product"] or
                bound.get("buildVersion") != request["target"]["build"] or
                bound.get("ecid") != request["target"]["ecid"]):
            raise ProtocolError("The installed Resize HFS identity differs from the selected target.")
        inspection = json_command(
            session, ipad.UI_CLI + " inspect", operation="Installed Resize HFS inspection")
        if (inspection.get("schemaVersion") != 1 or inspection.get("scope") != "mounted_geometry" or
                inspection.get("productType") != request["target"]["product"] or
                inspection.get("buildVersion") != request["target"]["build"]):
            raise ProtocolError("The installed Resize HFS helper failed its mounted inspection.")
    result.update(identity=bound, inspectionSHA256=digest(inspection))
    return Outcome(result)


def ios_plan(request):
    with ios_session(request) as session:
        inspection = checked_ios_identity(
            request, session, json_command(session, ipad.UI_CLI + " inspect"))
        plan = json_command(session, f"{ipad.UI_CLI} session plan {request['target_bytes']}")
    plan_id = plan.get("planID")
    if (not isinstance(plan_id, str) or not HEX64.fullmatch(plan_id) or
            plan.get("targetBytes") != request["target_bytes"]):
        raise ProtocolError("The iOS worker returned a plan for another target.")
    return Outcome({"inspection": inspection, "plan": plan, "planID": plan_id,
                    "ticketPolicy": request["ticket_policy"]})


def ios_collect_ticket(request):
    with ios_session(request) as session:
        ios_identity(request, session)
        checked_ios_platform(request, session)
        (raw, ticket, layout, bound_identity, operation,
         material) = recovery_export.receive_policy_ticket(
            session, request["target"], request["plan_id"], request["target_bytes"],
            request["ticket_policy"])
        saved = recovery_export.save_policy_ticket(
            raw, ticket, layout, Path(request["records_directory"]))
        acknowledged = recovery_export.acknowledge_policy_ticket(
            session, request["target"], request["plan_id"], request["target_bytes"])
    ticket = saved["ticket"]
    result = {"kind": "resize-hfs.ios-collect-ticket.v1", "schema": 1,
              "path": str(saved["path"]), "ticketSHA256": saved["ticket_sha256"],
              "recoveryPlanID": saved["layout"]["planID"], "ticketKind": ticket["kind"],
              "product": ticket["product"], "build": ticket["build"],
              "resizePlanID": request["plan_id"], "identity": bound_identity,
              "operation": operation, "acknowledgement": acknowledged,
              "ticketPolicy": request["ticket_policy"],
              "materialSHA256": digest(material), "source": "recovery-ticket-bound"}
    return Outcome(result)


def ios_shrink(request, gate):
    if request.get("ticket"):
        ticket_context(request)
    ecid = request["target"]["ecid"].removeprefix("0x")
    command = f"{ipad.UI_CLI} session start-bound {request['target_bytes']} {request['plan_id']} {ecid}"
    with ios_session(request) as session:
        inspection = checked_ios_identity(
            request, session, json_command(session, ipad.UI_CLI + " inspect"))
        plan = json_command(session, f"{ipad.UI_CLI} session plan {request['target_bytes']}")
        if (plan.get("planID") != request["plan_id"] or
                plan.get("targetBytes") != request["target_bytes"]):
            raise ProtocolError("The live iOS plan differs from the reviewed mutation.")
        bind_admission(
            request, inspection_sha256=digest(inspection), plan_sha256=digest(plan),
            ticket_policy=request["ticket_policy"],
            dispatch_identity={"mechanism": "resize-hfs-cli:session-start-bound",
                               "expected_ecid": request["target"]["ecid"]})
        gate()
        try:
            result = json_command(session, command)
        except (OSError, subprocess.SubprocessError) as error:
            raise InspectionRequired("The iOS resize reply is uncertain; inspect its durable journal.") from error
    if (result.get("schemaVersion") != 1 or result.get("state") != "submitted" or
            result.get("planID") != request["plan_id"]):
        raise InspectionRequired("The iOS resize result differs from the submitted plan.")
    result = {**result, "ticketPolicy": request["ticket_policy"]}
    if request.get("ticket") is None:
        return Outcome(result, "needs-action", "collect-ticket")
    return Outcome(result)


def native_prove(request):
    _, plan, layout, directory = ticket_context(request)
    remote = remote_for(request)
    native_identity(request, remote)
    if (directory / "write-intent.json").exists():
        raise InspectionRequired("A write was already submitted; inspect both headers.")
    result = recovery.prove(remote, plan, layout)
    recovery.persist(directory / "offline-proof.json", result, replace=True)
    return Outcome(result)


def linux_preflight(request):
    _, plan, layout, directory = ticket_context(request)
    recovery.checked_linux_transition(plan, layout)
    remote = remote_for(request)
    identity = linux_identity(request, remote)
    expected_identity = {"profile": identity["profile"], "ecid": int(identity["ecid"], 16),
                         "boot_id": identity["boot_id"]}
    return Outcome(recovery.preflight(
        remote, plan, layout, directory, expected_identity=expected_identity))


def linux_apply(request, gate):
    _, plan, layout, directory = ticket_context(request)
    recovery.checked_linux_transition(plan, layout)
    remote = remote_for(request)
    try:
        identity = linux_identity(request, remote)
        expected_identity = {"profile": identity["profile"],
                             "ecid": int(identity["ecid"], 16),
                             "boot_id": identity["boot_id"]}
        proof, preflight, worker = recovery.admit_apply(
            plan, layout, directory, request["plan_id"])
        fresh = recovery.revalidate_apply(
            remote, plan, layout, proof, preflight, worker, expected_identity)
    except FileExistsError as error:
        raise InspectionRequired(str(error)) from error
    bind_admission(request, proof_sha256=recovery.document_sha(proof),
                   preflight_sha256=recovery.document_sha(preflight), plan_id=layout["planID"],
                   orchard_recovery_revision=recovery.ORCHARD_RECOVERY_REVISION,
                   storage_fence_sha256=recovery.STORAGE_FENCE_SHA256,
                   update_request_sha256=fresh["updateRequestSHA256"],
                   update_capabilities_sha256=fresh["updateCapabilitiesSHA256"],
                   update_provider=fresh["provider"],
                   live_preflight_sha256=recovery.document_sha(fresh),
                   dispatch_identity={"mechanism": "linux-worker-identity-guard",
                                      "profile": identity["profile"], "ecid": identity["ecid"],
                                      "boot_id": identity["boot_id"]})
    gate()
    try:
        result = recovery.dispatch_apply(
            remote, plan, layout, directory, request["plan_id"], proof, preflight, worker,
            expected_identity, fresh)
    except recovery.UpdateInspectionRequired as error:
        return Outcome(error.result, "blocked-inspection", "inspect-media")
    except (OSError, subprocess.SubprocessError, FileExistsError) as error:
        raise InspectionRequired("The Linux write reply is uncertain; inspect both headers.") from error
    return Outcome(result)


def ios_verify(request):
    _, plan, layout, directory = ticket_context(request)
    with ios_session(request) as session:
        checked_ios_identity(request, session, json_command(session, ipad.UI_CLI + " inspect"))
        return Outcome(recovery.verify_mounted(session, plan, layout, directory))


def local_record_evidence(directory):
    names = ("offline-proof.json", "linux-preflight.json", "write-intent.json",
             "recovery-readback.json", "recovery-failure-readback.json",
             "mounted-readback.json")
    result, parsed, issues = {}, {}, []
    for name in names:
        path = directory / name
        if path.exists() or path.is_symlink():
            raw = None
            try:
                raw = read_private_file(path, 1 << 20, name, safe_mode=True)
                record = json.loads(raw, object_pairs_hook=unique_object)
                if not isinstance(record, dict):
                    raise ProtocolError(f"{name} is not a JSON object.")
            except (ProtocolError, UnicodeDecodeError, json.JSONDecodeError):
                result[name] = {"sha256": hashlib.sha256(raw).hexdigest() if raw is not None else None,
                                "kind": None, "valid": False}
                issues.append("invalid-local-" + name.removesuffix(".json"))
                continue
            result[name] = {"sha256": hashlib.sha256(raw).hexdigest(),
                            "kind": record.get("kind"), "valid": True}
            parsed[name] = record
    return result, parsed, issues


def local_records(directory):
    return local_record_evidence(directory)[0]


def stable_mutation_evidence(request, operation, plan_id):
    evidence = {"intent_sha256": None, "terminal_sha256": None,
                "intent_receipt_sha256": None, "terminal_receipt_sha256": None,
                "ledger_key": None, "intent_present": False, "terminal_present": False,
                "issues": []}
    if operation not in MUTATIONS or not isinstance(plan_id, str) or not HEX64.fullmatch(plan_id):
        return evidence
    synthetic = dict(request)
    synthetic["operation"] = operation
    synthetic["plan_id"] = plan_id
    synthetic["target_bytes"] = QUALIFIED_DATA_BYTES if operation == "ios-shrink" else None
    key = mutation_key(synthetic)
    evidence["ledger_key"] = key
    directory = (STATE_ROOT / request["target"]["ecid"].removeprefix("0x") /
                 operation / plan_id)
    if not directory.exists() and not directory.is_symlink():
        return evidence
    try:
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or
                stat.S_IMODE(info.st_mode) != 0o700):
            raise ProtocolError("The mutation ledger directory is unsafe.")
    except (OSError, ProtocolError):
        evidence["issues"].append("invalid-stable-ledger-directory")
        return evidence
    intent_path, terminal_path = directory / "intent.json", directory / "terminal.json"
    intent = None
    if intent_path.exists() or intent_path.is_symlink():
        evidence["intent_present"] = True
        try:
            raw = read_private_file(
                intent_path, 1 << 20, "stable mutation intent", required_mode=0o600)
            evidence["intent_sha256"] = hashlib.sha256(raw).hexdigest()
            candidate = json.loads(raw, object_pairs_hook=unique_object)
            bound_request = dict(synthetic)
            bound_request["dispatch_intent_sha256"] = candidate.get(
                "dispatch_intent_sha256")
            intent = validate_intent(candidate, bound_request, key)
            if intent["dispatch_intent_sha256"] != request["dispatch_intent_sha256"]:
                evidence["issues"].append("dispatch-intent-conflict")
                intent = None
            else:
                evidence["intent_receipt_sha256"] = intent["receipt_sha256"]
        except (ProtocolError, UnicodeDecodeError, json.JSONDecodeError, OSError):
            evidence["issues"].append("invalid-stable-intent")
    if terminal_path.exists() or terminal_path.is_symlink():
        evidence["terminal_present"] = True
        try:
            raw = read_private_file(
                terminal_path, 1 << 20, "stable mutation terminal", required_mode=0o600)
            evidence["terminal_sha256"] = hashlib.sha256(raw).hexdigest()
            if intent is None:
                raise ProtocolError("A stable terminal has no valid intent.")
            terminal = validate_ledger_terminal(
                json.loads(raw, object_pairs_hook=unique_object), synthetic, key, intent)
            evidence["terminal_receipt_sha256"] = terminal["receipt_sha256"]
        except (ProtocolError, UnicodeDecodeError, json.JSONDecodeError, OSError):
            evidence["issues"].append("invalid-stable-terminal")
    return evidence


def ios_mutation_observation(operation, expected_plan_id):
    issues = []
    if not isinstance(operation, dict) or type(operation.get("schemaVersion")) is not int or \
            operation.get("schemaVersion") != 1:
        return "inspection-required", expected_plan_id, ["invalid-ios-journal"]
    state, plan_id = operation.get("state"), operation.get("planID")
    if state == "no_request" and plan_id == "":
        return "not-started", expected_plan_id, issues
    if not isinstance(plan_id, str) or not HEX64.fullmatch(plan_id):
        return "inspection-required", expected_plan_id, ["invalid-ios-plan-id"]
    if expected_plan_id is not None and plan_id != expected_plan_id:
        issues.append("ios-plan-id-conflict")
    if state == "mounted_resize_verified":
        if not recovery_export.completed_resize_status(
                operation, plan_id, QUALIFIED_DATA_BYTES):
            issues.append("invalid-ios-completion")
        return ("completed" if not issues else "inspection-required"), plan_id, issues
    if state not in {"running", "kernel_returned", "stopped", "outcome_unknown",
                     "kernel_error_outcome_unknown", "submitted"}:
        issues.append("unknown-ios-journal-state")
    return "inspection-required", plan_id, issues


def linux_mutation_observation(plan, layout, media):
    try:
        recovery.checked_linux_transition(plan, layout)
        before = recovery.sha(recovery.decoded(plan["before"], recovery.BLOCK))
        after = recovery.sha(recovery.decoded(plan["after"], recovery.BLOCK))
    except (KeyError, TypeError, ValueError):
        return "inspection-required", ["invalid-status-ticket"]
    hashes = media.get("headerSHA256") if isinstance(media, dict) else None
    if (not isinstance(media, dict) or
            media.get("orchardRecoveryRevision") != recovery.ORCHARD_RECOVERY_REVISION or
            media.get("storageFenceSHA256") != recovery.STORAGE_FENCE_SHA256):
        return "inspection-required", ["unqualified-linux-recovery"]
    pair = media.get("pair")
    try:
        recovery.checked_update_evidence(
            plan, media, state="inspect", identical=pair != "mixed",
            updated=True if pair == "proposed" else False if pair == "original" else None)
    except ValueError:
        return "inspection-required", ["unqualified-linux-updater"]
    flags = media["updateCapabilities"]["flags"]
    available = bool(flags & recovery.APPLE_SFTL_LWVM_CAP_UPDATE_AVAILABLE)
    consumed = bool(flags & recovery.APPLE_SFTL_LWVM_CAP_UPDATE_CONSUMED)
    if pair == "original" and hashes == [before, before] and available and not consumed:
        return "not-started", []
    if pair == "proposed" and hashes == [after, after]:
        return "completed", []
    return "inspection-required", ["linux-media-needs-inspection"]


def mutation_status_receipt(request, operation, plan_id, media_state, observation,
                            stable, local_intent_sha256, issues, live_mutation):
    if operation not in MUTATIONS:
        raise ProtocolError("A mutation status receipt requires a named mutation.")
    issues = sorted(set(issues + stable["issues"]))
    started = stable["intent_present"] or local_intent_sha256 is not None
    durable_complete = (stable["intent_receipt_sha256"] is not None and
                        stable["terminal_receipt_sha256"] is not None)
    if media_state == "completed" and durable_complete and not issues:
        state = "completed"
    elif media_state == "not-started" and not started and not stable["terminal_present"] and not issues:
        state = "not-started"
    else:
        state = "inspection-required"
    mutation_count = int(state == "completed" or started or stable["terminal_present"] or
                         live_mutation)
    record = {"kind": "resize-hfs.driver.mutation-status.v1", "schema": 1,
              "operation": operation, "plan_id": plan_id, "state": state,
              "dispatch_intent_sha256": request["dispatch_intent_sha256"],
              "mutation_count": mutation_count,
              "observation_sha256": digest(observation),
              "intent_receipt_sha256": stable["intent_receipt_sha256"],
              "terminal_receipt_sha256": stable["terminal_receipt_sha256"],
              "local_intent_sha256": local_intent_sha256,
              "ledger_key": stable["ledger_key"], "issues": issues}
    if operation == "linux-apply":
        record.update(orchard_recovery_revision=recovery.ORCHARD_RECOVERY_REVISION,
                      storage_fence_sha256=recovery.STORAGE_FENCE_SHA256,
                      update_request_sha256=observation.get("update_request_sha256"),
                      update_capabilities_sha256=observation.get(
                          "update_capabilities_sha256"),
                      update_provider=observation.get("update_provider"))
    record["receipt_sha256"] = digest(record)
    return record


def status(request):
    result = {"records": {},
              "dispatchIntentSHA256": request["dispatch_intent_sha256"]}
    plan = layout = directory = None
    parsed_records, issues = {}, []
    if request.get("ticket"):
        _, plan, layout, directory = ticket_context(request)
        records, parsed_records, local_issues = local_record_evidence(directory)
        issues.extend(local_issues)
        result.update(planID=layout["planID"], records=records)
    environment = request["environment"]
    media_state, operation_name, media_error_sha256 = "unobserved", None, None
    plan_id = layout["planID"] if layout is not None else request.get("plan_id")
    if environment == "linux":
        if plan is None or request.get("ssh") is None:
            raise ProtocolError("Linux status requires ticket and SSH fields.")
        operation_name = "linux-apply"
        try:
            remote = remote_for(request)
            identity = linux_identity(request, remote)
            expected_identity = {"profile": identity["profile"],
                                 "ecid": int(identity["ecid"], 16),
                                 "boot_id": identity["boot_id"]}
            result["media"] = recovery.run_linux(
                remote, plan, None, "inspect", expected_identity=expected_identity)
            media_state, media_issues = linux_mutation_observation(plan, layout, result["media"])
            issues.extend(media_issues)
        except (OSError, ValueError, KeyError, ProtocolError,
                subprocess.SubprocessError) as error:
            result["mediaError"] = str(error)
            media_error_sha256 = digest(str(error).encode())
            media_state = "inspection-required"
            issues.append("linux-media-unavailable")
    elif environment == "ios":
        if request.get("ssh") is None:
            raise ProtocolError("iOS status requires SSH fields.")
        operation_name = "ios-shrink"
        try:
            with ios_session(request) as session:
                result["inspection"] = checked_ios_identity(
                    request, session, json_command(session, ipad.UI_CLI + " inspect"))
                result["operation"] = json_command(session, ipad.UI_CLI + " session status")
            media_state, _observed_plan_id, ios_issues = ios_mutation_observation(
                result["operation"], plan_id)
            issues.extend(ios_issues)
        except (OSError, ValueError, KeyError, ProtocolError,
                subprocess.SubprocessError) as error:
            result["mediaError"] = str(error)
            media_error_sha256 = digest(str(error).encode())
            media_state = "inspection-required"
            issues.append("ios-media-unavailable")
    elif plan is not None:
        operation_name = "linux-apply"
    if operation_name is None:
        return Outcome(result)
    stable = stable_mutation_evidence(request, operation_name, plan_id)
    if plan_id is not None:
        result["planID"] = plan_id
    local_intent_sha256 = result["records"].get("write-intent.json", {}).get("sha256")
    write_intent = parsed_records.get("write-intent.json")
    if write_intent is not None and (
            write_intent.get("planID") != plan_id or
            (plan is not None and write_intent.get("plan") != plan)):
        issues.append("local-intent-plan-conflict")
    observation = {"environment": environment,
                   "media_sha256": digest(result["media"]) if "media" in result else None,
                   "media_error_sha256": media_error_sha256,
                   "update_request_sha256": (result.get("media") or {}).get(
                       "updateRequestSHA256"),
                   "update_capabilities_sha256": (result.get("media") or {}).get(
                       "updateCapabilitiesSHA256"),
                   "update_provider": (result.get("media") or {}).get("provider"),
                   "device_operation_sha256": digest(result["operation"]) if "operation" in result else None,
                   "records": result["records"],
                   "stable_intent_sha256": stable["intent_sha256"],
                   "stable_terminal_sha256": stable["terminal_sha256"]}
    if environment == "ios":
        live_mutation = bool(result.get("operation", {}).get("planID"))
    elif environment == "linux":
        flags = result.get("media", {}).get("updateCapabilities", {}).get("flags", 0)
        live_mutation = (result.get("media", {}).get("pair") in {"mixed", "proposed"} or
                         bool(flags & recovery.APPLE_SFTL_LWVM_CAP_UPDATE_CONSUMED))
    else:
        live_mutation = False
    normalized = mutation_status_receipt(
        request, operation_name, plan_id, media_state, observation, stable,
        local_intent_sha256, issues, live_mutation)
    result["mutationStatus"] = normalized
    if normalized["state"] == "inspection-required":
        return Outcome(result, "blocked-inspection", "inspect-media")
    return Outcome(result)


HANDLERS = {"ios-prepare": ios_prepare, "ios-plan": ios_plan,
            "ios-collect-ticket": ios_collect_ticket, "ios-shrink": ios_shrink,
            "native-prove": native_prove,
            "linux-preflight": linux_preflight, "linux-apply": linux_apply,
            "ios-verify": ios_verify, "status": status}


def request_digest(request):
    binding = {key: value for key, value in request.items()
               if key != "records_directory" and not key.startswith("_")}
    if request.get("_ticket_sha256"):
        binding["ticket_sha256"] = request["_ticket_sha256"]
    if request.get("_ssh_config_sha256"):
        binding["ssh_config_sha256"] = request["_ssh_config_sha256"]
    if request.get("_ios_package_sha256"):
        binding["ios_package_sha256"] = request["_ios_package_sha256"]
        binding["ios_worker_sha256"] = request["_ios_worker_sha256"]
    return digest(binding)


def mutation_key(request):
    target_bytes = QUALIFIED_DATA_BYTES if request["operation"] == "ios-shrink" else None
    return digest({"protocol": PROTOCOL, "target": request["target"],
                   "operation": request["operation"], "plan_id": request["plan_id"],
                   "target_bytes": target_bytes})


def terminal_event(request, request_sha, outcome=None, *, status_value=None, message=None,
                   mutation_count=0, dispatch_state="not-started", ledger_key=None,
                   automatic_retry=False):
    result = outcome.value if outcome else None
    status_name = status_value or outcome.status
    plan_id = request.get("plan_id")
    if plan_id is None and isinstance(result, dict):
        plan_id = result.get("planID")
    ticket_sha = request.get("_ticket_sha256")
    event = {"kind": "resize-hfs.driver.terminal.v1", "protocol": PROTOCOL,
             "run_id": request["run_id"], "operation": request["operation"],
             "phase": request["operation"], "status": status_name, "target": request["target"],
             "request_sha256": request_sha, "plan_id": plan_id, "ticket_sha256": ticket_sha,
             "ssh_config_sha256": request.get("_ssh_config_sha256"),
             "observed_identity": request.get("_observed_identity"),
             "intent_receipt_sha256": request.get("_intent_receipt_sha256"),
             "dispatch_intent_sha256": request.get("dispatch_intent_sha256"),
             "ledger_key": ledger_key, "mutation_count": mutation_count,
             "dispatch_state": dispatch_state, "completed_at_ns": time.time_ns(),
             "needs_action": outcome.needs_action if outcome else "inspect-media" if status_name == "blocked-inspection" else None,
             "automatic_retry": automatic_retry, "result": result, "message": message}
    event["receipt_sha256"] = digest(event)
    return event


def validate_terminal(event, request, request_sha):
    if not isinstance(event, dict):
        raise ProtocolError("The saved terminal receipt is not a JSON object.")
    receipt = event.get("receipt_sha256")
    body = {key: value for key, value in event.items() if key != "receipt_sha256"}
    expected = {
        "kind": "resize-hfs.driver.terminal.v1",
        "protocol": PROTOCOL,
        "run_id": request["run_id"],
        "operation": request["operation"],
        "phase": request["operation"],
        "target": request["target"],
        "request_sha256": request_sha,
        "ticket_sha256": request.get("_ticket_sha256"),
        "ssh_config_sha256": request.get("_ssh_config_sha256"),
        "intent_receipt_sha256": request.get("_intent_receipt_sha256"),
        "dispatch_intent_sha256": request.get("dispatch_intent_sha256"),
        "ledger_key": mutation_key(request) if request["operation"] in MUTATIONS else None,
        "automatic_retry": False,
    }
    dispatch_state = event.get("dispatch_state")
    mutation = request["operation"] in MUTATIONS
    valid_count = (event.get("mutation_count") == 0 and dispatch_state == "not-started" or
                   mutation and event.get("mutation_count") == 1 and
                   dispatch_state in {"possible", "reported", "replayed"})
    if (any(event.get(key) != value for key, value in expected.items()) or
            (request.get("plan_id") is not None and event.get("plan_id") != request["plan_id"]) or
            event.get("status") not in TERMINAL_STATUSES or
            dispatch_state not in DISPATCH_STATES or not valid_count or
            type(event.get("completed_at_ns")) is not int or event["completed_at_ns"] <= 0 or
            not isinstance(receipt, str) or not HEX64.fullmatch(receipt) or
            digest(body) != receipt):
        raise ProtocolError("The saved terminal receipt failed validation.")
    return event


def rejected_event(number, raw_line, message):
    event = {"kind": "resize-hfs.driver.terminal.v1", "protocol": PROTOCOL,
             "run_id": None, "operation": None, "phase": "request", "status": "failed",
             "target": None, "request_sha256": hashlib.sha256(raw_line.encode()).hexdigest(),
             "plan_id": None, "ticket_sha256": None, "ssh_config_sha256": None,
             "observed_identity": None, "intent_receipt_sha256": None, "ledger_key": None,
             "dispatch_intent_sha256": None,
             "mutation_count": 0, "dispatch_state": "not-started",
             "completed_at_ns": time.time_ns(), "needs_action": None,
             "automatic_retry": False, "result": None,
             "message": message, "request_number": number}
    event["receipt_sha256"] = digest(event)
    return event


def emit(stream, event):
    stream.write(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n")
    stream.flush()


def operation_directory(request):
    ecid = request["target"]["ecid"].removeprefix("0x")
    records = Path(request["records_directory"])
    return durable_private_directory(
        records / "driver" / ecid / request["run_id"], records, records)


def ledger_directory(request):
    path = (STATE_ROOT / request["target"]["ecid"].removeprefix("0x") /
            request["operation"] / request["plan_id"])
    return durable_ledger_directory(path)


def receipt_valid(record):
    if not isinstance(record, dict):
        return False
    receipt = record.get("receipt_sha256")
    body = {key: value for key, value in record.items() if key != "receipt_sha256"}
    return isinstance(receipt, str) and bool(HEX64.fullmatch(receipt)) and digest(body) == receipt


def intent_record(request, key):
    admission = request.get("_admission")
    if not isinstance(admission, dict):
        raise ProtocolError("Mutation admission did not produce durable evidence.")
    record = {"kind": "resize-hfs.driver.intent.v1", "protocol": PROTOCOL,
              "target": request["target"], "operation": request["operation"],
              "plan_id": request["plan_id"], "ledger_key": key,
              "dispatch_intent_sha256": request["dispatch_intent_sha256"],
              "admission": admission, "admission_sha256": digest(admission),
              "created_at_ns": time.time_ns()}
    record["receipt_sha256"] = digest(record)
    return record


def validate_intent(record, request, key):
    expected = {"kind": "resize-hfs.driver.intent.v1", "protocol": PROTOCOL,
                "target": request["target"], "operation": request["operation"],
                "plan_id": request["plan_id"], "ledger_key": key,
                "dispatch_intent_sha256": request["dispatch_intent_sha256"]}
    admission = record.get("admission")
    ticket = request.get("_ticket_context")
    expected_update_request = (recovery.update_request_sha256(ticket[1])
                               if request["operation"] == "linux-apply" and ticket else None)
    environment = "ios" if request["operation"] == "ios-shrink" else "linux"
    if (not receipt_valid(record) or any(record.get(name) != value for name, value in expected.items()) or
            not isinstance(admission, dict) or record.get("admission_sha256") != digest(admission) or
            not identity_matches_target(admission.get("identity"), request["target"], environment) or
            not dispatch_identity_matches(admission, request["operation"], request["target"]) or
            not isinstance(admission.get("ssh_config_sha256"), str) or
            not HEX64.fullmatch(admission["ssh_config_sha256"]) or
            (request["operation"] == "ios-shrink" and
             admission.get("ticket_policy") != TICKET_POLICY) or
            (request["operation"] == "linux-apply" and
             (not isinstance(admission.get("ticket_sha256"), str) or
              not HEX64.fullmatch(admission["ticket_sha256"]) or
              admission.get("orchard_recovery_revision") != recovery.ORCHARD_RECOVERY_REVISION or
              admission.get("storage_fence_sha256") != recovery.STORAGE_FENCE_SHA256 or
              not isinstance(admission.get("update_request_sha256"), str) or
              not HEX64.fullmatch(admission["update_request_sha256"]) or
              admission["update_request_sha256"] != expected_update_request or
              not isinstance(admission.get("update_capabilities_sha256"), str) or
              not HEX64.fullmatch(admission["update_capabilities_sha256"]) or
              not isinstance(admission.get("live_preflight_sha256"), str) or
              not HEX64.fullmatch(admission["live_preflight_sha256"]) or
              not isinstance(admission.get("update_provider"), dict) or
              set(admission["update_provider"]) != {"name", "dev"} or
              admission["update_provider"].get("name") != "applesftl0" or
              not isinstance(admission["update_provider"].get("dev"), str) or
              not re.fullmatch(r"[0-9]+:[0-9]+", admission["update_provider"]["dev"])))):
        raise ProtocolError("The stable mutation intent failed validation.")
    return record


def restore_intent_evidence(request, intent):
    admission = intent["admission"]
    request["_ticket_sha256"] = admission.get("ticket_sha256")
    request["_ssh_config_sha256"] = admission["ssh_config_sha256"]
    request["_observed_identity"] = admission["identity"]
    request["_intent_receipt_sha256"] = intent["receipt_sha256"]
    request["dispatch_intent_sha256"] = intent["dispatch_intent_sha256"]


def dispatch_identity_matches(admission, operation, target):
    binding = admission.get("dispatch_identity")
    if operation == "ios-shrink":
        return binding == {"mechanism": "resize-hfs-cli:session-start-bound",
                           "expected_ecid": target["ecid"]}
    identity = admission.get("identity")
    return binding == {"mechanism": "linux-worker-identity-guard",
                       "profile": "p105ap", "ecid": target["ecid"],
                       "boot_id": identity.get("boot_id") if isinstance(identity, dict) else None}


def validate_ledger_terminal(record, request, key, intent):
    expected = {"kind": "resize-hfs.driver.terminal.v1", "protocol": PROTOCOL,
                "target": request["target"], "operation": request["operation"],
                "plan_id": request["plan_id"], "ledger_key": key,
                "mutation_count": 1, "automatic_retry": False,
                "dispatch_intent_sha256": intent["dispatch_intent_sha256"]}
    admission = intent["admission"]
    if (not receipt_valid(record) or any(record.get(name) != value for name, value in expected.items()) or
            record.get("status") not in TERMINAL_STATUSES or
            record.get("dispatch_state") not in {"possible", "reported"} or
            record.get("observed_identity") != admission["identity"] or
            record.get("ssh_config_sha256") != admission["ssh_config_sha256"] or
            record.get("ticket_sha256") != admission.get("ticket_sha256") or
            record.get("intent_receipt_sha256") != intent["receipt_sha256"]):
        raise ProtocolError("The stable mutation terminal failed validation.")
    return record


def terminal_strength(event):
    dispatch = {"not-started": 0, "possible": 1, "replayed": 2, "reported": 3}
    status_rank = {"failed": 0, "blocked-inspection": 1, "needs-action": 2, "ok": 3}
    return (dispatch.get(event.get("dispatch_state"), -1),
            int(event.get("result") is not None), status_rank.get(event.get("status"), -1),
            event.get("completed_at_ns", 0))


def save_caller_terminal(path, event, request):
    with exclusive_lock(path.with_name(path.name + ".lock")):
        if path.exists():
            raw = read_private_file(path, 1 << 20, "caller terminal receipt", required_mode=0o600)
            try:
                saved_request = dict(request)
                saved_event = json.loads(raw, object_pairs_hook=unique_object)
                saved_request["_intent_receipt_sha256"] = saved_event.get(
                    "intent_receipt_sha256")
                saved_request["dispatch_intent_sha256"] = saved_event.get(
                    "dispatch_intent_sha256")
                saved = validate_terminal(
                    saved_event, saved_request, saved_event.get("request_sha256"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ProtocolError("The saved caller terminal is invalid.") from error
            if request["operation"] not in MUTATIONS and request["operation"] not in REFRESH_OPERATIONS:
                return saved
            if request["operation"] in MUTATIONS and terminal_strength(saved) >= terminal_strength(event):
                return saved
        recovery.persist(path, event, replace=path.exists())
        return event


def persistence_failure_event(request, request_sha, prior, message, key):
    event = {name: value for name, value in prior.items() if name != "receipt_sha256"}
    event.update(status="blocked-inspection", dispatch_state="possible", mutation_count=1,
                 completed_at_ns=time.time_ns(), needs_action="inspect-media",
                 automatic_retry=False, message=message, ledger_key=key)
    event["receipt_sha256"] = digest(event)
    return validate_terminal(event, request, request_sha)


def emit_complete_failure(request, request_sha, output, diagnostics, message, *, mutation_count=0,
                          dispatch_state="not-started", ledger_key=None, force_blocked=False):
    print(f"resize-hfs driver: {message}", file=diagnostics)
    event = terminal_event(request, request_sha,
                           status_value="blocked-inspection" if force_blocked or mutation_count else "failed",
                           message=message, mutation_count=mutation_count,
                           dispatch_state=dispatch_state, ledger_key=ledger_key)
    validate_terminal(event, request, request_sha)
    emit(output, event)
    return False


def replay_event(request, request_sha, saved, key):
    request["_ticket_sha256"] = saved.get("ticket_sha256")
    request["_ssh_config_sha256"] = saved.get("ssh_config_sha256")
    request["_observed_identity"] = saved.get("observed_identity")
    request["_intent_receipt_sha256"] = saved.get("intent_receipt_sha256")
    result = {"ledger_receipt_sha256": saved["receipt_sha256"],
              "ledger_status": saved["status"], "ledger_result": saved.get("result")}
    outcome = Outcome(result, saved["status"], saved.get("needs_action"))
    return terminal_event(request, request_sha, outcome, mutation_count=1,
                          dispatch_state="replayed", ledger_key=key)


def execute(request, output, diagnostics):
    request_sha = request_digest(request)
    mutation = request["operation"] in MUTATIONS
    key = mutation_key(request) if mutation else None
    possible_dispatch = False
    ledger_intent = ledger_terminal = terminal = None
    status_observation = None
    status_observation_entered = False
    try:
        directory = operation_directory(request)
        terminal = directory / f"{request['operation']}.terminal.json"
        ledger = ledger_directory(request) if mutation else None
        ledger_intent = ledger / "intent.json" if mutation else None
        ledger_terminal = ledger / "terminal.json" if mutation else None

        if mutation:
            possible_dispatch = ledger_intent.exists() or ledger_terminal.exists()
            if request.get("ticket") is not None:
                ticket_context(request)
            with exclusive_lock(ledger / "transaction.lock"):
                if ledger_terminal.exists():
                    if not ledger_intent.exists():
                        raise ProtocolError("A stable mutation terminal exists without its intent.")
                    intent = validate_intent(json.loads(ledger_intent.read_bytes()), request, key)
                    saved = validate_ledger_terminal(
                        json.loads(ledger_terminal.read_bytes()), request, key, intent)
                    event = replay_event(request, request_sha, saved, key)
                    event = save_caller_terminal(terminal, event, request)
                    emit(output, event)
                    return event["status"] in {"ok", "needs-action"}
                if ledger_intent.exists():
                    saved_intent = validate_intent(json.loads(ledger_intent.read_bytes()), request, key)
                    restore_intent_evidence(request, saved_intent)
                    event = terminal_event(
                        request, request_sha, status_value="blocked-inspection",
                        message="A stable mutation intent exists without a terminal receipt.",
                        mutation_count=1, dispatch_state="possible", ledger_key=key)
                    try:
                        event = save_caller_terminal(terminal, event, request)
                    except Exception as error:
                        print(f"resize-hfs driver: Caller receipt persistence failed: {error}",
                              file=diagnostics)
                    emit(output, event)
                    return False

        if not mutation and request["operation"] not in REFRESH_OPERATIONS and terminal.exists():
            saved = validate_terminal(json.loads(terminal.read_bytes()), request, request_sha)
            emit(output, saved)
            return saved["status"] in {"ok", "needs-action"}

        freeze_transport(request, ledger if mutation else directory)
        emit(output, {"kind": "resize-hfs.driver.event.v1", "protocol": PROTOCOL,
                      "run_id": request["run_id"], "operation": request["operation"],
                      "phase": request["operation"], "status": "running", "target": request["target"],
                      "request_sha256": request_sha})
        gate_called = False

        def gate():
            nonlocal gate_called
            verify_transport(request)
            record = intent_record(request, key)
            try:
                recovery.persist(ledger_intent, record)
            except FileExistsError as error:
                saved_intent = None
                try:
                    saved_intent = validate_intent(
                        json.loads(ledger_intent.read_bytes()), request, key)
                    restore_intent_evidence(request, saved_intent)
                except Exception:
                    pass
                if saved_intent is not None and ledger_terminal.exists():
                    saved_terminal = validate_ledger_terminal(
                        json.loads(ledger_terminal.read_bytes()), request, key, saved_intent)
                    raise ReplayAvailable(saved_intent, saved_terminal) from error
                raise IntentPersistenceError("Another process published this mutation intent.",
                                             possible=True) from error
            except Exception as error:
                published = ledger_intent.exists()
                if published:
                    try:
                        saved_intent = validate_intent(
                            json.loads(ledger_intent.read_bytes()), request, key)
                        restore_intent_evidence(request, saved_intent)
                    except Exception:
                        pass
                raise IntentPersistenceError(f"Mutation intent persistence failed: {error}",
                                             possible=published) from error
            request["_intent_receipt_sha256"] = record["receipt_sha256"]
            gate_called = True

        if request["operation"] in REFRESH_OPERATIONS:
            status_observation = exclusive_lock(directory / "status-observation.lock")
            status_observation.__enter__()
            status_observation_entered = True
        try:
            outcome = (HANDLERS[request["operation"]](request, gate) if mutation
                       else HANDLERS[request["operation"]](request))
            if mutation and not gate_called:
                raise ProtocolError("Mutation handler returned without publishing its intent.")
            event = terminal_event(request, request_sha, outcome, mutation_count=int(mutation),
                                   dispatch_state="reported" if mutation else "not-started", ledger_key=key)
        except ReplayAvailable as replay:
            restore_intent_evidence(request, replay.intent)
            event = replay_event(request, request_sha, replay.terminal, key)
        except IntentPersistenceError as error:
            print(f"resize-hfs driver: {error}", file=diagnostics)
            event = terminal_event(request, request_sha, status_value="blocked-inspection", message=str(error),
                                   mutation_count=int(error.possible),
                                   dispatch_state="possible" if error.possible else "not-started", ledger_key=key)
        except InspectionRequired as error:
            print(f"resize-hfs driver: {error}", file=diagnostics)
            event = terminal_event(request, request_sha, status_value="blocked-inspection",
                                   message=str(error), mutation_count=int(gate_called),
                                   dispatch_state="possible" if gate_called else "not-started", ledger_key=key)
        except Exception as error:
            print(f"resize-hfs driver: {error}", file=diagnostics)
            event = terminal_event(request, request_sha,
                                   status_value="blocked-inspection" if gate_called else "failed",
                                   message=str(error), mutation_count=int(gate_called),
                                   dispatch_state="possible" if gate_called else "not-started", ledger_key=key)

        validate_terminal(event, request, request_sha)
        if mutation and gate_called:
            try:
                recovery.persist(ledger_terminal, event)
            except Exception as error:
                message = f"Stable terminal persistence failed after dispatch: {error}"
                print(f"resize-hfs driver: {message}", file=diagnostics)
                failure = persistence_failure_event(request, request_sha, event, message, key)
                try:
                    failure = save_caller_terminal(terminal, failure, request)
                except Exception as caller_error:
                    print(f"resize-hfs driver: Caller receipt persistence also failed: {caller_error}",
                          file=diagnostics)
                emit(output, failure)
                return False
        try:
            event = save_caller_terminal(terminal, event, request)
        except Exception as error:
            if mutation and (gate_called or event.get("mutation_count") == 1):
                message = f"Caller terminal persistence failed after dispatch: {error}"
                print(f"resize-hfs driver: {message}", file=diagnostics)
                event = persistence_failure_event(request, request_sha, event, message, key)
                try:
                    event = save_caller_terminal(terminal, event, request)
                except Exception as retry_error:
                    print(f"resize-hfs driver: Caller receipt retry failed: {retry_error}",
                          file=diagnostics)
                emit(output, event)
                return False
            return emit_complete_failure(
                request, request_sha, output, diagnostics,
                f"Caller terminal persistence failed: {error}", ledger_key=key)
        emit(output, event)
        return event["status"] in {"ok", "needs-action"}
    except Exception as error:
        if mutation:
            possible_dispatch = possible_dispatch or bool(
                (ledger_intent is not None and ledger_intent.exists()) or
                (ledger_terminal is not None and ledger_terminal.exists()))
        return emit_complete_failure(request, request_sha, output, diagnostics, str(error),
                                     mutation_count=int(possible_dispatch),
                                     dispatch_state="possible" if possible_dispatch else "not-started",
                                     ledger_key=key, force_blocked=possible_dispatch)
    finally:
        if status_observation_entered:
            status_observation.__exit__(None, None, None)


def run_stream(source, output, diagnostics, protocol):
    success = True
    for number, line in enumerate(source, 1):
        if not line.strip():
            continue
        try:
            request = validate_request(json.loads(line, object_pairs_hook=unique_object), protocol)
            success = execute(request, output, diagnostics) and success
        except (ProtocolError, UnicodeDecodeError, json.JSONDecodeError, OSError) as error:
            print(f"resize-hfs driver request {number}: {error}", file=diagnostics)
            emit(output, rejected_event(number, line, str(error)))
            success = False
    return success


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    driver = sub.add_parser("driver")
    driver.add_argument("--protocol", type=int, required=True)
    driver.add_argument("--request", required=True, help="JSON Lines request file, or - for stdin")
    args = parser.parse_args(argv)
    if args.request == "-":
        source, close = sys.stdin, False
    else:
        path = Path(args.request)
        if not path.is_file() or path.is_symlink():
            parser.error("--request must name a regular file or -.")
        source, close = path.open(), True
    try:
        return 0 if run_stream(source, sys.stdout, sys.stderr, args.protocol) else 1
    finally:
        if close:
            source.close()


if __name__ == "__main__":
    sys.exit(main())
