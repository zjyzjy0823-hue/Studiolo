import asyncio
import json

import pytest

from agent_node.adapters.acp_support import parse_model_state, split_tier
from test_antigravity_acp_core import fake_agy, records, submit


def rpc_calls(log):
    return [(row["method"], row["params"]) for row in records(log) if "method" in row]


def test_parse_model_families_and_efforts():
    session = {
        "models": {"currentModelId": "gemini-4-neon-high"},
        "configOptions": [
            {"id": "model", "type": "select", "currentValue": "gemini-4", "options": [
                {"value": "gemini-4", "name": "Gemini 4"}, {"value": "gemini-4-neon"},
                {"name": "missing ID"},
            ]},
            {"id": "thought_level", "type": "select", "currentValue": "medium", "options": [
                {"value": value} for value in ("LOW", "medium", "high", "xhigh")
            ]},
            {"id": "model", "type": "text", "currentValue": "ignored"},
            None,
        ],
    }
    families = [{"id": "gemini-4", "label": "Gemini 4"}, {"id": "gemini-4-neon", "label": "gemini-4-neon"}]
    efforts = ["low", "medium", "high", "xhigh"]
    assert parse_model_state(session) == {"families": families, "efforts": efforts,
                                          "currentFamily": "gemini-4-neon", "currentEffort": "high"}
    assert split_tier("gemini-4-neon", families, efforts) == ("gemini-4-neon", None)
    assert split_tier("gemini-4-neon-preview", families, efforts) == ("gemini-4-neon", None)
    assert split_tier("gemini-40-high", families, efforts) == (None, None)
    session["models"]["currentModelId"] = "unknown-high"
    assert parse_model_state(session) == {"families": families, "efforts": efforts,
                                          "currentFamily": "gemini-4", "currentEffort": "medium"}


@pytest.mark.parametrize("has_sessions", [True, False])
def test_list_models_warms_from_session(fake_agy, tmp_path, has_sessions):
    setup, log = fake_agy

    async def run():
        async with setup(FAKE_AGY_LIST_EMPTY="" if has_sessions else "1") as adapter:
            expected = [{"id": family, "label": family, "provider": "antigravity",
                         "efforts": ["low", "medium", "high", "xhigh"], "defaultEffort": default}
                        for family, default in (("gemini-4-neon", "high"), ("gemini-3.8-flash", None))]
            assert await adapter.list_models() == expected
            assert await adapter.list_models() == expected

    asyncio.run(run())
    calls = rpc_calls(log)
    assert [method for method, _ in calls] == [
        "initialize", "session/list", "session/resume" if has_sessions else "session/new",
    ]
    assert calls[-1][1] == ({"sessionId": "listed-1", "cwd": str(tmp_path)} if has_sessions else
                            {"cwd": str(tmp_path), "mcpServers": []})


def test_set_model_normalizes_id_and_reads_back_empty_result(fake_agy, tmp_path):
    setup, log = fake_agy

    async def run():
        async with setup() as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            assert await adapter.set_session_model(session_id=sid, model_id="gemini-3.8-flash-low") == {
                "currentModel": "gemini-3.8-flash",
            }
            assert adapter.session_model_fields(sid) == {"currentModel": "gemini-3.8-flash"}
            with pytest.raises(ValueError, match="该账号不可用.*unknown-high"):
                await adapter.set_session_model(session_id=sid, model_id="unknown-high")
            assert [row["defaultEffort"] for row in await adapter.list_models()] == [None, "high"]
            return sid

    sid = asyncio.run(run())
    assert rpc_calls(log)[2:] == [
        ("session/set_model", {"sessionId": sid, "modelId": "gemini-3.8-flash"}),
        ("session/resume", {"sessionId": sid, "cwd": str(tmp_path)}),
    ]


def test_set_model_rejects_unconfirmed_switch(fake_agy, tmp_path):
    setup, _ = fake_agy

    async def run():
        async with setup(FAKE_AGY_IGNORE_MODEL_CHANGE="1") as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            with pytest.raises(ValueError, match="未确认切换"):
                await adapter.set_session_model(session_id=sid, model_id="gemini-3.8-flash")
            assert adapter.session_model_fields(sid) == {"currentModel": "gemini-4-neon"}

    asyncio.run(run())


@pytest.mark.parametrize("inline_config", [True, False])
def test_set_effort_uses_confirmed_thought_level(fake_agy, tmp_path, inline_config):
    setup, log = fake_agy

    async def run():
        async with setup(FAKE_AGY_CONFIG_REPLY="1" if inline_config else "") as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            await adapter.set_session_model(session_id=sid, model_id="gemini-3.8-flash")
            assert await adapter.set_session_effort(session_id=sid, effort="xhigh") == {"currentEffort": "high"}
            assert adapter.session_effort_fields(sid) == {"currentEffort": "high"}
            with pytest.raises(ValueError, match="该账号不可用.*ultra"):
                await adapter.set_session_effort(session_id=sid, effort="ultra")
            return sid

    sid = asyncio.run(run())
    calls = rpc_calls(log)[4:]
    assert calls[0] == ("session/set_config_option", {"sessionId": sid, "configId": "thought_level", "value": "xhigh"})
    assert calls[1:] == ([] if inline_config else [("session/resume", {"sessionId": sid, "cwd": str(tmp_path)})])


def test_prompt_reports_confirmed_model_and_effort(fake_agy, tmp_path):
    setup, log = fake_agy

    async def run():
        async with setup() as adapter:
            sid = (await adapter.open_session(cwd=str(tmp_path)))["sessionId"]
            events = await submit(adapter, sid, options={"model": "gemini-3.8-flash-xhigh", "effort": "xhigh"})
            assert events[-1]["type"] == "Completed", events[-1]
            for event in (events[0], next(event for event in events if event["type"] == "ContextUsage")):
                assert (event["currentModel"], event["currentEffort"]) == ("gemini-3.8-flash", "high")

    asyncio.run(run())
    assert [method for method, _ in rpc_calls(log)[2:]] == [
        "session/set_model", "session/resume", "session/set_config_option", "session/resume", "session/prompt",
    ]


def test_open_new_and_existing_and_unsupported_mutations(fake_agy, tmp_path):
    setup, log = fake_agy

    async def run():
        async with setup() as adapter:
            new = await adapter.open_session(cwd=str(tmp_path))
            assert new["sessionId"] == "fake-session-1"
            assert await adapter.get_history(session_id=new["sessionId"]) == []
            opened = await adapter.open_session(cwd=str(tmp_path), session_id="listed-1")
            assert opened["sessionId"] == "listed-1"
            assert await adapter.get_history(session_id="listed-1", limit=1) == [
                {"role": "assistant", "text": "earlier answer"},
            ]
            assert await adapter.rename_session(session_id="listed-1", title="Local title") == {
                "sessionId": "listed-1", "title": "Local title",
            }
            assert await adapter.delete_session(session_id="listed-1") is None

    asyncio.run(run())
    assert rpc_calls(log)[1:] == [
        ("session/new", {"cwd": str(tmp_path), "mcpServers": []}),
        ("session/load", {"sessionId": "listed-1", "cwd": str(tmp_path), "mcpServers": []}),
    ]


def test_list_sessions_filters_before_paging(fake_agy, tmp_path):
    setup, log = fake_agy

    async def run():
        async with setup(FAKE_AGY_LIST_FIRST_CWD=f"{tmp_path}-outside") as adapter:
            assert await adapter.list_sessions(page=1, limit=1) == [
                {"sessionId": "listed-2", "provider": "antigravity", "title": "Listed session", "cwd": str(tmp_path),
                 "updatedAt": "2026-11-28T01:02:03Z"},
            ]
            assert await adapter.list_sessions(page=2, limit=1) == []

    asyncio.run(run())
    assert rpc_calls(log)[1:] == [("session/list", {}), ("session/list", {"cursor": "next"})] * 2


def test_get_history_folds_replay_after_model_warmup(fake_agy, tmp_path):
    setup, log = fake_agy

    async def run():
        async with setup(FAKE_AGY_RICH_HISTORY="1") as adapter:
            await adapter.list_models()
            rows = await adapter.get_history(session_id="listed-1", limit=2)
            assert rows[0] == {"role": "user", "text": "earlier question"}
            message = rows[1]
            assert message["role"] == "assistant"
            assert message["text"] == "earlier answer"
            assert message["thought"] == "check workspace"
            assert message["parts"] == [
                {"type": "thought", "text": "check workspace"}, {"type": "tool", "callId": "read-1"},
                {"type": "text", "text": "earlier "}, {"type": "tool", "callId": "edit-1"},
                {"type": "text", "text": "answer"},
            ]
            read, edit = message["toolCalls"]
            assert read == {"callId": "read-1", "name": "read_file", "title": "Read note.txt", "toolKind": "read",
                            "input": {"path": "note.txt"}, "output": json.dumps({"contents": "note"}),
                            "status": "completed", "durationMs": 42, "locations": [{"path": "note.txt", "line": 1}]}
            assert edit == {"callId": "edit-1", "name": "write_file", "toolKind": "edit", "input": None,
                            "status": "completed", "durationMs": None, "output": "updated", "detail": "updated"}
            read["status"] = "error"
            latest, = await adapter.get_history(session_id="listed-1", limit=1)
            assert latest["toolCalls"][0]["status"] == "completed"

    asyncio.run(run())
    assert rpc_calls(log)[2:] == [
        ("session/resume", {"sessionId": "listed-1", "cwd": str(tmp_path)}),
        ("session/load", {"sessionId": "listed-1", "cwd": str(tmp_path), "mcpServers": []}),
    ]
