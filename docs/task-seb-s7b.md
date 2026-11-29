# 任务 S7b · 「后台任务完成后自动总结」开关（前端）

## 背景

- S7a 已把 Hermes 的后台进程输出映射成 `proc-<id>` 的 terminal 工具卡（`fa5eb55`），回合外也能看到。
- 现在要按 JY 的决定加一个**设置开关**：
  - 默认**关**：只显示工具卡与输出，不花推理；
  - 打开后：后台任务完成时，自动向该会话发一句「总结」请求（走正常 `sendPromptToSpecificSession`，等于用户发了一条消息）。

## 目标（纯前端，存 localStorage，不同步 Core）

### 1. 新增 composable `src/composables/useAutoSummarize.ts`

仿照 `src/composables/useFontScale.ts` 的写法：
- key：`studiolo.fleet.autoSummarizeBackground`
- 默认 `false`
- 导出 `useAutoSummarize()` → `{ enabled, setEnabled }`，读写 localStorage 容错（坏值回落 false）。

### 2. 设置页开关

在 `src/components/settings/AgentsSettings.vue` 的卡片里加一行（用现有 `SettingRow` + `src/components/ui/Toggle.vue`）：

- 标签：「后台任务完成后自动总结」
- 说明：「关闭时只更新工具卡；开启后会在后台任务结束时让该 Agent 用一次推理总结结果（每个任务一次）。」
- 绑定 `useAutoSummarize()`。

### 3. 触发逻辑（`src/stores/fleet.ts`）

在 `ToolCallUpdate` 处理里（S4 之后已经有 `isActiveRun` 判定）增加：
- 条件：`frame.callId` 以 `proc-` 开头、`frame.status === 'completed'`、`isActiveRun === false`（即回合外完成）、`useAutoSummarize().enabled === true`。
- 动作：延迟 800ms 后调用 `sendPromptToSpecificSession(sKey, 文本)`，文本形如：
  `后台任务 ${callId} 已完成，输出见工具卡。请用不超过 3 行总结结果与下一步建议，不要重复执行该命令。`
- 去重：进程内 `Set<string>` 记录已自动总结的 `callId`（不持久化，重启清空即可）；同一次 App 生命周期内每个 `callId` 只发一次。
- 安全检查：若该会话当前仍在跑（`runningBySession[sKey]` 存在）或有未发送 outbox，**跳过**本次自动总结（不做排队），并写一条 debug 日志。

### 4. 不新增按钮/页面

手动触发留给后续；本阶段只做开关与自动发送。

## 测试（`tests/fleet.test.mjs`）

1. 开关关闭：收到 `proc-*` 完成帧 → **不**发任何 prompt。
2. 开关打开：收到一次 → 恰好发一条总结请求（文本含 `callId`）。
3. 同一 `callId` 重复完成帧 → 仍只发一条。
4. 会话仍在运行时收到完成帧 → 跳过，不发。
5. 既有 77 条用例不得弱化。

## 禁止

1. 不改后端/Core、不做跨设备同步
2. 不改 S1–S7a 的 node 侧逻辑
3. 不 commit、不改版本号

## 门禁

```bash
cd ~/Projects/Nexa-LumaDock && npm run test:fleet && npx vue-tsc --noEmit && npm run build
```
基线：`test:fleet` 77；`vue-tsc`/`build` 通过。

## 交付格式

同以往，另附「开关默认值与存储位置」和「为什么不会重复发送」。
