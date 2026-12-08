"""Opt-in transport for the dedicated Hermes text profile, never the Dashboard."""

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import sys
from time import monotonic
from uuid import uuid4

SCOPE = "managed-native-loopback-text-v1"
WS_PROTOCOL = "hermes-gateway-v1"


def _private(path: Path, is_kind) -> os.stat_result:
    info = path.lstat()
    if not is_kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Unsafe managed Hermes control path")
    return info


def _read_private(path: Path, limit: int) -> str:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        meta = os.fstat(file.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077 or meta.st_nlink != 1:
            raise PermissionError("Unsafe managed Hermes control file")
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Oversized managed Hermes control file")
    return data.decode("utf-8")


def _socket_path(home: Path) -> tuple[Path, tuple[int, int]]:
    if home.resolve(strict=True) != home or home.name != "studiolo-native-hermes":
        raise PermissionError("Invalid managed Hermes profile path")
    _private(home, stat.S_ISDIR)
    if json.loads(_read_private(home / ".studiolo-native.json", 256)) != {"profile": SCOPE}:
        raise PermissionError("Missing dedicated managed Hermes profile marker")
    path = home / "gateway.sock"
    try:
        meta = _private(path, stat.S_ISSOCK)
    except FileNotFoundError:
        # Hermes publishes a private pointer when the OS Unix socket path limit
        # would be exceeded. Accept only the upstream profile's hash and leaf.
        path = Path(_read_private(home / "gateway.sock.path", 256))
        key = sha256(os.fsencode(home)).hexdigest()[:16]
        if (not path.is_absolute() or path.resolve(strict=True) != path
                or path.name != "control.sock" or path.parent.name != f"hermes-gw-{key}"):
            raise PermissionError("Invalid managed Hermes socket pointer")
        _private(path.parent, stat.S_ISDIR)
        meta = _private(path, stat.S_ISSOCK)
    return path, (meta.st_dev, meta.st_ino)


def _peer_uid(peer: socket.socket) -> int:
    if hasattr(socket, "SO_PEERCRED"):
        return struct.unpack("iII", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
    if sys.platform == "darwin":
        import ctypes
        getpeereid = ctypes.CDLL(None, use_errno=True).getpeereid
        getpeereid.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)]
        getpeereid.restype = ctypes.c_int
        uid, gid = ctypes.c_uint(), ctypes.c_uint()
        if getpeereid(peer.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
            raise OSError(ctypes.get_errno(), "Cannot authenticate managed Hermes control peer")
        return uid.value
    raise PermissionError("Kernel peer credentials unavailable")


def _request(endpoint: tuple[Path, tuple[int, int]], verb: str, params: dict | None = None) -> dict:
    path, identity = endpoint
    rid = uuid4().hex
    data = {"protocol": 1, "id": rid, "verb": verb, **({"params": params} if params is not None else {})}
    deadline = monotonic() + 2
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(2)
        peer.connect(str(path))
        meta = _private(path, stat.S_ISSOCK)
        if _peer_uid(peer) != os.getuid() or (meta.st_dev, meta.st_ino) != identity:
            raise PermissionError("Managed Hermes control peer changed")
        peer.sendall(json.dumps(data).encode() + b"\n")
        line = bytearray()
        while len(line) <= 16_384 and b"\n" not in line and (left := deadline - monotonic()) > 0:
            peer.settimeout(left)
            chunk = peer.recv(4096)
            if not chunk:
                break
            line.extend(chunk)
    raw, sep, tail = line.partition(b"\n")
    if not sep or tail or len(raw) > 16_384:
        raise ValueError("Invalid managed Hermes control reply")
    answer = json.loads(raw)
    if (not isinstance(answer, dict) or answer.get("id") != rid or type(answer.get("protocol")) is not int
            or answer["protocol"] != 1 or answer.get("ok") is not True or not isinstance(answer.get("result"), dict)):
        raise PermissionError("Managed Hermes control verb refused")
    return answer["result"]


@dataclass(frozen=True)
class Runtime:
    profile: str
    instance: str
    epoch: int
    ws_url: str

    def matches(self, desc: dict) -> bool:
        return (desc.get("profile_id") == self.profile and desc.get("instance_id") == self.instance
                and type(desc.get("authority_epoch")) is int and desc["authority_epoch"] == self.epoch
                and isinstance(desc.get("capabilities"), list) and "durable-admission-v1" in desc["capabilities"])


def credentials(home: Path) -> tuple[Runtime, list[str]]:
    if not hasattr(os, "getuid") or not hasattr(socket, "AF_UNIX"):
        raise PermissionError("Managed Hermes requires a private POSIX control socket")
    endpoint = _socket_path(home)
    desc = _request(endpoint, "identify")
    instance, origin, epoch = (desc.get(k) for k in ("instance_id", "api_origin", "authority_epoch"))
    if (desc.get("studioloProfile") != SCOPE or desc.get("state") != "ready"
            or desc.get("hermes_home") != str(home)
            or desc.get("served_profiles") != [{"profile_id": str(home), "home": str(home)}]
            or type(desc.get("runtime_protocol")) is not int
            or desc["runtime_protocol"] != 1 or type(epoch) is not int or epoch < 1
            or not isinstance(instance, str) or re.fullmatch(r"[0-9a-f]{32}", instance) is None):
        raise PermissionError("Managed Hermes runtime identity did not match")
    port = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", origin) if isinstance(origin, str) else None
    if not port or int(port[1]) > 65_535:
        raise PermissionError("Managed Hermes origin is not numeric loopback")
    if _socket_path(home) != endpoint:
        raise PermissionError("Managed Hermes control socket changed")
    grant = _request(endpoint, "session-ticket", {"profile_id": str(home), "instance_id": instance,
                                                   "purpose": "interactive", "scope": "profile"})
    ticket = grant.get("ticket")
    if (grant.get("instance_id") != instance or grant.get("profile_id") != str(home)
            or type(grant.get("runtime_protocol")) is not int or grant["runtime_protocol"] != 1
            or not isinstance(ticket, str) or re.fullmatch(r"[A-Za-z0-9_-]{32,128}", ticket) is None):
        raise PermissionError("Managed Hermes ticket did not match")
    runtime = Runtime(str(home), instance, epoch, f"ws://127.0.0.1:{port[1]}/api/ws")
    return runtime, [WS_PROTOCOL, f"hermes-gateway-ticket.{ticket}"]
