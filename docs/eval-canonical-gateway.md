# 评估：把节点切换到 canonical Hermes 网关（方案 A）

> 评估时间：2026-11-29　｜　结论：**可行，成本比预期低**，但需先做一次隔离冒烟再切换

## 一、结论

方案 A 不是"换一套协议"，而是**换一个连接目标**：节点现在连的是桌面后端 `hermes serve`（9119，legacy tui_gateway），改成连本机已在运行的 canonical 网关（`hermes gateway`，端口 49383）。

适配器里已经有一整套 `_canonical` 分支（12 处：历史、resume、epoch、admission、事件回放），不是从零适配。

## 二、实测证据（本次评估现场跑的）

| 验证项 | 结果 |
|---|---|
| canonical 网关是否在运行 | ✅ launchd `ai.hermes.gateway` PID 665，`ws://127.0.0.1:49383/api/ws`，能力含 `session-authority-v1`、`event-replay-v1`、`durable-admission-v1` |
| `session.transcript` 是否存在 | ✅ 返回 `rows`（`row_kind` 字段齐全）——这正是 legacy 缺的那个方法 |
| 能否读到现有会话 | ✅ 用桌面会话 id `20261129_010708_d74bb9` 查询成功，返回 3 行 → **历史是同一份库，不丢** |
| 票据接口 | ✅ `POST /api/auth/ws-ticket` 用现有 dashboard token 返回 200 |
| `session.activate` / `session.open` | ❌ 均 `-32601`（适配器 canonical 分支本来就不用它们） |
| 网关侧会话 id 形态 | `local-c74348…`（local 平台会话）→ 说明网关上的会话属于 LOCAL 平台，`status.update` 会推给本地观察者 |

## 三、要改什么

1. **配置**：节点 `~/.hermes/studiolo-node/config.json` 里 hermes provider 的 `serveUrl` 由 `http://127.0.0.1:9119` 改为 `http://127.0.0.1:49383`（或直接给 `wsUrl`）。
2. **重启节点**：`launchctl kickstart -k ai.riri.studiolo-agent-node`。
3. **代码**：理论上**不需要改**；若冒烟发现个别方法缺失，按 canonical 分支补 fallback。
4. **回滚**：配置改回 9119 + 重启，1 分钟。

## 四、收益

| 收益 | 说明 |
|---|---|
| 压缩卡**带摘要 + 前后 token** | 直接读 `row_kind=compaction` 行，不用降级 |
| 去掉双轨代码 | 不需要"探测失败就走 B"的分支 |
| 重连更稳 | canonical 有 `event-replay-v1` + `replay_epoch`（S2 已适配） |
| 与 Hermes 主线一致 | canonical authority 是官方方向，legacy 迟早要退 |

## 五、风险与对策

| # | 风险 | 说明 | 对策 |
|---|---|---|---|
| R1 | **双运行时**：桌面 Hermes 面板（9119）与网关（49383）同时能操作同一会话 | 两边各有自己的回合槽，理论上可能抢同一会话 | 约定：Studiolo 只用网关，面板不要同时开同一会话；冒烟时专门验一次并发 |
| R2 | 能力面差异 | `cron.*`、`files.*`、`checkpoints`、`session.model.set` 在 canonical 上未必全有 | 逐个用 probe/冒烟验，缺的从能力声明里去掉而不是硬修 |
| R3 | `prompt.send` 对既有会话 | 只在网关新会话上验过（`local-…`） | 冒烟必须覆盖"用桌面旧会话 id 发一轮" |
| R4 | 压缩状态是否推给 WS 客户端 | `local_viewer_turn` 依赖平台判断 | 用一次真实压缩验证；不推则 A 只剩"能读 transcript"的价值，状态仍要 B 兜底 |
| R5 | 两个产品行为分叉 | Hermes 面板仍走 legacy | 可接受；若长期统一，再评估面板侧是否也接 canonical |

## 六、成本估计

| 工作 | 量级 |
|---|---|
| 改配置 + 起一个隔离节点实例（备用端口） | 0.5 小时 |
| 冒烟矩阵：聊天流式 / 审批 / 插话 / 历史 / 切模型 / 取消 / 重连 / **真实压缩** | 0.5 天 |
| 修冒烟暴露的个别方法差异 | 0.5–1 天（不确定） |
| 回滚 | 1 分钟 |

## 七、建议路径

1. **隔离冒烟**：复制一份节点配置到 49383、另起一个实例（不同端口/实例名），先不动生产配置
2. 跑完冒烟矩阵，特别是 **R4（压缩状态能否推达）** 与 **R3（旧会话能否续聊）**
3. 冒烟通过 → 切生产配置；不通过 → 回到方案 C（探测 + 降级），成本回到原计划
4. 两种情况下，缺口 #1/#3/#4（瞬态卡死、afterTokens 落盘、epoch 压缩行）**都要修**，与 A/C 选择无关

## 八、与方案 C 的取舍

| | A（切网关） | C（探测 + 降级） |
|---|---|---|
| 压缩卡质量 | 摘要 + token（最好） | 无摘要（可用） |
| 代码复杂度 | 低（删降级分支） | 中（两条路径） |
| 风险 | 中（协议/能力面） | 低（只动适配器） |
| 见效时间 | 0.5–1.5 天 | 当天 |
| 长期价值 | 高 | 中 |

---

## 九、A1 实切记录（2026-11-29 22:47）

- 生产节点已切到 canonical（`wsControlSocket = ~/.hermes/gateway.sock`），连接 `127.0.0.1:49383`。
- 实测通过：新会话创建 + 对话（`Accepted`/`TextDelta`/`Completed`）；空闲旧会话 `session.resume` 成功（样例 54 / 965 条历史）；`session.transcript` 读取含 `row_kind`。
- 两个必须知道的行为：
  1. **会话正被另一个运行时占用**（桌面面板里有回合在跑）时返回 `runtime_coordination_required`，节点提示「会话正在另一处运行，等当前回合结束后再打开」，只记 INFO，不刷堆栈。
  2. 重开旧会话时若其 cwd 超出 `allowedRoots`，节点用默认根打开（文件工具仍受 roots 约束）；新建会话的越界 cwd 仍拒绝。
- 回滚：删掉 `providers.hermes.wsControlSocket` / `wsTokenFile` 两个键 + `launchctl kickstart -k ai.riri.studiolo-agent-node`。

### 节点端连接约束（D14）

`wsControlSocket` 只给已配置的本机 Hermes 网关提供临时端口，不能改变配置的协议、主机名或路径前缀；`localhost` 和 `127.0.0.1` 不混用。响应没有合法端口、带用户信息、查询或片段，或者 socket 不可读时，节点保留静态配置或最近一次接受的端口。远程 `wss://` 按静态配置连接，不查询本机控制 socket。这一约束不验证本机网关进程或提供方账号，也不替代真机联调。
