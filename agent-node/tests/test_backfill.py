import asyncio
import json
import signal
from unittest.mock import AsyncMock

import httpx
import pytest

from agent_node import backfill
from agent_node.session_events import EventStore


CURRENT = "live-epoch"
RECENT = "recent-epoch"
OLD = "old-epoch"
SESSION = "same-session-private-id"
OTHER = "other-session-private-id"
TOKEN = "sn_live_test_private_token"
CWD = "/workspace/private-project"
BODY = "private conversation text"


@pytest.fixture
def store():
    with EventStore() as events:
        events.set_epoch(CURRENT)
        yield events


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIOLO_CORE_URL", "https://core.example")
    monkeypatch.setenv("STUDIOLO_NODE_TOKEN", TOKEN)
    monkeypatch.setenv("STUDIOLO_ALLOWED_ROOTS", str(tmp_path))
    requests = []

    def invoke(*args, respond=None):
        def capture(request):
            assert request.headers["authorization"] == f"Bearer {TOKEN}"
            payload = json.loads(request.content)
            requests.append(payload)
            if respond is not None:
                return respond(payload)
            return httpx.Response(200, json={"ackedSeq": payload["session"]["headNodeSeq"]})

        return backfill.main(["--pause-ms", "0", *args], transport=httpx.MockTransport(capture))

    return invoke, requests


def complete(store, session_id, epoch, at, *, messages=1, turn="turn"):
    store.append_frame(
        session_id=session_id, epoch=epoch, turn_id=None, participant_id="hermes", at=at,
        events=[("session.created", {"cwd": CWD})],
    )
    store.append_frame(
        session_id=session_id, epoch=epoch, turn_id=turn, participant_id="hermes", at=at,
        events=[
            ("turn.started", {}),
            *(("message.user", {"text": BODY}) for _ in range(messages)),
            ("turn.ended", {"status": "completed"}),
        ],
    )


def test_pairs_sort_by_latest_event_and_exclude_pending_deletions(store):
    complete(store, SESSION, OLD, 10)
    complete(store, SESSION, RECENT, 30)
    complete(store, OTHER, OLD, 20)
    complete(store, "deleted", OLD, 40)
    complete(store, "deleted", RECENT, 50)
    store.queue_core_upload_deletion("deleted", "hermes")
    store.append_frame(
        session_id=SESSION, epoch=OLD, turn_id=None, participant_id="hermes", at=60,
        events=[("session.running", {"running": False})],
    )

    assert store.core_upload_pairs() == [(SESSION, OLD, 60), (SESSION, RECENT, 30), (OTHER, OLD, 20)]


def test_current_epoch_requires_opt_in(store, run, capsys):
    invoke, requests = run
    complete(store, SESSION, CURRENT, 20)
    complete(store, SESSION, OLD, 10)

    assert invoke() == 0
    assert [p["session"]["headEpoch"] for p in requests] == [OLD]
    assert f"Epoch {CURRENT!r}: uploaded=0 skipped=1 remaining=0" in capsys.readouterr().out

    assert invoke("--include-current") == 0
    assert [p["session"]["headEpoch"] for p in requests] == [OLD, CURRENT]


def test_same_session_advances_each_epoch_without_relabeling_daemon_ack(store, run):
    invoke, requests = run
    complete(store, SESSION, OLD, 10, messages=2, turn="older-turn")
    complete(store, SESSION, RECENT, 20, messages=3, turn="newer-turn")
    # This legacy row has no per-epoch progress; its waterline still belongs to the daemon.
    with store._connection() as db:
        db.execute("INSERT INTO core_upload_state VALUES (?, ?, 90, 0)", (SESSION, CURRENT))

    assert invoke(respond=lambda _: httpx.Response(200, json={"ackedSeq": 90})) == 0
    assert [p["session"]["headEpoch"] for p in requests] == [RECENT, OLD]
    assert store.core_upload_position(SESSION, OLD) == (5, 0, None)
    assert store.core_upload_position(SESSION, RECENT) == (6, 0, None)
    assert store.core_upload_position(SESSION, CURRENT) == (90, 0, 90)


def test_rerun_sends_zero_requests(store, run, capsys):
    invoke, requests = run
    complete(store, SESSION, OLD, 10)
    store.append_frame(
        session_id=SESSION, epoch=OLD, turn_id="turn", participant_id="hermes", at=11,
        events=[("turn.ended", {"status": "completed"})],
    )

    assert invoke() == 0
    assert len(requests) == 1
    capsys.readouterr()
    assert invoke() == 0
    assert len(requests) == 1
    assert f"Epoch {OLD!r}: uploaded=0 skipped=1 remaining=0" in capsys.readouterr().out


def test_max_batches_keeps_partial_cursor_and_resumes(store, run, capsys):
    invoke, requests = run
    complete(store, SESSION, RECENT, 20, messages=250)
    complete(store, OTHER, OLD, 10)

    assert invoke("--max-batches", "1") == 0
    assert [len(p["messages"]) for p in requests] == [200]
    assert store.core_upload_position(SESSION, RECENT) == (0, 201, None)
    assert store.core_upload_position(OTHER, OLD) == (0, 0, None)
    assert f"Epoch {RECENT!r}: uploaded=0 skipped=0 remaining=1" in capsys.readouterr().out

    assert invoke() == 0
    assert [len(p["messages"]) for p in requests] == [200, 50, 1]
    assert requests[1]["messages"][0]["messageKey"] == "turn:user:200"
    assert store.core_upload_position(SESSION, RECENT) == (253, 0, None)


def test_resume_does_not_apply_partial_rows_to_a_repeated_completion(store, run):
    invoke, requests = run
    complete(store, SESSION, OLD, 10)
    store.append_frame(
        session_id=SESSION, epoch=OLD, turn_id="turn", participant_id="hermes", at=11,
        events=[("turn.ended", {"status": "completed"})],
    )
    complete(store, SESSION, OLD, 12, messages=250, turn="second")

    assert invoke("--max-batches", "1") == 0
    assert store.core_upload_position(SESSION, OLD) == (5, 200, None)
    assert invoke() == 0
    assert [len(p["messages"]) for p in requests] == [200, 51]
    assert requests[1]["messages"][0]["messageKey"] == "second:user:199"
    assert invoke() == 0
    assert len(requests) == 2


def test_ctrl_c_stops_with_last_committed_batch_intact(store, run, capsys, monkeypatch):
    invoke, requests = run
    complete(store, SESSION, OLD, 10, messages=250)

    async def interrupt(_delay):
        signal.raise_signal(signal.SIGINT)
        await asyncio.Future()

    monkeypatch.setattr(backfill.asyncio, "sleep", interrupt)
    assert invoke("--pause-ms", "200") == 130
    assert [len(p["messages"]) for p in requests] == [200]
    assert store.core_upload_position(SESSION, OLD) == (0, 201, None)
    assert "Backfill interrupted" in capsys.readouterr().err

    assert invoke() == 0
    assert [len(p["messages"]) for p in requests] == [200, 50]


def test_dry_run_counts_pending_batches_without_loading_config_or_writing(store, run, capsys, monkeypatch):
    invoke, requests = run
    complete(store, SESSION, OLD, 10, messages=250)
    complete(store, SESSION, CURRENT, 20)
    store.save_core_upload_progress(SESSION, CURRENT, 4, 0, 400)
    monkeypatch.delenv("STUDIOLO_NODE_TOKEN")

    assert invoke("--dry-run") == 0
    assert requests == []
    assert store.core_upload_position(SESSION, OLD) == (0, 0, None)
    assert store.core_upload_position(SESSION, CURRENT) == (4, 0, 400)
    out = capsys.readouterr().out
    assert f"Epoch {OLD!r} session={SESSION[:8]!r}: completed=1 skipped=0 batches=2" in out
    assert "Batches: 2" in out
    assert all(private not in out for private in (SESSION, BODY, TOKEN, CWD))


@pytest.mark.parametrize("status_code", [500, 422])
def test_failed_batch_leaves_group_pending_and_paces_next_group(store, run, capsys, monkeypatch, status_code):
    invoke, requests = run
    complete(store, SESSION, RECENT, 20, messages=250)
    complete(store, OTHER, OLD, 10)
    sleep = AsyncMock()
    monkeypatch.setattr(backfill.asyncio, "sleep", sleep)

    def respond(payload):
        if payload["session"]["externalSessionId"] == SESSION:
            return httpx.Response(status_code, text=f"{TOKEN} {CWD} {BODY}")
        return httpx.Response(200, json={"ackedSeq": payload["session"]["headNodeSeq"]})

    assert invoke("--pause-ms", "500", respond=respond) == 1
    assert [p["session"]["externalSessionId"] for p in requests] == [SESSION, OTHER]
    sleep.assert_awaited_once_with(0.5)
    assert store.core_upload_position(SESSION, RECENT) == (0, 0, None)
    assert store.core_upload_position(OTHER, OLD) == (4, 0, None)
    out = capsys.readouterr().out
    assert f"Epoch {RECENT!r}: uploaded=0 skipped=0 remaining=1" in out
    assert f"Epoch {OLD!r}: uploaded=1 skipped=0 remaining=0" in out
    assert f"Failed: epoch={RECENT!r} session={SESSION[:8]!r}" in out
    assert all(private not in out for private in (SESSION, OTHER, BODY, TOKEN, CWD))


def test_status_reads_local_and_legacy_positions_across_epochs(store, run, capsys):
    invoke, requests = run
    complete(store, SESSION, OLD, 10, messages=250)
    complete(store, SESSION, CURRENT, 20)
    store.save_core_upload_progress(SESSION, OLD, 0, 201, None)
    with store._connection() as db:
        db.execute("INSERT INTO core_upload_state VALUES (?, ?, 4, 0)", (SESSION, CURRENT))

    assert invoke("--status") == 0
    assert requests == []
    out = capsys.readouterr().out
    assert f"Epoch {OLD!r} session={SESSION[:8]!r}: finished_seq=0 partial_rows=201 acked_seq=-" in out
    assert f"Epoch {CURRENT!r} session={SESSION[:8]!r}: finished_seq=4 partial_rows=0 acked_seq=4" in out


def test_only_session_can_be_repeated(store, run):
    invoke, requests = run
    complete(store, SESSION, OLD, 30)
    complete(store, OTHER, OLD, 20)
    complete(store, "excluded-session", OLD, 10)

    assert invoke("--only-session", OTHER, "--only-session", SESSION) == 0
    assert [p["session"]["externalSessionId"] for p in requests] == [SESSION, OTHER]


@pytest.mark.parametrize("args", [["--max-batches", "0"], ["--pause-ms", "-1"], ["--dry-run", "--status"]])
def test_invalid_args_exit_with_status_two(args):
    with pytest.raises(SystemExit) as error:
        backfill.main(args)
    assert error.value.code == 2
