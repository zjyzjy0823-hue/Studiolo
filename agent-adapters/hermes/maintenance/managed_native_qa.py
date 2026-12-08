#!/usr/bin/env python3
"""Real Hermes managed listener and durable receipts against a disposable loopback model."""
import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, closing, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

from native_gateway_qa import _marker, _rpc, _until, RELEASE, STATUS


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, data, mime='application/json'):
        self.send_response(200)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        with suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(data)

    def do_GET(self):
        self._send(b'{"data": []}')

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        text = next(m['content'] for m in reversed(body['messages']) if m['role'] == 'user')
        self.server.rows.append((text, bool(body.get('tools'))))
        if text == 'fixture-block':
            self.server.started.set()
            self.server.release.wait(24)
        elif text == 'fixture-node':
            self.server.node_started.set()
            self.server.node_release.wait(24)
        message = {'role': 'assistant', 'content': 'MANAGED_FIXTURE:' + text}
        if body.get('stream'):
            delta = json.dumps({'id': 'fixture', 'object': 'chat.completion.chunk',
                                'choices': [{'index': 0, 'delta': message, 'finish_reason': 'stop'}]})
            self._send(f'data: {delta}\n\ndata: [DONE]\n\n'.encode(), 'text/event-stream')
        else:
            self._send(json.dumps({'id': 'fixture', 'choices': [{'index': 0, 'message': message,
                        'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 5,
                        'total_tokens': 15}}).encode())


@asynccontextmanager
async def _node_wire(home, real, component_credentials):
    """Exercise Node's real fleet websocket command receiver; the endpoint is a frame harness, not Core."""
    import websockets
    from agent_node.config import load_node_config
    from agent_node.daemon import AgentNodeDaemon

    workspace = home.parent / 'workspace'
    workspace.mkdir(mode=0o700)
    connected = asyncio.Queue()

    async def fleet(ws):
        auth = json.loads(await ws.recv())
        await ws.send(json.dumps({'type': 'NodeReady', 'nodeId': 'dfc35c69-397e-4ff0-8af9-d299897c70b2'}))
        await connected.put((ws, auth))
        await ws.wait_closed()

    async with AsyncExitStack() as resources:
        server = await resources.enter_async_context(websockets.serve(fleet, '127.0.0.1', 0))
        config = home.parent / 'node.json'
        config.write_text(json.dumps({'coreUrl': f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}',
            'nodeToken': 'sn_live_isolated_hermes_node_fixture', 'allowedRoots': [str(workspace)],
            'directTransfer': {'enabled': False},
            'providers': {**{name: {'enabled': False} for name in ('codex', 'dsh', 'opencode', 'antigravity')},
                          'hermes': {'wsManagedNative': {'profileHome': str(home), 'workspace': str(workspace)}}}}))
        config.chmod(0o600)
        proc = task = None
        try:
            if real:
                proc = await asyncio.create_subprocess_exec(sys.executable, '-m', 'agent_node', '--config', str(config))
            else:
                from unittest.mock import patch
                resources.enter_context(patch('agent_node.adapters.hermes_native.credentials', side_effect=component_credentials))
                task = asyncio.create_task(AgentNodeDaemon(load_node_config(config)).run_forever())
            ws, auth = await asyncio.wait_for(connected.get(), 15)
            assert auth['type'] == 'auth' and auth['token'] == 'sn_live_isolated_hermes_node_fixture'
            route, = auth['hello']['adapters']
            assert route['status'] == 'ready' and route['version'] == 'gateway-ws-managed-native-text', route
            assert not {'cron', 'worktree', 'files', 'models', 'approval'} & set(route['capabilities'])

            async def send(kind, request, **params):
                await ws.send(json.dumps({'type': kind, 'provider': 'hermes', 'requestId': request, **params}))

            async def collect(request, *expect):
                events = []
                async with asyncio.timeout(19):
                    while True:
                        frame = json.loads(await ws.recv())
                        if frame.get('requestId') != request:
                            continue
                        assert str(home) not in json.dumps(frame), 'private Hermes path leaked to Node client'
                        events.append(frame)
                        if frame['type'] in expect:
                            return frame, events
                        assert frame['type'] != 'Failed', frame

            yield workspace, send, collect
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            if proc is not None and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except TimeoutError:
                    proc.kill()  # Exclusively the disposable Node subprocess.
                    await proc.wait()


def _node_receipt_id(home, session_id, request_id):
    db = home / 'state.db'
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=2)) as conn:
        row, = conn.execute('SELECT admission_id FROM session_admissions WHERE target_session_id=? AND request_id=?',
                            (session_id, request_id))
    return row[0]


async def _qa(home, model, real, include_node=False):
    import httpx
    import websockets
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from gateway.runtime_ownership import process_ownership
    from gateway.session import SessionSource
    from gateway.studiolo_managed_native import ManagedNativeProfile, SCOPE, prepare, required_config
    from persistence_assembly import close_stores_under

    private = home / '.studiolo-maintenance'
    url = f'http://127.0.0.1:{model.server_port}/v1'
    for path, content in ((home / '.studiolo-native.json', {'profile': SCOPE}),
                          (home / 'config.yaml', required_config('test-model', url))):
        path.write_text(json.dumps(content))
        path.chmod(0o600)
    (home / 'models_dev_cache.json').write_text('{"offline":{"id":"offline","env":[],"models":{}}}')
    os.environ.update(OPENAI_BASE_URL=url, OPENAI_API_KEY='fixture-only')
    nonce = _marker(private)
    runner = profile = listener = process = None
    instance = origin = None
    epoch = 0
    node_sid = node_admission = None
    resources = AsyncExitStack()

    def component_credentials(path):
        from agent_node.adapters.hermes_native import Runtime, WS_PROTOCOL
        assert not real and path == home
        ticket = runner.session_ticket_store.mint(profile_id=str(home), subject=f'uid:{os.getuid()}', purpose='interactive')
        return (Runtime(str(home), instance, epoch, origin.replace('http:', 'ws:') + '/api/ws'),
                [WS_PROTOCOL, 'hermes-gateway-ticket.' + ticket])

    def info(idle):
        try:
            data = json.loads((private / STATUS).read_text())
        except FileNotFoundError:
            return None
        if data.get('nonce') != nonce or data.get('instanceId') != instance:
            return None
        assert data['scope'] == SCOPE and data['wholeGatewayProven'] is False and data['canonicalAdmitting'] is False
        assert data['nativeControlVerified'] is real
        return data if data['managedNativeIdle'] is idle and time.time() - data['publishedAt'] < 3 else None

    async def control(verb, params=None):
        from gateway.control_socket import query_gateway_control
        return await asyncio.to_thread(query_gateway_control, home, verb, params=params, timeout=2.0)

    async def start():
        nonlocal profile, runner, listener, process, epoch, instance, origin
        if real:
            process = await asyncio.create_subprocess_exec(sys.executable, '-m', 'gateway.studiolo_managed_native')
            async with asyncio.timeout(15):
                while process.returncode is None:
                    reply = await control('identify')
                    if reply and reply.get('state') == 'ready':
                        epoch, instance, origin = reply['authority_epoch'], reply['instance_id'], reply['api_origin']
                        return
                    await asyncio.sleep(.05)
            raise RuntimeError('native CLI did not establish its private control socket')
        profile = ManagedNativeProfile(home)
        process_ownership.reserve([home], purpose='studiolo-native')
        runner = await prepare(profile)
        # Component mode has no OS socket. No CLI flag can bypass socket setup.
        profile.bound = True
        listener = await start_gateway_api(runner)
        runner.session_runtime_descriptor['state'] = 'ready'
        epoch, instance, origin = (runner.session_authority.epoch,
                                  runner.session_runtime_descriptor['instance_id'], listener.api_origin)

    async def stop(clean=True):
        nonlocal listener, runner, profile, process
        if process is not None and process.returncode is None:
            process.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), 8)
            except TimeoutError:
                process.kill()  # This PID and home are exclusively test fixtures.
                await process.wait()
                if clean:
                    raise
            if clean:
                assert process.returncode == 0
        if not real:
            if profile is not None:
                profile.bound = False
            if listener is not None:
                await stop_gateway_api(listener)
            close_stores_under(home)
            process_ownership.release(home)
        listener = runner = profile = process = None

    async def client(purpose='interactive', path='/api/ws', **opts):
        if real:
            reply = await control('session-ticket', {'profile_id': str(home), 'instance_id': instance, 'purpose': purpose})
            ticket = reply['ticket'] if reply else 'fixture-invalid'
        else:
            ticket = runner.session_ticket_store.mint(profile_id=str(home), subject=f'uid:{os.getuid()}', purpose=purpose)
        return await websockets.connect(origin.replace('http:', 'ws:') + path, proxy=None,
                       subprotocols=['hermes-gateway-v1', 'hermes-gateway-ticket.' + ticket], **opts)

    async def receipt(ws, sid, aid, expected):
        async with asyncio.timeout(19):
            while True:
                r = await _rpc(ws, 'prompt.receipt', session_id=sid, admission_id=aid, include_result=True)
                if r['status'] == 'terminal':
                    assert r['outcome'] == 'completed' and r.get('result', {}).get('final_response') == 'MANAGED_FIXTURE:' + expected
                    return
                await asyncio.sleep(.07)

    try:
        await start()
        async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
            for route in ('/api/gateway/drain', '/api/auth/ws-ticket', '/api/pty', '/v1/chat/completions',
                          '/api/chat', '/api/webhook', '/api/cron/run', '/api/sessions'):
                reply = await http.post(origin + route, json={})
                assert reply.status_code == 404 and reply.json()['error'] == 'managed_native_http_disabled', route
        for opts in ({'path': '/api/ws?token=test'}, {'path': '/api/pty'}, {'origin': 'http://127.0.0.1'},
                     {'purpose': 'worker-adoption'}):
            try:
                ws = await client(**opts)
            except websockets.InvalidStatus:
                pass
            else:
                await ws.close()
                raise AssertionError('alternate transport admitted')
        if runner is not None:
            try:
                await runner._handle_message(MessageEvent(text='fixture', source=SessionSource(
                    platform=Platform.TELEGRAM, chat_id='fixture', user_id='fixture')))
            except ValueError:
                pass
            else:
                raise AssertionError('direct platform ingress admitted')

        a = await client()
        try:
            await _rpc(a, 'session.create', source='cli', request_id='cold', expect='runtime_draining')
            await _until(lambda: info(True))
            _marker(private, RELEASE, nonce=nonce)
            await _until(lambda: not (private / STATUS).exists())
            if include_node:
                workspace, send, collect = await resources.enter_async_context(_node_wire(home, real, component_credentials))
                await send('session.open', 'node-open', cwd=str(workspace))
                opened, _ = await collect('node-open', 'SessionOpened')
                node_sid = opened['sessionId']
                assert opened['cwd'] == str(workspace)
                await send('prompt.send', 'node-turn', sessionId=node_sid, text='fixture-node')
                accepted, _ = await collect('node-turn', 'Accepted')
                assert accepted['runId'] == 'node-turn'
                assert await asyncio.to_thread(model.node_started.wait, 16), 'Node dispatch did not reach the model'
                node_admission = await asyncio.to_thread(_node_receipt_id, home, node_sid, 'node-turn')
                nonce = _marker(private)
                await _until(lambda: info(False))
                await send('session.open', 'node-blocked', cwd=str(workspace))
                refused, _ = await collect('node-blocked', 'Failed')
                assert 'runtime_draining' in refused['message'], refused
                model.node_release.set()
                completed, events = await collect('node-turn', 'Completed')
                assert completed['runId'] == 'node-turn' and completed['sessionId'] == node_sid
                assert 'MANAGED_FIXTURE:fixture-node' in ''.join(
                    row.get('text', '') for row in events if row['type'] == 'TextDelta')
                await _until(lambda: info(True))
                _marker(private, RELEASE, nonce=nonce)
                await _until(lambda: not (private / STATUS).exists())
            sid = (await _rpc(a, 'session.create', source='cli', request_id='text-session'))['session_id']
            for name in ('cron.submit', 'kanban.run', 'bot_relay.deliver', 'a2a.forward', 'worker.register', 'config.set'):
                await _rpc(a, name, expect='managed_native_method_disabled')
            await _rpc(a, 'session.create', source='cli', request_id='tools', toolsets=['terminal'],
                       expect='managed_native_method_disabled')
            await _rpc(a, 'prompt.submit', session_id=sid, input_id='command', text='/cron',
                       expect='managed_native_method_disabled')
            first = await _rpc(a, 'prompt.submit', session_id=sid, input_id='first', text='fixture-block', finite=True)
            assert await asyncio.to_thread(model.started.wait, 16), 'real loopback model never started'
            second = await _rpc(a, 'prompt.submit', session_id=sid, input_id='second', text='fixture-queued', finite=True)
            nonce = _marker(private)
            await _until(lambda: info(False))
            await _rpc(a, 'prompt.submit', session_id=sid, input_id='blocked', text='no', expect='runtime_draining')
            b = await client()
            try:
                await _rpc(b, 'session.resume', session_id=sid, omit_messages=True)
                await _rpc(b, 'prompt.submit', session_id=sid, input_id='blocked-reconnect', text='no',
                           expect='runtime_draining')
                model.release.set()
                await receipt(b, sid, first['admission_id'], 'fixture-block')
                await receipt(b, sid, second['admission_id'], 'fixture-queued')
                await _until(lambda: info(True))
            finally:
                await b.close()
        finally:
            await a.close()

        old_instance, old_epoch = instance, epoch
        await stop()
        await start()
        assert instance != old_instance and epoch > old_epoch
        await _until(lambda: info(True))
        b = await client()
        try:
            await _rpc(b, 'session.resume', session_id=sid, omit_messages=True)
            await receipt(b, sid, first['admission_id'], 'fixture-block')
            await receipt(b, sid, second['admission_id'], 'fixture-queued')
            if include_node:
                await _rpc(b, 'session.resume', session_id=node_sid, omit_messages=True)
                await receipt(b, node_sid, node_admission, 'fixture-node')
                await send('session.history', 'node-history', sessionId=node_sid)
                history, _ = await collect('node-history', 'SessionHistory')
                assert any(row['role'] == 'assistant' and row.get('text') == 'MANAGED_FIXTURE:fixture-node'
                           for row in history['messages']), history
            await _rpc(b, 'prompt.submit', session_id=sid, input_id='still-blocked', text='no', expect='runtime_draining')
            _marker(private, RELEASE, nonce=nonce)
            await _until(lambda: not (private / STATUS).exists())
            last = await _rpc(b, 'prompt.submit', session_id=sid, input_id='last', text='fixture-released', finite=True)
            await receipt(b, sid, last['admission_id'], 'fixture-released')
            nonce = _marker(private)
            await _until(lambda: info(True))
        finally:
            await b.close()
        assert model.rows == ([('fixture-node', False)] if include_node else []) + [
            ('fixture-block', False), ('fixture-queued', False), ('fixture-released', False)]
        print(json.dumps({'scopedManagedNative': True, 'externalRestAndTransportRefused': True,
                          'schedulerAndSideProducerRpcRefused': True, 'modelTurns': len(model.rows),
                          'busyNotIdle': True, 'durableReceiptsAfterRestart': True,
                          'fencedUntilExplicitRelease': True, 'nativeControlProcess': real,
                          **({'nodeFleetTextDispatch': True, 'nodeAdmissionReceiptAfterRestart': True,
                              'nodeHistoryAfterRestart': True} if include_node else {})}))
    finally:
        model.release.set()
        model.node_release.set()
        await resources.aclose()
        await stop(False)


def _child(real, include_node=False):
    home = Path(os.environ['HERMES_HOME'])
    if (home.name != 'studiolo-native-hermes' or home.resolve() != home
            or not home.parent.name.startswith('studiolo-managed-hermes-')
            or home.parent.parent != Path(tempfile.gettempdir()).resolve()
            or not (home.parent / '.isolated-hermes-fixture').is_file() or Path.home() != home.parent / 'user'):
        raise RuntimeError('isolated test home required')
    model = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    model.rows = []
    model.started, model.release = threading.Event(), threading.Event()
    model.node_started, model.node_release = threading.Event(), threading.Event()
    threading.Thread(target=model.serve_forever, daemon=True).start()
    try:
        asyncio.run(_qa(home, model, real, include_node))
    finally:
        model.release.set()
        model.node_release.set()
        model.shutdown()
        model.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--dependency-path', action='append', default=[])
    parser.add_argument('--native-process', action='store_true')
    parser.add_argument('--node-dispatch', action='store_true')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='studiolo-managed-hermes-') as folder:
        scratch = Path(folder).resolve()
        home = scratch / 'studiolo-native-hermes'
        home.mkdir(mode=0o700)
        (home / '.studiolo-maintenance').mkdir(mode=0o700)
        (scratch / 'user').mkdir(mode=0o700)
        (scratch / '.isolated-hermes-fixture').touch(mode=0o600)
        paths = [str(args.source.resolve(strict=True)), str(Path(__file__).resolve().parent)]
        if args.node_dispatch:
            paths.append(str(Path(__file__).resolve().parents[3] / 'agent-node'))
        paths += [str(Path(x).resolve(strict=True)) for x in args.dependency_path]
        env = {'PATH': os.defpath, 'HOME': str(scratch / 'user'), 'TMPDIR': str(scratch.parent),
               'LANG': 'C.UTF-8', 'HERMES_HOME': str(home), 'HERMES_DISABLE_LAZY_INSTALLS': '1',
               'HERMES_STUDIOLO_CANONICAL_MAINTENANCE': '1', 'NO_PROXY': '*',
               'PYTHONPATH': os.pathsep.join(paths), 'PYTHONDONTWRITEBYTECODE': '1',
               'STUDIOLO_SESSION_EVENTS': '0'}
        subprocess.run([sys.executable, '-B', '-c',
                        'import managed_native_qa,sys; managed_native_qa._child(*(x=="1" for x in sys.argv[1:]))',
                        str(int(args.native_process)), str(int(args.node_dispatch))],
                       env=env, cwd=args.source.resolve(), timeout=155, check=True)


if __name__ == '__main__':
    main()
