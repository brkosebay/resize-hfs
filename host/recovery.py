#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Carry a Resize HFS partition plan between native RAM recovery, Linux recovery and iOS."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shlex
import stat
import struct
import subprocess
import sys
import tempfile
import time
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "device/ios9"))
from capture_headers import Remote, bind_pair, bounded_output
from mounted_providers import offline_providers
import ipad

BLOCK = 4096
CHUNK = 64 << 20
BACKUP = CHUNK - BLOCK
CHECKER = ROOT / ".build/ui/check-layout"
WORKER = ROOT / "recovery/linux_media.py"
PREFLIGHT_MAX_AGE = 10 * 60


def sha(data):
    return hashlib.sha256(data).hexdigest()


def document_sha(value):
    """Hash a parsed JSON document without depending on its whitespace."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return sha(encoded)


def worker_bytes():
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(WORKER, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("The Linux recovery worker must be a regular file.")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read((1 << 20) + 1)
        if not raw or len(raw) > 1 << 20:
            raise ValueError("The Linux recovery worker length is invalid.")
        raw.decode("utf-8")
        return raw
    finally:
        os.close(fd)


def decoded(value, size):
    data = base64.b64decode(value, validate=True)
    if len(data) != size:
        raise ValueError("Unexpected field size in recovery plan.")
    return data


def ticket_bytes(raw, checker=CHECKER):
    if len(raw) > 32768:
        raise ValueError("Oversized recovery plan.")
    plan = json.loads(raw)
    if (plan.get("kind"), plan.get("product"), plan.get("build")) != ("resize-hfs.recovery.v1", "iPad2,5", "13G36"):
        raise ValueError("Expected a P105 13G36 recovery plan exported by Resize HFS.")
    before, after = decoded(plan["before"], BLOCK), decoded(plan["after"], BLOCK)
    identity = decoded(plan["volumeIdentity"], 12)
    fields = ("filesystemBytes", "usedBytes", "blockBytes", "requestedBytes", "targetBytes")
    if any(type(plan[k]) != int or plan[k] < 0 for k in fields) or type(plan["replaceFollowing"]) != bool:
        raise ValueError("Invalid capacity or replacement choice.")
    if not checker.is_file():
        raise ValueError("Build the host layout checker with python3 App/package.py.")
    args = [str(plan[k]) for k in fields[:4]] + [plan["space"], str(int(plan["replaceFollowing"]))]
    result = subprocess.run([checker, *args], input=before + after, check=True, stdout=subprocess.PIPE)
    layout = json.loads(result.stdout)
    if layout["targetBytes"] != plan["targetBytes"]:
        raise ValueError("The approved byte count differs from the aligned target.")
    layout["planID"] = sha(b"resize-hfs/recovery/1\0" + before + after + identity +
                           struct.pack(">QQ", plan["filesystemBytes"], plan["targetBytes"]))
    return plan, layout


def ticket(path, checker=CHECKER):
    return ticket_bytes(path.read_bytes(), checker)


def persist(path, record, *, replace=False):
    # Publish the complete record in a single directory operation. Writes of a
    # new intent race on link(), which succeeds for only one submitter.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        json.dump(record, file, indent=2)
        file.write("\n")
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


def require_unmounted(remote, whole):
    output = remote.command("LC_ALL=C /sbin/mount", 64 * 1024, "Check RAM recovery mounts").decode("ascii")
    mounts = re.findall(r"^(\S+) on (\S+) \(", output, re.MULTILINE)
    if len(mounts) != len(output.strip().splitlines()) or not any(path == "/" for _, path in mounts):
        raise ValueError("Could not identify the recovery root and all mounts.")
    if any(re.fullmatch(r"/dev/r?" + re.escape(whole) + r"(?:s[0-9]+)*", dev) for dev, _ in mounts):
        raise ValueError("System and Data must be unmounted in native RAM recovery.")


def recovery_identity(remote):
    raw = remote.command(
        "/bin/cat /private/etc/p105-recovery-build.json",
        4096,
        "Native recovery identity",
    )
    try:
        marker = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("Native recovery identity is invalid.") from error
    required = {
        "schema": 1,
        "model": "iPad2,5",
        "build": "13G36",
        "internal_volumes_expected_unmounted": True,
        "root_device_expected": "/dev/md0",
        "ramdisk_bytes": 33_554_432,
    }
    if not isinstance(marker, dict) or any(marker.get(key) != value for key, value in required.items()):
        raise ValueError("Native recovery identity differs from the reviewed P105 image.")
    return marker


def fs_identity(h, expected, size, *, mounted=False):
    if len(h) != 512:
        raise ValueError("Incomplete HFS volume header.")
    attrs = struct.unpack_from(">I", h, 4)[0]
    block, blocks, free = struct.unpack_from(">III", h, 40)
    required = 0x40002000 if mounted else 0x40002100
    if (h[:4] != b"HX\0\5" or h[16:20] + h[104:112] != expected or
            block != BLOCK or blocks * block != size or free > blocks or
            attrs & required != required or attrs & 0x00008880):
        raise ValueError("HFSX identity, attributes or size differs from the reviewed volume.")


def offsets(before, size, provider):
    words = struct.unpack_from("<1024H", before, 0x800)
    # An LwVM logical chunk is stored at the physical index of its unique map cell.
    result = {}
    for offset in sorted({0, size-BLOCK, provider-BLOCK}):
        logical, inside = divmod(offset, CHUNK)
        word = 0x1000 | logical
        if words.count(word) != 1:
            raise ValueError("Data has an ambiguous physical metadata witness.")
        result[offset] = words.index(word) * CHUNK + inside
    return result


def size_before_table(plan, layout):
    if layout["dataAfter"] > layout["dataBefore"]:
        return plan["filesystemBytes"]
    return plan["targetBytes"]


def prove(remote, plan, layout):
    recovery_identity(remote)
    raw = remote.command("ioreg -a -l -p IOService -r -c IOMedia", 16 << 20, "Offline IOMedia inventory")
    before, identity = decoded(plan["before"], BLOCK), decoded(plan["volumeIdentity"], 12)
    system_uid = str(UUID(bytes=before[0x210:0x220]))
    data_uid = str(UUID(bytes=before[0x290:0x2a0]))
    providers = offline_providers(plistlib.loads(raw), system_uid, data_uid)
    whole, data = providers.whole, providers.data
    require_unmounted(remote, whole.bsd_name)
    def check_pair():
        primary, backup = remote.block(whole, 0), remote.block(whole, BACKUP)
        bind_pair(primary, backup, providers)
        if primary != before:
            raise ValueError("The native LwVM pair differs from the review.")
    check_pair()
    # Shrink must finish first. Growth beyond the current provider follows the table update.
    size = size_before_table(plan, layout)
    if data.provider_bytes != layout["dataBefore"] or size > layout["dataAfter"]:
        raise ValueError("The Data provider cannot preserve the verified HFS size.")
    windows = offsets(before, size, data.provider_bytes)
    def sample():
        witnesses = {}
        for offset, physical in windows.items():
            block = remote.block(data, offset)
            h = block[1024:1536] if offset == 0 else block[-1024:-512]
            fs_identity(h, identity, size)
            witnesses[str(physical)] = sha(remote.block(whole, physical))
        return witnesses
    witnesses = sample()
    # The kernel resolves the same registry-bound Data slice for fsck. -n leaves it read-only.
    fsck = bounded_output([*remote.ssh, "/sbin/fsck_hfs -f -n /dev/r" + data.bsd_name], 192 << 10,
                          "Read-only unmounted HFS check", timeout=1200)
    require_unmounted(remote, whole.bsd_name)
    check_pair()
    if sample() != witnesses:
        raise ValueError("Data changed across the native filesystem check.")
    return {"kind":"resize-hfs.offline-proof.v1", "planID":layout["planID"], "filesystemBytes":size,
            "anchors":witnesses, "fsckExit":0, "fsckOutput":fsck.decode(errors="replace"),
            "observedAt":int(time.time())}


def guarded_worker_source(worker, expected_identity, *, identity_path="/run/orchard/identity.json",
                          identity_uid=0):
    if (not isinstance(expected_identity, dict) or
            set(expected_identity) != {"profile", "ecid", "boot_id"} or
            expected_identity["profile"] != "p105ap" or
            type(expected_identity["ecid"]) is not int or
            not 0 < expected_identity["ecid"] < 2**64 or
            not isinstance(expected_identity["boot_id"], str) or
            str(UUID(expected_identity["boot_id"])) != expected_identity["boot_id"] or
            type(identity_uid) is not int or identity_uid < 0):
        raise ValueError("The Linux dispatch identity is invalid.")
    source = worker.decode("utf-8")
    return f'''import json as _identity_json
import os as _identity_os
import stat as _identity_stat
import uuid as _identity_uuid
def _identity_unique(pairs):
    result = {{}}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate identity key")
        result[key] = value
    return result
_identity_flags = _identity_os.O_RDONLY | getattr(_identity_os, "O_CLOEXEC", 0) | getattr(_identity_os, "O_NOFOLLOW", 0)
_identity_fd = _identity_os.open({identity_path!r}, _identity_flags)
with _identity_os.fdopen(_identity_fd, "rb") as _identity_stream:
    _identity_info = _identity_os.fstat(_identity_stream.fileno())
    _identity_raw = _identity_stream.read(4097)
if (not _identity_stat.S_ISREG(_identity_info.st_mode) or _identity_info.st_uid != {identity_uid!r} or
        _identity_stat.S_IMODE(_identity_info.st_mode) != 0o600 or not 0 < len(_identity_raw) <= 4096):
    raise ValueError("unsafe Linux recovery identity")
_identity = _identity_json.loads(_identity_raw, object_pairs_hook=_identity_unique)
_identity_expected = {expected_identity!r}
if (not isinstance(_identity, dict) or set(_identity) != {{"profile", "ecid", "boot_id"}} or
        _identity.get("profile") != "p105ap" or type(_identity.get("ecid")) is not int or
        not isinstance(_identity.get("boot_id"), str) or
        str(_identity_uuid.UUID(_identity["boot_id"])) != _identity["boot_id"] or
        _identity != _identity_expected):
    raise ValueError("Linux recovery identity changed before dispatch")
_worker_source = {source!r}
exec(compile(_worker_source, "resize-hfs-linux-media.py", "exec"), {{"__name__": "__main__"}})
'''


def run_linux(remote, plan, proof, action, worker=None, expected_identity=None):
    request = {k:plan[k] for k in ("before","after")}
    request.update(action=action, anchors=proof["anchors"] if proof else {})
    worker = worker_bytes() if worker is None else worker
    source = (guarded_worker_source(worker, expected_identity)
              if expected_identity is not None else worker.decode("utf-8"))
    command = "python3 -c " + shlex.quote(source)
    # Remote.ssh normally supplies -n. This call sends only our fixed JSON request on stdin.
    argv = [v if v != "-nT" else "-T" for v in remote.ssh]
    result = subprocess.run([*argv, command], input=json.dumps(request).encode(), check=True,
                            stdout=subprocess.PIPE, timeout=180)
    return json.loads(result.stdout)


def checked_proof(plan, layout, directory):
    proof = json.loads((directory / "offline-proof.json").read_bytes())
    size = size_before_table(plan, layout)
    expected = {str(p) for p in offsets(decoded(plan["before"],BLOCK),size,layout["dataBefore"]).values()}
    anchors = proof.get("anchors")
    if (proof.get("kind") != "resize-hfs.offline-proof.v1" or proof.get("planID") != layout["planID"] or
            proof.get("fsckExit") != 0 or proof.get("filesystemBytes") != size or
            not isinstance(anchors, dict) or set(anchors) != expected or
            any(not isinstance(h, str) or not re.fullmatch(r"[a-f0-9]{64}", h) for h in anchors.values())):
        raise ValueError("The offline proof differs from this recovery plan.")
    return proof


def checked_preflight_result(plan, result):
    if (not isinstance(result, dict) or result.get("pair") != "original" or
            result.get("witnessesMatch") is not True or
            result.get("headerSHA256") != [sha(decoded(plan["before"], BLOCK))]*2):
        raise ValueError("The Linux recovery preflight did not verify the original pair and native HFS witnesses.")
    return result


def preflight(remote, plan, layout, directory, worker=None):
    if (directory / "write-intent.json").exists():
        raise ValueError("A write was submitted for this plan. Read both copies with status.")
    worker = worker_bytes() if worker is None else worker
    proof = checked_proof(plan, layout, directory)
    result = checked_preflight_result(plan, run_linux(remote, plan, proof, "preflight", worker))
    observed = int(time.time())
    receipt = {
        "kind": "resize-hfs.linux-preflight.v1",
        "planID": layout["planID"],
        "planSHA256": document_sha(plan),
        "proofSHA256": document_sha(proof),
        "workerSHA256": sha(worker),
        "result": result,
        "observedAt": observed,
        "expiresAt": observed + PREFLIGHT_MAX_AGE,
    }
    persist(directory / "linux-preflight.json", receipt, replace=True)
    return receipt


def checked_preflight(plan, layout, proof, directory, worker=None):
    try:
        receipt = json.loads((directory / "linux-preflight.json").read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("Run a fresh Linux recovery preflight for this plan and native proof.") from error
    observed = receipt.get("observedAt")
    expires = receipt.get("expiresAt")
    now = int(time.time())
    worker = worker_bytes() if worker is None else worker
    if (receipt.get("kind") != "resize-hfs.linux-preflight.v1" or
            receipt.get("planID") != layout["planID"] or
            receipt.get("planSHA256") != document_sha(plan) or
            receipt.get("proofSHA256") != document_sha(proof) or
            receipt.get("workerSHA256") != sha(worker) or
            type(observed) is not int or type(expires) is not int or
            expires != observed + PREFLIGHT_MAX_AGE or not observed <= now <= expires):
        raise ValueError("Run a fresh Linux recovery preflight for this plan and native proof.")
    checked_preflight_result(plan, receipt.get("result"))
    return receipt


def admit_apply(plan, layout, directory, confirm, worker=None):
    intent = directory / "write-intent.json"
    if intent.exists():
        raise FileExistsError("A write intent already exists. Read both copies with status.")
    worker = worker_bytes() if worker is None else worker
    proof = checked_proof(plan, layout, directory)
    receipt = checked_preflight(plan, layout, proof, directory, worker)
    if confirm != layout["planID"]:
        raise ValueError("Use the exact plan ID from review to approve the offline write.")
    return proof, receipt, worker


def dispatch_apply(remote, plan, layout, directory, confirm, proof, receipt, worker,
                   expected_identity=None):
    intent = directory / "write-intent.json"
    persist(intent, {"plan":plan, "planID":confirm, "proof":proof, "preflight":receipt,
                     "submittedAt":int(time.time())})
    result = run_linux(remote, plan, proof, "apply", worker, expected_identity)
    if result.get("pair") != "proposed" or result.get("headerSHA256") != [sha(decoded(plan["after"],BLOCK))]*2:
        raise ValueError("The Linux readback differs from the approved pair. Use status.")
    persist(directory / "recovery-readback.json", result)
    return result


def apply(remote, plan, layout, directory, confirm):
    proof, receipt, worker = admit_apply(plan, layout, directory, confirm)
    return dispatch_apply(remote, plan, layout, directory, confirm, proof, receipt, worker)


def verify_mounted(session, plan, layout, directory):
    intent = json.loads((directory / "write-intent.json").read_bytes())
    proof = intent["proof"]
    if (intent.get("plan") != plan or intent.get("planID") != layout["planID"] or
            proof.get("planID") != layout["planID"] or proof.get("kind") != "resize-hfs.offline-proof.v1" or
            proof.get("fsckExit") != 0 or proof.get("filesystemBytes") != size_before_table(plan, layout)):
        raise ValueError("The saved native proof and write intent must match the exported plan.")
    def read(command):
        return session.command(ipad.UI_CLI + " " + command, capture_output=True).stdout
    report = json.loads(read("inspect"))
    target, provider = plan["targetBytes"], layout["dataAfter"]
    size = report["data"]["filesystemBytes"]
    if ((report.get("productType"), report.get("buildVersion")) != ("iPad2,5", "13G36") or
            report["data"]["providerBytes"] != provider or report["data"]["blockBytes"] != BLOCK or
            size not in (target, proof["filesystemBytes"])):
        raise ValueError("Mounted System or Data differs from the planned iPad layout.")
    after = decoded(plan["after"], BLOCK)
    raw = read("layout-headers")
    if len(raw) != 9728 or raw[:BLOCK] != after or raw[BLOCK:2*BLOCK] != after:
        raise ValueError("Both current physical headers must match the approved partition table.")
    identity = decoded(plan["volumeIdentity"], 12)
    for pos in (8192, 8704):
        fs_identity(raw[pos:pos+512], identity, size, mounted=True)
    result = {"planID":layout["planID"], "filesystemBytes":size, "providerBytes":provider,
              "filesystemAtTarget":size == target, "tableSHA256":sha(after)}
    if size == target:
        fs_identity(raw[9216:], identity, size, mounted=True)
    else:
        if provider != target or provider <= layout["dataBefore"] or size >= target:
            raise ValueError("The current HFS size differs from the committed layout.")
        operation = json.loads(read("session status"))
        prior = operation["planID"]
        if not ((prior == "" and operation["state"] == "no_request") or
                (re.fullmatch(r"[a-f0-9]{64}", prior) and operation["acknowledged"] is True)):
            raise ValueError("Review the current filesystem operation before approving grow-back.")
        # The checksum binds the expanded table, volume, source and previous operation.
        # The worker uses it only to grow into this newly exposed provider end.
        transition = b"resize-hfs/1/iPad2,5/13G36/Data/60701716480->42949672960\0"
        binding = sha(transition + after + identity)
        resize_id = sha(f"resize-hfs/2/{binding}/{prior}/{size}/{target}".encode())
        marker = session.directory / "expanded-plan"
        marker.write_text(resize_id)
        remote = "/private/var/root/.resize-hfs-expanded-" + secrets.token_hex(12)
        try:
            session.sftp(f"put {ipad.sftp_path(marker)} {remote}\nchmod 600 {remote}\n")
            session.command("/bin/mv -f " + remote + " /private/var/root/.resize-hfs-expanded-v1")
        finally:
            session.sftp(f"-rm {remote}\n")
        reviewed = json.loads(read("session plan " + str(target)))
        if reviewed.get("planID") != resize_id or reviewed.get("applyAvailable") is not True:
            raise ValueError("The mounted worker's grow plan differs from the verified expansion.")
        result["availableGrowPlanID"] = resize_id
    persist(directory / "mounted-readback.json", result, replace=True)
    return result


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path, help="ResizeHFS-Recovery.json exported from the app")
    parser.add_argument("--records", type=Path, default=ROOT/".local/recovery")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("review")
    verify = sub.add_parser("verify", help="check the committed layout on normal iOS over paired USB SSH")
    verify.add_argument("--udid", help="choose one connected iPad")
    for name, help_text in (("prove","native iOS RAM recovery"),
                            ("preflight","read-only P105 Linux recovery"),
                            ("apply","P105 Linux recovery"), ("status","P105 Linux recovery")):
        p = sub.add_parser(name)
        p.add_argument("--ssh-host", required=True, help="trusted SSH alias for " + help_text)
        p.add_argument("--ssh-config", type=Path)
        if name == "apply":
            p.add_argument("--confirm", required=True, metavar="PLAN_ID")
    args = parser.parse_args()
    plan, layout = ticket(args.plan)
    directory = args.records / layout["planID"]
    if args.action == "review":
        result = layout
    elif args.action == "verify":
        with ipad.connection(args.udid) as usb:
            result = verify_mounted(usb, plan, layout, directory)
    else:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        remote = Remote(args.ssh_host, config=args.ssh_config)
        if args.action == "prove":
            if (directory / "write-intent.json").exists():
                raise ValueError("A write was submitted for this plan. Read both copies with status.")
            result = prove(remote, plan, layout)
            persist(directory / "offline-proof.json", result, replace=True)
        elif args.action == "preflight":
            result = preflight(remote, plan, layout, directory)
        elif args.action == "apply":
            result = apply(remote, plan, layout, directory, args.confirm)
        else:
            result = run_linux(remote, plan, None, "inspect")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        sys.exit(f"resize-hfs recovery: {error}")
