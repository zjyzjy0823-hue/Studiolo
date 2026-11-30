# 交接 · 2026-11-30 · 「空间」多节点星系编排视图（前端 UI 定版）

> 给下一次接手的自己或下一个 Agent 用；读这份即可接续工作，无需翻完整对话历史。
> 仓库：`d:\xiangmu\LumaDock`（GitHub: `zjyzjy0823-hue/Studiolo`）
> 关联架构文档：`docs/architecture-foundation-2026-11-30.md`、`docs/spec-frontend-p1-seq-epoch.md`

---

## 0. 一页纸摘要

| 项 | 状态 |
|---|---|
| 当前分支 | `feat/universe-orchestration-ui`（基于 `main` @ `e00fec9`） |
| 已推送提交 | `80eb8a6` `feat(universe): 新增多节点「空间」星系编排视图与双端入口`（`origin/feat/universe-orchestration-ui` 已同步） |
| 视觉与交互样式 | ✅ 已与用户逐轮打磨定版、清理测试控件，桌面端与手机端均验证通过 |
| 双端导航入口 | ✅ 桌面端位于左侧栏「今天」下方；手机端占底部 TabBar 第 5 位（替换原「任务」，原「任务」仍可从「今天」任务卡进入） |
| 真实 Fleet 联调 | 🟡 仅具备基础快照投影（`fleet.nodes.length >= 2` 自动切换），**尚未接入主动拉取、增量 reconcile、真实审批/子代理/Outbox 联动** |
| 主线阶段 0 安全止血 | ❌ 仍未修（`/inbox/preview` 白名单信任节点自报、`/_debug/client-log` 上限轮转） |
| 本地预览进程 | ⏹ 此前拉起的 Vite `5179` / FastAPI `8000` / Mock `agent-node` 已随服务重启停止，需按第 6 节按需重启 |

**一句话**：完成了 Studiolo 零文字全屏「空间（`/universe`）」多星系 Canvas 视图的完整视觉、微动效与桌面/手机双端适配并推送分支；下一步即可直接把 `useFleetStore()` 真实实时事件接进来，或先处理阶段 0 安全止血。

---

## 1. 本次落地内容与文件清单

提交 `80eb8a6` 共 7 个文件（工作区干净，未混入无关 `package-lock.json` 改动）：

| 文件 | 改动 | 职责说明 |
|---|---|---|
| `src/pages/UniversePage.vue` | 新增（~850 行） | 「空间」主页面：全屏 Canvas、物理帧循环（轨道欠阻尼弹簧、同轨角度弹簧平分、后坐力/火花/冲击环、Core 两跳中继）、点阵鼠标引力跟随、桌面径向外展轻卡 + 手机贴底 Bottom Sheet、双指捏合缩放、返回键关闭底卡（`handleMobileBack`） |
| `src/components/universe/universeCanvasRenderer.ts` | 新增（~990 行） | 零文字纯净 Canvas 绘制引擎：高密时空点阵多井引力扭曲（鼠标 + Core + 在线恒星 + 飞行子弹尾波）、Client 观测站、Studiolo Core 官方 `S` 双环中枢、宿主机恒星（Apple/Ubuntu/Windows）、Agent 专属轨道 + 晋升扫光、行星本体（含 Hermes 无描边圆形头像 + 呼吸柔晕 + 恒星供能脉冲 + 闲置降饱和）、Agent 头像子代理卫星（圆规描轨 + 数据回传微粒）、精密光学四段旋转选中准星 + 柔光晕、悬停/点选 Core/Client 时显影星型虚线拓扑 |
| `src/components/universe/universeModel.ts` | 新增（~600 行） | 空间数据模型与算法：`UniverseStar` / `AgentOrbit` / `UniversePlanet` / `UniverseMoon` / `CoreHub` / `ClientBeacon` / `TracerBullet`（含 `relay` 两跳）/ `UniverseSpark`、轨道间距 `ORBIT_SLOTS = [48, 84, 120, 156]`、`MOON_RADIUS = { running: 14.5, idle: 21.5 }`、同轨平分与请求量排位算法、演示宇宙与 `buildLiveFleetUniverse()` 实时投影构造器 |
| `src/styles/opus-icons.ts` | 修改 | 新增并重绘 `orbit`（24×24 同心断轨星盘图标：中心恒星 + 对角双行星 + 留白断口轨道，与 `today`/`globe`/`tasks` 视觉重心一致） |
| `src/components/layout/opusNavigation.ts` | 修改 | 桌面端 `navigation[0]` 在「今天」下方加入 `{ page: 'Universe', label: '空间', icon: 'orbit' }`；手机端 `mobileTabs` 第 5 位由「任务」替换为「空间」 |
| `src/components/layout/OpusShell.vue` | 修改 | 移除底部 TabBar 已替换项 `Automation` 的冗余角标判断，自动高亮 `Universe` 主位 |
| `src/App.vue` | 修改 | 注册 `Universe` 页面路由 `/universe`、挂载 `<UniversePage ref="universePageRef">`，并将 `universePageRef` 接入移动端系统返回键链 |

---

## 2. 已锁定的设计决策（与用户逐轮确认，请勿回退）

| 决策项 | 最终锁定规则 |
|---|---|
| **画布零文字** | Canvas 内不绘制任何节点名、标签或数字；全部信息通过点选后的轻卡片承载 |
| **无右侧固定抽屉** | 保持 100% 全屏画布，不使用右侧常驻抽屉与厚重顶栏；界面已清理为极简态（左上单枚视角胶囊、左下缩放+动效暂停单胶囊、右下仅存在待批 Gate 时显示琥珀圆点、右上全留白） |
| **Hermes 头像零描边** | 行星与子代理卫星为 `hermes` 时渲染 `/hermes-agent.png` 圆形裁剪头像，**严禁外加描边**；闲置时通过轻度灰阶与降不透明度区分运行态 |
| **卫星使用 Agent 头像** | 子代理卫星（`UniverseMoon`）带 `provider` 字段，默认继承母行星 Agent 类型，渲染为对应迷你 Agent 头像，不再用纯色小圆点 |
| **无 Agent Node 停靠图标** | 用户明确取消宿主机恒星旁停靠的 `server` 机架小徽章；保留 **Client** 与 **Studiolo Core（官方 `S` 双环）**，宿主机恒星直接代表节点 |
| **运行态克制表达** | 用户明确**去掉**双层彗星流光尾与自转流光弧；保留运行态渐变呼吸柔光晕 + 恒星径向供能微光粒 + 卫星蓝点回传 + 闲置态柔灰退隐 |
| **选中态体验** | 采用「四段旋转光学准星 + 柔光晕 + 对角微游标点」替换旧版黑虚线圈；选中行星/卫星时**不直接停转**，而是降至 **8% / 6% 极慢速漂移**，且浮窗展开瞬间锁定外展方向（`popoverPreferLeft`）避免漂移跨轴跳边 |
| **背景点阵与轨道疏密** | 高密时空点阵（`step 13–21px`，`dotR 0.95`，`baseAlpha 0.26`）+ 轻量指针/恒星/子弹引力微弯；轨道间距为 `[48, 84, 120, 156]`（步距 `36`） |
| **手机端入口与交互** | 底部 TabBar 第 5 主位为「空间」（替换「任务」）；支持双指捏合缩放、控件自动避让底部悬浮 TabBar、点选星体改为贴底宽卡（Bottom Sheet） |

---

## 3. 验证证据（实际执行记录）

- **前端单测**：`npm run test:fleet` → **85/85 passed**（`0 failed`）。
- **类型检查与生产构建**：`npm run build`（`vue-tsc --noEmit && vite build`）→ **exit 0**，零 TS / Vite 报错。
- **浏览器实景验证**（`http://127.0.0.1:5179/universe`）：
  - 桌面视口 `1280×900`：核验清理后的极简四角控件、新版同心断轨星盘侧栏图标、Hermes 无描边头像、Agent 头像卫星、四段光学准星、Core 点击拓扑导引丝、外展轻卡不遮挡恒星，全程零新增 `ConsoleError`；
  - 手机视口 `390×844`：核验底部 5 Tab（`今天 · 对话 · + · 资料 · 空间`）、点击进入 `/universe`、悬浮控件位于 TabBar 上方无重叠、点击行星在 TabBar 正上方弹出 Bottom Sheet 且自动隐藏角落控件，全程零新增 `ConsoleError`。
  - *已知无关响应*：本地模式下 `GET /api/v1/core/connection` 返回 `409 Conflict`（未配置本地同步目录），与 `/universe` 无关。

---

## 4. 没做完 / 待接入清单（诚实记录）

1. **挂载未主动拉取 Fleet**：`UniversePage.vue` 挂载时目前未主动调用 `fleet.loadNodes()` 与 `fleet.connectSocket()`，直接刷新 `/universe` 时若未先访问过 `/chat` 可能拿到空节点列表。
2. **数据切实时仍有阈值与全量重建**：
   - 当前 `isLiveMultiNode = computed(() => fleet.nodes.length >= 2)`，仅 1 台真实节点时仍回退展示 3 星系演示宇宙；
   - `watch` 监听到 `nodes / sessionsByKey / pendingApprovalsList` 变化时会整页重跑 `loadUniverseData()`，会重置行星当前相位并清空在飞子弹。正式接真数据时须改为**增量 reconcile**（按 `node.id` / `sKey` 就地增删更新，保留角度、弹簧换轨与子弹）。
3. **审批与发弹联动未完全接实**：
   - `resolveGate()` 目前仅修改本地对象状态，尚未真正调用 `fleet.respondPermission(callId, 'allow_once' | 'deny')`；
   - `sendMessageToPlanet()` 在实时模式下会调 `fleet.sendPromptToSpecificSession()`，但尚未监听真实回复/工具事件反向触发 `Planet → Core → Client` 回传子弹。
4. **真实子代理卫星与 Outbox 尚未映射**：
   - `fleet.subagentsBySession[sKey]`（`SubagentItem`）与 `fleet.refreshSessionActivity(sKey)` 已有现成前端 Store 接口，尚未在 `buildLiveFleetUniverse` / reconcile 中映射为 `UniverseMoon`；
   - `recallMoon()` 目前仅前端螺旋回收演示，真实后端尚无子代理取消协议（接真数据时建议改为点击查看子代理详情/跳转会话）；
   - `fleet.outbox`（`FleetOutboxItem[]`）尚未映射为 Core 外缘悬停呼吸的离线子弹。
5. **Core 在线状态未绑定**：`core.value.online` 目前静态为 `true`，需绑定 `fleet.wsState === 'online'`。

---

## 5. 下一步建议顺序

### 路线 A：先把「空间」接成真实数据（纯前端即可完成，无需等后端改表）
在 `feat/universe-orchestration-ui`（或新分支）完成以下 6 步：
1. `UniversePage.vue` 挂载时调用 `fleet.loadNodes()` + `fleet.connectSocket()`，用 `fleet.wsState` 驱动 `core.online`；
2. 去掉 `nodes.length >= 2` 限制（有登录且有节点即用真实数据，无节点时优雅展示 Client + Core 引导态）；
3. 将 `loadUniverseData` 改为**增量 reconcile**（保留行星角度、弹簧速度与飞行中子弹），并将真实 `tokenUsageBySession` / `messagesBySession` 映射到轨道 `requests` 排位；
4. 接入真实 `fleet.respondPermission`、`fleet.pendingFormsById` 与真实 WS 消息/运行态差异触发 Core 两跳子弹；
5. 映射 `fleet.subagentsBySession[sKey]` → `UniverseMoon`（按运行/闲置分内外蓝轨，点击查看目标列表或跳转子代理会话）；
6. 映射 `fleet.outbox` → Core 外缘悬停呼吸子弹，flush 成功后触发二次点火。

### 路线 B：按主线架构交接文档推进后端与安全
详见 `docs/architecture-foundation-2026-11-30.md` 与 `docs/spec-frontend-p1-seq-epoch.md`：
1. **🔴 阶段 0 安全止血（最高优先级，仍未修）**：`/inbox/preview` 改为 Core 静态白名单（Core 模式默认关、local 保留）+ `/_debug/client-log` 加大小上限与轮转；
2. **🟡 前端 P1 可选清理**：先确认节点已重启加载 `61e146d` 并完成 2.6 观测，再做 `FleetWsEvent` 类型补齐、比较优先 `seq`、`streamIdBySession → epochBySession`（**暂不删 2.4 的 `Accepted/Steer*` 旁路**）；
3. **🔵 阶段 3–5 编排引擎**：开工阶段 4/5 前需用户拍板架构文档第 6 节两个裁决（① `runs/turns` 真相源归属；②「聊天正文永不进 Core」是否硬约束）。

---

## 6. 环境与联调备忘

```powershell
# 1. 前端测试与构建门禁
npm run test:fleet
npm run build

# 2. 启动本地前端预览（注意：本机 5173 端口可能被另一项目 Arovel 占用，建议用 5179）
npx vite --host 127.0.0.1 --port 5179 --strictPort

# 3. 启动本地 FastAPI 后端（另一个终端）
Set-Location d:\xiangmu\LumaDock\backend
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000

# 4. 如需启动本地 Mock agent-node（配置在会话 scratch 目录）
Set-Location d:\xiangmu\LumaDock\agent-node
python -m agent_node --config "C:\Users\yuans\.gemini\antigravity\brain\4d2259a1-c72d-4968-b656-0ba59e4a768d\scratch\mock_node_config.json"
```

- 本地演示账号：`demo` / `demo123456`（访问 `http://127.0.0.1:5179/universe`）。
- PR 入口：https://github.com/zjyzjy0823-hue/Studiolo/pull/new/feat/universe-orchestration-ui
