# M1 worktree execution contract (D01/D02, first slice)

Automatic tasks default to `isolation: "worktree"`. Set `payload.cwd` to an existing Git repository or working subdirectory on the selected Node; optionally pin task `baseSha` to a full, locally available commit ID. Without a pin, the Node records the checkout's original HEAD at creation. `isolation: "shared"` explicitly opts out. Direct chat and older Core-to-Node shared frames keep their old semantics.

Core only sends isolated work to a currently authenticated adapter advertising `orch.worktree.v1`. The initial opt-in is **local Codex**: its real app-server session metadata must attest to the bound directory, and the directory is supplied again on every isolated `turn/start`. Hermes, OpenCode, Antigravity and OpenClaw are not advertised. Their current adapters do not yet prove the execution directory for this contract.

Node creates a detached linked Git worktree per dispatch ID under the Git common directory's `studiolo-orch` directory. It does not change the source checkout or its index. Nodes store only a request fingerprint and resource/delivery receipts in the local `orch-dispatches.sqlite3`, not the prompt. Same-ID redelivery returns the existing receipt and cannot start a second prompt. The Core persists `cwd`, `worktreeId`, `worktreePath`, and actual `baseSha` in the dispatch record. Node starts the provider only after Core validates and commits the matching delivery claim.

- Legacy Node or provider without the capability: `isolation_unsupported`; prompt not delivered.
- Lost dispatch acknowledgement: Core resends the same ID (including a transaction rollback before the initial receipt is committed).
- Node crash during preparation: retain the worktree and its local record; unresolved preparation fails closed for manual reconciliation. It does not recreate or silently reuse an unverifiable provider session.
- Accepted delivery whose lease expires unreported: report unknown outcome and require review rather than automatically duplicating potentially live work. Manual retries create a new ID; confirm the prior process has stopped when its outcome is unknown.
- No automatic deletion of dirty worktrees; management UI, archival, and cancellation/reconciliation beyond this slice are follow-ups. A worktree is **not** an OS sandbox.

## Reproduce locally (Linux/Windows)

Create and activate a Python 3.12+ test venv. Install `backend/requirements.txt` and `agent-node/requirements.txt`. With Git on PATH:

```text
python scripts/verify-orch-worktrees.py
cd agent-node
python -m pytest -q tests/test_orch_worktree.py tests/test_orch_dispatch.py
cd ../backend
python -m pytest -q tests/test_orch_dispatch.py tests/test_orch_retry.py
```

The smoke uses a disposable SQLite DB and repository, actual Core REST and Fleet WebSocket connections on loopback, actual Node and Git worktrees, and a deterministic file-writing adapter. It creates two automatic jobs that write different content to the same relative filename, verifies the original file/HEAD/index/status, then redelivers exactly one dispatch ID and proves no third checkout or write. It does not require your account, call a paid provider, or connect to production. Separately verify PostgreSQL and real Codex/desktop on the relevant hosts.
