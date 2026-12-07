# SPDX-License-Identifier: MIT
"""Receive the app's saved recovery plan through the existing USB SSH session."""
import base64
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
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


def acknowledge(session, identity, path):
    local = session.directory / "export-receipt.json"
    local.write_text(json.dumps({"requestID": identity, "path": str(path)}))
    staged = RECEIPT + "." + secrets.token_hex(12)
    try:
        session.sftp(f"put {ipad.sftp_path(local)} {staged}\nchmod 644 {staged}\nrename {staged} {RECEIPT}\n", timeout=15)
    except (OSError, subprocess.SubprocessError):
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
