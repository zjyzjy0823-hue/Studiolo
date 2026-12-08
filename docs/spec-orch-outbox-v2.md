# V2 durable automatic worktree dispatch

Enable `STUDIOLO_ORCH_DISPATCH=1` and `STUDIOLO_ORCH_OUTBOX=1` on a migrated Core. New worktree tasks record their outbox authority; toggling the latter flag does not convert existing tasks to legacy. Direct chat, pre-existing tasks, and explicit shared tasks retain their existing path. Disabling orchestration pauses delivery while allowing terminal reports to settle.

Core writes the execution and immutable command in the business transaction. The courier claims and commits a lease before awaiting Fleet RPC, then validates the worktree receipt in a separate transaction. The courier uses Fleet WebSockets in the same process by default. Moving it to another process requires a courier transport to the socket owner.

`operationId` equals `dispatchId`. `deliveryFence` increases only on delivery attempts before a start claim. The Node fingerprints immutable command details, not the delivery fence. It must advertise `orch.dispatch.v2`. A receipt and Core's matching start grant are prerequisites for a provider prompt.

- `submitted`: a command has committed; no Node receipt.
- `preparing`: a courier owns a bounded delivery lease; this is not Node acceptance.
- `unknown` with retry scheduled: a transport acknowledgement was lost before preparation was confirmed. Retry the same operation only.
- `prepared`: Core recorded the Node's actual cwd, worktree, base and session.
- `claimed`: Core granted one start, not proof a provider actually acted.
- `finished`, `rejected`, `canceled`: recorded terminal paths. Cancellation does not prove that an already granted execution stopped.
- `unknown` parked: the prior outcome is unresolved. Do not launch or requeue a replacement automatically, or through the ordinary retry route.

The Node saves fenced terminal reports locally before delivering them and replays on reconnect. Core ignores stale fences. A session the Node cannot verify after restart does not get recreated. This provides fenced at-most-once start authorization, not exactly-once provider side effects.

## Verification

From the repo with Python venv and both Core/Node requirements installed:

```text
python scripts/verify-orch-worktrees.py --outbox
cd backend && python -m pytest -q tests/test_orch_outbox.py
cd ../agent-node && python -m pytest -q tests/test_orch_outbox_recovery.py
```

The smoke uses actual loopback HTTP, Fleet WebSocket, Node and Git. SQLite and a deterministic file writer substitute for the production DB and model. Separately test PostgreSQL/RLS and real models and clients before rollout. Preserve delivery records when rolling back; do not downgrade the schema with active or unresolved work.
