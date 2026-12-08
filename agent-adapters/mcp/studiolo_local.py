"""Curated Local Agent Data Actions for the Studiolo stdio MCP (stdlib only).

The backend remains the authority for live agent grants, ownership, domain
validation and atomic receipts. Never forward a caller-selected action/URL or
expose the whole registry: its Space reads don't implement per-read consent.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import re
from uuid import UUID

from studiolo_transport import Failure, FixedHTTP


@dataclass(frozen=True)
class LedgerTool:
    action: str
    scope: str
    description: str
    schema: dict


def _object(properties, *required):
    result = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        result["required"] = list(required)
    return result


_MONTH = r"^[0-9]{4}-(0[1-9]|1[0-2])$"
_MONTH_INPUT = _object({"month": {"type": ["string", "null"], "pattern": _MONTH}})
# Older Local releases accept only a month, not DB pagination. Never query all
# history. The transport bounds the month response by bytes; slice before it
# reaches the model. Offset is navigation, not a transaction snapshot.
_PAGE_INPUT = _object({
    "month": {"type": "string", "pattern": _MONTH},
    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
    "offset": {"type": "integer", "minimum": 0, "default": 0},
}, "month")
_AMOUNT = r"^(?:[1-9][0-9]{0,11}(?:\.[0-9]{1,2})?|0\.(?:[1-9][0-9]?|0[1-9]))$"
_CREATE_INPUT = _object({
    "actionId": {"type": "string", "format": "uuid", "description":
                 "One UUID for this posting. Retain it with the exact arguments across retries, even after a restart."},
    "type": {"type": "string", "enum": ["expense", "income"]},
    "amount": {"anyOf": [{"type": "string", "pattern": _AMOUNT},
                         {"type": "number", "exclusiveMinimum": 0, "maximum": 999999999999.99,
                          "multipleOf": 0.01}], "description": "Positive amount in major units (not cents), preferably a decimal string, e.g. 18.50."},
    "description": {"type": "string", "minLength": 1, "maxLength": 200},
    "occurredAt": {"type": "string", "format": "date-time", "description": "ISO timestamp with a timezone offset."},
    "categoryId": {"type": ["string", "null"], "format": "uuid",
                   "description": "Optional ID of a category of the same income/expense type."},
    "merchant": {"type": "string", "maxLength": 120},
    "note": {"type": "string", "maxLength": 500},
}, "actionId", "type", "amount", "description", "occurredAt")

_TOOLS = {
    "ledger_categories_list": LedgerTool("ledger.categories.list", "ledger:read",
        "List the authorized Local ledger's categories so a matching category can be selected.", _object({})),
    "ledger_transactions_list": LedgerTool("ledger.transactions.list", "ledger:read",
        "List one page from one Local ledger month (YYYY-MM required), newest first. The default is 25, "
        "maximum 100. Pass page.nextOffset to continue; null means done.", _PAGE_INPUT),
    "ledger_summary_get": LedgerTool("ledger.summary.get", "ledger:read",
        "Get monthly income, expense, balance, category breakdown and historical spending trend. "
        "If month is omitted, Local uses the current month in its configured timezone.", _MONTH_INPUT),
    "ledger_transaction_create": LedgerTool("ledger.transaction.create", "ledger:write",
        "Record one authorized expense or income. Supply a fresh actionId per distinct posting; if the outcome is "
        "unknown, retry only with the SAME actionId and arguments. A different payload with that ID is a conflict.",
        _CREATE_INPUT),
}
LOCAL_NAMES = frozenset(_TOOLS)


def _uuid(value):
    if isinstance(value, str) and len(value) == 36:
        try:
            return str(UUID(value)) == value.lower()
        except ValueError:
            pass
    return False


def _validate_posting(args):
    if args["type"] not in ("expense", "income"):
        raise Failure("Local ledger type must be income or expense")
    # MCP may be called without client-side JSON Schema validation. Retain the
    # original values in the wire envelope instead of silently rounding a payment.
    amount = args["amount"]
    if (type(amount) not in (str, int, float)
            or isinstance(amount, str) and not re.fullmatch(_AMOUNT, amount)):
        raise Failure("Use a positive Local ledger amount with at most two decimal places")
    dec = Decimal(str(amount))
    if (not dec.is_finite() or not 0 < dec <= Decimal("999999999999.99")
            or dec != dec.quantize(Decimal("0.01"))):
        raise Failure("Use a positive Local ledger amount with at most two decimal places")
    for key, maximum in (("description", 200), ("merchant", 120), ("note", 500)):
        if key in args and (not isinstance(args[key], str) or len(args[key]) > maximum):
            raise Failure("Invalid Local ledger description, merchant or note")
    if not args["description"].strip():
        raise Failure("Local ledger description cannot be blank")
    stamp = args["occurredAt"]
    try:
        if not isinstance(stamp, str) or len(stamp) > 64 or stamp[10:11].upper() != "T":
            raise ValueError
        stamp = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
        if datetime.fromisoformat(stamp).tzinfo is None:
            raise ValueError
    except ValueError:
        raise Failure("Use an ISO occurredAt timestamp with a timezone offset") from None


def _envelope(tool, arguments):
    # Don't let tool arguments shadow the trusted envelope, path, token or actor.
    if not isinstance(arguments, dict) or arguments.keys() - tool.schema["properties"].keys():
        raise Failure("Invalid Local ledger arguments")
    if set(tool.schema.get("required", ())) - arguments.keys():
        raise Failure("Missing required Local ledger arguments")
    args = dict(arguments)
    body = {"action": tool.action, "arguments": args}
    if tool.scope == "ledger:write":
        action_id = args.pop("actionId")
        if not _uuid(action_id):
            raise Failure("A stable UUID actionId is required for a Local posting")
        if args.get("categoryId") is not None and not _uuid(args["categoryId"]):
            raise Failure("Invalid Local ledger categoryId")
        _validate_posting(args)
        body["actionId"] = action_id
    elif tool.action == "ledger.transactions.list":
        if not isinstance(args["month"], str) or not re.fullmatch(_MONTH, args["month"]):
            raise Failure("A YYYY-MM month is required for Local ledger transactions")
        limit, offset = args.pop("limit", 25), args.pop("offset", 0)
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise Failure("Invalid Local ledger page; use limit 1..100 and nonnegative offset")
    elif args.get("month") is not None and (
        not isinstance(args["month"], str) or not re.fullmatch(_MONTH, args["month"])
    ):
        raise Failure("Local ledger month must be YYYY-MM")
    return body


def _strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _checked_result(tool, body, value):
    write = tool.scope == "ledger:write"
    msg = ("Invalid Local write receipt; the posting may have committed. Retry only with identical actionId and arguments."
           if write else "Invalid Local ledger response")
    if (not isinstance(value, dict) or value.get("status") != "ok" or value.get("action") != tool.action
            or type(value.get("replayed")) is not bool or "actionId" not in value or "data" not in value):
        raise Failure(msg)
    data = value["data"]
    if write:
        if (not _uuid(value["actionId"]) or value["actionId"].lower() != body["actionId"].lower()
                or not isinstance(data, dict) or data.get("entityType") != "ledger.transaction"
                or not _uuid(data.get("entityId"))):
            raise Failure(msg)
        # A write-only grant gets identities, never ledger content or arbitrary metadata.
        data = {"entityId": data["entityId"], "entityType": data["entityType"]}
    elif (value["actionId"] is not None or value["replayed"]
          or not isinstance(data, dict if tool.action == "ledger.summary.get" else list)):
        raise Failure(msg)
    return {"action": tool.action, "actionId": value["actionId"], "status": "ok", "replayed": value["replayed"], "data": data}


class Local:
    def __init__(self, origin, token):
        self.http = FixedHTTP(origin, token, "Local")

    def catalog(self):
        # Only trust the live authenticated Local API. Scopes are independent;
        # a read/write grant and the corresponding concrete action must BOTH exist.
        data = self.http.json("/api/agent/actions/catalog")
        if (not isinstance(data, dict) or data.get("connected") is not True
                or not _strings(data.get("actions")) or not _strings(data.get("dataScopes"))):
            raise Failure("Invalid Local Agent Data Actions catalog")
        actions, scopes = set(data["actions"]), set(data["dataScopes"])
        return {"tools": [
            {"name": name, "description": tool.description, "inputSchema": tool.schema}
            for name, tool in _TOOLS.items() if tool.action in actions and tool.scope in scopes
        ]}

    def request(self, name, arguments):
        tool = _TOOLS.get(name) if isinstance(name, str) else None
        if tool is None:
            raise Failure("Unknown Local ledger tool")
        body = _envelope(tool, arguments)
        # The router rechecks this provider's catalog and Local independently
        # reauthorizes every execute, even replay. Never auto-generate a write ID.
        value = self.http.json("/api/agent/actions/execute", body)
        result = _checked_result(tool, body, value)
        if tool.action == "ledger.transactions.list":
            rows, limit, offset = result["data"], arguments.get("limit", 25), arguments.get("offset", 0)
            end = offset + limit
            result["data"] = rows[offset:end]
            result["page"] = {"offset": offset, "limit": limit, "nextOffset": end if end < len(rows) else None}
        return result
