# SPDX-License-Identifier: MIT
"""Contract tests for the Orchard external-driver protocol."""
import io
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import orchard_driver as driver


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
        self.ticket.write_text("{}")

    def request(self, operation="status", **changes):
        request = {
            "protocol": 1,
            "operation": operation,
            "run_id": "run-1",
            "target": {"ecid": "0x0123456789ab", "board": "p105", "product": "iPad2,5",
                       "build": "13G36", "capacity_bytes": 64_000_000_000},
            "records_directory": str(self.records),
        }
        if operation != "status":
            request["ssh"] = {"alias": "root@test", "config": str(self.config)}
        if operation in {"ios-plan", "ios-shrink"}:
            request["target_bytes"] = 40 << 30
        if operation in {"ios-shrink", "linux-apply"}:
            request["plan_id"] = "1" * 64
        if operation in {"native-prove", "linux-preflight", "linux-apply", "ios-verify"}:
            request["ticket"] = str(self.ticket)
        request.update(changes)
        return request

    def run_one(self, request, handler=None):
        output, errors = io.StringIO(), io.StringIO()
        handlers = {request["operation"]: handler} if handler else {}
        with patch.dict(driver.HANDLERS, handlers):
            ok = driver.run_stream(io.StringIO(json.dumps(request) + "\n"), output, errors, 1)
        return ok, [json.loads(line) for line in output.getvalue().splitlines()], errors.getvalue()

    def test_status_receipt_is_private_bound_and_idempotent(self):
        request = self.request()
        outcome = driver.Outcome({"records": {}, "planID": "2" * 64})
        ok, events, errors = self.run_one(request, lambda _: outcome)
        self.assertTrue(ok)
        self.assertEqual(errors, "")
        self.assertEqual([event["status"] for event in events], ["running", "ok"])
        terminal = events[-1]
        self.assertEqual(terminal["target"], request["target"])
        self.assertRegex(terminal["receipt_sha256"], r"^[0-9a-f]{64}$")
        saved = next(self.records.glob("driver/*/run-1/status.terminal.json"))
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        for parent in (saved.parent, saved.parent.parent, saved.parent.parent.parent):
            self.assertEqual(parent.stat().st_mode & 0o777, 0o700)
        ok, repeated, _ = self.run_one(request, lambda _: self.fail("handler reran"))
        self.assertTrue(ok)
        self.assertEqual(repeated, [terminal])

        saved.write_text(saved.read_text().replace('"status": "ok"', '"status": "failed"'))
        ok, rejected, errors = self.run_one(request, lambda _: self.fail("handler reran"))
        self.assertFalse(ok)
        self.assertEqual(rejected[-1]["status"], "failed")
        self.assertEqual(rejected[-1]["phase"], "request")
        self.assertRegex(rejected[-1]["receipt_sha256"], r"^[0-9a-f]{64}$")
        self.assertIn("failed validation", errors)

    def test_every_operation_has_a_versioned_dispatch(self):
        for index, operation in enumerate(sorted(driver.OPERATIONS)):
            with self.subTest(operation=operation):
                request = self.request(operation, run_id=f"run-{index + 10}")
                result = {"planID": request.get("plan_id", "3" * 64), "operation": operation}
                ok, events, _ = self.run_one(request, lambda _, result=result: driver.Outcome(result))
                self.assertTrue(ok)
                self.assertEqual(events[-1]["kind"], "resize-hfs.driver.terminal.v1")
                self.assertEqual(events[-1]["operation"], operation)
                self.assertEqual(events[-1]["mutation_count"], int(operation in driver.MUTATIONS))

    def test_mutation_uncertainty_is_never_retried(self):
        request = self.request("linux-apply")
        def lost(_):
            raise driver.InspectionRequired("reply lost")
        ok, events, errors = self.run_one(request, lost)
        self.assertFalse(ok)
        self.assertIn("reply lost", errors)
        terminal = events[-1]
        self.assertEqual(terminal["status"], "blocked-inspection")
        self.assertEqual(terminal["needs_action"], "inspect-media")
        self.assertFalse(terminal["automatic_retry"])
        self.assertEqual(terminal["mutation_count"], 1)
        ok, repeated, _ = self.run_one(request, lambda _: self.fail("mutation replayed"))
        self.assertFalse(ok)
        self.assertEqual(repeated, [terminal])

    def test_request_schema_rejects_credentials_and_target_drift(self):
        for changed in (
                {"password": "do-not-store"},
                {"target": {**self.request()["target"], "board": "n42"}},
                {"target": {**self.request()["target"], "ecid": "1F5E41C7DA8"}},
                {"target": {**self.request()["target"], "capacity_bytes": 42_949_672_960}},
                {"records_directory": "relative"},
                {"protocol": 2},
                {"ssh": {"alias": "root:embedded@test", "config": str(self.config)}},
                {"ssh": {"alias": "root@test", "config": str(self.config),
                         "nested": {"api_token": "value"}}}):
            with self.subTest(changed=changed):
                request = {**self.request(), **changed}
                ok, events, errors = self.run_one(request)
                self.assertFalse(ok)
                self.assertEqual(events[-1]["status"], "failed")
                self.assertNotEqual(errors, "")
        for path in self.records.rglob("*.json"):
            self.assertNotIn("do-not-store", path.read_text())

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
        self.assertEqual([event["run_id"] for event in events if event["status"] == "ok"], ["one", "two"])

    def test_needs_action_is_a_successful_protocol_exchange(self):
        request = self.request("ios-shrink")
        outcome = driver.Outcome({"planID": request["plan_id"]}, "needs-action", "collect-ticket")
        ok, events, errors = self.run_one(request, lambda _: outcome)
        self.assertTrue(ok)
        self.assertEqual(errors, "")
        self.assertEqual(events[-1]["status"], "needs-action")
        self.assertEqual(events[-1]["needs_action"], "collect-ticket")

    def test_ios_shrink_checks_ticket_plan_before_dispatch(self):
        request = driver.validate_request(self.request("ios-shrink", ticket=str(self.ticket)), 1)
        with patch.object(driver.recovery, "ticket",
                          return_value=({}, {"planID": "2" * 64})), \
                patch.object(driver, "ios_session") as session:
            with self.assertRaisesRegex(driver.ProtocolError, "differs from the recovery ticket"):
                driver.ios_shrink(request)
        session.assert_not_called()

    def test_terminal_binds_ticket_bytes_captured_before_dispatch(self):
        request = self.request("linux-apply")
        expected = hashlib.sha256(self.ticket.read_bytes()).hexdigest()

        def remove_ticket(_):
            self.ticket.unlink()
            return driver.Outcome({"planID": request["plan_id"]})

        ok, events, errors = self.run_one(request, remove_ticket)
        self.assertTrue(ok)
        self.assertEqual(errors, "")
        self.assertEqual(events[-1]["ticket_sha256"], expected)

    def test_ios_plan_checks_identity_target_and_command_shape(self):
        request = driver.validate_request(self.request("ios-plan"), 1)

        class Session:
            def __init__(self):
                self.commands = []

            def command(self, command, **_):
                self.commands.append(command)
                result = ({"productType": "iPad2,5", "buildVersion": "13G36"}
                          if command.endswith(" inspect") else
                          {"planID": "4" * 64, "targetBytes": 40 << 30})
                return SimpleNamespace(stdout=json.dumps(result).encode())

        session = Session()
        manager = MagicMock()
        manager.__enter__.return_value = session
        manager.__exit__.return_value = False
        with patch.object(driver, "ios_session", return_value=manager):
            outcome = driver.ios_plan(request)
        self.assertEqual(outcome.value["planID"], "4" * 64)
        self.assertEqual(session.commands, [driver.ipad.UI_CLI + " inspect",
                                            driver.ipad.UI_CLI + " session plan 42949672960"])

    def test_ios_status_stops_on_target_identity_mismatch(self):
        request = driver.validate_request(self.request(
            ssh={"alias": "root@test", "config": str(self.config)}, environment="ios"), 1)
        session = MagicMock()
        session.command.return_value = SimpleNamespace(stdout=json.dumps(
            {"productType": "iPhone5,1", "buildVersion": "13G36"}).encode())
        manager = MagicMock()
        manager.__enter__.return_value = session
        manager.__exit__.return_value = False
        with patch.object(driver, "ios_session", return_value=manager):
            with self.assertRaisesRegex(driver.ProtocolError, "identity differs"):
                driver.status(request)
        self.assertEqual(session.command.call_count, 1)


if __name__ == "__main__":
    unittest.main()
