"""节点本地不可由远端覆盖的安全配置与 allowedRoots 沙箱路径守卫。"""

from dataclasses import dataclass, field
from ipaddress import ip_address
import json
import os
from pathlib import Path
import socket
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .alist_publish import (
    DEFAULT_PROBE_BYTES,
    DEFAULT_PROBE_TTL,
    DEFAULT_THRESHOLD_BYTES,
    DEFAULT_TTL_SECONDS,
    PublishConfig,
)


class PathOutsideAllowedRootsError(PermissionError):
    """请求路径越出了节点本地白名单 allowedRoots。"""


@dataclass(frozen=True)
class DirectTransferConfig:
    enabled: bool = True
    bind_host: str = "127.0.0.1"
    port: int = 18910
    advertise_urls: tuple[str, ...] = ()


@dataclass(frozen=True)
class HermesMediaConfig:
    base_url: str
    token_file: Path = field(repr=False)
    max_bytes: int = 50 * 1024 * 1024
    timeout_seconds: int = 55


@dataclass(frozen=True)
class HermesManagedNativeConfig:
    profile_home: Path = field(repr=False)
    workspace: Path


def load_hermes_managed_native(raw: Any, roots: tuple[Path, ...]) -> HermesManagedNativeConfig | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"profileHome", "workspace"}:
        raise ValueError("Hermes wsManagedNative requires profileHome and workspace")
    if any(not isinstance(value, str) or not value or "\x00" in value for value in raw.values()):
        raise ValueError("Hermes managed paths must be nonempty strings")
    home, work = (Path(raw[key]) for key in ("profileHome", "workspace"))
    if (not home.is_absolute() or home.name != "studiolo-native-hermes" or home.resolve() != home
            or not work.is_absolute() or work.resolve() != work
            or any(home.is_relative_to(root) or root.is_relative_to(home) for root in roots)
            or home.is_relative_to(work) or work.is_relative_to(home)):
        raise ValueError("Hermes managed profile must be canonical and outside all Node workspaces")
    if not work.is_dir():
        raise ValueError("Hermes managed workspace directory does not exist")
    return HermesManagedNativeConfig(home, ensure_allowed_path(work, roots))


@dataclass(frozen=True)
class NodeConfig:
    core_url: str
    node_token: str = field(repr=False)
    allowed_roots: tuple[Path, ...]
    direct: DirectTransferConfig = field(default_factory=DirectTransferConfig)
    providers: dict[str, dict[str, Any]] = field(default_factory=dict)
    hermes_media: HermesMediaConfig | None = None
    alist: PublishConfig | None = None
    core_ingest_enabled: bool = False
    core_ingest_interval_seconds: int = 30
    orch_dispatch_enabled: bool = False

    # A separately provisioned, local-only Hermes profile. Never sent to Core.
    hermes_planner_home: Path | None = field(default=None, repr=False)

    @property
    def ws_url(self) -> str:
        parts = urlsplit(self.core_url)
        ws_scheme = "wss" if parts.scheme == "https" else "ws"
        return urlunsplit((ws_scheme, parts.netloc, "/ws/fleet/node", "", ""))


def validate_core_base_url(value: str, *, allow_insecure: bool = False) -> str:
    """规范化 Core 地址，非回环主机强制使用 HTTPS。"""
    raw = value.strip().rstrip("/")
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("Invalid Core URL")
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise ValueError("Core URL must not embed credentials, query, or fragment")
    host = parts.hostname.lower()
    is_loopback = host in ("localhost", "127.0.0.1", "::1")
    if not is_loopback:
        try:
            addr = ip_address(host)
            is_loopback = addr.is_loopback
        except ValueError:
            pass
    if parts.scheme == "http" and not (is_loopback or allow_insecure):
        raise ValueError("Non-loopback Core URL must use https")
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


def canonicalize_roots(roots: list[str] | tuple[str, ...]) -> tuple[Path, ...]:
    resolved: list[Path] = []
    for raw in roots:
        if not raw or not str(raw).strip():
            continue
        p = Path(os.path.realpath(os.path.expanduser(str(raw).strip())))
        resolved.append(p)
    if not resolved:
        raise ValueError("Node allowedRoots must configure at least one directory")
    return tuple(dict.fromkeys(resolved))


def ensure_allowed_path(target: str | Path, allowed_roots: tuple[Path, ...]) -> Path:
    """解析真实路径与符号链接，确认目标位于节点 allowedRoots 之内。"""
    candidate = Path(os.path.realpath(os.path.expanduser(str(target))))
    for root in allowed_roots:
        if os.name == "nt":
            try:
                Path(str(candidate).lower()).relative_to(Path(str(root).lower()))
                return candidate
            except ValueError:
                continue
        else:
            if candidate.is_relative_to(root):
                return candidate
    raise PathOutsideAllowedRootsError(f"Path '{candidate}' is outside node allowedRoots")


def detect_lan_urls(port: int) -> list[str]:
    """探测本机非回环私网 IPv4，供同局域网设备直传加密分块时选路。"""
    urls: list[str] = []
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("10.255.255.255", 1))
        ip = sock.getsockname()[0]
        sock.close()
        addr = ip_address(ip)
        if addr.is_private and not addr.is_loopback:
            urls.append(f"http://{ip}:{port}")
    except OSError:
        pass
    return urls


def load_hermes_media_config(raw: dict[str, Any], env: dict[str, str]) -> HermesMediaConfig | None:
    url = env.get("STUDIOLO_HERMES_MEDIA_URL") or raw.get("baseUrl")
    if not url:
        return None
    base = validate_core_base_url(str(url))
    parts = urlsplit(str(url))
    try:
        loopback = ip_address(parts.hostname or "").is_loopback
    except ValueError:
        loopback = parts.hostname == "localhost"
    if not loopback or parts.path not in ("", "/"):
        raise ValueError("Hermes media URL must be a loopback HTTP(S) origin")
    token_file = env.get("STUDIOLO_HERMES_MEDIA_TOKEN_FILE") or raw.get("tokenFile")
    if not token_file:
        raise ValueError("Hermes media requires a dashboard token file")
    max_bytes = int(env.get("STUDIOLO_HERMES_MEDIA_MAX_BYTES") or raw.get("maxBytes", HermesMediaConfig.max_bytes))
    timeout = int(env.get("STUDIOLO_HERMES_MEDIA_TIMEOUT_SECONDS") or raw.get("timeoutSeconds", HermesMediaConfig.timeout_seconds))
    if min(max_bytes, timeout) <= 0:
        raise ValueError("Hermes media size and timeout must be positive")
    return HermesMediaConfig(base, Path(str(token_file)).expanduser(), max_bytes, timeout)


def load_alist_config(raw: Any, env: dict[str, str]) -> PublishConfig | None:
    """加载可选的 AList 外链发布配置；未配置 baseUrl 时返回 None 保持原有中继行为。"""
    section = raw if isinstance(raw, dict) else {}
    url = str(env.get("STUDIOLO_ALIST_URL") or section.get("baseUrl") or "").strip()
    if not url:
        return None
    allow_insecure = env.get("STUDIOLO_ALLOW_INSECURE_CORE", "").lower() in ("1", "true")
    base_url = validate_core_base_url(url, allow_insecure=allow_insecure)
    token = str(env.get("STUDIOLO_ALIST_TOKEN") or section.get("token") or "").strip()
    if not token:
        raise ValueError("Alist config requires token")
    mount_raw = str(env.get("STUDIOLO_ALIST_MOUNT_PATH") or section.get("mountPath") or "/dl").strip() or "/dl"
    mount_path = "/" + mount_raw.lstrip("/")

    env_hosts = env.get("STUDIOLO_ALIST_HOSTS")
    if env_hosts is not None and env_hosts.strip():
        raw_hosts: list[Any] = [item for item in env_hosts.split(",") if item.strip()]
    else:
        configured_hosts = section.get("hosts")
        if configured_hosts is None:
            raw_hosts = []
        elif isinstance(configured_hosts, (list, tuple)):
            raw_hosts = [item for item in configured_hosts if isinstance(item, str) and item.strip()]
        else:
            raise ValueError("Alist hosts must be a list of URLs")
    hosts = tuple(validate_core_base_url(str(item), allow_insecure=allow_insecure) for item in raw_hosts)

    ttl_raw = env.get("STUDIOLO_ALIST_TTL_SECONDS")
    ttl_seconds = int(ttl_raw) if ttl_raw else int(
        DEFAULT_TTL_SECONDS if section.get("ttlSeconds") is None else section["ttlSeconds"]
    )
    threshold_raw = env.get("STUDIOLO_ALIST_THRESHOLD_BYTES")
    threshold_bytes = int(threshold_raw) if threshold_raw else int(
        DEFAULT_THRESHOLD_BYTES if section.get("thresholdBytes") is None else section["thresholdBytes"]
    )
    probe_bytes = int(DEFAULT_PROBE_BYTES if section.get("probeBytes") is None else section["probeBytes"])
    probe_ttl_seconds = int(
        DEFAULT_PROBE_TTL if section.get("probeTtlSeconds") is None else section["probeTtlSeconds"]
    )
    if min(ttl_seconds, threshold_bytes, probe_bytes, probe_ttl_seconds) <= 0:
        raise ValueError("Alist ttlSeconds, thresholdBytes, probeBytes and probeTtlSeconds must be positive")
    return PublishConfig(
        base_url=base_url,
        token=token,
        mount_path=mount_path,
        hosts=hosts,
        ttl_seconds=ttl_seconds,
        threshold_bytes=threshold_bytes,
        probe_bytes=probe_bytes,
        probe_ttl_seconds=probe_ttl_seconds,
    )


def load_hermes_planner_home(raw: Any, roots: tuple[Path, ...]) -> Path | None:
    # A broken optional profile must not interrupt ordinary chat, Node startup or updates.
    if not isinstance(raw, dict) or raw.get("enabled") is not True or set(raw) != {"enabled", "profileHome"}:
        return None
    home = raw.get("profileHome")
    if not isinstance(home, str) or not home or "\x00" in home:
        return None
    path = Path(home)
    if not path.is_absolute() or path.name != "studiolo-planner":
        return None
    try:
        if (path.resolve() != path or any(path.is_relative_to(root) or root.is_relative_to(path) for root in roots)):
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    return path


def load_node_config(config_path: str | Path | None = None, environ: dict[str, str] | None = None) -> NodeConfig:
    env = dict(os.environ if environ is None else environ)
    raw: dict[str, Any] = {}
    if config_path is not None:
        raw = json.loads(Path(config_path).read_text(encoding="utf-8"))

    core_url = validate_core_base_url(
        env.get("STUDIOLO_CORE_URL") or str(raw.get("coreUrl") or ""),
        allow_insecure=env.get("STUDIOLO_ALLOW_INSECURE_CORE", "").lower() in ("1", "true"),
    )
    token_env = str(raw.get("nodeTokenEnv") or "STUDIOLO_NODE_TOKEN")
    token = (env.get(token_env) or raw.get("nodeToken") or "").strip()
    if not token.startswith("sn_live_"):
        raise ValueError("Node credential must start with sn_live_")

    env_roots = [x for x in env.get("STUDIOLO_ALLOWED_ROOTS", "").split(os.pathsep) if x]
    roots = canonicalize_roots(env_roots or raw.get("allowedRoots") or [])

    direct_raw = raw.get("directTransfer") or {}
    direct_cfg = DirectTransferConfig(
        enabled=bool(direct_raw.get("enabled", True)),
        bind_host=str(env.get("STUDIOLO_DIRECT_HOST") or direct_raw.get("bindHost") or "127.0.0.1"),
        port=int(env.get("STUDIOLO_DIRECT_PORT") or direct_raw.get("port") or 18910),
        advertise_urls=tuple(direct_raw.get("advertiseUrls") or ()),
    )
    providers = dict(raw.get("providers") or {})
    hermes = {**(providers.get("hermes") or {}), **(raw.get("hermes") or {})}
    hermes["transport"] = str(env.get("STUDIOLO_HERMES_TRANSPORT") or hermes.get("transport") or "ws").strip().lower()
    if hermes["transport"] not in ("ws", "acp"):
        raise ValueError("Hermes transport must be ws or acp")
    for key, suffix in (("wsPort", "WS_PORT"), ("wsUrl", "WS_URL"), ("wsTokenFile", "WS_TOKEN_FILE"),
                        ("wsToken", "WS_TOKEN")):
        if value := env.get(f"STUDIOLO_HERMES_{suffix}"):
            hermes[key] = value
    providers["hermes"] = hermes
    ingest_override = env.get("STUDIOLO_CORE_INGEST_ENABLED")
    orch_override = env.get("STUDIOLO_ORCH_DISPATCH")
    ingest_interval = int(env.get("STUDIOLO_CORE_INGEST_INTERVAL_SECONDS") or raw.get(
        "coreIngestIntervalSeconds", NodeConfig.core_ingest_interval_seconds,
    ))
    if ingest_interval <= 0:
        raise ValueError("Core ingest interval must be positive")
    return NodeConfig(
        core_url=core_url,
        node_token=token,
        allowed_roots=roots,
        direct=direct_cfg,
        providers=providers,
        hermes_media=load_hermes_media_config(raw.get("hermesMedia") or {}, env),
        alist=load_alist_config(raw.get("alist"), env),
        hermes_planner_home=load_hermes_planner_home(raw.get("hermesPlanner"), roots),
        core_ingest_enabled=(
            bool(raw.get("coreIngestEnabled", NodeConfig.core_ingest_enabled))
            if ingest_override is None else ingest_override.strip().lower() in {"1", "true"}
        ),
        core_ingest_interval_seconds=ingest_interval,
        orch_dispatch_enabled=(
            raw.get("orchDispatchEnabled", NodeConfig.orch_dispatch_enabled) is True
            if orch_override is None else orch_override.strip().lower() in {"1", "true"}
        ),
    )
