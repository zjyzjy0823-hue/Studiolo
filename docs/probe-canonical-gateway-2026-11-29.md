# Canonical Hermes gateway · P-0 实测

执行时间：2026-11-29T21:51:09+08:00

| 验证项 | 结果 | 观测 |
|---|---|---|
| hermes gateway attach | 成功 | url=ws://127.0.0.1:49383/api/ws; protocols=hermes-gateway-v1（凭证已省略） |
| session.create | 成功 | title=studiolo-compaction-probe-20261129-215055-079034；字段 authority_epoch, execution_generation, info, last_sequence, message_count, messages, open_requests, pending, pending_connection, prompts, replay_epoch, revision, running, session_id, stored_session_id, subscription_id, todo_state |
| 临时会话 session.resume | 成功 | 字段 authority_epoch, execution_generation, info, last_sequence, message_count, messages, messages_omitted, open_requests, pending, pending_connection, prompts, replay_epoch, revision, running, session_id, stored_session_id, subscription_id, todo_state；$.info.cwd=/tmp；$.info.launch_request.cwd=/tmp；顶层缺 runtime_id、cwd |
| 临时会话 prompt.submit | 成功 | admission_id, authority_epoch, execution_generation, outcome, ref, sequence, status |
| 临时会话流式事件 | 成功 | TextDelta 对应的非空增量 1 帧；message.complete 1 帧（status=complete）；status.update kinds=[]；session.usage 1 帧；原始事件 session.info, message.start, session.info, agent.step, thinking.delta, thinking.delta, message.delta, thinking.delta, session.usage, session.info, message.complete；收到终止帧 |
| session.transcript(order=latest, limit=20) | 成功 | next_cursor, reset, rows, session_id |
| transcript 行 1 | message | display_metadata, role, row_id, row_kind, text, timestamp |
| transcript 行 2 | message | role, row_id, row_kind, text, timestamp |
| session.mutate(rename) | 成功 | execution_generation, operation, revision, session_id, title |
| session.mutate(workspace) | 成功 | branch, cwd, execution_generation, git_repo_root, operation, revision, session_id |
| session.stats | 成功 | 字段 active_subagents, api_calls, avg_latency_s, cache_read_tokens, cache_write_tokens, completion_tokens, compression_count, config_context_length, context_length, context_source, context_tokens, fallback_model, input_tokens, last_prompt_tokens, last_turn_tokens, model, output_tokens, prompt_tokens, provider, rate_limit, reasoning_tokens, tokens_per_s, total_tokens；$.context_tokens=0；$.context_length=None；缺 usedTokens、capacityTokens |
| session.context_breakdown | 成功 | 字段 categories, context_estimated, context_max, context_percent, context_source, context_used, estimated_total, model；$.context_used=0；$.context_max=0；缺 usedTokens、capacityTokens |
| session.steer({}) | 方法存在 | RPC 4001 invalid_params；仅空参调用 |
| session.mutate(delete) · 清理临时会话 | 成功 | deleted_ids, execution_generation, operation, revision, session_id |
| 旧会话 session.resume | 失败 | RPC 4001 runtime_coordination_required |
| Unix socket {"command": "identify"} | 未取得 origin | 字段结构 `{"error": "str", "ok": "bool", "protocol": "int", "supported_verbs": ["str"]}`；error=unknown verb: None；未返回 api_origin |
| Unix socket {"protocol": 1, "verb": "identify", "id": 1} | 成功 | 字段结构 `{"id": "int", "ok": "bool", "protocol": "int", "result": {"api_origin": "str", "authority_epoch": "int", "capabilities": ["str"], "code_sha": "str", "code_version": "str", "hermes_home": "str", "instance_id": "str", "kind": "str", "launch_supervisor": "str", "parked_profiles": {}, "pid": "int", "profile": "str", "protocol": "int", "runtime_protocol": "int", "served_profiles": [{"home": "str", "profile_id": "str"}], "start_time": "int", "state": "str", "supervisor": "str"}}`；$.result.api_origin=http://127.0.0.1:49383 |

## U1–U6 结论

- **U1** 旧会话 session.resume。失败。RPC 4001 runtime_coordination_required。未发消息，仅验证 resume。
- **U2** 临时会话流式事件。成功。TextDelta 对应的非空增量 1 帧；message.complete 1 帧（status=complete）；status.update kinds=[]；session.usage 1 帧；原始事件 session.info, message.start, session.info, agent.step, thinking.delta, thinking.delta, message.delta, thinking.delta, session.usage, session.info, message.complete；收到终止帧
- **U3** transcript 返回 2 行，row_kind=message；压缩行未观察，工具行未观察；各行字段见表。
- **U4** session.mutate(rename)：成功，execution_generation, operation, revision, session_id, title；session.mutate(workspace)：成功，branch, cwd, execution_generation, git_repo_root, operation, revision, session_id；session.stats：成功，字段 active_subagents, api_calls, avg_latency_s, cache_read_tokens, cache_write_tokens, completion_tokens, compression_count, config_context_length, context_length, context_source, context_tokens, fallback_model, input_tokens, last_prompt_tokens, last_turn_tokens, model, output_tokens, prompt_tokens, provider, rate_limit, reasoning_tokens, tokens_per_s, total_tokens；$.context_tokens=0；$.context_length=None；缺 usedTokens、capacityTokens；session.context_breakdown：成功，字段 categories, context_estimated, context_max, context_percent, context_source, context_used, estimated_total, model；$.context_used=0；$.context_max=0；缺 usedTokens、capacityTokens；session.mutate(delete) · 清理临时会话：成功，deleted_ids, execution_generation, operation, revision, session_id
- **U5** Unix socket {"protocol": 1, "verb": "identify", "id": 1}。成功。字段结构 `{"id": "int", "ok": "bool", "protocol": "int", "result": {"api_origin": "str", "authority_epoch": "int", "capabilities": ["str"], "code_sha": "str", "code_version": "str", "hermes_home": "str", "instance_id": "str", "kind": "str", "launch_supervisor": "str", "parked_profiles": {}, "pid": "int", "profile": "str", "protocol": "int", "runtime_protocol": "int", "served_profiles": [{"home": "str", "profile_id": "str"}], "start_time": "int", "state": "str", "supervisor": "str"}}`；$.result.api_origin=http://127.0.0.1:49383
- **U6** session.steer({})。方法存在。RPC 4001 invalid_params；仅空参调用

## 更正：U1 的结论被推翻（补充实测）

P-0 脚本里 `session.resume` 失败的那条会话是**当前正在桌面运行时里活跃**的会话（`20261129_010708_d74bb9`），所以返回 `runtime_coordination_required` 是**运行时占用**，不是"旧会话不兼容"。

补测两条**空闲**的旧会话（用 `hermes gateway attach` 的 ticket 连接，`max_size=64MB`）：

```text
20261120_121031_11423f -> OK stored: 20261120_121031_11423f msgs: 54  epoch: 0e9aa555dd424a08bf5650b49eda4ec7
20261120_124725_2b2083 -> OK stored: 20261120_124725_2b2083 msgs: 965 epoch: d0e44b81c53d45ddbe75534d3fec3b06
```

**更正后的 U1 / R3 结论：**

- ✅ 空闲的旧会话可以在 canonical 上 `session.resume`，历史完整（含 965 条消息的会话）
- ⚠️ **正在另一个运行时里活跃**的会话不能同时被 canonical 接管（`runtime_coordination_required`），这是 R1 双运行时的真实表现，不是迁移阻塞
- 因此 R3 **不阻塞**方案 A；真正的约束是"同一会话不要同时被两个运行时打开"
- 首轮 `session.resume` 需要 `max_size ≥ 64MB`，否则大历史会话会把 WS 撑爆（`1009 message too big`）——适配器当前 `max_size=8MB`，切 canonical 前必须调大
