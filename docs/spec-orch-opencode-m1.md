# OpenCode native worktree isolation

For automatic worktree tasks, OpenCode support is limited to native **2.x** on a trusted numeric loopback endpoint (for example, `http://127.0.0.1:4096`). The isolated requests disable inherited HTTP proxies and redirects. Node creates a fresh native session with the isolated directory, verifies the persisted location without a query override, checks it again before prompting, and passes the verified path explicitly. It refuses remote/incompatible runtimes, workspace/fork routing, mismatches, and unverifiable sessions. A worktree is not an OS sandbox.

An OpenCode worktree task can pin `payload.model` to an exact `provider/model`, for example `opencode-go/deepseek-v4.1-flash` (the Go edition of DeepSeek V4.1 Flash 1017). That ID is part of the durable dispatch identity. Before submitting a prompt, the Node checks the workspace's model catalog and reads back the server's selected model. If unavailable or changed it reports `opencode_model_unavailable`, with no alternate model and no automatic retry.

## Verification

1. Run `python scripts/verify-opencode-orch-worktrees.py --opencode /path/to/opencode` with the backend/Node test dependencies installed. It starts the actual native daemon with fresh credential-free configuration, exercises Node with two real Git worktrees, checks native session/location and same-ID redelivery, and proves the unavailable Go pin sends no upstream model prompt. The Core claim/report endpoint is a deterministic fixture in this script; the Node adapter uses real local HTTP.
2. Run `python -m pytest tests/test_opencode_orch_worktree.py` from `agent-node` for successful model/HTTP/SSE fixture coverage and actual distinct Git writes. From `backend`, run `python -m pytest tests/test_orch_opencode_model.py` for Core model propagation and rejection coverage.
3. In the authorized runtime, first check that OpenCode Go is authenticated and lists `opencode-go/deepseek-v4.1-flash`. Run a real model only if both are true. Do not substitute the cold-start free model.
