"""根据节点本地配置统一构建启用的 AgentAdapter 注册表。"""

from ..config import NodeConfig, load_hermes_managed_native
from .antigravity import AntigravityAdapter
from .base import AgentAdapter
from .codex import CodexAdapter
from .dsh import DshAdapter
from .hermes import HermesAdapter
from .hermes_ws import HermesWsAdapter
from .mock import MockAdapter
from .openclaw import OpenClawAdapter
from .opencode import OpenCodeAdapter


def build_adapter_registry(config: NodeConfig) -> dict[str, AgentAdapter]:
    p = config.providers
    roots = config.allowed_roots
    registry: dict[str, AgentAdapter] = {}

    if p.get("codex", {}).get("enabled", True):
        registry["codex"] = CodexAdapter(roots, command=str(p.get("codex", {}).get("command") or "codex"))
    if p.get("opencode", {}).get("enabled", True):
        oc = p.get("opencode", {})
        registry["opencode"] = OpenCodeAdapter(
            roots,
            serve_url=str(oc.get("serveUrl") or "http://127.0.0.1:4096"),
            username=oc.get("username"),
            password=oc.get("password"),
            command=str(oc.get("command") or "opencode"),
            auto_start=bool(oc.get("autoStart", False)),
        )
    if p.get("hermes", {}).get("enabled", True):
        hm = p.get("hermes", {})
        common = dict(
            command=str(hm.get("command") or "hermes"),
            serve_url=hm.get("serveUrl"),
            api_key=hm.get("apiKey"),
        )
        native = load_hermes_managed_native(hm.get("wsManagedNative"), roots)
        if native is not None and hm.get("transport", "ws") != "ws":
            raise ValueError("Hermes wsManagedNative requires the ws transport")
        if hm.get("transport", "ws") == "ws":
            registry["hermes"] = HermesWsAdapter(
                roots, **common, ws_url=hm.get("wsUrl"), ws_port=hm.get("wsPort"),
                token_file=hm.get("wsTokenFile"), token=hm.get("wsToken"), media=config.hermes_media,
                control_socket=hm.get("wsControlSocket"), managed_native=native,
            )
        else:
            registry["hermes"] = HermesAdapter(roots, **common, mode=str(hm.get("mode") or "acp"))
    agy = p.get("antigravity", {})
    if agy.get("enabled", True):
        registry["antigravity"] = AntigravityAdapter(
            roots,
            command=str(agy.get("command") or "agy"),
            args=agy.get("args") or (),
            geminiDir=agy.get("geminiDir") or "",
            appDataDir=agy.get("appDataDir") or "",
            clientInfo=agy.get("clientInfo"),
            dangerouslySkipPermissions=agy.get("dangerouslySkipPermissions") is True,
            minVersion=agy.get("minVersion") or "1.5.1",
            quotaCommand=str(agy.get("quotaCommand") or ""),
            env=agy.get("env"),
        )
    if p.get("dsh", {}).get("enabled", True):
        registry["dsh"] = DshAdapter(roots, command=str(p.get("dsh", {}).get("command") or "dsh"))
    if p.get("openclaw", {}).get("enabled", False):
        claw = p.get("openclaw", {})
        registry["openclaw"] = OpenClawAdapter(
            roots,
            gateway_url=str(claw.get("gatewayUrl") or "ws://127.0.0.1:18789"),
            token=claw.get("token"),
        )
    if p.get("mock", {}).get("enabled", False):
        registry["mock"] = MockAdapter(roots)

    return registry
