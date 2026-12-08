"""Local MCP unit and boundary tests. All rows, inputs and identities are fabricated."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock
from uuid import uuid4

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
try:
    from studiolo_local import LOCAL_NAMES, Local
    from studiolo_transport import Failure
finally:
    sys.path.pop(0)

READ = ["ledger.categories.list", "ledger.transactions.list", "ledger.summary.get"]
WRITE = "ledger.transaction.create"
OTHER = ["ledger.category.create", "ledger.transaction.update", "ledger.transaction.delete",
         "space.list", "space.entries.list", "space.entry.get", "agent.dispatch", "http.request"]
SAFE_READ = {"ledger_categories_list", "ledger_transactions_list", "ledger_summary_get"}
SAFE_WRITE = {"ledger_transaction_create"}
EXECUTE = "/api/agent/actions/execute"


def posting():
    return {"actionId": str(uuid4()), "type": "expense", "amount": "18.50", "description": "午餐",
            "occurredAt": "2026-12-08T12:30:00+08:00"}


def envelope(action, payload, *, key=None, replayed=False):
    return {"action": action, "actionId": key, "status": "ok", "replayed": replayed, "data": payload}


class TestLedger(unittest.TestCase):
    def setUp(self):
        self.local = Local("http://127.0.0.1:1", "na_live_" + "x" * 43)
        self.http = self.local.http = Mock()

    def names(self, scopes, actions):
        self.http.json.return_value = {"connected": True, "dataScopes": scopes, "actions": actions}
        visible = {t["name"] for t in self.local.catalog()["tools"]}
        self.http.json.assert_called_with("/api/agent/actions/catalog")
        return visible

    def test_live_intersection_rejects_wildcards_new_actions_and_implicit_grants(self):
        everything = [*READ, WRITE, *OTHER]
        self.assertEqual(LOCAL_NAMES, SAFE_READ | SAFE_WRITE)
        self.assertEqual(self.names(["ledger:read", "ledger:write", "ledger:delete", "space:read"], everything),
                         LOCAL_NAMES)
        # A stale/inconsistent action list cannot turn a write grant into read or vice versa.
        self.assertEqual(self.names(["ledger:write"], everything), SAFE_WRITE)
        self.assertEqual(self.names(["ledger:read"], everything), SAFE_READ)
        self.assertEqual(self.names(["ledger:read", "ledger:write"], [READ[2], *OTHER]), {"ledger_summary_get"})
        self.assertEqual(self.names(["*","ledger:*","ledger:delete","space:read"], everything), set())
        self.assertEqual(self.names([], everything), set())
        self.assertEqual(self.names(["ledger:write"], []), set())

    def test_malformed_discovery_is_not_authorization(self):
        templates = [{"connected": True, "actions": [WRITE], "dataScopes": ["ledger:write"]},
                     {"connected": True, "actions": [], "dataScopes": []}]
        for base in templates:
            for updates in ({"connected": 1}, {"connected": False}, {"actions": WRITE},
                            {"dataScopes": "ledger:write"}, {"actions": [WRITE, {}]}, {"dataScopes": None}):
                with self.subTest(updates=updates), self.assertRaises(Failure):
                    self.http.json.return_value = {**base, **updates}
                    self.local.catalog()

    def test_no_generic_alias_space_update_delete_or_override(self):
        for name in [*OTHER, "space_entry_get", "ledger_transaction_update", "ledger_transaction_delete",
                     "ledger.transaction.create", "catalog", "/api/v1/spaces", "ticket_start", None, {}]:
            with self.subTest(name=name), self.assertRaises(Failure):
                self.local.request(name, {})
        for key in ("url", "token", "action", "arguments", "workspaceId", "agentId", "path", "method", "payload"):
            with self.subTest(key=key), self.assertRaises(Failure):
                self.local.request("ledger_transaction_create", {**posting(), key: "not-an-option"})
        with self.assertRaises(Failure):
            self.local.request("ledger_categories_list", {"actionId": str(uuid4())})
        self.http.json.assert_not_called()

    def test_month_required_and_both_read_and_write_arguments_bounded(self):
        for args in ({}, {"month": None}, {"month": "2026-13"}, {"month": "２０２６-０１"}, {"month": 202612},
                     {"month":"2026-12","limit":101}, {"month":"2026-12","limit":0},
                     {"month":"2026-12","limit":True}, {"month":"2026-12","offset":-1},
                     {"month":"2026-12","offset":0.5}, {"month":"2026-12","offset":False}):
            with self.subTest(args=args), self.assertRaises(Failure):
                self.local.request("ledger_transactions_list", args)
        for bad in ({"actionId": None}, {"actionId": "42"}, {"actionId": uuid4().hex}, {"categoryId": "../other"},
                    {"type":"unknown"}, {"description":" "}, {"merchant":{}}, {"note":"x" * 501},
                    {"occurredAt":"yesterday"}, {"occurredAt":"2026-12-13T07:00:00"},
                    {"amount":True}, {"amount":-1}, {"amount":"0.00"}, {"amount":"0.001"},
                    {"amount":38.102}, {"amount":1e12}, {"amount":float("nan")}):
            with self.subTest(bad=bad), self.assertRaises(Failure):
                self.local.request("ledger_transaction_create", {**posting(), **bad})
        args = posting()
        del args["actionId"]
        with self.assertRaises(Failure):
            self.local.request("ledger_transaction_create", args)
        self.http.json.assert_not_called()

    def test_paging_hides_unrequested_rows_and_controls_never_reach_backend(self):
        rows = [{"id": str(uuid4()), "description": f"only this month's row {i}"} for i in range(126)]
        self.http.json.return_value = envelope(READ[1], rows)
        first = self.local.request("ledger_transactions_list", {"month": "2026-12"})
        self.assertEqual(first["data"], rows[:25])
        self.assertEqual(first["page"], {"limit":25, "offset":0, "nextOffset":25})
        last = self.local.request("ledger_transactions_list", {"month":"2026-12","limit":100,"offset":100})
        self.assertEqual(last["data"], rows[100:])
        self.assertEqual(last["page"], {"limit":100, "offset":100, "nextOffset":None})
        tail = self.local.request("ledger_transactions_list", {"month":"2026-12","offset":100000})
        self.assertEqual(tail["data"], [])
        for call in self.http.json.call_args_list:
            self.assertEqual(call.args, (EXECUTE, {"action": READ[1], "arguments":{"month":"2026-12"}}))

    def test_summary_and_categories_map_to_their_own_scoped_actions(self):
        for name, action, args, result in (("ledger_summary_get", READ[2], {}, {"month":"2026-12","balance":"18.50"}),
                                            ("ledger_summary_get", READ[2], {"month":"2026-12"}, {"month":"2026-12"}),
                                            ("ledger_categories_list", READ[0], {}, [])):
            self.http.json.return_value = envelope(action, result)
            self.assertEqual(self.local.request(name, args)["data"], result)
            self.http.json.assert_called_with(EXECUTE, {"action":action, "arguments":args})

    def test_exact_idempotent_body_not_generated_mutated_or_normalized(self):
        args = {**posting(), "categoryId": None, "merchant": "测试"}
        tx_id = str(uuid4())
        receipt = {"entityType":"ledger.transaction", "entityId":tx_id}
        self.http.json.side_effect = [envelope(WRITE, {**receipt,"note":"must-not-leak"}, key=args["actionId"]),
                                      envelope(WRITE, receipt, key=args["actionId"], replayed=True)]
        for retry in [False, True]:
            response = self.local.request("ledger_transaction_create", args)
            self.assertIs(response["replayed"], retry)
            self.assertEqual(response["data"], receipt)
            self.assertNotIn("must-not-leak", json.dumps(response))
        for call in self.http.json.call_args_list:
            self.assertEqual(call.args, (EXECUTE, {"action": WRITE, "actionId": args["actionId"],
                              "arguments":{k:v for k,v in args.items() if k != "actionId"}}))
        self.assertIn("actionId", args)

    def test_malformed_receipts_cannot_be_reported_as_a_successful_write(self):
        args = posting()
        receipt = envelope(WRITE, {"entityType":"ledger.transaction", "entityId":str(uuid4())}, key=args["actionId"])
        for edits in ({"action":READ[0]}, {"actionId":str(uuid4())}, {"status":"error"}, {"data":None},
                      {"replayed":"yes"}, {"data":{"entityId":None, "entityType":"ledger.transaction"}}, {}):
            self.http.json.return_value = None if not edits else {**receipt, **edits}
            with self.subTest(edits=edits), self.assertRaisesRegex(Failure, "may have committed"):
                self.local.request("ledger_transaction_create", args)

    def test_catalog_matches_repository_registry_business_fields(self):
        # The bridge can be installed alone. At test time ensure this small, curated
        # schema and upstream's checked-in generated business catalog don't drift.
        upstream = json.loads((HERE.parent / "openclaw/plugin/src/catalog.json").read_text(encoding="utf-8"))
        actions = {entry["action"]:entry["parameters"] for entry in upstream}
        self.names(["ledger:read","ledger:write"], [*READ,WRITE])
        for tool in self.local.catalog()["tools"]:
            name, schema = tool["name"], tool["inputSchema"]
            base = actions[name.replace("_",".")]
            controls = {"actionId"} if name == "ledger_transaction_create" else (
                {"limit","offset"} if name == "ledger_transactions_list" else set())
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(set(schema["properties"]) - controls, set(base["properties"]))
            self.assertLessEqual(set(base.get("required", [])), set(schema.get("required", [])))


if __name__ == "__main__":
    unittest.main()
