# Studiolo 待开发盘点（2026-11-29）

> 基线：`main @ 049bb92`，最新发行 tag `v0.9.15`，291 commits
> 盘点方式：读 `docs/` 路线图 + 进度索引 + 逐个功能在代码里核对（不采信文档里的 ⬜，很多已过时）
> 代码规模：114,835 行（pygount，不含空行/注释）
>
> **更新（2026-11-29 06:00）**：本文件里的 P0「Antigravity(agy) ACP 适配器」已于当夜完成，6 个提交在 `feat/antigravity-acp`（main 未动），真机链路已验收；详见 `docs/progress-antigravity-acp.md`。其余条目仍为待开发。

---

## 一、结论先说

现在真正没做完的只有三块，加一堆外围小尾巴：

| 优先级 | 事项 | 现状证据 | 估时 |
|---|---|---|---|
| **P0** | **Android 全业务离线**（路线图 v0.8.2 整段未开始） | 本机 Rust 层只有 7 个方法、1 张迁移（`studiolo-local-core/migrations/0001_websites_and_sync.sql`），只覆盖「网站 + 分类」 | 14–24 人日 |
| **P0** | **Antigravity ACP 适配器** | `adapters/antigravity.py` 只有 48 行 stub，`args_template=("run",)`，实测 `agy run "hi"` 直接 rc=2；spec 已写：`docs/spec-antigravity-acp.md`（状态：待实现） | 7–10 人日 |
| **P1** | **发布工程**（别人能不能装） | macOS 只有自签 `Studiolo Dev` + `codesign`，CI 无 `notarytool`；Windows 无 `signtool`/证书；`FileCredentialStore` 仍是默认凭据实现（`backend/app/core_connection.py:21`） | 5–8 人日 + 采购 |
| **P1** | **Fleet 通道对等尾巴** | Codex/OpenCode 无 `fetch_transcript`（只有 `hermes_ws.py` 有），087-03/04/05 未做；`revert`（消息级回退）未做；skills/config 只有 daemon 接口无 UI 面板 | 3–5 人日 |
| **P2** | **Outbox 投递看门狗** | `docs/spec-outbox-delivery-and-steer.md` 状态：待实现；`fleet.ts` 里无 `outboxWaitReason`，`sending` 可以永远不变 | 1–2 人日 |
| **P2** | **10 个 TBD 产品决策** | `architecture-plan-v0.6.2.md` 里 TBD-01…10（共享空间成员/角色、配额选型、内容 API、撤销范围、部署拓扑、自动化接续 UX、附件/Diff/协作房、主题扩展、迁移导出、Cron 迁移） | 决策，不是工时 |
| **P2** | **文档债 + 分支清理** | `docs/` 138 个文件、46 个 spec，多个已完成但没标状态；`feat/codex-opencode-native` 已全并入 main 但仍挂着 | 0.5 天 |

---

## 二、P0 · Android 全业务离线（最大的一块）

### 现状（已核对代码，不是看文档）

| 能力 | 桌面/Web | Android 本机离线 |
|---|---|---|
| 网站 + 分类 CRUD | ✅ | ✅ `local_command!` 七个命令 |
| Sync v3 / 冲突裁决 / 拒收列表 | ✅ | ✅ 仅限网站域 |
| Ledger（记账） | ✅ | ❌ 无本机表、无命令，只能连 Core |
| Data（数据） | ✅ | ❌ 同上 |
| Automation | ✅ | ❌ 同上 |
| Conflict Center | ✅ `components/settings/ConflictCenter.vue` | ⚠️ 只有网站冲突 |
| Share to Studiolo | — | ❌ `AndroidManifest.xml` 里只有 MAIN/LAUNCHER，无 VIEW/SEND intent-filter |
| Shared Space 密文块离线缓存 | ✅ | ❌ 无本机密文仓储 |
| WorkManager 后台同步 | — | ❌ 源码中不存在（只在 build 中间产物里出现） |
| 无障碍 / 48dp / TalkBack | — | 未做验收 |

**根因**：`packages/studiolo-local-core` 的 `repository.rs`（525 行）只有 `websites` / `categories` / `save_website` / `visit_website` / `delete_website` / `save_category` / `delete_category` 七个方法。

### 要补的

1. 本机 SQLite 新表 + 迁移：ledger、data、automation、space(cipher blobs)
2. 对应 Rust 命令 + 前端 `androidLocal` 分支（`src/api/*.ts` 目前只有 `sync.ts` 走 Android 分支）
3. Android 侧 Outbox 泛化到多域（现在只有网站 change log）
4. `ACTION_SEND` / `ACTION_VIEW` intent-filter + 冷热启动入库
5. Shared Space 密文块离线缓存（复用桌面密码学，仍按次输密）
6. WorkManager 前后台同步 + 省电/重启恢复压测
7. 真机验收：TalkBack、≥48dp、放大字体、低端机无模糊

---

## 三、P0 · Antigravity（agy）ACP 适配器

### 现状

- `agent-node/agent_node/adapters/antigravity.py`：48 行，`SubprocessCliAdapter` + `args_template=("run",)` → **功能上不可用**（agy 没有 `run` 子命令）
- `probe()` 只看 `agy --version`，二进在就报 `ready` → UI 看着能用，一发就失败
- 规格文档已写全（564 行，含协议事实、事件映射、权限、额度、版本门、测试用例、7–10 人日分阶段）：`docs/spec-antigravity-acp.md`（**未 git add**）

### 需要你拍板的一件事

这份 spec 与之前「Studiolo 不接 agy（封号风险）」的结论冲突。spec 自己的立场是：只驱动官方 `agy acp`、不碰 OAuth token、不做账号轮换，因此不属于 ToS §6 的 token 复用，但仍落在官方 FAQ 的 `not supported` 灰区，需要产品上如实披露。

→ **要么做（7–10 人日，Fleet 多一个可用 provider），要么把 spec 归档并删掉 stub 让 UI 明确显示「不支持」**。现在是第三种状态（UI 显示可用、实际必失败），最差。

---

## 四、P1 · Fleet 通道对等（v0.9.15 之后的尾巴）

| 项 | 状态 | 说明 |
|---|---|---|
| Codex 空闲主动消息（087-03） | ❌ | 只有 `hermes_ws.py:1021` 有 `fetch_transcript`；`daemon.py:1021` 的 `watch_idle` 硬编码 `provider == "hermes"` |
| OpenCode 空闲主动消息（087-04） | ❌ | 同上 |
| 统一 `IdleMessageSource` 协议（087-05） | ❌ | 未抽象，仍是 `hasattr` 探测 |
| 消息级 `revert` | ❌ | daemon 只有 git checkpoint 的 `create` / `restore`，没有按消息回退 |
| MCP 写操作（连接/断开/工具调用） | ❌ | 只做了 `mcpServerStatus/list` 只读 |
| Skills / Config UI 面板 | ❌ | daemon 有 `provider.skills.list` / `provider.config.read`，前端无面板（`grep` 无组件） |
| 配置写入 / 插件安装 | ❌ | 明确本阶段不做 |
| 登录/登出/OAuth | 不做（设计选择） | 避免碰厂商凭据，保持只读 |
| Codex `turn/plan` delta | 🟡 | experimental，只写 debug |
| OpenCode 1.x `set_session_model` | ❌ | 上游无端点，返回 `None`；prompt body 可带 model |
| 老客户端忙时 `prompt.send` 降级 | 🟡 | 新前端已走 `prompt.steer`，老路径未改 |

**最快的价值点**：087-03/04/05 三件套（1–2 人日）。Hermes 已经跑通「后台任务跑完主动汇报」，Codex/OpenCode 现在还是哑巴——这是体感最明显的差距。

---

## 五、P1 · 发布工程（决定「别人能不能装」）

| 项 | 现状 | 影响 |
|---|---|---|
| macOS 公证 | CI 里只有自签证书 `Studiolo Dev` + `codesign --deep`，**无 `notarytool` / `stapler`** | 换一台别人的 Mac：`Gatekeeper` 直接拒；自家机器要 `xattr -dr com.apple.quarantine` |
| Windows 代码签名 | 无 `signtool`、无证书 secret | SmartScreen 红屏「未知发布者」 |
| 凭据存储 | `FileCredentialStore` 仍是默认（`core_connection.py:21`），明文文件 | v0.9.0 要求的「迁到系统安全存储」没做；钥匙串目前只用于 WebCrypto 主密钥 |
| 升级 / 回退演练 | 无演练记录 | v1.0.0 门禁 |
| 兼容矩阵、校验和清单 | 部分（`latest.json`、`updates.isidel.com`） | 需补正式矩阵文档 |

**采购依赖**：macOS 公证要 Apple Developer Program（$99/年，需企业/个人主体）；Windows 要 OV/EV 代码签名证书（约 ¥1500–3000/年）。这两项不是写代码能解决的，卡在采购。

---

## 六、P2 · 其他

- **Outbox 投递看门狗**：`spec-outbox-delivery-and-steer.md` 待实现，核心是「`sending` 超时兜底 + `outboxWaitReason`」，否则断网/上游不确认时消息永远转圈。
- **TBD-01…10**：全部是产品决策（共享空间成员与每用户封套、配额与对象存储选型、是否开放独立内容 API、离线吊销范围、部署拓扑、自动化接续 UX、附件/Diff/协作房边界、主题扩展预算、迁移导出与剪贴板边界、Cron owner 迁移）。决策前对应入口应保持关闭。
- **文档债**：46 个 `spec-*.md` 里至少 10 个已实现但没标「已完成」，`inventory-codex-opencode-native.md` 的 ⬜ 状态大面积过时（实际已接的 account/config/mcp 仍显示 ⬜），下次盘点会再次误判。
- **分支清理**：`feat/codex-opencode-native` 已 0 ahead / 6 behind main，可删。
- **代码内 TODO 标记为 0**（全仓 grep 无 `TODO`/`FIXME`），所有未做事项只存在于文档，靠人记。

---

## 七、建议顺序

1. **先做体感差距**（1–2 天）：Codex/OpenCode 空闲主动消息 + outbox 看门狗。改完手机上「后台跑完会自动汇报」，不用再手动问。
2. **再决定 Android 还是 Antigravity**：
   - 想尽快让手机端真能用 → Android 全业务离线（14–24 人日，最大工作量、最大价值）
   - 想多一个能打的 provider → Antigravity ACP（7–10 人日，但有政策灰区，需先拍板）
3. **发布工程放到「要给别人装」之前**：公证/签名要先走采购，采购周期比开发长，建议现在就开始问价。
4. TBD 决策项挑 2–3 个和下一版有关的（TBD-06 自动化接续 UX、TBD-07 附件/Diff 边界）先定，其余继续挂着。

---

## 八、证据命令（可复现）

```bash
cd ~/Projects/Nexa-LumaDock

# Android 离线能力：只有 7 个方法 / 1 张迁移
grep -nE "pub (async )?fn [a-z_]+\(" src-tauri/crates/studiolo-local-core/src/repository.rs
ls src-tauri/crates/studiolo-local-core/migrations/

# Antigravity 仍是 stub
wc -l agent-node/agent_node/adapters/antigravity.py   # 48

# 空闲主动消息只有 Hermes
grep -ln fetch_transcript agent-node/agent_node/adapters/*.py

# 公证 / Windows 签名缺失
grep -rn "notarytool\|signtool" .github/workflows/*.yml

# 凭据仍是文件存储
grep -n "credential_store: CredentialStore" backend/app/core_connection.py
```
