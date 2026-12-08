#!/usr/bin/env python3
"""Rehearse patched Hermes's real authenticated WebSocket without a service or model account."""
import argparse
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

FIXTURE_MARKER = '.studiolo-qa-only'
REQUEST = 'canonical.request.json'
RELEASE = 'canonical.release.json'
STATUS = 'canonical.status.json'


def _confine():
    home = Path(os.environ['HERMES_HOME'])
    if (home.name != 'hermes-fixture' or home.parent.parent != Path(tempfile.gettempdir()).resolve()
            or not home.parent.name.startswith('studiolo-hermes-fence-')
            or not (home.parent / FIXTURE_MARKER).is_file() or home.resolve() != home
            or Path.home() != home.parent / 'user'):
        raise RuntimeError('provision a disposable test home with the harness launcher')
    return home


def _marker(state, name=REQUEST, *, nonce=None, raw=None, mode=0o600):
    nonce = nonce or uuid4().hex
    fd, path = tempfile.mkstemp(dir=state)
    with os.fdopen(fd, 'w') as output:
        os.fchmod(output.fileno(), mode)
        output.write(raw if raw is not None else json.dumps({'nonce': nonce}))
    os.replace(path, state / name)
    return nonce


async def _until(predicate, timeout=9):
    async with asyncio.timeout(timeout):
        while not (value := predicate()):
            await asyncio.sleep(.04)
        return value


def _status(state, nonce, instance_id):
    try:
        path = state / STATUS
        info = path.stat()
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if data.get('nonce') != nonce:
        return None
    assert set(data) == {'nonce', 'pid', 'instanceId', 'publishedAt', 'canonicalAdmitting', 'scope', 'wholeGatewayProven'}
    assert data['pid'] == os.getpid() and data['instanceId'] == instance_id
    assert data['canonicalAdmitting'] is False and data['wholeGatewayProven'] is False
    assert data['scope'] == 'canonical-ws' and stat.S_IMODE(info.st_mode) == 0o600 and info.st_uid == os.getuid()
    assert 0 <= time.time() - data['publishedAt'] < 3
    return data


async def _rpc(ws, method, *, expect=None, **params):
    rid = uuid4().hex
    await ws.send(json.dumps({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params}))
    async with asyncio.timeout(8):
        while True:
            frame = json.loads(await ws.recv())
            if frame.get('id') == rid:
                if expect:
                    assert frame.get('error', {}).get('message') == expect, (method, frame.get('error'))
                    assert frame.get('error', {}).get('code') == 4001, method
                    return None
                assert 'result' in frame, (method, frame.get('error'))
                return frame['result']


async def _exercise():
    home = _confine()
    # Import only after the disposable home and scrubbed child environment exist.
    import websockets

    from gateway import session_finite
    from gateway.config import Platform
    from gateway.run import GatewayRunner
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from gateway.runtime_bootstrap import TicketStore
    from gateway.session import SessionSource
    from gateway.session_authority import LiveSession, initialize_session_authority
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import close_stores_under

    state = home / '.studiolo-maintenance'
    instance, sid = uuid4().hex, 'disposable-canonical-ws'
    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id=instance)
    authority.persistence.sessions.create(NewSession(session_id=sid, source='telegram'))
    live = authority.sessions[sid] = LiveSession(
        SessionSource(platform=Platform.TELEGRAM, chat_id='isolated', user_id='fixture'), 'isolated-route')
    runner.session_runtime_descriptor = {'state': 'ready', 'instance_id': instance}
    runner.session_ticket_store = TicketStore(instance, frozenset({str(home)}))
    runner._running = True

    first_started, released = asyncio.Event(), asyncio.Event()
    ran, decisions = [], []

    def response(kind, prompt_id, choice):
        decisions.append((kind, prompt_id, choice))
        released.set()

    async def offline_model(owner, ref, row):
        # Only substitute the model turn; keep authentication, gate, queue,
        # approval projection, events, and durable receipt implementation real.
        ran.append(row['request_id'])
        if row['request_id'] == 'already-running':
            live.controls.remote_responders['fixture-approval'] = response
            live.controls.register(
                sid, live.route, row['generation'], {'request_id': 'fixture-approval',
                 'command': 'fixture-text-only', 'allow_session': False, 'allow_permanent': False})
            first_started.set()
            await released.wait()
        return 'isolated fixture reply'

    async def completed(ws, admission_id):
        deadline = time.monotonic() + 9
        while time.monotonic() < deadline:
            reply = await _rpc(ws, 'prompt.receipt', session_id=sid, admission_id=admission_id)
            if reply['status'] == 'terminal':
                assert reply['outcome'] == 'completed', reply['outcome']
                return
            await asyncio.sleep(.04)
        raise AssertionError('previously admitted prompt never settled')

    session_finite.execute_finite_admission = offline_model
    api = None

    def client():
        ticket = runner.session_ticket_store.mint(profile_id=str(home), subject=f'uid:{os.getuid()}',
                                                 purpose='interactive')
        return websockets.connect(api.api_origin.replace('http:', 'ws:') + '/api/ws',
                                  subprotocols=['hermes-gateway-v1', 'hermes-gateway-ticket.' + ticket],
                                  proxy=None)

    try:
        cold_nonce = _marker(state)
        api = await start_gateway_api(runner)
        # No waiting for a second watcher tick: a marker already there gates the first request.
        async with client() as first:
            assert first.subprotocol == 'hermes-gateway-v1'
            await _rpc(first, 'session.create', request_id='cold-start', source='cli', expect='runtime_draining')
        await _until(lambda: _status(state, cold_nonce, instance))
        _marker(state, RELEASE, nonce=cold_nonce)
        await _until(lambda: not runner.studiolo_canonical_maintenance.held)

        async with client() as before:
            await _rpc(before, 'session.resume', session_id=sid, omit_messages=True)
            running = await _rpc(before, 'prompt.submit', session_id=sid, input_id='already-running', text='first')
            assert running['status'] == 'queued'
            await asyncio.wait_for(first_started.wait(), 9)
            queued = await _rpc(before, 'prompt.submit', session_id=sid, input_id='already-queued', text='second')
            assert queued['status'] == 'queued'

            nonce = _marker(state)
            seen = await _until(lambda: _status(state, nonce, instance))
            await _rpc(before, 'prompt.submit', session_id=sid, input_id='blocked-old-socket',
                       text='not admitted', expect='runtime_draining')
            # Fresh, one-use authenticated connection during the same held lease.
            async with client() as after:
                assert after.subprotocol == 'hermes-gateway-v1'
                resumed = await _rpc(after, 'session.resume', session_id=sid, omit_messages=True)
                wanted = next(p for p in resumed['prompts'] if p['prompt_id'] == 'fixture-approval')
                refused = {'prompt.submit': {'session_id': sid, 'input_id': 'blocked-new-socket', 'text': 'not admitted'},
                           'session.create': {'request_id': 'create', 'source': 'cli'},
                           'session.resume': {'session_id': 'not-a-live-session'},
                           'cron.submit': {'job_id': 'fixture-job', 'request_id': 'try', 'extra_prompt': ''},
                           'kanban.run': {'card_id': 'fixture-card'},
                           'cron.create': {},
                           'worker.register': {},
                           'worker.persist': {'operation': 'child.reserve'},
                           'command.dispatch': {'session_id': sid, 'name': 'help'}}
                for name, payload in refused.items():
                    await _rpc(after, name, expect='runtime_draining', **payload)
                choice = await _rpc(after, 'approval.respond', session_id=sid,
                                    prompt_id=wanted['prompt_id'], execution_generation=wanted['execution_generation'],
                                    choice='deny')
                assert choice['status'] == 'resolved'
                assert decisions == [('approval', 'fixture-approval', 'deny')]
                for receipt in (running, queued):
                    await completed(after, receipt['admission_id'])
                assert (state / REQUEST).is_file()
                assert ran == ['already-running', 'already-queued']
                await _until(lambda: (
                    later if (later := _status(state, nonce, instance)) is not None
                    and later['publishedAt'] > seen['publishedAt'] else None))

                # Fresh legitimate request, then malformed replacement: no
                # duplicate proof generation or fallback to open admission.
                _marker(state, raw='{"nonce":"rehearsal-invalid"}')
                await asyncio.sleep(.65)
                await _rpc(after, 'prompt.submit', session_id=sid, input_id='bad-lease',
                           text='not admitted', expect='runtime_draining')
                _marker(state, mode=0o644)
                await asyncio.sleep(.65)
                await _rpc(after, 'prompt.submit', session_id=sid, input_id='public-lease',
                           text='not admitted', expect='runtime_draining')
                # Losing a marker or replacing its entire directory cannot
                # be interpreted as permission to accept new tasks.
                (state / REQUEST).unlink()
                await asyncio.sleep(.65)
                await _rpc(after, 'prompt.submit', session_id=sid, input_id='missing-request',
                           text='not admitted', expect='runtime_draining')
                moved = state.with_name('.studiolo-maintenance-displaced')
                state.rename(moved)
                await asyncio.sleep(.65)
                await _rpc(after, 'prompt.submit', session_id=sid, input_id='missing-directory',
                           text='not admitted', expect='runtime_draining')
                moved.rename(state)
                latest = _marker(state)
                await _until(lambda: _status(state, latest, instance))
                _marker(state, RELEASE, nonce=nonce)
                await asyncio.sleep(.65)
                await _rpc(after, 'prompt.submit', session_id=sid, input_id='wrong-release',
                           text='not admitted', expect='runtime_draining')
                _marker(state, RELEASE, nonce=latest)
                await _until(lambda: not runner.studiolo_canonical_maintenance.held)
                resumed = await _rpc(after, 'prompt.submit', session_id=sid, input_id='after-release', text='third')
                await completed(after, resumed['admission_id'])

        rows = authority.persistence.admissions.list(session_id=sid, pending_only=False)
        assert {row.request_id for row in rows} == {'already-running', 'already-queued', 'after-release'}
        print(json.dumps({'coldStartFenced': True, 'newCanonicalAdmissionRejected': True,
                          'authenticatedReconnectWorked': True, 'pendingApprovalAndBothReceiptsSettled': True,
                          'unsafeOrMissingMarkerFailedClosed': True, 'wrongReleaseRejected': True,
                          'releaseResumedAdmission': True,
                          'scope': 'canonical-ws', 'wholeGatewayProven': False}, sort_keys=True))
    finally:
        released.set()
        if live.task is not None:
            with suppress(Exception):
                await asyncio.wait_for(live.task, 4)
        if api is not None:
            await stop_gateway_api(api)
        close_stores_under(home)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, help='clean, already patched v0.23.6 source tree')
    parser.add_argument('--dependency-path', action='append', default=[],
                        help='optional extra site-packages directory; may be repeated')
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    if not (source / 'gateway/studiolo_canonical_maintenance.py').is_file():
        parser.error('source must have the pinned patch applied')
    with tempfile.TemporaryDirectory(prefix='studiolo-hermes-fence-') as folder:
        temp = Path(folder).resolve()
        home, user = temp / 'hermes-fixture', temp / 'user'
        home.mkdir(mode=0o700)
        user.mkdir(mode=0o700)
        (home / '.studiolo-maintenance').mkdir(mode=0o700)
        (temp / FIXTURE_MARKER).touch()
        loopback = 'http://127.0.0.1:1/v1'  # The fixture replaces inference; no listener or credentials here.
        (home / 'config.yaml').write_text(json.dumps({
            'model': {'provider': 'custom', 'default': 'fixture-model', 'base_url': loopback},
            'auxiliary': {'title_generation': {'enabled': False}}, 'platform_toolsets': {'cli': []}}))
        (home / 'models_dev_cache.json').write_text('{"offline":{"id":"offline","env":[],"models":{}}}')
        deps = [str(Path(p).resolve(strict=True)) for p in args.dependency_path]
        env = {'PATH': os.defpath, 'LANG': 'C.UTF-8', 'HOME': str(user), 'USERPROFILE': str(user),
               'TMPDIR': str(temp.parent), 'NO_PROXY': '*', 'HERMES_HOME': str(home),
               'HERMES_DISABLE_LAZY_INSTALLS': '1', 'HERMES_STUDIOLO_CANONICAL_MAINTENANCE': '1',
               'PYTHONPATH': os.pathsep.join([str(source), *deps]), 'OPENAI_API_KEY': 'loopback-fixture',
               'OPENAI_BASE_URL': loopback, 'PYTHONDONTWRITEBYTECODE': '1'}
        code = "import asyncio,runpy,sys; asyncio.run(runpy.run_path(sys.argv[1])['_exercise']())"
        subprocess.run([sys.executable, '-B', '-c', code, str(Path(__file__).resolve())],
                       cwd=source, env=env, stdin=subprocess.DEVNULL, check=True, timeout=70)


if __name__ == '__main__':
    main()
