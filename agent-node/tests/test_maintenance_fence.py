"""Managed Node protocol, including a real python -m agent_node against a loopback Core fixture."""

import asyncio
import json
import os
from pathlib import Path
import stat
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import websockets

from agent_node.adapters.antigravity import AntigravityAdapter
from agent_node.adapters.codex import CodexAdapter
from agent_node.adapters.dsh import DshAdapter
from agent_node.adapters.hermes import HermesAdapter
from agent_node.adapters.hermes_ws import HermesWsAdapter
from agent_node.adapters.mock import MockAdapter
from agent_node.adapters.opencode import OpenCodeAdapter
from agent_node.config import DirectTransferConfig, NodeConfig
from agent_node.daemon import AgentNodeDaemon
from agent_node.maintenance import MaintenanceFence

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='managed launchd fence is POSIX only')


@pytest.fixture
def setup(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    state = home / '.studiolo-core/ctl/state'
    state.mkdir(mode=0o700, parents=True)
    workspace = home / 'work'
    workspace.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('STUDIOLO_CTL_STATE_DIR', str(state))
    monkeypatch.setenv('STUDIOLO_SESSION_EVENTS', '0')
    return SimpleNamespace(home=home, state=state, work=workspace, request=state/'maintenance.request',
                           ack=state/'maintenance.ack', node_id=str(uuid4()))


def hold(s):
    nonce = uuid4().hex
    tmp = s.state / 'create.request'
    tmp.write_text(json.dumps({'nonce': nonce})); tmp.chmod(0o600); tmp.replace(s.request)
    return nonce


def node(s, adapters):
    conf = NodeConfig('http://127.0.0.1:1', 'sn_live_offline_fixture', (s.work,),
                      DirectTransferConfig(enabled=False), orch_dispatch_enabled=True)
    return AgentNodeDaemon(conf, adapters=adapters, staging_dir=s.home/'staging')


def test_managed_location_and_private_fresh_atomic_ack(setup, monkeypatch):
    s = setup
    fence = MaintenanceFence.from_environment()
    assert not fence.held()
    callback = lambda: True
    nonce = hold(s)
    fence.refresh(callback, None, None)
    assert fence.held() and not s.ack.exists()  # No local identity copied from config/hello.
    fence.refresh(callback, s.node_id, None)
    ack = json.loads(s.ack.read_text())
    assert set(ack) == {'nonce','pid','ts','idle','node_id','last_heartbeat'}
    assert (ack['pid'], ack['nonce'], ack['node_id'], ack['idle'], ack['last_heartbeat']) == (
        os.getpid(), nonce, s.node_id, True, None)
    assert stat.S_IMODE(s.ack.stat().st_mode) == 0o600 and abs(time.time()-ack['ts']) < 2
    with fence.work():
        fence.refresh(callback, s.node_id, 123.0)
        assert json.loads(s.ack.read_text())['idle'] is False
    assert hold(s) != nonce
    fence.refresh(lambda: False, s.node_id, None)
    assert not json.loads(s.ack.read_text())['idle']
    s.request.unlink()
    assert not fence.held()
    fence.refresh(callback, s.node_id, None)
    assert not s.ack.exists()

    monkeypatch.setenv('STUDIOLO_CTL_STATE_DIR', str(s.work))
    with pytest.raises(ValueError):
        MaintenanceFence.from_environment()
    monkeypatch.delenv('STUDIOLO_CTL_STATE_DIR')
    assert MaintenanceFence.from_environment() is None


@pytest.mark.parametrize('bad', ['invalid','duplicate','oversize','world','fifo','directory','hardlink','symlink',
                                 'parent_link','state_mode','absent_state'])
def test_uncertain_state_blocks_admission_without_ack(setup, bad):
    s = setup
    fence = MaintenanceFence.from_environment()
    nonce = hold(s)
    if bad == 'invalid':
        s.request.write_text('{"nonce":null}')
    elif bad == 'duplicate':
        s.request.write_text('{"nonce":"%s","nonce":"%s"}' % (nonce,nonce))
    elif bad == 'oversize':
        s.request.write_text(' '*400)
    elif bad == 'world':
        s.request.chmod(0o644)
    elif bad in ('fifo','directory','hardlink','symlink'):
        original = s.state/'ordinary'; s.request.rename(original)
        if bad == 'fifo': os.mkfifo(s.request, 0o600)
        elif bad == 'directory': s.request.mkdir()
        elif bad == 'hardlink': os.link(original, s.request)
        else: s.request.symlink_to(original)
    elif bad == 'parent_link':
        real = s.state.parent.with_name('real-ctl'); s.state.parent.rename(real); s.state.parent.symlink_to(real)
    elif bad == 'state_mode':
        s.state.chmod(0o755)
    else:
        s.request.unlink(); s.state.rmdir()
    assert fence.held()
    fence.refresh(lambda: True, s.node_id, 1)
    assert not s.ack.exists()


def test_external_caches_untracked_children_and_writable_proof_are_not_authority(setup):
    s = setup
    d = node(s,{})
    roots = (s.work,)
    for a in (HermesWsAdapter(roots), HermesAdapter(roots, mode='gateway'),
              HermesAdapter(roots, mode='acp', serve_url='http://127.0.0.1:1'), object()):
        d.adapters = {'upstream': a}
        assert not d._maintenance_idle()
    for a in (CodexAdapter(roots), HermesAdapter(roots), AntigravityAdapter(roots)):
        d.adapters = {a.provider:a}; d._maintenance_used_stdio.clear()
        assert d._maintenance_idle()
        a._proc = object()
        assert not d._maintenance_idle()
        a._proc = None
        d._maintenance_used_stdio.add(a.provider)
        assert not d._maintenance_idle()
    dsh = DshAdapter(roots)
    d.adapters = {'dsh':dsh}
    assert d._maintenance_idle()
    dsh._procs['task'] = SimpleNamespace(returncode=None)
    assert not d._maintenance_idle()
    dsh._procs['task'].returncode = 0
    assert d._maintenance_idle()
    d.adapters = {}
    d.config = NodeConfig('http://127.0.0.1:1', 'sn_live_offline_fixture', (s.home,))
    assert not d._maintenance_idle()


def test_held_direct_stream_and_cancelled_command_fail_closed(setup):
    s = setup
    fence = MaintenanceFence.from_environment()
    async def run():
        started, end = asyncio.Event(), asyncio.Event()
        async def downstream(scope, receive, send):
            started.set(); await end.wait()
        guarded = fence.guard_app(downstream)
        send = AsyncMock()
        stream = asyncio.create_task(guarded({'type':'http'}, None, send))
        await started.wait(); hold(s)
        assert fence.operations == 1
        await guarded({'type':'http'}, None, send)
        assert send.await_args_list[0].args[0]['status'] == 503 and fence.operations == 1
        end.set(); await stream
        assert not fence.operations
        with pytest.raises(asyncio.CancelledError):
            with fence.work(latch_on_cancel=True):
                raise asyncio.CancelledError()
        fence.refresh(lambda:True, s.node_id, None)
        assert not json.loads(s.ack.read_text())['idle']
    asyncio.run(run())


def test_real_orch_nested_prompt_settles_but_independent_reentry_is_refused(setup):
    s = setup; d = node(s, {'codex':MockAdapter((s.work,))})
    class Socket:
        def __init__(self): self.frames=[]
        async def send(self, raw):
            msg = json.loads(raw); self.frames.append(msg)
            if msg['type'] == 'OrchDispatchResult' and msg.get('ok'):
                hold(s)  # request appears precisely after Core got its dispatch receipt
                assert d._maintenance.operations > 0
    async def run():
        ws = Socket(); d._orch_dispatcher._send_report = AsyncMock()
        await d.handle_command(ws, {'type':'orch.dispatch','provider':'codex','requestId':'r','_rpcId':'r',
            'dispatchId':'dispatch','runId':'run','taskId':'task','cwd':str(s.work),'prompt':'controlled fixture'},
            node_id=s.node_id)
        await d._orch_dispatcher.finish_reports()
        assert any(f['type'] == 'Completed' for f in ws.frames)
        assert d._orch_dispatcher._send_report.await_count == 1
        await d.handle_command(ws, {'type':'prompt.send','provider':'codex','sessionId':'unrelated'},
                               node_id=s.node_id, _orch_prompt=True)
        assert ws.frames[-1]['code'] == 'node_maintenance'
        await d.handle_command(ws, {'type':'workspace.control.action','terminal':{'action':'open'},
                                    '_rpcId':'fixture'}, node_id=s.node_id)
        assert ws.frames[-1] == {'type':'WorkspaceControlResult','_rpcId':'fixture',
                                'result':{'ok':False,'code':'node_maintenance'}}
    asyncio.run(run())


@pytest.mark.parametrize("provider", ["hermes", "opencode"])
def test_external_adapter_receipt_does_not_prove_gateway_drained(setup, provider):
    """Real Node admission/receipt boundary; the provider transport is a controlled fixture."""
    s = setup
    adapter = (HermesWsAdapter((s.work,)) if provider == "hermes"
               else OpenCodeAdapter((s.work,), serve_url="http://127.0.0.1:1"))
    d = node(s, {provider: adapter})
    d._maintenance_node_id = s.node_id

    class Wire:
        def __init__(self):
            self.frames = []

        async def send(self, raw):
            self.frames.append(json.loads(raw))

    async def run():
        ws = Wire()
        started, finish = asyncio.Event(), asyncio.Event()

        async def provider_turn(*, session_id, request_id, emit, **_):
            await emit({"type": "Accepted", "sessionId": session_id, "requestId": request_id})
            started.set()
            await finish.wait()
            await emit({"type": "Completed", "sessionId": session_id, "requestId": request_id})

        adapter.send_prompt = AsyncMock(side_effect=provider_turn)

        def prompt(key):
            return {"type": "prompt.send", "provider": provider, "sessionId": "fixture-session",
                    "cwd": str(s.work), "requestId": key, "text": "isolated rehearsal"}

        first = asyncio.create_task(d.handle_command(ws, prompt("first"), node_id=s.node_id))
        try:
            await asyncio.wait_for(started.wait(), 5)
            nonce = hold(s)
            d._refresh_maintenance(time.time())
            active_ack = json.loads(s.ack.read_text())
            assert active_ack["idle"] is False
            assert active_ack["blocker"] == "external_gateway_drain_unsupported"
            await d.handle_command(ws, prompt("second"), node_id=s.node_id)
            assert any(f["type"] == "Failed" and f.get("requestId") == "second"
                       and f.get("code") == "node_maintenance" for f in ws.frames)
            assert adapter.send_prompt.await_count == 1

            finish.set()
            await asyncio.wait_for(first, 5)
            assert sum(f["type"] == "Completed" and f.get("requestId") == "first" for f in ws.frames) == 1
            assert not d._active_runs

            # A completed Node receipt is not proof that another gateway entry
            # cannot have work. Losing fresh evidence also cannot create proof.
            for heartbeat in (time.time(), None):
                d._refresh_maintenance(heartbeat)
                ack = json.loads(s.ack.read_text())
                assert ack["nonce"] == nonce and ack["idle"] is False
                assert ack["last_heartbeat"] == heartbeat
                assert ack["blocker"] == "external_gateway_drain_unsupported"
        finally:
            finish.set()
            if not first.done():
                await asyncio.wait_for(first, 5)

    asyncio.run(run())


async def await_ack(s, predicate):
    async with asyncio.timeout(12):
        while True:
            if s.ack.exists():
                ack = json.loads(s.ack.read_text())
                if predicate(ack): return ack
            await asyncio.sleep(.03)


async def frame(ws, kind):
    async with asyncio.timeout(12):
        while True:
            event = json.loads(await ws.recv())
            if event['type'] == kind: return event


def test_real_entrypoint_fences_on_boot_rebinds_heartbeat_and_resumes(setup):
    s = setup
    async def run():
        connections = asyncio.Queue()
        ready_gates = [asyncio.Event(), asyncio.Event()]
        async def core(ws):
            auth = json.loads(await ws.recv())
            assert auth['type'] == 'auth'
            gate = ready_gates.pop(0)
            await connections.put((ws, gate, auth['hello']['adapters']))
            await gate.wait()
            await ws.send(json.dumps({'type':'NodeReady','nodeId':s.node_id}))
            await ws.wait_closed()
        async with websockets.serve(core, '127.0.0.1', 0) as server:
            config = s.home/'config.json'
            providers = {name:{'enabled':name == 'mock'} for name in
                         ('codex','opencode','hermes','antigravity','dsh','openclaw','mock')}
            config.write_text(json.dumps({'coreUrl':f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}',
                'nodeToken':'sn_live_offline_fixture', 'allowedRoots':[str(s.work)],
                'directTransfer':{'enabled':False}, 'providers':providers}))
            nonce = hold(s)
            env = {'HOME':str(s.home), 'PATH':os.environ['PATH'], 'PYTHONPATH':str(Path(__file__).resolve().parents[1]),
                   'STUDIOLO_CTL_STATE_DIR':str(s.state), 'STUDIOLO_SESSION_EVENTS':'0'}
            proc = await asyncio.create_subprocess_exec(sys.executable,'-m','agent_node','--config',str(config),
                      cwd=s.work, env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                async with asyncio.timeout(12): ws, ready, routes = await connections.get()
                assert routes == [] and not s.ack.exists()
                ready.set()
                assert (await frame(ws,'NodeHeartbeat'))['adapters'] == []
                first = await await_ack(s, lambda a:a['nonce']==nonce and a['idle'] and a['last_heartbeat'])
                assert first['pid'] == proc.pid and first['node_id'] == s.node_id
                await ws.send(json.dumps({'type':'session.open','provider':'mock','cwd':str(s.work)}))
                assert (await frame(ws,'Failed'))['code'] == 'node_maintenance'
                s.request.unlink()
                await ws.send(json.dumps({'type':'session.open','provider':'mock','cwd':str(s.work)}))
                sid = (await frame(ws,'SessionOpened'))['sessionId']
                await ws.send(json.dumps({'type':'prompt.send','provider':'mock','sessionId':sid,'requestId':'one',
                                          'text':'please RUN_CMD in the fixture'}))
                permission = await frame(ws,'PermissionRequest')
                nonce = hold(s)
                await await_ack(s, lambda a:a['nonce']==nonce and not a['idle'])
                await ws.send(json.dumps({'type':'prompt.send','provider':'mock','sessionId':sid,'requestId':'two'}))
                assert (await frame(ws,'Failed'))['requestId']=='two'
                await ws.send(json.dumps({'type':'permission.respond','callId':permission['callId'],'decision':'deny'}))
                assert (await frame(ws,'Completed'))['requestId'] == 'one'
                prior = await await_ack(s, lambda a:a['nonce']==nonce and a['idle'] and a['last_heartbeat'])
                await ws.close()
                async with asyncio.timeout(12): again, ready2, routes = await connections.get()
                assert routes == []
                await await_ack(s, lambda a:a['nonce']==nonce and a['idle'] and a['last_heartbeat'] is None)
                ready2.set()
                await frame(again, 'NodeHeartbeat')
                await await_ack(s, lambda a:a['nonce']==nonce and a['idle'] and a['last_heartbeat']
                                and a['last_heartbeat']>prior['last_heartbeat'])
                await again.send(json.dumps({'type':'orch.dispatch','_rpcId':'reconnect'}))
                assert (await frame(again,'OrchDispatchResult'))['code']=='node_maintenance'
                s.request.unlink()
                await again.send(json.dumps({'type':'session.open','provider':'mock','cwd':str(s.work)}))
                assert (await frame(again,'SessionOpened'))['sessionId'] != sid
            finally:
                if proc.returncode is None:
                    proc.terminate()
                await asyncio.wait_for(proc.wait(),5)
    asyncio.run(run())
