# SPDX-License-Identifier: MIT
"""Contract tests for the Orchard external-driver protocol."""
from contextlib import ExitStack
import base64
import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import orchard_driver as driver


ECID = 0x123456789ABC
ECID_TEXT = "0x123456789abc"
PLAN_ID = "1" * 64
OTHER_PLAN_ID = "2" * 64
BOOT_ID = "12345678-1234-4234-8234-123456789abc"
DARWIN_IDENTITY = b'  | "unique-chip-id" = <bc9a785634120000>\n'
REAL_HANDLER = object()
IOS_WORKER = b"fixture start-bound identity-bound worker"
IOS_PACKAGE = b"fixture deb"
IOS_EVIDENCE = {"package": "ca.resize-hfs.app", "version": "0.1",
                "architecture": "iphoneos-arm", "package_sha256": hashlib.sha256(IOS_PACKAGE).hexdigest(),
                "worker_sha256": hashlib.sha256(IOS_WORKER).hexdigest(), "worker_bytes": len(IOS_WORKER)}
IOS_SNAPSHOT = (IOS_PACKAGE, IOS_EVIDENCE, IOS_WORKER)


def ios_operation(state, plan_id=PLAN_ID):
    if state == "no_request":
        return {"schemaVersion": 1, "state": state, "planID": "", "kernelErrno": 0,
                "workerPID": 0, "recordTime": 0, "acknowledged": False}
    return {"schemaVersion": 1, "protocol": 2, "state": state, "planID": plan_id,
            "workerPID": 0 if state == "mounted_resize_verified" else 123,
            "beforeBytes": 60_701_716_480, "targetBytes": 40 << 30,
            "observedBytes": 40 << 30, "stepBytes": 40 << 30,
            "recordTime": 123, "kernelErrno": 0, "canStop": False,
            "stopRequested": False, "acknowledged": False}


def linux_wire(*, profile="p105ap", ecid=ECID, boot_id=BOOT_ID, uid=0, mode=0o600,
               regular=True, record=None):
    value = record if record is not None else {
        "profile": profile, "ecid": ecid, "boot_id": boot_id,
    }
    content = bytes(value) if isinstance(value, (bytes, bytearray)) else json.dumps(
        value, sort_keys=True).encode()
    return json.dumps({"uid": uid, "mode": mode, "regular": regular,
                       "content_hex": content.hex()}, sort_keys=True).encode()


class DriverTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.records = self.root / "records"
        self.records.mkdir(mode=0o700)
        self.config = self.root / "ssh-config"
        self.config.write_text("Host test\n  HostName 127.0.0.1\n")
        self.ticket = self.root / "ticket.json"
        self.ticket.write_bytes(b'{"fixture":"original"}')
        state = patch.object(driver, "STATE_ROOT", self.root / "state")
        state.start()
        self.addCleanup(state.stop)

    def request(self, operation="status", **changes):
        request = {
            "protocol": 1,
            "operation": operation,
            "run_id": "run-1",
            "target": {"ecid": ECID_TEXT, "board": "p105", "product": "iPad2,5",
                       "build": "13G36", "capacity_bytes": 64_000_000_000},
            "records_directory": str(self.records),
        }
        if operation != "status":
            request["ssh"] = {"alias": "root@test", "config": str(self.config)}
        if operation in {"ios-prepare", "ios-collect-ticket"}:
            request["environment"] = "ios"
        if operation in {"ios-plan", "ios-shrink", "ios-collect-ticket"}:
            request["target_bytes"] = 40 << 30
        if operation in {"ios-shrink", "ios-collect-ticket", "linux-apply"}:
            request["plan_id"] = PLAN_ID
        if operation in {"native-prove", "linux-preflight", "linux-apply", "ios-verify"}:
            request["ticket"] = str(self.ticket)
        request.update(changes)
        return request

    @staticmethod
    def mutation_handler(outcome=None, error=None, before_gate=None, after_gate=None):
        def handler(request, gate):
            environment = "ios" if request["operation"] == "ios-shrink" else "linux"
            if environment == "ios":
                identity = {"environment": "ios", "source": "IODeviceTree:/chosen",
                            "ecid": ECID_TEXT}
            else:
                identity = {"environment": "linux", "source": "/run/orchard/identity.json",
                            "profile": "p105ap", "ecid": ECID_TEXT, "boot_id": BOOT_ID}
            request["_observed_identity"] = identity
            dispatch_identity = ({"mechanism": "resize-hfs-cli:session-start-bound",
                                  "expected_ecid": ECID_TEXT} if environment == "ios" else
                                 {"mechanism": "linux-worker-identity-guard", "profile": "p105ap",
                                  "ecid": ECID_TEXT, "boot_id": BOOT_ID})
            driver.bind_admission(
                request, evidence_sha256="a" * 64, dispatch_identity=dispatch_identity)
            if before_gate is not None:
                before_gate(request)
            gate()
            if after_gate is not None:
                after_gate(request)
            if error is not None:
                raise error
            return outcome or driver.Outcome({"planID": request["plan_id"]})
        return handler

    def run_one(self, request, handler=REAL_HANDLER, *, ticket_plan_id=None):
        output, errors = io.StringIO(), io.StringIO()
        with ExitStack() as stack:
            if request["operation"] == "ios-prepare":
                stack.enter_context(patch.object(
                    driver.ipad, "ui_package_evidence", return_value=IOS_SNAPSHOT))
            if handler is not REAL_HANDLER:
                stack.enter_context(patch.dict(driver.HANDLERS, {request["operation"]: handler}))
            if "ticket" in request:
                layout_id = ticket_plan_id or request.get("plan_id") or PLAN_ID
                stack.enter_context(patch.object(
                    driver.recovery, "ticket_bytes",
                    return_value=({"fixture": "parsed"}, {"planID": layout_id}),
                ))
            ok = driver.run_stream(io.StringIO(json.dumps(request) + "\n"), output, errors, 1)
        return ok, [json.loads(line) for line in output.getvalue().splitlines()], errors.getvalue()

    def test_status_refreshes_same_run_and_replaces_private_receipt(self):
        calls = []

        def handler(_request):
            calls.append(len(calls) + 1)
            return driver.Outcome({"sequence": calls[-1]})

        request = self.request()
        ok, first, errors = self.run_one(request, handler)
        self.assertTrue(ok)
        self.assertEqual(errors, "")
        ok, second, errors = self.run_one(request, handler)
        self.assertTrue(ok)
        self.assertEqual(errors, "")
        self.assertEqual(calls, [1, 2])
        self.assertEqual([event["status"] for event in second], ["running", "ok"])
        self.assertNotEqual(first[-1]["receipt_sha256"], second[-1]["receipt_sha256"])
        saved = next(self.records.glob("driver/*/run-1/status.terminal.json"))
        self.assertEqual(json.loads(saved.read_bytes())["result"], {"sequence": 2})
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        for parent in (saved.parent, saved.parent.parent, saved.parent.parent.parent):
            self.assertEqual(parent.stat().st_mode & 0o777, 0o700)

    def ios_status_session(self, operation):
        class Session:
            def bounded(self, command, _limit, _label, timeout=20):
                if command == driver.DARWIN_IDENTITY_COMMAND:
                    return DARWIN_IDENTITY
                if command == driver.ipad.UI_CLI + " inspect":
                    return json.dumps({"schemaVersion": 1, "scope": "mounted_geometry",
                                       "productType": "iPad2,5", "buildVersion": "13G36"}).encode()
                if command == driver.ipad.UI_CLI + " session status":
                    return json.dumps(operation).encode()
                raise AssertionError(command)

        manager = MagicMock()
        manager.__enter__.return_value = Session()
        manager.__exit__.return_value = False
        return manager

    def test_ios_status_normalizes_not_started_completed_and_inspection(self):
        cases = (("no_request", "not-started", True),
                 ("mounted_resize_verified", "completed", True),
                 ("running", "inspection-required", False))
        for index, (device_state, expected, succeeds) in enumerate(cases):
            with self.subTest(device_state=device_state):
                request = self.request(
                    run_id=f"status-state-{index}", environment="ios", plan_id=PLAN_ID,
                    ssh={"alias": "root@test", "config": str(self.config)})
                with patch.object(driver, "ios_session",
                                  return_value=self.ios_status_session(ios_operation(device_state))):
                    ok, events, errors = self.run_one(request)
                self.assertEqual(ok, succeeds)
                self.assertEqual(errors, "")
                terminal = events[-1]
                normalized = terminal["result"]["mutationStatus"]
                self.assertEqual(normalized["state"], expected)
                body = {key: value for key, value in normalized.items() if key != "receipt_sha256"}
                self.assertEqual(normalized["receipt_sha256"], driver.digest(body))
                self.assertRegex(normalized["observation_sha256"], r"^[0-9a-f]{64}$")
                self.assertEqual(
                    terminal["status"], "blocked-inspection" if not succeeds else "ok")

    def test_status_receipt_is_stable_for_the_same_completed_observation(self):
        request = self.request(
            run_id="stable-status", environment="ios", plan_id=PLAN_ID,
            ssh={"alias": "root@test", "config": str(self.config)})
        receipts = []
        for _ in range(2):
            with patch.object(driver, "ios_session", return_value=self.ios_status_session(
                    ios_operation("mounted_resize_verified"))):
                ok, events, errors = self.run_one(request)
            self.assertTrue(ok)
            self.assertEqual(errors, "")
            receipts.append(events[-1]["result"]["mutationStatus"]["receipt_sha256"])
        self.assertEqual(receipts[0], receipts[1])

    def test_status_requires_inspection_when_stable_intent_conflicts_with_no_request(self):
        shrink = self.request("ios-shrink")
        ok, _events, errors = self.run_one(shrink, self.mutation_handler())
        self.assertTrue(ok)
        self.assertEqual(errors, "")
        request = self.request(
            run_id="status-after-intent", environment="ios", plan_id=PLAN_ID,
            ssh={"alias": "root@test", "config": str(self.config)})
        with patch.object(driver, "ios_session",
                          return_value=self.ios_status_session(ios_operation("no_request"))):
            ok, events, errors = self.run_one(request)
        self.assertFalse(ok)
        self.assertEqual(errors, "")
        normalized = events[-1]["result"]["mutationStatus"]
        self.assertEqual(normalized["state"], "inspection-required")
        self.assertRegex(normalized["intent_receipt_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(normalized["terminal_receipt_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(normalized["issues"], [])

    def test_status_normalizes_malformed_stable_evidence_to_inspection(self):
        ledger = (driver.STATE_ROOT / ECID_TEXT.removeprefix("0x") /
                  "ios-shrink" / PLAN_ID)
        ledger.mkdir(mode=0o700, parents=True)
        intent = ledger / "intent.json"
        intent.write_bytes(b'{"truncated":')
        intent.chmod(0o600)
        request = self.request(
            run_id="status-malformed-intent", environment="ios", plan_id=PLAN_ID,
            ssh={"alias": "root@test", "config": str(self.config)})
        with patch.object(driver, "ios_session",
                          return_value=self.ios_status_session(ios_operation("no_request"))):
            ok, events, errors = self.run_one(request)
        self.assertFalse(ok)
        self.assertEqual(errors, "")
        normalized = events[-1]["result"]["mutationStatus"]
        self.assertEqual(normalized["state"], "inspection-required")
        self.assertEqual(normalized["issues"], ["invalid-stable-intent"])
        self.assertRegex(normalized["observation_sha256"], r"^[0-9a-f]{64}$")

    def test_linux_media_normalization_requires_exact_pair_hashes(self):
        before, after = b"a" * driver.recovery.BLOCK, b"b" * driver.recovery.BLOCK
        plan = {"before": base64.b64encode(before).decode(),
                "after": base64.b64encode(after).decode()}
        original = {"pair": "original", "headerSHA256": [hashlib.sha256(before).hexdigest()] * 2}
        proposed = {"pair": "proposed", "headerSHA256": [hashlib.sha256(after).hexdigest()] * 2}
        mixed = {"pair": "mixed", "headerSHA256": [original["headerSHA256"][0],
                                                     proposed["headerSHA256"][0]]}
        self.assertEqual(driver.linux_mutation_observation(plan, original), ("not-started", []))
        self.assertEqual(driver.linux_mutation_observation(plan, proposed), ("completed", []))
        self.assertEqual(driver.linux_mutation_observation(plan, mixed),
                         ("inspection-required", ["linux-media-needs-inspection"]))

    def test_linux_status_publishes_normalized_completed_receipt(self):
        before, after = b"a" * driver.recovery.BLOCK, b"b" * driver.recovery.BLOCK
        plan = {"before": base64.b64encode(before).decode(),
                "after": base64.b64encode(after).decode()}
        layout = {"planID": PLAN_ID}
        request = self.request(
            ticket=str(self.ticket), environment="linux",
            ssh={"alias": "root@test", "config": str(self.config)})
        validated = driver.validate_request(request, 1)
        media = {"pair": "proposed", "headerSHA256": [hashlib.sha256(after).hexdigest()] * 2}

        def identity(selected, _remote):
            value = {"environment": "linux", "source": "/run/orchard/identity.json",
                     "profile": "p105ap", "ecid": ECID_TEXT, "boot_id": BOOT_ID}
            selected["_observed_identity"] = value
            return value

        output, errors = io.StringIO(), io.StringIO()
        with patch.object(driver.recovery, "ticket_bytes", return_value=(plan, layout)), \
                patch.object(driver, "linux_identity", side_effect=identity), \
                patch.object(driver.recovery, "run_linux", return_value=media):
            ok = driver.execute(validated, output, errors)
        self.assertTrue(ok)
        self.assertEqual(errors.getvalue(), "")
        terminal = json.loads(output.getvalue().splitlines()[-1])
        normalized = terminal["result"]["mutationStatus"]
        self.assertEqual(normalized["state"], "completed")
        self.assertEqual(normalized["operation"], "linux-apply")
        self.assertEqual(normalized["plan_id"], PLAN_ID)
        self.assertRegex(normalized["receipt_sha256"], r"^[0-9a-f]{64}$")

    def test_local_status_with_a_ticket_requires_live_mutation_evidence(self):
        request = self.request(ticket=str(self.ticket), environment="local")
        ok, events, errors = self.run_one(request)
        self.assertFalse(ok)
        self.assertEqual(errors, "")
        terminal = events[-1]
        self.assertEqual(terminal["status"], "blocked-inspection")
        normalized = terminal["result"]["mutationStatus"]
        self.assertEqual(normalized["operation"], "linux-apply")
        self.assertEqual(normalized["state"], "inspection-required")

    def test_status_without_a_named_mutation_omits_mutation_receipt(self):
        ok, events, errors = self.run_one(self.request(environment="local"))
        self.assertTrue(ok)
        self.assertEqual(errors, "")
        self.assertNotIn("mutationStatus", events[-1]["result"])

    def test_ios_status_transport_failure_is_normalized_for_inspection(self):
        request = self.request(
            environment="ios", plan_id=PLAN_ID,
            ssh={"alias": "root@test", "config": str(self.config)})
        with patch.object(driver, "ios_session", side_effect=OSError("transport unavailable")):
            ok, events, errors = self.run_one(request)
        self.assertFalse(ok)
        self.assertEqual(errors, "")
        terminal = events[-1]
        self.assertEqual(terminal["status"], "blocked-inspection")
        normalized = terminal["result"]["mutationStatus"]
        self.assertEqual(normalized["state"], "inspection-required")
        self.assertEqual(normalized["issues"], ["ios-media-unavailable"])
        self.assertRegex(normalized["observation_sha256"], r"^[0-9a-f]{64}$")

    def test_linux_status_identity_failure_is_normalized_for_inspection(self):
        request = self.request(
            ticket=str(self.ticket), environment="linux",
            ssh={"alias": "root@test", "config": str(self.config)})
        with patch.object(driver, "linux_identity", side_effect=ValueError("identity unavailable")):
            ok, events, errors = self.run_one(request)
        self.assertFalse(ok)
        self.assertEqual(errors, "")
        terminal = events[-1]
        self.assertEqual(terminal["status"], "blocked-inspection")
        normalized = terminal["result"]["mutationStatus"]
        self.assertEqual(normalized["state"], "inspection-required")
        self.assertEqual(normalized["issues"], ["linux-media-unavailable"])
        self.assertRegex(normalized["observation_sha256"], r"^[0-9a-f]{64}$")

    def test_non_status_operation_keeps_valid_idempotent_receipt(self):
        request = self.request("ios-plan")
        outcome = driver.Outcome({"planID": OTHER_PLAN_ID})
        ok, first, _ = self.run_one(request, lambda _: outcome)
        self.assertTrue(ok)
        ok, repeated, _ = self.run_one(request, lambda _: self.fail("handler reran"))
        self.assertTrue(ok)
        self.assertEqual(repeated, [first[-1]])

    def test_every_operation_has_a_versioned_dispatch(self):
        for index, operation in enumerate(sorted(driver.OPERATIONS)):
            with self.subTest(operation=operation):
                request = self.request(operation, run_id=f"run-{index + 10}")
                result = {"planID": request.get("plan_id", OTHER_PLAN_ID), "operation": operation}
                outcome = driver.Outcome(result)
                handler = (self.mutation_handler(outcome) if operation in driver.MUTATIONS
                           else lambda _, outcome=outcome: outcome)
                ok, events, errors = self.run_one(request, handler)
                self.assertTrue(ok)
                self.assertEqual(errors, "")
                terminal = events[-1]
                self.assertEqual(terminal["kind"], "resize-hfs.driver.terminal.v1")
                self.assertEqual(terminal["operation"], operation)
                self.assertEqual(terminal["mutation_count"], int(operation in driver.MUTATIONS))

    def test_mutation_uncertainty_replays_stable_block_without_dispatch(self):
        request = self.request("linux-apply")
        handler = self.mutation_handler(error=driver.InspectionRequired("reply lost"))
        ok, events, errors = self.run_one(request, handler)
        self.assertFalse(ok)
        self.assertIn("reply lost", errors)
        terminal = events[-1]
        self.assertEqual(terminal["status"], "blocked-inspection")
        self.assertEqual(terminal["dispatch_state"], "possible")
        self.assertEqual(terminal["mutation_count"], 1)
        ok, repeated, _ = self.run_one(
            request, self.mutation_handler(after_gate=lambda _: self.fail("mutation replayed")))
        self.assertFalse(ok)
        self.assertEqual(len(repeated), 1)
        self.assertEqual(repeated[0]["status"], "blocked-inspection")
        self.assertEqual(repeated[0]["dispatch_state"], "replayed")

    def test_mutation_ledger_survives_records_root_and_run_id_changes(self):
        calls = []
        handler = self.mutation_handler(after_gate=lambda _: calls.append("dispatch"))
        first = self.request("ios-shrink")
        ok, events, _ = self.run_one(first, handler)
        self.assertTrue(ok)
        ledger_receipt = events[-1]["receipt_sha256"]
        second = self.request("ios-shrink", records_directory=str(self.root / "records-two"))
        ok, replay, _ = self.run_one(second, handler)
        self.assertTrue(ok)
        self.assertEqual(replay[-1]["dispatch_state"], "replayed")
        self.assertEqual(replay[-1]["result"]["ledger_receipt_sha256"], ledger_receipt)
        third = self.request("ios-shrink", run_id="another-run",
                             records_directory=str(self.root / "records-three"))
        ok, replay, _ = self.run_one(third, handler)
        self.assertTrue(ok)
        self.assertEqual(replay[-1]["dispatch_state"], "replayed")
        self.assertEqual(calls, ["dispatch"])

    def test_request_schema_rejects_credentials_target_drift_and_unsafe_config(self):
        unsafe = self.root / "unsafe-config"
        unsafe.write_text("Host test\n")
        unsafe.chmod(0o666)
        for changed in (
                {"password": "do-not-store"},
                {"target": {**self.request()["target"], "board": "n42"}},
                {"target": {**self.request()["target"], "ecid": "0123456789abc"}},
                {"target": {**self.request()["target"], "ecid": "0x0123456789abc"}},
                {"target": {**self.request()["target"], "capacity_bytes": 42_949_672_960}},
                {"records_directory": "relative"},
                {"protocol": 2},
                {"ssh": {"alias": "root:embedded@test", "config": str(self.config)}},
                {"ssh": {"alias": "root@test"}},
                {"ssh": {"alias": "root@test", "config": str(unsafe)}},
                {"ssh": {"alias": "root@test", "config": str(self.config),
                         "nested": {"api_token": "value"}}}):
            with self.subTest(changed=changed):
                request = {**self.request("ios-plan"), **changed}
                ok, events, errors = self.run_one(request)
                self.assertFalse(ok)
                self.assertEqual(events[-1]["status"], "failed")
                self.assertNotEqual(errors, "")
        for path in self.records.rglob("*.json"):
            self.assertNotIn("do-not-store", path.read_text())

    def test_ssh_config_rejects_include_and_match_equals_forms(self):
        for directive in ("Include=/tmp/other", "Match=exec true"):
            with self.subTest(directive=directive):
                self.config.write_text(directive + "\nHost test\n  HostName 127.0.0.1\n")
                ok, events, errors = self.run_one(self.request("ios-plan"))
                self.assertFalse(ok)
                self.assertEqual(events[-1]["phase"], "request")
                self.assertIn(directive.split("=", 1)[0].lower(), errors.lower())

    def test_mutation_uses_frozen_ssh_config_after_source_changes(self):
        original = self.config.read_bytes()
        request = driver.validate_request(self.request("ios-shrink"), 1)
        seen = []

        def before_gate(current):
            self.config.write_text("Host test\n  HostName 203.0.113.9\n")
            frozen = Path(driver.transport_config(current))
            seen.append((frozen, frozen.read_bytes()))

        output, errors = io.StringIO(), io.StringIO()
        handler = self.mutation_handler(before_gate=before_gate)
        with patch.dict(driver.HANDLERS, {"ios-shrink": handler}):
            ok = driver.execute(request, output, errors)
        self.assertTrue(ok)
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(seen[0][1], original)
        self.assertNotEqual(seen[0][0], self.config)
        self.assertEqual(hashlib.sha256(original).hexdigest(), request["_ssh_config_sha256"])

    def test_json_lines_processes_multiple_safe_requests(self):
        first = self.request(run_id="one")
        second = self.request(run_id="two")
        output, errors = io.StringIO(), io.StringIO()
        with patch.dict(driver.HANDLERS, {"status": lambda _: driver.Outcome({"records": {}})}):
            ok = driver.run_stream(io.StringIO(json.dumps(first) + "\n" + json.dumps(second) + "\n"),
                                   output, errors, 1)
        self.assertTrue(ok)
        self.assertEqual(errors.getvalue(), "")
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([event["run_id"] for event in events if event["status"] == "ok"],
                         ["one", "two"])

    def test_real_ios_async_reply_reaches_collect_ticket(self):
        request = self.request("ios-shrink")
        commands = []

        class Session:
            def command(self, command, **_kwargs):
                commands.append(command)
                if command == driver.DARWIN_IDENTITY_COMMAND:
                    raw = DARWIN_IDENTITY
                elif command.endswith(" inspect"):
                    raw = json.dumps(
                        {"productType": "iPad2,5", "buildVersion": "13G36"}).encode()
                elif command.endswith(" session plan 42949672960"):
                    raw = json.dumps({"planID": PLAN_ID, "targetBytes": 40 << 30}).encode()
                elif command.endswith(
                        " session start-bound 42949672960 " + PLAN_ID + " 123456789abc"):
                    self_case.assertEqual(len(list(driver.STATE_ROOT.rglob("intent.json"))), 1)
                    raw = json.dumps(
                        {"schemaVersion": 1, "state": "submitted", "planID": PLAN_ID}).encode()
                else:
                    raise AssertionError(command)
                return SimpleNamespace(stdout=raw)

        self_case = self
        manager = MagicMock()
        manager.__enter__.return_value = Session()
        manager.__exit__.return_value = False
        with patch.object(driver, "ios_session", return_value=manager):
            ok, events, errors = self.run_one(request)
        self.assertTrue(ok)
        self.assertEqual(errors, "")
        self.assertEqual(events[-1]["status"], "needs-action")
        self.assertEqual(events[-1]["needs_action"], "collect-ticket")
        self.assertEqual(events[-1]["mutation_count"], 1)
        self.assertEqual(
            commands[-1], driver.ipad.UI_CLI +
            " session start-bound 42949672960 " + PLAN_ID + " 123456789abc")
        intent = json.loads(next(driver.STATE_ROOT.rglob("intent.json")).read_bytes())
        self.assertEqual(
            intent["admission"]["dispatch_identity"],
            {"mechanism": "resize-hfs-cli:session-start-bound", "expected_ecid": ECID_TEXT})

    def test_ios_prepare_binds_package_worker_and_live_identity(self):
        request = self.request("ios-prepare")
        prepared = {"kind": "resize-hfs.ios-prepare.v1", "schema": 1,
                    "action": "already-current", "package": "ca.resize-hfs.app",
                    "version": "0.1", "architecture": "iphoneos-arm",
                    "workerBytes": len(IOS_WORKER),
                    "packageSHA256": IOS_EVIDENCE["package_sha256"],
                    "installedNativeHelperSHA256": IOS_EVIDENCE["worker_sha256"],
                    "protocolWorkerSHA256": IOS_EVIDENCE["worker_sha256"]}
        commands = []

        class Session:
            def bounded(self, command, limit, operation, timeout=20):
                commands.append((command, limit, operation, timeout))
                if command == driver.DARWIN_IDENTITY_COMMAND:
                    return DARWIN_IDENTITY
                if command == "/usr/sbin/sysctl -n hw.machine kern.osversion":
                    return b"iPad2,5\n13G36\n"
                if command.endswith(" identity-bound 123456789abc"):
                    return json.dumps({"schemaVersion": 1, "scope": "device_identity",
                                       "productType": "iPad2,5", "buildVersion": "13G36",
                                       "ecid": ECID_TEXT}).encode()
                if command.endswith(" inspect"):
                    return json.dumps({"schemaVersion": 1, "scope": "mounted_geometry",
                                       "productType": "iPad2,5", "buildVersion": "13G36"}).encode()
                raise AssertionError(command)

        manager = MagicMock()
        session = Session()
        manager.__enter__.return_value = session
        manager.__exit__.return_value = False
        with patch.object(driver, "ios_session", return_value=manager), \
                patch.object(driver.ipad, "prepare_ui_package", return_value=prepared) as prepare:
            ok, events, errors = self.run_one(request)
        self.assertTrue(ok)
        self.assertEqual(errors, "")
        prepare.assert_called_once_with(session, ECID_TEXT, snapshot=IOS_SNAPSHOT)
        result = events[-1]["result"]
        self.assertEqual(result["packageSHA256"], IOS_EVIDENCE["package_sha256"])
        self.assertEqual(result["protocolWorkerSHA256"], IOS_EVIDENCE["worker_sha256"])
        self.assertEqual(result["installedNativeHelperSHA256"], IOS_EVIDENCE["worker_sha256"])
        self.assertEqual(result["identity"]["ecid"], ECID_TEXT)
        self.assertRegex(result["inspectionSHA256"], r"^[0-9a-f]{64}$")
        terminal = next(self.records.rglob("ios-prepare.terminal.json"))
        saved = json.loads(terminal.read_bytes())
        self.assertEqual(saved["result"], result)
        self.assertEqual(len(commands), 4)

    def test_ios_prepare_rejects_wrong_identity_before_install(self):
        with patch.object(driver.ipad, "ui_package_evidence", return_value=IOS_SNAPSHOT):
            request = driver.validate_request(self.request("ios-prepare"), 1)

        class Session:
            def bounded(self, command, _limit, _operation, timeout=20):
                if command == driver.DARWIN_IDENTITY_COMMAND:
                    return b'"unique-chip-id" = <bd9a785634120000>\n'
                raise AssertionError(command)

        manager = MagicMock()
        manager.__enter__.return_value = Session()
        manager.__exit__.return_value = False
        with patch.object(driver, "ios_session", return_value=manager), \
                patch.object(driver.ipad, "prepare_ui_package") as prepare, \
                self.assertRaises(driver.ProtocolError):
            driver.ios_prepare(request)
        prepare.assert_not_called()

    def test_ios_collect_ticket_refreshes_same_run_and_acknowledges_after_save(self):
        request = self.request("ios-collect-ticket")
        identity = {"schemaVersion": 1, "scope": "device_identity", "productType": "iPad2,5",
                    "buildVersion": "13G36", "ecid": ECID_TEXT}
        operation = {"schemaVersion": 1, "state": "mounted_resize_verified", "planID": PLAN_ID}
        ticket = {"kind": "resize-hfs.recovery.v1", "product": "iPad2,5", "build": "13G36"}
        plan_path = self.records / OTHER_PLAN_ID / "ResizeHFS-Recovery.json"
        saved = {"request_id": "b281f257-42fe-405c-b9b9-bb597a35c5a0", "path": plan_path,
                 "ticket_sha256": "3" * 64, "layout": {"planID": OTHER_PLAN_ID},
                 "ticket": ticket}

        class Session:
            directory = self.records
            def bounded(self, command, _limit, _operation, timeout=20):
                if command == driver.DARWIN_IDENTITY_COMMAND:
                    return DARWIN_IDENTITY
                if command == "/usr/sbin/sysctl -n hw.machine kern.osversion":
                    return b"iPad2,5\n13G36\n"
                raise AssertionError(command)

        manager = MagicMock()
        session = Session()
        manager.__enter__.return_value = session
        manager.__exit__.return_value = False
        calls = []
        with patch.object(driver, "ios_session", return_value=manager), \
                patch.object(driver.recovery_export, "receive_export",
                             side_effect=[(None, identity, operation), (b"export", identity, operation)]) as receive, \
                patch.object(driver.recovery_export, "save_driver_export",
                             side_effect=lambda *args: calls.append("save") or saved), \
                patch.object(driver.recovery_export, "acknowledge",
                             side_effect=lambda *args, **kwargs: calls.append("ack")) as acknowledge:
            first_ok, first_events, first_errors = self.run_one(request)
            second_ok, second_events, second_errors = self.run_one(request)
        self.assertTrue(first_ok)
        self.assertTrue(second_ok)
        self.assertEqual(first_errors + second_errors, "")
        self.assertEqual(first_events[-1]["status"], "needs-action")
        self.assertEqual(first_events[-1]["needs_action"], "export-ticket")
        self.assertEqual(second_events[-1]["status"], "ok")
        result = second_events[-1]["result"]
        self.assertEqual(result["path"], str(plan_path))
        self.assertEqual(result["ticketSHA256"], "3" * 64)
        self.assertEqual(result["recoveryPlanID"], OTHER_PLAN_ID)
        self.assertEqual(result["ticketKind"], "resize-hfs.recovery.v1")
        self.assertEqual((result["product"], result["build"]), ("iPad2,5", "13G36"))
        self.assertEqual(calls, ["save", "ack"])
        self.assertEqual(receive.call_count, 2)
        acknowledge.assert_called_once_with(
            session, saved["request_id"], plan_path, evidence=saved, target_ecid=ECID_TEXT)
        terminal = json.loads(next(self.records.rglob("ios-collect-ticket.terminal.json")).read_bytes())
        self.assertEqual(terminal["status"], "ok")
        self.assertEqual(terminal["result"], result)

    def test_ios_collect_ticket_does_not_acknowledge_a_persistence_failure(self):
        request = self.request("ios-collect-ticket")
        identity = {"schemaVersion": 1, "scope": "device_identity", "productType": "iPad2,5",
                    "buildVersion": "13G36", "ecid": ECID_TEXT}
        operation = {"schemaVersion": 1, "state": "running", "planID": PLAN_ID}

        class Session:
            def bounded(self, command, _limit, _operation, timeout=20):
                if command == driver.DARWIN_IDENTITY_COMMAND:
                    return DARWIN_IDENTITY
                if command == "/usr/sbin/sysctl -n hw.machine kern.osversion":
                    return b"iPad2,5\n13G36\n"
                raise AssertionError(command)

        manager = MagicMock()
        manager.__enter__.return_value = Session()
        manager.__exit__.return_value = False
        with patch.object(driver, "ios_session", return_value=manager), \
                patch.object(driver.recovery_export, "receive_export",
                             return_value=(b"export", identity, operation)), \
                patch.object(driver.recovery_export, "save_driver_export",
                             side_effect=OSError("injected persistence failure")), \
                patch.object(driver.recovery_export, "acknowledge") as acknowledge:
            ok, events, errors = self.run_one(request)
        self.assertFalse(ok)
        self.assertIn("injected persistence failure", errors)
        self.assertEqual(events[-1]["status"], "failed")
        self.assertEqual(events[-1]["mutation_count"], 0)
        acknowledge.assert_not_called()

    def test_ticket_plan_rejection_happens_before_intent_or_ios_session(self):
        request = self.request("ios-shrink", ticket=str(self.ticket))
        with patch.object(driver, "ios_session") as session:
            ok, events, errors = self.run_one(request, ticket_plan_id=OTHER_PLAN_ID)
        self.assertFalse(ok)
        self.assertIn("differs from the recovery ticket", errors)
        terminal = events[-1]
        self.assertEqual(terminal["operation"], "ios-shrink")
        self.assertEqual(terminal["target"], request["target"])
        self.assertEqual(terminal["mutation_count"], 0)
        self.assertEqual(terminal["dispatch_state"], "not-started")
        session.assert_not_called()
        self.assertEqual(list(driver.STATE_ROOT.rglob("intent.json")), [])

    def test_ticket_replacement_after_validation_uses_frozen_descriptor_bytes(self):
        original = self.ticket.read_bytes()
        request = driver.validate_request(self.request("linux-apply"), 1)
        replacement = self.root / "replacement.json"
        replacement.write_bytes(b'{"fixture":"replacement"}')
        replacement.replace(self.ticket)
        captured = []

        def parse(raw):
            captured.append(raw)
            return {"fixture": "parsed"}, {"planID": PLAN_ID}

        with patch.object(driver.recovery, "ticket_bytes", side_effect=parse):
            driver.ticket_context(request)
        self.assertEqual(captured, [original])
        self.assertEqual(request["_ticket_sha256"], hashlib.sha256(original).hexdigest())

    def test_ios_identity_wrong_or_missing_blocks_before_gate(self):
        for raw in (b'', b'  "unique-chip-id" = <bd9a785634120000>\n'):
            with self.subTest(raw=raw):
                request = driver.validate_request(self.request("ios-shrink"), 1)

                class Session:
                    def command(self, command, **_kwargs):
                        if command == driver.DARWIN_IDENTITY_COMMAND:
                            return SimpleNamespace(stdout=raw)
                        if command.endswith(" inspect"):
                            value = {"productType": "iPad2,5", "buildVersion": "13G36"}
                            return SimpleNamespace(stdout=json.dumps(value).encode())
                        raise AssertionError(command)

                manager = MagicMock()
                manager.__enter__.return_value = Session()
                manager.__exit__.return_value = False
                gate = MagicMock()
                with patch.object(driver, "ios_session", return_value=manager), \
                        self.assertRaises(driver.ProtocolError):
                    driver.ios_shrink(request, gate)
                gate.assert_not_called()

    def test_native_identity_wrong_or_missing_blocks_proof(self):
        for raw in (b'', b'  "unique-chip-id" = <bd9a785634120000>\n'):
            with self.subTest(raw=raw):
                request = driver.validate_request(self.request("native-prove"), 1)
                remote = MagicMock()
                remote.command.return_value = raw
                with patch.object(driver.recovery, "ticket_bytes",
                                  return_value=({}, {"planID": PLAN_ID})), \
                        patch.object(driver, "remote_for", return_value=remote), \
                        patch.object(driver.recovery, "prove") as prove, \
                        self.assertRaises(driver.ProtocolError):
                    driver.native_prove(request)
                prove.assert_not_called()

    def test_linux_identity_wrong_or_missing_blocks_apply_admission(self):
        for raw in (b'', linux_wire(ecid=ECID + 1)):
            with self.subTest(raw=raw):
                request = driver.validate_request(self.request("linux-apply"), 1)
                remote = MagicMock()
                remote.command.return_value = raw
                gate = MagicMock()
                with patch.object(driver.recovery, "ticket_bytes",
                                  return_value=({}, {"planID": PLAN_ID})), \
                        patch.object(driver, "remote_for", return_value=remote), \
                        patch.object(driver.recovery, "admit_apply") as admit, \
                        self.assertRaises(driver.ProtocolError):
                    driver.linux_apply(request, gate)
                admit.assert_not_called()
                gate.assert_not_called()

    def test_identity_parsers_require_one_exact_unit_bound_record(self):
        request = {"target": self.request()["target"]}
        self.assertEqual(driver.checked_darwin_ecid(request, DARWIN_IDENTITY, "ios")["ecid"],
                         ECID_TEXT)
        for raw in (
                DARWIN_IDENTITY + b'  "unique-chip-id" = <bc9a785634120000>\n',
                DARWIN_IDENTITY + b'  "unique-chip-id" = <bc9a78>\n',
                b'prefix "unique-chip-id" = <bc9a785634120000> suffix\n',
                b'  "unique-chip-id" = <bc9a78>\n'):
            with self.subTest(raw=raw), self.assertRaises(driver.ProtocolError):
                driver.checked_darwin_ecid({"target": self.request()["target"]}, raw, "ios")

        remote = MagicMock()
        remote.command.return_value = linux_wire()
        identity = driver.linux_identity({"target": self.request()["target"]}, remote)
        self.assertEqual(identity["profile"], "p105ap")
        duplicate = (b'{"profile":"p105ap","ecid":20015998343868,"ecid":20015998343868,'
                     b'"boot_id":"12345678-1234-4234-8234-123456789abc"}')
        invalid = (
            linux_wire(record=duplicate),
            linux_wire(record={"profile": "p105ap", "ecid": ECID, "boot_id": BOOT_ID,
                               "extra": 1}),
            linux_wire(profile="p105"),
            linux_wire(boot_id=BOOT_ID.upper()),
            linux_wire(uid=501),
            linux_wire(mode=0o644),
            linux_wire(regular=False),
        )
        for raw in invalid:
            with self.subTest(raw=raw):
                remote.command.return_value = raw
                with self.assertRaises(driver.ProtocolError):
                    driver.linux_identity({"target": self.request()["target"]}, remote)

    def test_intent_write_failure_prevents_dispatch_and_stays_plan_bound(self):
        request = self.request("linux-apply")
        dispatched = []
        handler = self.mutation_handler(after_gate=lambda _: dispatched.append(True))
        persist = driver.recovery.persist

        def fail_intent(path, record, *, replace=False):
            if path.name == "intent.json" and driver.STATE_ROOT in path.parents:
                raise OSError("injected intent failure")
            return persist(path, record, replace=replace)

        with patch.object(driver.recovery, "persist", side_effect=fail_intent):
            ok, events, errors = self.run_one(request, handler)
        self.assertFalse(ok)
        self.assertEqual(dispatched, [])
        self.assertIn("intent persistence failed", errors.lower())
        terminal = events[-1]
        self.assertEqual(terminal["operation"], "linux-apply")
        self.assertEqual(terminal["target"], request["target"])
        self.assertEqual(terminal["status"], "blocked-inspection")
        self.assertEqual(terminal["mutation_count"], 0)
        self.assertEqual(terminal["dispatch_state"], "not-started")

    def test_intent_publish_with_lost_fsync_blocks_as_possible(self):
        request = self.request("linux-apply")
        dispatched = []
        handler = self.mutation_handler(after_gate=lambda _: dispatched.append(True))
        persist = driver.recovery.persist

        def publish_then_fail(path, record, *, replace=False):
            result = persist(path, record, replace=replace)
            if path.name == "intent.json" and driver.STATE_ROOT in path.parents:
                raise OSError("injected post-publish failure")
            return result

        with patch.object(driver.recovery, "persist", side_effect=publish_then_fail):
            ok, events, errors = self.run_one(request, handler)
        self.assertFalse(ok)
        self.assertEqual(dispatched, [])
        self.assertIn("intent persistence failed", errors.lower())
        self.assertEqual(events[-1]["mutation_count"], 1)
        self.assertEqual(events[-1]["dispatch_state"], "possible")
        self.assertRegex(events[-1]["intent_receipt_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(len(list(driver.STATE_ROOT.rglob("intent.json"))), 1)

    def test_replay_validates_current_ticket_before_returning_saved_result(self):
        request = self.request("linux-apply")
        calls = []
        handler = self.mutation_handler(after_gate=lambda _: calls.append("dispatch"))
        ok, _events, _errors = self.run_one(request, handler)
        self.assertTrue(ok)

        replay = self.request("linux-apply", run_id="other-run",
                              records_directory=str(self.root / "other-records"))
        ok, events, errors = self.run_one(replay, handler, ticket_plan_id=OTHER_PLAN_ID)
        self.assertFalse(ok)
        self.assertIn("differs from the recovery ticket", errors)
        self.assertEqual(events[-1]["status"], "blocked-inspection")
        self.assertEqual(events[-1]["mutation_count"], 1)
        self.assertEqual(events[-1]["dispatch_state"], "possible")
        self.assertEqual(calls, ["dispatch"])

    def test_terminal_write_failure_after_dispatch_emits_complete_block(self):
        request = self.request("linux-apply")
        dispatched = []
        handler = self.mutation_handler(after_gate=lambda _: dispatched.append(True))
        persist = driver.recovery.persist

        def fail_terminal(path, record, *, replace=False):
            if path.name == "terminal.json" and driver.STATE_ROOT in path.parents:
                raise OSError("injected terminal failure")
            return persist(path, record, replace=replace)

        with patch.object(driver.recovery, "persist", side_effect=fail_terminal):
            ok, events, errors = self.run_one(request, handler)
        self.assertFalse(ok)
        self.assertEqual(dispatched, [True])
        self.assertIn("terminal persistence failed", errors.lower())
        terminal = events[-1]
        self.assertEqual(terminal["operation"], "linux-apply")
        self.assertEqual(terminal["target"], request["target"])
        self.assertEqual(terminal["status"], "blocked-inspection")
        self.assertEqual(terminal["mutation_count"], 1)
        self.assertEqual(terminal["dispatch_state"], "possible")
        self.assertEqual(terminal["result"], {"planID": PLAN_ID})
        saved = next(self.records.rglob("linux-apply.terminal.json"))
        self.assertEqual(json.loads(saved.read_bytes()), terminal)

    def test_concurrent_status_keeps_the_newest_serial_observation(self):
        request = self.request()
        first_entered = threading.Event()
        release_first = threading.Event()
        second_attempted = threading.Event()
        second_entered = threading.Event()
        call_lock = threading.Lock()
        calls = []
        outputs = [io.StringIO(), io.StringIO()]

        def handler(_request):
            with call_lock:
                sequence = len(calls) + 1
                calls.append(sequence)
            if sequence == 1:
                first_entered.set()
                self.assertTrue(release_first.wait(2))
            else:
                second_entered.set()
            return driver.Outcome({"sequence": sequence})

        def run(index):
            if index == 1:
                self.assertTrue(first_entered.wait(2))
                second_attempted.set()
            validated = driver.validate_request(dict(request), 1)
            driver.execute(validated, outputs[index], io.StringIO())

        threads = [threading.Thread(target=run, args=(index,)) for index in range(2)]
        with patch.dict(driver.HANDLERS, {"status": handler}):
            threads[0].start()
            self.assertTrue(first_entered.wait(2))
            threads[1].start()
            self.assertTrue(second_attempted.wait(2))
            time.sleep(0.05)
            self.assertFalse(second_entered.is_set())
            release_first.set()
            for thread in threads:
                thread.join(2)
                self.assertFalse(thread.is_alive())
        self.assertEqual(calls, [1, 2])
        saved = next(self.records.rglob("status.terminal.json"))
        self.assertEqual(json.loads(saved.read_bytes())["result"], {"sequence": 2})

    def test_concurrent_mutation_loser_cannot_replace_success(self):
        request = self.request("ios-shrink")
        barrier = threading.Barrier(2)
        loser_failed = threading.Event()
        stable_saved = threading.Event()
        calls = []
        outputs = [io.StringIO(), io.StringIO()]
        real_persist = driver.recovery.persist

        def raced_persist(path, record, *, replace=False):
            try:
                result = real_persist(path, record, replace=replace)
            except FileExistsError:
                if path.name == "intent.json" and driver.STATE_ROOT in path.parents:
                    loser_failed.set()
                    self.assertTrue(stable_saved.wait(2))
                raise
            if path.name == "terminal.json" and driver.STATE_ROOT in path.parents:
                stable_saved.set()
            return result

        def handler(current, gate):
            current["_observed_identity"] = {
                "environment": "ios", "source": "IODeviceTree:/chosen", "ecid": ECID_TEXT}
            driver.bind_admission(
                current, evidence_sha256="a" * 64,
                dispatch_identity={"mechanism": "resize-hfs-cli:session-start-bound",
                                   "expected_ecid": ECID_TEXT})
            barrier.wait(2)
            gate()
            self.assertTrue(loser_failed.wait(2))
            calls.append("dispatch")
            return driver.Outcome({"planID": PLAN_ID})

        def run(index):
            validated = driver.validate_request(dict(request), 1)
            driver.execute(validated, outputs[index], io.StringIO())

        threads = [threading.Thread(target=run, args=(index,)) for index in range(2)]
        with patch.dict(driver.HANDLERS, {"ios-shrink": handler}), \
                patch.object(driver.recovery, "persist", side_effect=raced_persist):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(3)
                self.assertFalse(thread.is_alive())
        self.assertEqual(calls, ["dispatch"])
        caller = json.loads(next(self.records.rglob("ios-shrink.terminal.json")).read_bytes())
        ledger = json.loads(next(driver.STATE_ROOT.rglob("terminal.json")).read_bytes())
        self.assertEqual((caller["status"], caller["dispatch_state"]), ("ok", "reported"))
        self.assertEqual(caller, ledger)

    def test_caller_and_plan_directories_are_durable_and_private(self):
        synced = []
        real_fsync = driver.fsync_directory

        def record_fsync(path):
            synced.append(Path(path))
            return real_fsync(path)

        with patch.object(driver, "fsync_directory", side_effect=record_fsync):
            ok, _events, _errors = self.run_one(
                self.request(), lambda _: driver.Outcome({"records": {}}))
            self.assertTrue(ok)
            request = driver.validate_request(self.request("native-prove"), 1)
            with patch.object(driver.recovery, "ticket_bytes",
                              return_value=({}, {"planID": PLAN_ID})):
                driver.ticket_context(request)
        caller = self.records / "driver" / ECID_TEXT.removeprefix("0x") / "run-1"
        plan = self.records / PLAN_ID
        self.assertTrue({caller.parent.parent, caller.parent, caller, plan}.issubset(set(synced)))
        for directory in (caller.parent.parent, caller.parent, caller, plan):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

        unsafe = self.root / "unsafe-records"
        unsafe.mkdir(mode=0o755)
        unsafe.chmod(0o755)
        with self.assertRaises(driver.ProtocolError):
            driver.validate_request(self.request(records_directory=str(unsafe)), 1)

    def test_durable_ledger_fsyncs_each_level_and_reopens_intent(self):
        request = self.request("linux-apply")
        handler = self.mutation_handler()
        persisted = driver.recovery.persist
        synced = []
        real_fsync = driver.fsync_directory

        def record_fsync(path):
            synced.append(Path(path))
            return real_fsync(path)

        def lose_terminal(path, record, *, replace=False):
            if path.name == "terminal.json" and driver.STATE_ROOT in path.parents:
                raise OSError("injected terminal loss")
            return persisted(path, record, replace=replace)

        with patch.object(driver, "fsync_directory", side_effect=record_fsync), \
                patch.object(driver.recovery, "persist", side_effect=lose_terminal):
            ok, events, _errors = self.run_one(request, handler)
        self.assertFalse(ok)
        self.assertEqual(events[-1]["dispatch_state"], "possible")
        plan_directory = (driver.STATE_ROOT / ECID_TEXT.removeprefix("0x") /
                          "linux-apply" / PLAN_ID)
        expected = {driver.STATE_ROOT, driver.STATE_ROOT / ECID_TEXT.removeprefix("0x"),
                    driver.STATE_ROOT / ECID_TEXT.removeprefix("0x") / "linux-apply",
                    plan_directory}
        self.assertTrue(expected.issubset(set(synced)))
        self.assertTrue((plan_directory / "intent.json").is_file())

        reopened = self.request("linux-apply", run_id="reopened",
                                records_directory=str(self.root / "reopened-records"))
        ok, events, _errors = self.run_one(
            reopened, self.mutation_handler(after_gate=lambda _: self.fail("redispatched")))
        self.assertFalse(ok)
        self.assertEqual(events[-1]["status"], "blocked-inspection")
        self.assertEqual(events[-1]["intent_receipt_sha256"],
                         json.loads((plan_directory / "intent.json").read_bytes())["receipt_sha256"])

    def test_caller_receipt_failure_after_dispatch_never_becomes_rejected_event(self):
        request = self.request("ios-shrink")
        handler = self.mutation_handler()
        persist = driver.recovery.persist

        def fail_caller(path, record, *, replace=False):
            if path.name == "ios-shrink.terminal.json":
                raise OSError("injected caller receipt failure")
            return persist(path, record, replace=replace)

        with patch.object(driver.recovery, "persist", side_effect=fail_caller):
            ok, events, errors = self.run_one(request, handler)
        self.assertFalse(ok)
        self.assertIn("caller terminal persistence failed", errors.lower())
        terminal = events[-1]
        self.assertEqual(terminal["operation"], "ios-shrink")
        self.assertEqual(terminal["target"], request["target"])
        self.assertEqual(terminal["mutation_count"], 1)
        self.assertEqual(terminal["dispatch_state"], "possible")

    def test_predispatch_rejection_does_not_publish_mutation_intent(self):
        request = self.request("ios-shrink")

        def reject(_request, _gate):
            raise driver.ProtocolError("review failed")

        ok, events, errors = self.run_one(request, reject)
        self.assertFalse(ok)
        self.assertIn("review failed", errors)
        self.assertEqual(events[-1]["status"], "failed")
        self.assertEqual(events[-1]["mutation_count"], 0)
        self.assertEqual(list(driver.STATE_ROOT.rglob("intent.json")), [])

        ok, retry, errors = self.run_one(request, self.mutation_handler())
        self.assertTrue(ok)
        self.assertEqual(errors, "")
        self.assertEqual(retry[-1]["status"], "ok")

    def test_ios_plan_checks_identity_target_and_command_shape(self):
        request = driver.validate_request(self.request("ios-plan"), 1)

        class Session:
            def __init__(self):
                self.commands = []

            def command(self, command, **_kwargs):
                self.commands.append(command)
                if command == driver.DARWIN_IDENTITY_COMMAND:
                    raw = DARWIN_IDENTITY
                elif command.endswith(" inspect"):
                    raw = json.dumps(
                        {"productType": "iPad2,5", "buildVersion": "13G36"}).encode()
                else:
                    raw = json.dumps({"planID": OTHER_PLAN_ID, "targetBytes": 40 << 30}).encode()
                return SimpleNamespace(stdout=raw)

        session = Session()
        manager = MagicMock()
        manager.__enter__.return_value = session
        manager.__exit__.return_value = False
        with patch.object(driver, "ios_session", return_value=manager):
            outcome = driver.ios_plan(request)
        self.assertEqual(outcome.value["planID"], OTHER_PLAN_ID)
        self.assertEqual(session.commands, [driver.ipad.UI_CLI + " inspect",
                                            driver.DARWIN_IDENTITY_COMMAND,
                                            driver.ipad.UI_CLI + " session plan 42949672960"])

    def test_ios_status_normalizes_product_mismatch_after_ecid_proof(self):
        request = driver.validate_request(self.request(
            ssh={"alias": "root@test", "config": str(self.config)}, environment="ios"), 1)
        session = MagicMock()

        def command(value, **_kwargs):
            if value == driver.DARWIN_IDENTITY_COMMAND:
                return SimpleNamespace(stdout=DARWIN_IDENTITY)
            return SimpleNamespace(stdout=json.dumps(
                {"productType": "iPhone5,1", "buildVersion": "13G36"}).encode())

        session.command.side_effect = command
        manager = MagicMock()
        manager.__enter__.return_value = session
        manager.__exit__.return_value = False
        with patch.object(driver, "ios_session", return_value=manager):
            outcome = driver.status(request)
        self.assertEqual(outcome.status, "blocked-inspection")
        self.assertEqual(outcome.value["mutationStatus"]["state"], "inspection-required")
        self.assertEqual(outcome.value["mutationStatus"]["issues"], ["ios-media-unavailable"])
        self.assertEqual(session.command.call_count, 2)


if __name__ == "__main__":
    unittest.main()
