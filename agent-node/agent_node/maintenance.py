"""Local-only admission fence for a managed Node. Never grants a remote maintenance API.

The daemon and controller share the *existence* of a request, not a timeout:
malformed/inaccessible requests fence work too, but can never earn an idle ack.
All admissions and idle snapshots are serialized by the Node event loop.
"""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time


_REQUEST = 'maintenance.request'
_ACK = 'maintenance.ack'
_INVALID = ''


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate field')
    return obj


class MaintenanceFence:
    def __init__(self, home: Path, configured: str) -> None:
        self.home = home
        if os.name != 'posix' or not home.is_absolute() or configured != str(home / '.studiolo-core/ctl/state'):
            raise ValueError('STUDIOLO_CTL_STATE_DIR must be the fixed private managed state directory')
        self.operations = 0
        # A lost transport may cancel an await while its real child/thread is
        # still executing. Never reinterpret this as positive proof of idle.
        self.uncertain = False
        self._wrote_ack = False

    @classmethod
    def from_environment(cls) -> "MaintenanceFence | None":
        value = os.environ.get('STUDIOLO_CTL_STATE_DIR')
        return cls(Path.home(), value) if value is not None else None

    @contextmanager
    def _directory(self) -> Iterator[int]:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(self.home, flags)
        try:
            for component in ('.studiolo-core', 'ctl', 'state'):
                meta = os.fstat(fd)
                if meta.st_uid != os.getuid() or stat.S_IMODE(meta.st_mode) & 0o022:
                    raise PermissionError('unsafe maintenance directory')
                child = os.open(component, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            meta = os.fstat(fd)
            if meta.st_uid != os.getuid() or stat.S_IMODE(meta.st_mode) != 0o700:
                raise PermissionError('unsafe maintenance state directory')
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _request(directory: int) -> str | None:
        try:
            fd = os.open(_REQUEST, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        except FileNotFoundError:
            return None  # Only absence of the request IN a verified directory releases the fence.
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o600 or not 0 < info.st_size <= 256):
                return _INVALID
            data = os.read(fd, 257)
        finally:
            os.close(fd)
        if len(data) != info.st_size:
            return _INVALID
        try:
            request = json.loads(data.decode('ascii'), object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            return _INVALID
        if (not isinstance(request, dict) or set(request) != {'nonce'} or not isinstance(request['nonce'], str)
                or re.fullmatch('[a-f0-9]{32}', request['nonce']) is None):
            return _INVALID
        return request['nonce']

    def held(self) -> bool:
        try:
            with self._directory() as directory:
                return self._request(directory) is not None
        except (OSError, ValueError):
            return True

    @contextmanager
    def work(self, *, latch_on_cancel: bool = False) -> Iterator[None]:
        self.operations += 1
        try:
            yield
        except asyncio.CancelledError:
            if latch_on_cancel:
                self.uncertain = True
            raise
        finally:
            self.operations -= 1

    @contextmanager
    def admit_background(self) -> Iterator[bool]:
        if self.held():
            yield False
        else:
            with self.work():
                yield True

    def guard_app(self, app):
        async def guarded(scope, receive, send):
            kind = scope['type']
            if kind not in ('http', 'websocket'):
                return await app(scope, receive, send)
            with self.admit_background() as admitted:
                if admitted:
                    return await app(scope, receive, send)  # Includes the full streaming response/session.
                if kind == 'websocket':
                    return await send({'type': 'websocket.close', 'code': 1013})
                await send({'type': 'http.response.start', 'status': 503, 'headers': [(b'retry-after', b'5')]})
                await send({'type': 'http.response.body', 'body': b'Node is in maintenance'})
        return guarded

    def refresh(self, idle: Callable[[], bool], node_id: str | None, heartbeat: float | None,
                *, unsupported_gateway: bool = False) -> None:
        """Only called in our event loop, with the last authenticated Core-issued identity."""
        try:
            with self._directory() as directory:
                nonce = self._request(directory)
                if not nonce or not node_id:
                    if self._wrote_ack:
                        try:
                            os.unlink(_ACK, dir_fd=directory)
                        except FileNotFoundError:
                            pass
                        self._wrote_ack = False
                    return
                data = {'nonce': nonce, 'pid': os.getpid(), 'node_id': node_id, 'ts': time.time(),
                        'idle': not unsupported_gateway and not self.uncertain and not self.operations and idle(),
                        'last_heartbeat': heartbeat}
                if unsupported_gateway:
                    # Optionally explains a permanent negative; never adds a path to idle.
                    data['blocker'] = 'external_gateway_drain_unsupported'
                tmp = '.maintenance-' + secrets.token_hex(16)
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                try:
                    with os.fdopen(fd, 'w', encoding='ascii') as out:
                        json.dump(data, out, allow_nan=False)
                    os.replace(tmp, _ACK, src_dir_fd=directory, dst_dir_fd=directory)
                    self._wrote_ack = True
                finally:
                    try:
                        os.unlink(tmp, dir_fd=directory)
                    except FileNotFoundError:
                        pass
        except (OSError, ValueError):
            # A missing/corrupt state directory can't manufacture an ack. Admissions
            # still fail closed. The controller requires a matching, fresh process ack.
            return
