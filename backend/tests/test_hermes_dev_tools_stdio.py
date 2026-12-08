"""The MCP byte stream does not inherit the Windows console code page."""
from io import BytesIO, TextIOWrapper
import json
from pathlib import Path
import runpy
import sys


BRIDGE = Path(__file__).resolve().parents[2] / "agent-adapters" / "hermes" / "dev_tools_mcp.py"


def test_mcp_accepts_and_returns_utf8_under_legacy_stdout(monkeypatch):
    bridge = runpy.run_path(str(BRIDGE))
    words = "工单回执 🧪"

    class Core:
        def request(self, name, args):
            assert (name, args) == ("workspace_graph", {"fixture": words})
            return {"receipt": words}

    def frame(ident, method, params, encoding="utf-8"):
        return json.dumps({"jsonrpc": "2.0", "id": ident, "method": method, "params": params},
                          ensure_ascii=False).encode(encoding) + b"\n"

    frames = frame(1, "initialize", {"protocolVersion": "2025-06-18"})
    frames += frame(2, "ping", {}, "utf-16")  # valid JSON in an invalid wire encoding
    frames += frame(3, "tools/call", {"name": "workspace_graph", "arguments": {"fixture": words}})
    out = BytesIO()
    windows_stdout = TextIOWrapper(out, encoding="gbk")
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdout", windows_stdout)
        bridge["serve"](Core(), BytesIO(frames))
    first, invalid, call = map(json.loads, out.getvalue().decode("utf-8").splitlines())
    assert first["result"]["protocolVersion"] == "2025-06-18"
    assert invalid["error"]["code"] == -32700
    assert json.loads(call["result"]["content"][0]["text"]) == {"receipt": words}
