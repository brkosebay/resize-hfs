#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Versioned machine protocol between Orchard and Resize HFS."""
from contextlib import contextmanager
from dataclasses import dataclass
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from typing import Optional

import ipad
import recovery
from capture_headers import Remote


PROTOCOL = 1
OPERATIONS = {"ios-plan", "ios-shrink", "native-prove", "linux-preflight",
              "linux-apply", "ios-verify", "status"}
MUTATIONS = {"ios-shrink", "linux-apply"}
QUALIFIED_TARGET = {"board": "p105", "product": "iPad2,5", "build": "13G36"}
QUALIFIED_DATA_BYTES = 40 << 30
QUALIFIED_CAPACITY_BYTES = 64_000_000_000
HEX64 = re.compile(r"[0-9a-f]{64}")
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SAFE_ALIAS = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@-]{0,127}")
FORBIDDEN_KEY = re.compile(r"password|passwd|passphrase|credential|private[_-]?key|secret|token", re.I)
COMMON_FIELDS = {"protocol", "operation", "run_id", "target", "records_directory"}
OPTIONAL_FIELDS = {"target_bytes", "plan_id", "ticket", "ssh", "environment"}
TERMINAL_STATUSES = {"ok", "needs-action", "blocked-inspection", "failed"}


class ProtocolError(ValueError):
    pass


class InspectionRequired(RuntimeError):
    pass


@dataclass(frozen=True)
class Outcome:
    value: dict
    status: str = "ok"
    needs_action: Optional[str] = None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(value if isinstance(value, bytes) else canonical(value)).hexdigest()


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ProtocolError(f"The records directory {path} must belong to this user and have mode 0700.")
    return path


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
    if not isinstance(ecid, str) or not re.fullmatch(r"0x[0-9a-f]{8,16}", ecid):
        raise ProtocolError("target.ecid must be a normalized hexadecimal ECID.")
    capacity = value.get("capacity_bytes")
    if capacity != QUALIFIED_CAPACITY_BYTES:
        raise ProtocolError("target.capacity_bytes must identify the qualified 64,000,000,000-byte medium.")
    return value.copy()


def checked_ssh(value):
    if not isinstance(value, dict) or not {"alias", "config"}.issuperset(value):
        raise ProtocolError("ssh must contain only alias and optional config.")
    alias = value.get("alias")
    if not isinstance(alias, str) or not SAFE_ALIAS.fullmatch(alias):
        raise ProtocolError("ssh.alias is invalid.")
    config = value.get("config")
    if config is not None:
        if not isinstance(config, str):
            raise ProtocolError("ssh.config must be a path.")
        path = Path(config)
        if not path.is_absolute() or not path.is_file() or path.is_symlink():
            raise ProtocolError("ssh.config must be an existing absolute regular file.")
        config = str(path)
    return {"alias": alias, "config": config}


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
    records = private_directory(Path(records))
    request = {**raw, "target": target, "records_directory": str(records)}
    target_bytes = raw.get("target_bytes")
    if operation in {"ios-plan", "ios-shrink"}:
        if target_bytes != QUALIFIED_DATA_BYTES:
            raise ProtocolError("This P105 profile requires a 42,949,672,960-byte Data target.")
    elif target_bytes is not None and (type(target_bytes) is not int or target_bytes <= 0):
        raise ProtocolError("target_bytes must be a positive integer.")
    plan_id = raw.get("plan_id")
    if operation in {"ios-shrink", "linux-apply"} and (not isinstance(plan_id, str) or not HEX64.fullmatch(plan_id)):
        raise ProtocolError("This operation requires the reviewed 64-digit plan_id.")
    if plan_id is not None and (not isinstance(plan_id, str) or not HEX64.fullmatch(plan_id)):
        raise ProtocolError("plan_id must be a lowercase 64-digit SHA-256 value.")
    ticket = raw.get("ticket")
    if operation in {"native-prove", "linux-preflight", "linux-apply", "ios-verify"}:
        if not isinstance(ticket, str):
            raise ProtocolError("This operation requires a recovery ticket path.")
    if ticket is not None:
        path = Path(ticket)
        if not path.is_absolute() or not path.is_file() or path.is_symlink():
            raise ProtocolError("ticket must be an existing absolute regular file.")
        if path.stat().st_size > 32768:
            raise ProtocolError("The recovery ticket is too large.")
        request["ticket"] = str(path)
        request["_ticket_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    ssh = raw.get("ssh")
    if operation != "status" and ssh is None:
        raise ProtocolError("This operation requires an ephemeral SSH alias.")
    if ssh is not None:
        request["ssh"] = checked_ssh(ssh)
    environment = raw.get("environment", "local")
    if environment not in {"local", "ios", "native", "linux"}:
        raise ProtocolError("environment must be local, ios, native or linux.")
    request["environment"] = environment
    return request


def ticket_context(request):
    path = Path(request["ticket"])
    expected_sha = request["_ticket_sha256"]
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected_sha:
        raise ProtocolError("The recovery ticket changed after request validation.")
    plan, layout = recovery.ticket(path)
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected_sha:
        raise ProtocolError("The recovery ticket changed while it was inspected.")
    plan_id = layout["planID"]
    supplied = request.get("plan_id")
    if supplied is not None and supplied != plan_id:
        raise ProtocolError("plan_id differs from the recovery ticket.")
    directory = private_directory(Path(request["records_directory"]) / plan_id)
    return path, plan, layout, directory


@contextmanager
def ios_session(request):
    ssh = request["ssh"]
    options = ["-F", ssh["config"]] if ssh.get("config") else ["-F", "/dev/null"]
    options += ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes"]
    with tempfile.TemporaryDirectory(prefix="resize-hfs-driver-") as directory:
        yield ipad.Session(options, ssh["alias"], Path(directory))


def json_command(session, command):
    raw = session.command(command, capture_output=True).stdout
    try:
        result = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProtocolError("The device returned invalid JSON.") from error
    if not isinstance(result, dict):
        raise ProtocolError("The device response must be a JSON object.")
    return result


def checked_ios_identity(request, inspection):
    if (inspection.get("productType"), inspection.get("buildVersion")) != (
            request["target"]["product"], request["target"]["build"]):
        raise ProtocolError("The mounted iOS identity differs from the selected target.")
    return inspection


def ios_plan(request):
    with ios_session(request) as session:
        inspection = checked_ios_identity(request, json_command(session, ipad.UI_CLI + " inspect"))
        plan = json_command(session, f"{ipad.UI_CLI} session plan {request['target_bytes']}")
    plan_id = plan.get("planID")
    if (not isinstance(plan_id, str) or not HEX64.fullmatch(plan_id) or
            plan.get("targetBytes") != request["target_bytes"]):
        raise ProtocolError("The iOS worker returned a plan for another target.")
    return Outcome({"inspection": inspection, "plan": plan, "planID": plan_id})


def ios_shrink(request):
    if request.get("ticket"):
        ticket_context(request)
    command = f"{ipad.UI_CLI} session start {request['target_bytes']} {request['plan_id']}"
    try:
        with ios_session(request) as session:
            result = json_command(session, command)
    except (OSError, subprocess.SubprocessError) as error:
        raise InspectionRequired("The iOS resize reply is uncertain; inspect its durable journal.") from error
    if (result.get("planID") != request["plan_id"] or
            result.get("targetBytes") != request["target_bytes"]):
        raise InspectionRequired("The iOS resize result differs from the submitted plan.")
    if request.get("ticket") is None:
        return Outcome(result, "needs-action", "collect-ticket")
    return Outcome(result)


def native_prove(request):
    _, plan, layout, directory = ticket_context(request)
    remote = Remote(request["ssh"]["alias"], config=request["ssh"].get("config"))
    if (directory / "write-intent.json").exists():
        raise InspectionRequired("A write was already submitted; inspect both headers.")
    result = recovery.prove(remote, plan, layout)
    recovery.persist(directory / "offline-proof.json", result, replace=True)
    return Outcome(result)


def linux_preflight(request):
    _, plan, layout, directory = ticket_context(request)
    remote = Remote(request["ssh"]["alias"], config=request["ssh"].get("config"))
    return Outcome(recovery.preflight(remote, plan, layout, directory))


def linux_apply(request):
    _, plan, layout, directory = ticket_context(request)
    remote = Remote(request["ssh"]["alias"], config=request["ssh"].get("config"))
    try:
        return Outcome(recovery.apply(remote, plan, layout, directory, request["plan_id"]))
    except FileExistsError as error:
        raise InspectionRequired(str(error)) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise InspectionRequired("The Linux write reply is uncertain; inspect both headers.") from error


def ios_verify(request):
    _, plan, layout, directory = ticket_context(request)
    with ios_session(request) as session:
        return Outcome(recovery.verify_mounted(session, plan, layout, directory))


def local_records(directory):
    names = ("offline-proof.json", "linux-preflight.json", "write-intent.json",
             "recovery-readback.json", "mounted-readback.json")
    result = {}
    for name in names:
        path = directory / name
        if path.is_file() and not path.is_symlink():
            raw = path.read_bytes()
            try:
                record = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                record = None
            result[name] = {"sha256": hashlib.sha256(raw).hexdigest(),
                            "kind": record.get("kind") if isinstance(record, dict) else None}
    return result


def status(request):
    result = {"records": {}}
    plan = directory = None
    if request.get("ticket"):
        _, plan, layout, directory = ticket_context(request)
        result.update(planID=layout["planID"], records=local_records(directory))
    environment = request["environment"]
    if environment == "linux":
        if plan is None or request.get("ssh") is None:
            raise ProtocolError("Linux status requires ticket and SSH fields.")
        remote = Remote(request["ssh"]["alias"], config=request["ssh"].get("config"))
        result["media"] = recovery.run_linux(remote, plan, None, "inspect")
    elif environment == "ios":
        if request.get("ssh") is None:
            raise ProtocolError("iOS status requires SSH fields.")
        with ios_session(request) as session:
            result["inspection"] = checked_ios_identity(
                request, json_command(session, ipad.UI_CLI + " inspect"))
            result["operation"] = json_command(session, ipad.UI_CLI + " session status")
    return Outcome(result)


HANDLERS = {"ios-plan": ios_plan, "ios-shrink": ios_shrink, "native-prove": native_prove,
            "linux-preflight": linux_preflight, "linux-apply": linux_apply,
            "ios-verify": ios_verify, "status": status}


def terminal_event(request, request_sha, outcome=None, *, status_value=None, message=None,
                   mutation_count=0, automatic_retry=False):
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
             "mutation_count": mutation_count,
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
        "mutation_count": int(request["operation"] in MUTATIONS),
        "automatic_retry": False,
    }
    if (any(event.get(key) != value for key, value in expected.items()) or
            (request.get("plan_id") is not None and event.get("plan_id") != request["plan_id"]) or
            event.get("status") not in TERMINAL_STATUSES or
            not isinstance(receipt, str) or not HEX64.fullmatch(receipt) or
            digest(body) != receipt):
        raise ProtocolError("The saved terminal receipt failed validation.")
    return event


def rejected_event(number, raw_line, message):
    event = {"kind": "resize-hfs.driver.terminal.v1", "protocol": PROTOCOL,
             "run_id": None, "operation": None, "phase": "request", "status": "failed",
             "target": None, "request_sha256": hashlib.sha256(raw_line.encode()).hexdigest(),
             "plan_id": None, "ticket_sha256": None, "mutation_count": 0,
             "needs_action": None, "automatic_retry": False, "result": None,
             "message": message, "request_number": number}
    event["receipt_sha256"] = digest(event)
    return event


def emit(stream, event):
    stream.write(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n")
    stream.flush()


def operation_directory(request):
    ecid = request["target"]["ecid"].removeprefix("0x")
    root = private_directory(Path(request["records_directory"]) / "driver")
    target = private_directory(root / ecid)
    return private_directory(target / request["run_id"])


def execute(request, output, diagnostics):
    binding = {key: value for key, value in request.items()
               if key != "records_directory" and not key.startswith("_")}
    if request.get("_ticket_sha256"):
        binding["ticket_sha256"] = request["_ticket_sha256"]
    request_sha = digest(binding)
    directory = operation_directory(request)
    terminal = directory / f"{request['operation']}.terminal.json"
    intent = directory / f"{request['operation']}.intent.json"
    if terminal.exists():
        saved = validate_terminal(json.loads(terminal.read_bytes()), request, request_sha)
        emit(output, saved)
        return saved["status"] in {"ok", "needs-action"}
    mutation = request["operation"] in MUTATIONS
    if mutation and intent.exists():
        saved_intent = json.loads(intent.read_bytes())
        if saved_intent.get("request_sha256") != request_sha:
            raise ProtocolError("The existing mutation intent belongs to another request.")
        event = terminal_event(request, request_sha, status_value="blocked-inspection",
                               message="A mutation intent exists without a terminal receipt.", mutation_count=1)
        recovery.persist(terminal, event)
        emit(output, event)
        return False
    emit(output, {"kind": "resize-hfs.driver.event.v1", "protocol": PROTOCOL,
                  "run_id": request["run_id"], "operation": request["operation"],
                  "phase": request["operation"], "status": "running", "target": request["target"],
                  "request_sha256": request_sha})
    if mutation:
        recovery.persist(intent, {"kind": "resize-hfs.driver.intent.v1", "protocol": PROTOCOL,
                                  "run_id": request["run_id"], "operation": request["operation"],
                                  "target": request["target"], "request_sha256": request_sha})
    try:
        outcome = HANDLERS[request["operation"]](request)
        event = terminal_event(request, request_sha, outcome, mutation_count=int(mutation))
    except InspectionRequired as error:
        print(f"resize-hfs driver: {error}", file=diagnostics)
        event = terminal_event(request, request_sha, status_value="blocked-inspection",
                               message=str(error), mutation_count=int(mutation))
    except (ProtocolError, ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        print(f"resize-hfs driver: {error}", file=diagnostics)
        event = terminal_event(request, request_sha,
                               status_value="blocked-inspection" if mutation else "failed",
                               message=str(error), mutation_count=int(mutation))
    recovery.persist(terminal, event)
    emit(output, event)
    return event["status"] in {"ok", "needs-action"}


def run_stream(source, output, diagnostics, protocol):
    success = True
    for number, line in enumerate(source, 1):
        if not line.strip():
            continue
        try:
            request = validate_request(json.loads(line), protocol)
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
