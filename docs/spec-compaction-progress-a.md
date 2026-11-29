# 实现「上下文压缩中」的实时指示（方案 A · 极简骨架）

## 背景
Studiolo（`~/Projects/Nexa-LumaDock`，Tauri + Vue3）里，Hermes 会话做上下文压缩时实测要 4~5 分钟。
现在只有一个「正在压缩上下文…」的一行提示，而且 **只在 `isStreaming` 为真时显示**：
手动点「压缩上下文」时没有流式回合，所以整段时间界面完全没反馈，用户以为卡死（已经造成过误操作）。
节点侧已经会发 `SessionCompacting{active:true|false}`，`src/stores/fleet.ts` 已经把它写进 `contextCompacting[sKey]`，**不需要改协议和 store**。

## 目标（只做这一件事）
把聊天流底部的压缩提示，改成方案 A 的形态，并且在**非流式（手动压缩）**时也显示：

```
────────────  ◐ 正在压缩上下文…  ────────────
█████████████████████████████████████
███████████████████████
```
（左右两条细线夹住文案；中间是转圈 + 灰字；下面两条骨架条做呼吸动画）

## 精确改动范围

### 1. 模板 — `src/components/chat/AgentChatThread.vue`
现状（约 3086 行）：
```vue
      <div v-if="isStreaming && effectiveKey && fleet.contextCompacting[effectiveKey]" class="interrupted-bar" role="status">
        <span class="interrupted-txt">正在压缩上下文…</span>
      </div>
```
改为（保持同一位置，紧挨在「停止中」那一条之前）：
- 条件去掉 `isStreaming`，只保留 `effectiveKey && fleet.contextCompacting[effectiveKey]`
- 结构换成：
```vue
      <div v-if="effectiveKey && fleet.contextCompacting[effectiveKey]" class="compaction-progress" role="status">
        <div class="compaction-progress-rule">
          <span class="compaction-spinner" aria-hidden="true"></span>
          <span class="compaction-progress-label">正在压缩上下文…</span>
        </div>
        <div class="compaction-skeleton" aria-hidden="true">
          <i></i>
          <i></i>
        </div>
      </div>
```

### 2. 样式 — 同一个 `.vue` 文件的 `<style scoped>` 里
- 组件已有的颜色变量**只能**用这些（文件中已在用）：`--text-2`、`--text-3`、`--line`、`--line-strong`、`--surface-2`、`--accent`、`--fs`
- 需要的效果（数值可微调，观感对齐方案 A）：
  - `.compaction-progress`：`padding: 8px 0 12px;`
  - `.compaction-progress-rule`：flex 居中；文案左右各一条 1px 线（用 `::before` / `::after`，`flex:1`，`background: var(--line)`）；文案 12px、`color: var(--text-2)`；元素间距 10px
  - `.compaction-spinner`：11px 圆环，`border: 1.5px solid var(--line-strong)`，`border-top-color: var(--accent)`，`animation: compaction-spin .9s linear infinite`
  - `@keyframes compaction-spin { to { transform: rotate(360deg) } }`
  - `.compaction-skeleton`：`margin-top: 8px; display: grid; gap: 6px;`
  - `.compaction-skeleton i`：`display:block; height:6px; border-radius:3px; background: var(--line); animation: compaction-pulse 1.6s ease-in-out infinite;`
  - 第一条宽 92%、第二条宽 61% 且 `animation-delay: .25s`
  - `@keyframes compaction-pulse { 0%,100%{opacity:.45} 50%{opacity:.9} }`
  - `@media (prefers-reduced-motion: reduce)`：两条动画都设 `animation: none`

### 3. 不要动的东西（越界即失败）
- `src/stores/fleet.ts`（`contextCompacting` 的写入门控已经正确，不要放宽/收紧）
- 任何 `agent-node/` 下的 Python
- 压缩完成后的摘要卡（`.context-event*`）、`interrupted-bar` 的其它用途
- `SessionCompacting` / `SessionCompacted` 帧格式
- 不新增依赖、不改 `package.json`

## 必须通过的验证（你自己跑，把真实输出贴进交付）
```bash
cd ~/Projects/Nexa-LumaDock
npx vue-tsc --noEmit          # 必须 0 错误
npm run build                  # 必须成功
npm run test:fleet             # 必须 85 pass / 0 fail
```

## 交付格式
1. 改了哪些文件、每个改动的 `文件:行号`
2. 上面三条命令的真实输出（最后几行）
3. 如果实现时发现方案 A 的代码位置与我描述的不一致，说明实际位置和原因

## 硬性禁止
- **不要 `git commit`、不要 `git add`、不要 push**
- 不要修改本 BRIEF 之外的文件
- 不要为了让构建通过而放宽类型或删除测试
