"""Response shapes for app-server requests handled by the local adapter."""

from .jsonrpc import JsonRpcServerError


class UnsupportedServerRequest(JsonRpcServerError):
    def __init__(self, method: str, *, blocking: bool = True) -> None:
        super().__init__(-32601, f"Unsupported server request: {method}")
        self.blocking = blocking


DECISIONS = {
    "allow_once": "accept",
    "allow_session": "acceptForSession",
    "allow_trust": "acceptForSession",
    "deny": "decline",
    "accept": "accept",
    "acceptForSession": "acceptForSession",
    "decline": "decline",
    "cancel": "cancel",
}
ITEM_APPROVALS = {
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
}
PERMISSIONS_APPROVAL = "item/permissions/requestApproval"
LEGACY_DECISIONS = {
    "accept": "approved",
    "acceptForSession": "approved_for_session",
    "decline": {"denied": {"rejection": "User declined the request"}},
    "cancel": "abort",
}
LEGACY_APPROVALS = {"applyPatchApproval", "execCommandApproval"}
APPROVAL_METHODS = ITEM_APPROVALS | LEGACY_APPROVALS | {PERMISSIONS_APPROVAL}
USER_INPUT = "item/tool/requestUserInput"
MCP_ELICITATION = "mcpServer/elicitation/request"


def normalize_decision(decision: str) -> str:
    return DECISIONS.get(decision, "decline")


def build_response(
    method: str,
    params: dict,
    decision: str,
    *,
    answers: dict | None = None,
    content: dict | None = None,
) -> dict:
    decision = normalize_decision(decision)
    if method in ITEM_APPROVALS:
        return {"decision": decision}
    if method == PERMISSIONS_APPROVAL:
        return {
            "permissions": (params.get("permissions") or {}) if decision in {"accept", "acceptForSession"} else {},
            "scope": "session" if decision == "acceptForSession" else "turn",
        }
    if method in LEGACY_APPROVALS:
        return {"decision": LEGACY_DECISIONS[decision]}
    if method == USER_INPUT:
        supplied = answers or {}
        result = {}
        for question in params.get("questions") or []:
            question_id = question["id"]
            labels = supplied.get(question_id, [])
            if isinstance(labels, dict):
                labels = labels.get("answers", [])
            if isinstance(labels, str):
                labels = [labels]
            result[question_id] = {"answers": labels}
        return {"answers": result}
    if method == MCP_ELICITATION:
        action = "accept" if decision == "acceptForSession" else decision
        return {"action": action, "content": (content or {}) if action == "accept" else {}}
    if method == "item/tool/call":
        return {"contentItems": [], "success": False}
    # Token refresh and device attestation are unavailable in the local adapter.
    raise UnsupportedServerRequest(method, blocking=params.get("isBlocking") is not False)
