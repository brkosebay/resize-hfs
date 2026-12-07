# SPDX-License-Identifier: MIT
"""Receive the app's saved recovery plan through the existing USB SSH session."""
import base64
import binascii
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import subprocess
import tempfile
import time

import ipad
import recovery

EXPORTS = ipad.ROOT / ".local/recovery-exports"
RECEIPT = "/var/run/resize-hfs-recovery-export.json"
REQUEST_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
MAX_REQUEST_BYTES = 49152
MAX_BOUND_RESPONSE_BYTES = MAX_REQUEST_BYTES + 8192
EXPORT_KIND = "resize-hfs.usb-export.v1"
EXPORT_FIELDS = {"kind", "schemaVersion", "requestID", "product", "build", "ecid",
                 "targetBytes", "plan"}
PLAN_FIELDS = {"kind", "product", "build", "before", "after", "volumeIdentity",
               "filesystemBytes", "usedBytes", "blockBytes", "requestedBytes", "targetBytes",
               "space", "replaceFollowing"}
STATUS_FIELDS = {"schemaVersion", "protocol", "state", "planID", "workerPID", "beforeBytes",
                 "targetBytes", "observedBytes", "stepBytes", "recordTime", "kernelErrno",
                 "canStop", "stopRequested", "acknowledged"}
MATERIAL_FIELDS = {"schemaVersion", "scope", "product", "build", "ecid", "resizePlanID",
                   "filesystemBytes", "usedBytes", "blockBytes", "requestedBytes",
                   "targetBytes", "space", "replaceFollowing", "linuxBytes", "mappedChunks",
                   "beforeHex", "afterHex", "volumeIdentityHex"}

REQUEST_PATH = "'Library/Application Support/ResizeHFS/USBExport.json'"
READ_REQUEST = f"""
set --
for file in /var/mobile/{REQUEST_PATH} \\
    /var/mobile/Containers/Data/Application/*/{REQUEST_PATH} \\
    /var/mobile/Applications/*/{REQUEST_PATH}; do
    if [ -f "$file" ] && [ ! -L "$file" ]; then
        set -- "$@" "$file"
    fi
done
case $# in
    0) exit 0 ;;
    1) exec /bin/dd if="$1" bs={MAX_REQUEST_BYTES + 1} count=1 2>/dev/null ;;
    *) exit 1 ;;
esac
"""


def unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("The USB export contains a duplicate JSON key.")
        result[name] = value
    return result


def bound_read_command(ecid, plan_id):
    if not re.fullmatch(r"0x[0-9a-f]{8,16}", ecid):
        raise ValueError("The expected export ECID is invalid.")
    if not re.fullmatch(r"[0-9a-f]{64}", plan_id):
        raise ValueError("The expected resize plan ID is invalid.")
    helper = shlex.quote(ipad.UI_CLI)
    return ("set -e\n" + helper + " identity-bound " + ecid[2:] + "\n" + helper +
            " session status " + plan_id + "\n" + READ_REQUEST)


def parse_line(raw, label):
    try:
        value = json.loads(raw, object_pairs_hook=unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"The {label} is invalid JSON.") from error
    if not isinstance(value, dict):
        raise ValueError(f"The {label} is not a JSON object.")
    return value


def completed_resize_status(operation, plan_id, target_bytes):
    return (isinstance(operation, dict) and STATUS_FIELDS.issubset(operation) and
            type(operation.get("schemaVersion")) is int and operation["schemaVersion"] == 1 and
            type(operation.get("protocol")) is int and operation["protocol"] == 2 and
            operation.get("state") == "mounted_resize_verified" and
            operation.get("planID") == plan_id and
            type(operation.get("workerPID")) is int and operation["workerPID"] == 0 and
            type(operation.get("beforeBytes")) is int and operation["beforeBytes"] > target_bytes and
            type(operation.get("targetBytes")) is int and operation["targetBytes"] == target_bytes and
            type(operation.get("observedBytes")) is int and operation["observedBytes"] == target_bytes and
            type(operation.get("stepBytes")) is int and operation["stepBytes"] == target_bytes and
            type(operation.get("recordTime")) is int and operation["recordTime"] > 0 and
            type(operation.get("kernelErrno")) is int and operation["kernelErrno"] == 0 and
            operation.get("canStop") is False and operation.get("stopRequested") is False and
            type(operation.get("acknowledged")) is bool)


def receive_export(session, target, plan_id, target_bytes):
    raw = ipad.bounded_session_output(
        session, bound_read_command(target["ecid"], plan_id), MAX_BOUND_RESPONSE_BYTES,
        "Resize HFS recovery export", timeout=20)
    identity_raw, separator, remainder = raw.partition(b"\n")
    status_raw, second_separator, export = remainder.partition(b"\n")
    if not separator or not second_separator:
        raise ValueError("The bound recovery-export response is incomplete.")
    identity = parse_line(identity_raw, "bound iOS identity")
    expected_identity = {"schemaVersion": 1, "scope": "device_identity",
                         "productType": target["product"], "buildVersion": target["build"],
                         "ecid": target["ecid"]}
    if identity != expected_identity or type(identity.get("schemaVersion")) is not int:
        raise ValueError("The bound recovery-export identity differs from the selected target.")
    operation = parse_line(status_raw, "bound resize status")
    if not completed_resize_status(operation, plan_id, target_bytes):
        raise ValueError("The bound recovery-export status is not the completed reviewed resize plan.")
    if len(export) > MAX_REQUEST_BYTES:
        raise ValueError("The USB export exceeds the maximum size.")
    return export or None, identity, operation


def policy_ticket_command(target, plan_id, target_bytes, policy):
    if (policy != {"space": "linux", "replace_following": False} or
            not re.fullmatch(r"0x[0-9a-f]{8,16}", target.get("ecid", "")) or
            not re.fullmatch(r"[0-9a-f]{64}", plan_id) or target_bytes != 40 << 30):
        raise ValueError("The bound recovery-ticket policy is invalid.")
    return (shlex.quote(ipad.UI_CLI) + " recovery-ticket-bound " + plan_id + " " +
            target["ecid"][2:] + " linux 0 " + str(target_bytes))


def receive_policy_ticket(session, target, plan_id, target_bytes, policy,
                          checker=recovery.CHECKER):
    raw = ipad.bounded_session_output(
        session, policy_ticket_command(target, plan_id, target_bytes, policy), 32768,
        "Bound Resize HFS allocated recovery ticket", timeout=20)
    operation_raw, separator, material_raw = raw.partition(b"\n")
    if not separator or not material_raw or b"\n" in material_raw.rstrip(b"\n"):
        raise ValueError("The bound recovery-ticket response is incomplete.")
    operation = parse_line(operation_raw, "bound resize status")
    if not completed_resize_status(operation, plan_id, target_bytes):
        raise ValueError("The bound recovery-ticket status is not the completed reviewed resize plan.")
    material = parse_line(material_raw, "bound recovery-ticket material")
    if (set(material) != MATERIAL_FIELDS or material.get("schemaVersion") != 1 or
            type(material.get("schemaVersion")) is not int or
            material.get("scope") != "recovery_ticket_material" or
            material.get("product") != target["product"] or
            material.get("build") != target["build"] or material.get("ecid") != target["ecid"] or
            material.get("resizePlanID") != plan_id or
            material.get("filesystemBytes") != target_bytes or
            type(material.get("usedBytes")) is not int or
            material["usedBytes"] != target_bytes or
            material.get("blockBytes") != 4096 or
            material.get("requestedBytes") != target_bytes or
            material.get("targetBytes") != target_bytes or material.get("space") != "linux" or
            material.get("replaceFollowing") is not False or
            material.get("linuxBytes") != 17_752_043_520 or
            material.get("mappedChunks") != 265):
        raise ValueError("The bound recovery-ticket material differs from the selected target policy.")
    encoded = {}
    for name, size in (("beforeHex", 4096), ("afterHex", 4096),
                       ("volumeIdentityHex", 12)):
        value = material.get(name)
        if (not isinstance(value, str) or len(value) != size * 2 or
                not re.fullmatch(r"[0-9a-f]+", value)):
            raise ValueError("The bound recovery-ticket binary material is invalid.")
        encoded[name] = base64.b64encode(bytes.fromhex(value)).decode("ascii")
    ticket = {"kind": "resize-hfs.recovery.v1", "product": target["product"],
              "build": target["build"], "before": encoded["beforeHex"],
              "after": encoded["afterHex"], "volumeIdentity": encoded["volumeIdentityHex"],
              "filesystemBytes": material["filesystemBytes"],
              "usedBytes": material["usedBytes"], "blockBytes": material["blockBytes"],
              "requestedBytes": material["requestedBytes"],
              "targetBytes": material["targetBytes"], "space": "linux",
              "replaceFollowing": False}
    ticket_raw = json.dumps(ticket, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    try:
        parsed, layout = recovery.ticket_bytes(ticket_raw, checker)
        recovery.checked_linux_transition(parsed, layout)
        recovery.checked_p105_linux_headers(parsed)
    except (KeyError, TypeError, ValueError, subprocess.CalledProcessError) as error:
        raise ValueError("The allocated recovery ticket failed validation.") from error
    expected_linux_id = bytearray(hashlib.sha256(
        ("resize-hfs/recovery-ticket/1/" + plan_id + "/" + target["ecid"][2:]).encode()
    ).digest()[:16])
    expected_linux_id[6] = (expected_linux_id[6] & 0x0f) | 0x40
    expected_linux_id[8] = (expected_linux_id[8] & 0x3f) | 0x80
    after = bytes.fromhex(material["afterHex"])
    if after[0x200 + 2 * 128 + 16:0x200 + 2 * 128 + 32] != expected_linux_id:
        raise ValueError("The allocated Linux identity differs from the bound resize request.")
    identity = {"schemaVersion": 1, "scope": "device_identity",
                "productType": target["product"], "buildVersion": target["build"],
                "ecid": target["ecid"]}
    return ticket_raw, parsed, layout, identity, operation, material


def save_policy_ticket(raw, parsed, layout, directory):
    """Publish one canonical native ticket under its derived recovery plan ID."""
    if not isinstance(raw, bytes) or not isinstance(parsed, dict) or not isinstance(layout, dict):
        raise ValueError("The allocated recovery ticket is incomplete.")
    plan_id = layout.get("planID")
    if not isinstance(plan_id, str) or not re.fullmatch(r"[0-9a-f]{64}", plan_id):
        raise ValueError("The allocated recovery plan ID is invalid.")
    destination = durable_child(Path(directory), plan_id) / "ResizeHFS-Recovery.json"
    immutable_bytes(destination, raw)
    return {"path": destination, "plan": raw, "ticket": parsed, "layout": layout,
            "ticket_sha256": hashlib.sha256(raw).hexdigest()}


def acknowledge_policy_ticket(session, target, resize_plan_id, target_bytes):
    """Acknowledge the completed HFS operation after its ticket is durable."""
    if (not re.fullmatch(r"0x[0-9a-f]{8,16}", target.get("ecid", "")) or
            not re.fullmatch(r"[0-9a-f]{64}", resize_plan_id)):
        raise ValueError("The policy-ticket acknowledgement binding is invalid.")
    helper = shlex.quote(ipad.UI_CLI)
    command = (helper + " identity-bound " + target["ecid"][2:] + " >/dev/null && exec " +
               helper + " session done " + resize_plan_id)
    raw = ipad.bounded_session_output(
        session, command, 8192, "Bound Resize HFS ticket acknowledgement", timeout=20)
    operation = parse_line(raw.rstrip(b"\n"), "bound ticket acknowledgement")
    if (not completed_resize_status(operation, resize_plan_id, target_bytes) or
            operation.get("acknowledged") is not True):
        raise ValueError("The Resize HFS ticket acknowledgement was not durable.")
    return operation


def parse_driver_export(raw, target, target_bytes, checker=recovery.CHECKER):
    if not 0 < len(raw) <= MAX_REQUEST_BYTES:
        raise ValueError("The USB export size is invalid.")
    request = parse_line(raw, "USB export")
    if set(request) != EXPORT_FIELDS or request.get("kind") != EXPORT_KIND or \
            type(request.get("schemaVersion")) is not int or request["schemaVersion"] != 1:
        raise ValueError("The USB export envelope is not protocol version 1.")
    identity = request["requestID"]
    if not isinstance(identity, str) or not REQUEST_ID.fullmatch(identity):
        raise ValueError("The USB export request ID is invalid.")
    if (request.get("product") != target["product"] or request.get("build") != target["build"] or
            request.get("ecid") != target["ecid"] or
            type(request.get("targetBytes")) is not int or request["targetBytes"] != target_bytes):
        raise ValueError("The USB export target differs from the selected resize target.")
    encoded = request.get("plan")
    if not isinstance(encoded, str):
        raise ValueError("The USB export is missing its recovery plan.")
    try:
        plan = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as error:
        raise ValueError("The USB export recovery plan is not valid base64.") from error
    if (not 0 < len(plan) <= 32768 or
            base64.b64encode(plan).decode("ascii") != encoded):
        raise ValueError("The recovery plan size or encoding is invalid.")
    document = parse_line(plan, "recovery plan")
    if (set(document) != PLAN_FIELDS or document.get("kind") != "resize-hfs.recovery.v1" or
            document.get("product") != target["product"] or document.get("build") != target["build"] or
            document.get("targetBytes") != target_bytes):
        raise ValueError("The recovery plan identity differs from its USB export envelope.")
    parsed, layout = recovery.ticket_bytes(plan, checker)
    return {"request_id": identity, "envelope": request, "plan": plan,
            "ticket": parsed, "layout": layout,
            "ticket_sha256": hashlib.sha256(plan).hexdigest()}


def durable_child(parent, name):
    parent = ipad.private_directory(parent)
    path = parent / name
    created = False
    try:
        path.mkdir(mode=0o700)
        created = True
    except FileExistsError:
        pass
    ipad.private_directory(path)
    if created:
        descriptor = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return path


def immutable_bytes(path, raw):
    with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as output:
        os.fchmod(output.fileno(), 0o400)
        output.write(raw)
        output.flush()
        os.fsync(output.fileno())
    staged = Path(output.name)
    try:
        try:
            os.link(staged, path)
        except FileExistsError:
            flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags)
            try:
                info = os.fstat(descriptor)
                with os.fdopen(descriptor, "rb", closefd=False) as stream:
                    observed = stream.read(len(raw) + 1)
            finally:
                os.close(descriptor)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                    stat.S_IMODE(info.st_mode) != 0o400 or info.st_nlink != 1 or observed != raw):
                raise ValueError("An earlier recovery plan has the same ID and different contents.")
        staged.unlink()
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        staged.unlink(missing_ok=True)


def save_driver_export(raw, directory, target, target_bytes, checker=recovery.CHECKER):
    parsed = parse_driver_export(raw, target, target_bytes, checker)
    plan_id = parsed["layout"]["planID"]
    destination = durable_child(Path(directory), plan_id) / "ResizeHFS-Recovery.json"
    immutable_bytes(destination, parsed["plan"])
    parsed["path"] = destination
    return parsed


def save_export(raw, directory, checker=recovery.CHECKER):
    if len(raw) > MAX_REQUEST_BYTES:
        raise ValueError("The USB export exceeds the maximum size.")
    request = json.loads(raw)
    if not isinstance(request, dict):
        raise ValueError("Expected a USB export request.")
    identity = request.get("requestID")
    if not isinstance(identity, str) or not REQUEST_ID.fullmatch(identity):
        raise ValueError("The USB export request ID is invalid.")
    if not isinstance(request.get("plan"), str):
        raise ValueError("The USB export is missing its recovery plan.")
    plan = base64.b64decode(request["plan"], validate=True)
    if not 0 < len(plan) <= 32768:
        raise ValueError("The recovery plan size is invalid.")

    directory = ipad.private_directory(directory)
    with tempfile.TemporaryDirectory(dir=directory) as work:
        staged = Path(work) / "ResizeHFS-Recovery.json"
        with staged.open("xb") as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(plan)
            output.flush()
            os.fsync(output.fileno())
        recovery.ticket(staged, checker)
        target = ipad.private_directory(directory / identity) / staged.name
        try:
            os.link(staged, target)
        except FileExistsError:
            info = target.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != len(plan) or target.read_bytes() != plan:
                raise ValueError("An earlier USB export has the same request ID and different contents.")
        fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return identity, target


def acknowledge(session, identity, path, evidence=None, target_ecid=None):
    local = session.directory / "export-receipt.json"
    receipt = {"requestID": identity, "path": str(path)}
    if evidence is not None:
        receipt.update(kind="resize-hfs.usb-export-receipt.v1", schemaVersion=1,
                       ticketSHA256=evidence["ticket_sha256"],
                       recoveryPlanID=evidence["layout"]["planID"])
    if target_ecid is not None:
        if not re.fullmatch(r"0x[0-9a-f]{8,16}", target_ecid):
            raise ValueError("The acknowledgement ECID is invalid.")
        receipt["ecid"] = target_ecid
    local.write_text(json.dumps(receipt))
    local.chmod(0o600)
    staged = RECEIPT + "." + secrets.token_hex(12)
    try:
        if target_ecid is None:
            session.sftp(
                f"put {ipad.sftp_path(local)} {staged}\nchmod 644 {staged}\n"
                f"rename {staged} {RECEIPT}\n", timeout=15)
        else:
            session.sftp(
                f"put {ipad.sftp_path(local)} {staged}\nchmod 600 {staged}\n", timeout=15)
            command = (shlex.quote(ipad.UI_CLI) + " identity-bound " + target_ecid[2:] +
                       " >/dev/null && test ! -L " + staged + " && test -f " + staged +
                       " && chmod 644 " + staged + " && exec /bin/mv -f " + staged + " " + RECEIPT)
            ipad.bounded_session_output(
                session, command, 4096, "Recovery export acknowledgement", timeout=15)
    except (OSError, ValueError, subprocess.SubprocessError):
        try:
            session.sftp(f"-rm {staged}\n", timeout=8)
        except (OSError, subprocess.SubprocessError):
            pass
        raise


def watch(udid):
    udid = ipad.select_device(udid)
    socket = ipad.control_socket(udid)
    options = ipad.ssh_options(udid, socket)
    check = ["ssh", *options, "-O", "check", ipad.PEER]
    if subprocess.run(check, capture_output=True, timeout=5).returncode:
        raise ValueError("Run python3 host/ipad.py login first to open a USB session.")

    with socket.with_suffix(".exports.lock").open("a") as lock, tempfile.TemporaryDirectory() as work:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        session = ipad.Session(options + ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes"],
                               ipad.PEER, Path(work))
        deadline = time.monotonic() + 30 * 60
        handled, reported_error = None, None
        while time.monotonic() < deadline:
            if subprocess.run(check, capture_output=True, timeout=5).returncode:
                return
            try:
                raw = session.command(READ_REQUEST, capture_output=True, timeout=12).stdout
                if raw and raw != handled:
                    try:
                        identity, path = save_export(raw, EXPORTS)
                    except (ValueError, KeyError, subprocess.CalledProcessError) as error:
                        print(f"Could not validate the recovery plan. {error}", flush=True)
                    else:
                        acknowledge(session, identity, path)
                        print(f"Recovery plan saved to {path}", flush=True)
                    handled = raw
                reported_error = None
            except (OSError, subprocess.SubprocessError) as error:
                message = f"USB export interrupted. {type(error).__name__}"
                if message != reported_error:
                    print(message, flush=True)
                reported_error = message
            time.sleep(2)
