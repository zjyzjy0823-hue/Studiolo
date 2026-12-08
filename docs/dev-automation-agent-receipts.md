# D10 groundwork: separate a scheduled Agent task receipt from its outcome

The Core automation engine still owns trigger deduplication, leases, retry and the original execution status. For the legacy `agent.run` action, `AutomationExecution.status=succeeded` means **Core created an AgentTask**. It never meant that an Agent received a model prompt or completed work. The task's authoritative lifecycle is recorded independently by the runtime's claim/complete/fail endpoints.

## What the UI can say now

Core's workflow execution history/detail and same-workspace enrolled-client reads optionally return `agentTaskReceipt` (`lastAgentTaskReceipt` on runtime summary). The field is only issued for the concrete execution snapshot of a native `agent.run`. It joins the existing committed action receipt's `taskId` to the exact configured Agent in the same workspace and user. It does not trust historical result JSON, task labels, client completion notifications or similarly named event logs.

| Phase | Meaning |
|---|---|
| `unverified` | No scoped exact task evidence, or old history/missing task. Cannot call it a success. |
| `queued` | The linked task exists and is waiting to be claimed. |
| `claimed` | The runtime claimed it. Does not establish prompt delivery, provider activity, workspace or model. |
| `completed` / `failed` | The linked task has an actual terminal runtime transition and a finish timestamp. |

The projection includes the exact task identifier and available timestamps, never the raw provider result or failure text. Existing scheduler `status` / `lastResult` semantics are unchanged for compatibility. The updated UI separates scheduler execution from Agent task outcome and treats old Core successful submissions without a verifiable task receipt as unknown.

## Scope and what's next

No new scheduler, table, event source, dispatch or provider calls. This is not the workspace/outbox implementation of D10. Native automation still has no pinned workspace and no reliable mapping to a Fleet attempt. Enabling it requires a separate typed action, not guessing one based on task title, a legacy task UUID, or a provider Cron log.

1. Establish a validated workspace generation, pinned base and exact provider/model in the trigger's action snapshot. Bind authorization to the workflow's owner; never let trigger content choose a host or a path.
2. Use the existing orchestration service under workspace scope, a stable run key derived from the execution ID, and a transactional durable action receipt carrying the exact run ID. Do not call the HTTP route or make a Fleet network call from a scheduler transaction.
3. Have the existing orchestration worker reconcile acceptance, checkout, start and terminal attempt identity. Only a matching terminal outcome can mark completion. New/reused workspace and new/continued session policies need explicit authorization and retry tests.
4. Verify crash after commit, repeated schedule ticks, archive/renew, late receipts, no duplicate checkout and no duplicate prompt. Runtime readiness and actual model proof remain distinct.

## Reproduction

Run `pytest -q tests/test_automation_agent_receipts.py` in backend with an isolated test DSN supplied via `STUDIOLO_CHAT_RLS_TEST_DATABASE` for the PostgreSQL variants (never a production DSN). Tests use real Core HTTP, trigger→runtime execution with deterministic response-loss injection, same-request retry, runtime fixture credentials and real SQLite/PostgreSQL. No model connection. `npm run test:automation` exercises the rendered receipt state on old Core, queued, claimed, failure and completion.
