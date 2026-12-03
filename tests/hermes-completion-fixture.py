"""Generate an rc.3 SQLite snapshot and its matching events.since response."""
from dataclasses import asdict
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent-node"))
from agent_node.session_events import EventStore

with TemporaryDirectory() as directory:
    path = Path(directory) / "events.db"
    sid = "sess-older"
    with EventStore(path) as store:
        epoch = store.epoch()
        def emit(turn, kind, **payload):
            store.append_frame(session_id=sid, epoch=epoch, turn_id=turn,
                               participant_id="hermes", at=100, events=[(kind, payload)])
        emit("launch", "turn.started", startedAt=100)
        for name in ["first", "second"]:
            emit("launch", "tool.call.completed", ok=True, callId=name, name="terminal",
                 processId="proc_" + name, input={"command": "echo " + name})
        if "within" in sys.argv:
            emit(None, "process.updated", processId="proc_second", processStatus="cancelled", exitCode=0)
        emit("launch", "message.assistant.completed", text="STARTED")
        emit("launch", "turn.ended", endedAt=100, status="completed")
        for name, code in ([("second", 9)] if "within" not in sys.argv else []) + [("first", 0), ("first", 0)]:
            emit(None, "process.updated", processId="proc_" + name, processStatus="exited", exitCode=code)
    with EventStore(path) as store:
        snapshot = asdict(store.snapshot(sid, epoch))
        print(json.dumps(dict(epoch=epoch, lastSeq=snapshot["lastSeq"], snapshot=snapshot,
                              events=store.events_since(sid, epoch, 0, 500))))
