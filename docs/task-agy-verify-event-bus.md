# 任务：独立验证「会话级事件推送」结论 + 重做 T3 Code / Orca 架构分析

> 角色：你是独立评审者。riri（另一个 agent）已经给出一版结论，你的价值在于**证伪**，不是附和。
> 只读任务：不要 commit、不要改任何仓库文件。把结论打印到 stdout。

## 0. 可用源码（本机，直接读，不要上网）

| 项目 | 路径 |
|---|---|
| Hermes 本体（gateway / ACP / agent 运行时） | `/Users/zjy/.hermes/hermes-agent` |
| Studiolo（我们的产品，agent-node + 前端） | `/Users/zjy/Projects/Nexa-LumaDock` |
| T3 Code（`pingdotgg/t3code`，shallow + sparse 检出） | `/Users/zjy/.hermes/cache/scratch/refs/t3code` |
| Orca（`stablyai/orca`，shallow + sparse 检出） | `/Users/zjy/.hermes/cache/scratch/refs/orca` |

如果某个目录缺文件，先用 `git -C <dir> ls-tree -r --name-only HEAD | grep <关键词>` 找路径，再 `git -C <dir> show HEAD:<path>` 读（这是 blobless clone，按需取）。

## 1. 待验证的判断（逐条给「成立 / 不成立 / 部分成立」，每条必须带 文件:行号 证据）

### A. Hermes（`hermes serve` 的 `/api/ws`）

1. 事件帧按 **session 路由**：带 `params.session_id` 的事件会被写到该会话绑定的 transport，与是哪个请求触发无关（riri 引：`tui_gateway/server.py` `write_json` 的 docstring）。
2. 客户端可以用 `session.activate`（或 `session.resume`）把 transport 绑到一个已存在的会话上，从而持续收到该会话的事件。
3. 每条事件有 **每会话单调 `seq`**，并进一个有界重放环；重连用 `session.events.since(sid, last_seen)` 拿 `{events, latest_seq, truncated}`；进程重启用 `epoch` 区分。
4. **因此**：Hermes 后台任务结束后 agent 产出的消息，会作为事件推给已绑定的客户端，**不需要轮询**。
5. 反证检查：是否存在「只有提交 prompt 的那个连接/admission 才能收到事件」的限制？`admission_id` 过滤是客户端侧还是服务端侧？多客户端同时绑同一会话时事件是广播还是单播？

### B. Codex（`codex app-server`）

6. 后台进程结束时会有 `process/exited`（及 `process/outputDelta`）通知；回合结束后这些通知仍会到达同一个 app-server 进程。
7. `item/*`、`turn/completed`、`thread/status/changed` 足以在没有活跃 turn 时把「agent 自己继续产出」的事件归属出来。
8. Studiolo 现在把这些通知丢了：`agent-node/agent_node/adapters/codex.py` 里 `_turns.get(thread_id)` 为空即 return。

### C. OpenCode（`opencode serve`）

9. `/event`（v1）与 `/api/event`（v2）是**全局**事件流，不绑定单个会话/单次 prompt；事件带 `durable.seq`。
10. Studiolo 现在是在 `send_prompt` 内部开流、回合结束即关（`agent-node/agent_node/adapters/opencode.py`），因此回合外收不到。

### D. Antigravity（`agy acp`）

11. ACP 的 `session/update` 是常驻通知，回合结束后仍可能到达（T3 Code 明确处理了这一点）。
12. ACP 没有原生序号，因此 continuation 的结束需要「静默 debounce」而不是显式终态。

### E. riri 的总体结论

13. 「把 run 生命周期从传输生命周期里拆出来（会话级 sink + continuation run），删除轮询」是四家统一的正确解，且四家能力足以支撑。
14. 轮询（Studiolo 现在的 `fetch_transcript` + 2s 定时器）在 Hermes 上**不是最优**，只是「不改事件路由」的保守选择。

**要求**：对 1–14 逐条判定。不成立的，指出具体反证；部分成立的，说清边界条件（哪个版本/哪个模式/哪个 transport）。

## 2. 重做 T3 Code / Orca 分析（这是本次重点，要具体）

对每一家，回答下列问题，**每条都要 `文件:行号`**：

1. **会话与连接的生命周期**：谁常驻？一个 thread/session 对应几个进程/连接？回合结束后连接是否保留？
2. **回合外消息怎么进 UI**：靠什么机制（持续监听 SSE/JSON-RPC 通知 / 轮询 / 延迟 finalize / 主动 fetch 历史）？有没有"continuation"或等价的 run 概念？它怎么标记归属（哪个 run/哪条消息）？
3. **结束判定**：continuation 什么时候算结束？（显式终态 / debounce / 空闲事件）
4. **去重与重连**：有没有 seq/epoch/游标？重连后用什么 API 补齐？截断了怎么办？
5. **多客户端**：同一会话被多个窗口/手机同时看时，事件是广播还是各自连上游？
6. **有没有任何轮询**：列出它们所有定时器（`setInterval`/`poll`/`watch`）与用途；如果确实轮询，说明轮询的对象和周期。
7. **PTY 兜底**（Orca 有终端通道）：PTY 模式下"后台完成"如何感知？和结构化 ACP 通道是否共用一套 UI 事件？
8. **对我们最有价值的三条设计**：具体到可以抄的接口/状态机，不要泛泛而谈。

同时明确回答一个问题：**T3 Code / Orca 是否也用了 Studiolo 这种"每 2 秒拉一次 transcript"的做法？** 如果有，指出位置；如果没有，说明它们靠什么替代。

## 3. 输出格式（严格）

```
## 一、14 条判断的裁决
| # | 判断 | 裁决 | 证据（文件:行号） | 备注 |
（每条一行，裁决只能是 成立/不成立/部分成立）

## 二、T3 Code 的具体机制
（按上面 8 个问题逐条，每条带 文件:行号）

## 三、Orca 的具体机制
（同上）

## 四、两家是否轮询 / 它们的定时器清单

## 五、riri 结论里错的地方（重点）
（如果没错，写"未发现错误"，并说明你检查了哪些反面可能性）

## 六、如果要实现"回合外推送"，你建议的最优架构
（不超过 60 行，含状态机与归属规则；与 riri 方案不同之处要指出）
```

## 4. 禁止

- 不要改任何仓库文件、不要 commit
- 不要凭印象作答：没有 `文件:行号` 的结论一律不要写
- 不要因为 riri 已经写了就默认它对——你的任务是找出它错在哪
