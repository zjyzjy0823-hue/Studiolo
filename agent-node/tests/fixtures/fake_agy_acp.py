#!/usr/bin/env python3
"""Deterministic NDJSON Antigravity peer for adapter integration tests."""

import json
import os
from pathlib import Path
import sys


def write_frame(**frame):
    print(json.dumps({"jsonrpc": "2.0", **frame}), flush=True)


def record(value):
    if path := os.environ.get("FAKE_AGY_LOG"):
        with Path(path).open("a", encoding="utf-8") as log:
            log.write(json.dumps(value) + "\n")


class FakeAgy:
    def __init__(self):
        self.sessions = {}
        self.prompts = {}
        self.permissions = {}
        self.next_permission = 0

    def update(self, sid, update_type, **fields):
        write_frame(method="session/update", params={
            "sessionId": sid, "update": {"sessionUpdate": update_type, **fields},
        })

    def text(self, sid, kind, text):
        self.update(sid, kind, content={"type": "text", "text": text})

    def state(self, sid, cwd):
        return self.sessions.setdefault(sid, {"cwd": cwd, "model": "gemini-4-neon", "effort": "high"})

    def session_state(self, sid, cwd):
        state = self.state(sid, cwd)
        families = ("gemini-4-neon", "gemini-3.8-flash")
        efforts = ("low", "medium", "high", "xhigh")
        return {
            "sessionId": sid,
            "models": {
                "currentModelId": f"{state['model']}-{state['effort']}",
                "availableModels": [{"modelId": f"{family}-{effort}", "name": f"{family} ({effort})"}
                                    for family in families for effort in efforts],
            },
            "configOptions": [
                {"id": key, "type": "select", "currentValue": state[current],
                 "options": [{"value": val, "name": val} for val in values]}
                for key, current, values in (("model", "model", families), ("thought_level", "effort", efforts))
            ],
            "modes": {"currentModeId": "default", "availableModes": [{"id": "default", "name": "Default"}]},
        }

    def replay(self, sid):
        self.text(sid, "user_message_chunk", "earlier ")
        self.text(sid, "user_message_chunk", "question")
        if os.getenv("FAKE_AGY_RICH_HISTORY"):
            self.text(sid, "agent_thought_chunk", "check ")
            self.text(sid, "agent_thought_chunk", "workspace")
            self.update(sid, "tool_call", toolCallId="read-1", name="read_file", kind="read", title="Read note",
                        locations=[{"path": "note.txt"}], status="pending", rawInput={"path": "note.txt"})
            self.text(sid, "agent_message_chunk", "earlier ")
            self.update(sid, "tool_call", toolCallId="edit-1", name="write_file", kind="edit", status="in_progress")
            self.update(sid, "tool_call_update", toolCallId="edit-1", status="completed",
                        content=[{"type": "diff", "path": "note.txt", "newText": "updated"}])
            self.update(sid, "tool_call_update", toolCallId="read-1", title="Read note.txt", status="completed",
                        rawOutput={"contents": "note"}, durationMs=42)
            self.update(sid, "tool_call_update", toolCallId="read-1", locations=[{"path": "note.txt", "line": 1}])
            self.text(sid, "agent_message_chunk", "answer")
        else:
            self.text(sid, "agent_message_chunk", "earlier answer")

    def handle_request(self, frame):
        method, params = frame["method"], frame.get("params", {})
        sid, rid = params.get("sessionId"), frame.get("id")
        if method == "initialize":
            capabilities = {cap: {} for cap in os.getenv("FAKE_AGY_CAPABILITIES", "resume,list,load").split(",") if cap}
            return {
                "protocolVersion": 1,
                "agentInfo": {"name": os.getenv("FAKE_AGY_AGENT_NAME", "Antigravity ACP Server"),
                              "version": os.getenv("FAKE_AGY_AGENT_VERSION", "1.5.18")},
                "agentCapabilities": {"loadSession": "load" in capabilities, "sessionCapabilities": capabilities},
            }
        if method == "session/new":
            return self.session_state(f"fake-session-{len(self.sessions) + 1}", params["cwd"])
        if method in ("session/resume", "session/load"):
            if method == "session/load":
                self.replay(sid)
            return self.session_state(sid, params["cwd"])
        if method == "session/list":
            if os.getenv("FAKE_AGY_LIST_EMPTY"):
                return {"sessions": []}
            second_page = params.get("cursor") == "next"
            cwd_option = "FAKE_AGY_LIST_SECOND_CWD" if second_page else "FAKE_AGY_LIST_FIRST_CWD"
            cwd = os.getenv(cwd_option, os.getcwd())
            return {
                "sessions": [{"sessionId": f"listed-{2 if second_page else 1}", "cwd": cwd,
                              "title": "Listed session", "updatedAt": "2026-11-28T01:02:03Z"}],
                **({} if second_page else {"nextCursor": "next"}),
            }
        if method == "session/set_model":
            if not os.getenv("FAKE_AGY_IGNORE_MODEL_CHANGE"):
                self.sessions[sid]["model"] = params["modelId"]
            return {}
        if method == "session/set_config_option":
            state = self.sessions[sid]
            effort = params["value"]
            state["effort"] = "high" if effort == "xhigh" and state["model"] == "gemini-3.8-flash" else effort
            if os.getenv("FAKE_AGY_CONFIG_REPLY"):
                result = self.session_state(sid, state["cwd"])
                result["models"]["currentModelId"] = f"{state['model']}-{effort}"
                return result
            return {}
        if method == "session/prompt":
            self.start_prompt(sid, rid, params["prompt"][0]["text"])
            return None
        if method == "session/cancel":
            if sid in self.prompts:
                write_frame(id=self.prompts.pop(sid), result={"stopReason": os.getenv("FAKE_AGY_STOP_REASON", "cancelled")})
            return {}
        if rid is not None:
            write_frame(id=rid, error={"code": -32601, "message": "Unsupported fake method"})
        return None

    def start_prompt(self, sid, rid, text):
        if text == "crash":
            os._exit(17)
        if text in ("auth", "quota", "rpc-error"):
            code, message = {
                "auth": (-32000, "auth required"),
                "quota": (-32001, "RESOURCE_EXHAUSTED"),
                "rpc-error": (-32602, "invalid params"),
            }[text]
            write_frame(id=rid, error={"code": code, "message": message})
            return
        self.prompts[sid] = rid
        self.text(sid, "agent_thought_chunk", "thinking")
        self.text(sid, "agent_message_chunk", "hello ")
        if text == "wait":
            return
        if os.getenv("FAKE_AGY_UPDATE_STEPS"):
            steps = [{"title": "Inspect", "status": "done"}, {"title": "Test", "status": "in_progress"},
                     {"title": "Review"}]
            self.update(sid, "tool_call", toolCallId="call-steps", title="Run update_steps", kind="other",
                        rawInput={"steps": steps})
            self.update(sid, "tool_call_update", toolCallId="call-steps", status="in_progress",
                        rawInput={"steps": [{"title": "Do not replay", "status": "done"}]})
            self.update(sid, "tool_call_update", toolCallId="call-steps", status="completed")
        if client_request := os.getenv("FAKE_AGY_CLIENT_REQUEST"):
            request = json.loads(client_request)
            self.permissions["client-request"] = (sid, "client-request")
            write_frame(id="client-request", method=request["method"], params={"sessionId": sid, **request.get("params", {})})
            return
        tool = {"toolCallId": "call-execute", "title": "List files", "name": "run_command", "kind": "execute",
                "status": "pending", "rawInput": {"CommandLine": "ls"}}
        if text == "interaction":
            tool = {"toolCallId": "interaction_choice", "title": "Choose an option", "kind": "other"}
        elif os.getenv("FAKE_AGY_APPROVAL_KIND"):
            tool["kind"] = os.environ["FAKE_AGY_APPROVAL_KIND"]
        self.update(sid, "tool_call", **tool)
        self.next_permission += 1
        permission = f"permission-{self.next_permission}"
        self.permissions[permission] = (sid, tool["toolCallId"])
        options = [
            {"kind": "allow_once", "optionId": "yes", "name": "Allow"},
            {"kind": "reject_once", "optionId": "no", "name": "Deny"},
        ]
        if options_json := os.getenv("FAKE_AGY_PERMISSION_OPTIONS"):
            options = json.loads(options_json)
        write_frame(id=permission, method="session/request_permission",
                    params={"sessionId": sid, "toolCall": tool, "options": options})

    def finish_prompt(self, frame):
        entry = self.permissions.pop(frame["id"], None)
        if entry is None:
            return
        sid, call_id = entry
        if sid not in self.prompts:
            return
        allowed = frame.get("result", {}).get("outcome", {}).get("optionId") in ("yes", "always")
        self.update(sid, "tool_call_update", toolCallId=call_id, status="completed" if allowed else "failed",
                    rawOutput="listed files" if allowed else "denied")
        if allowed:
            self.update(sid, "tool_call", toolCallId="call-edit", name="write_file", title="Edit note", kind="edit",
                        locations=[{"path": "note.txt"}], status="in_progress")
            diff = {"type": "diff", "path": "note.txt", "newText": "new text"}
            if patch := os.getenv("FAKE_AGY_DIFF_PATCH"):
                diff = {"type": "diff", "path": "note.txt", "patch": patch}
            self.update(sid, "tool_call_update", toolCallId="call-edit", status="completed", content=[diff],
                        **({"rawOutput": "edited note"} if "patch" in diff else {}))
        self.text(sid, "agent_message_chunk", "world")
        self.update(sid, "usage_update", used=32, size=1048576)
        write_frame(id=self.prompts.pop(sid), result={
            "stopReason": "end_turn", "usage": {
                "inputTokens": 10, "cachedReadTokens": 4, "cachedWriteTokens": 2,
                "outputTokens": 5, "thoughtTokens": 3,
            },
        })

    def serve(self):
        for line in sys.stdin:
            frame = json.loads(line)
            record(frame)
            if "method" not in frame:
                self.finish_prompt(frame)
                continue
            result = self.handle_request(frame)
            if result is not None and "id" in frame:
                write_frame(id=frame["id"], result=result)


def main():
    args = sys.argv[1:]
    record({"argv": args, "updatesDisabled": os.getenv("AGY_CLI_DISABLE_AUTO_UPDATE"),
            "customEnv": os.getenv("FAKE_AGY_CUSTOM_ENV"), "cwd": os.getcwd()})
    if args == ["--version"]:
        print(os.getenv("FAKE_AGY_CLI_VERSION", "Antigravity CLI 1.5.18"))
    elif args == ["acp", "--help"]:
        print(os.getenv("FAKE_AGY_HELP", "Usage: agy acp [options]"))
    elif args and args[0] == "acp":
        FakeAgy().serve()
    else:
        sys.exit(2)


if __name__ == "__main__":
    main()
