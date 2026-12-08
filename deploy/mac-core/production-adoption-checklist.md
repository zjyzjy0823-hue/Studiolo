# Mac 正式环境接管清单（草案，尚未放行）

**当前决定：不切换。** 已知基线是 Core 自报 `0.9.21`、`ai.riri.studiolo-core` / `ai.riri.studiolo-agent-node` 旧作业、共享 checkout、Postgres.app。以现场只读复核为准；Core 自报版本、磁盘 HEAD、数据库实际 Alembic head 是三条不同证据。旧部署可以诊断，不能直接交给 `studioloctl upgrade`。托管结构见[托管部署说明](studioloctl-managed.md)。

## 1. 现场只读盘点

由 Mac 原登录用户运行已核对来源的 **独立** CLI 副本，不替换正在使用的 checkout。只记录必要的状态与时间，不公开配置、DSN、标识、日志正文、密钥或 `launchctl print` 原文。

```sh
scripts/studioloctl --version
scripts/studioloctl --json status
scripts/studioloctl --json doctor
scripts/studioloctl --json upgrade --target both --to "$APPROVED_SHA" --dry-run
```

- [ ] **G1 基线。** 确认旧 Label、PID/cwd、Core 健康、数据库实际 head、原 Node 身份和 Core 已记录的新心跳。TCP 已连接不等于心跳；观察器未配置或 ACL 阻断则记录未知并停止。可使用另行批准的最小权限本机[旧版观察器](studioloctl-managed.md#现有-mac-的只读诊断)，不可借用备份或应用凭据。
- [ ] **G2 兼容。** 在独立仓库用 `git diff "$VERIFIED_OLD_SHA" "$APPROVED_SHA" -- backend/migrations backend/alembic.ini 'backend/requirements*.txt' agent-node/requirements.txt` 比较，核对可信发布树、解释器和实际 head。仓库 `windows-v0.9.21`（`280fc37`）的代码 head 为 `0034_dev_inbox`；含统一 MCP 的候选增加了 0035–0038，head 为 `0038_dev_ticket_labels`。这不是对正式库的测量。**任一迁移定义、实际 head 或稳定依赖不匹配，本次 v1 接管不能放行。** 不得借启动 Core 偷跑迁移。

## 2. 隔离演练并签收门槛

- [ ] **G3 恢复通道。** 有 Mac 本地控制台或独立于 Studiolo、frpc/入口及 Hermes/OpenCode 的既有可用运维通道。在隔离环境证明业务通道全停仍可登录对应 GUI 用户并加载已知作业；正式窗口前另行只读确认值守员能从独立通道到达本机。全程保留这个通道。旧 plist、解释器、checkout、接入配置及路由的本机私密留底可在该通道取用。仅靠在 Studiolo/Hermes 发消息不算。没有值守人、回退截止时间或可用通道就不开始。
- [ ] **G4 可恢复数据。** 核对实际数据库实例、主要版本/扩展、数据库和表的所有者/ACL，由数据库维护者验证同源完整转储，包括 FORCE RLS 下可恢复的所有租户行。用不同端口、临时数据目录的全新 PostgreSQL 试恢复，核对 head、结构、代表性数据、ACL 和应用账号登录；再验证 Node SQLite、blob、配置与已有密钥的独立备份。支持 Postgres.app **只读**不等于适配其生产备份：托管 CLI 当前仅接受相应版本的受信 Homebrew 工具目录。工具不匹配、读不到数据或恢复失败就停；不换生产数据库服务器、不改 RLS、不接受过滤过的转储，备份在受保护存储。
- [ ] **G5 演练。** 在独立 Mac 的测试账号与沙盒数据库上，用相同系统架构、launchd 布局和经核对的发布树演练旧作业 → 托管作业 → 验收 → 回到旧作业；验证错误健康、错误身份/心跳、未排空时都停止。可用下面这些仓库测试作补充。若 G2 不通过，只能另立迁移方案：向**隔离副本**注入测试专用数据库配置，从候选 `backend/` 用候选 venv 运行 `python -m alembic -c alembic.ini upgrade head`，核对数据、ACL、功能、停机预算与恢复后如何保留新写入；通过后仍需独立的正式迁移批准和新基线，**不算放行本次切换**。
- [ ] **G6 持续排空。** 同时挡住新派工、计划/队列入口、会话/网关入口和传输，核对现有运行、终端、待确认、分块传输与回执已经收尾；不杀任务。旧 Node 没有原生维护回执，必须有独立、可在生产窗口持续证明的入口管控。现有 Hermes WS/OpenCode/OpenClaw 若不能证明所有入口已停接且工作为空，则 **NO-GO**。无消息、在线状态、手写回执、临时关闭适配器均不算。托管 Node 之后还必须通过它自己的原生栅栏；隔离 fixture 绿灯不能代替正式 provider 排空。

```sh
# 只在隔离副本。测试 Python 预装 backend/requirements-postgres.txt；
# QA_PG_BIN 指已核准版本的 PostgreSQL 工具目录。
python3 -B -m unittest discover -s ops/studioloctl/tests -v
python3 -B tests/studioloctl-managed.integration.py -v
python3 -B tests/studioloctl-pg.integration.py --pg-bin "$QA_PG_BIN" --app-schema -v
```

新的 0034→当前 head 演练先用两套临时 PostgreSQL：原库保留 0034，目标库从经过验证的备份恢复后再迁移。检查工单编号、历史回执、跨工作区不可见、数据库所有者及 ACL，同时复核原库结构和数据未改。

## 3. 条件式正式窗口：G1–G6 全部有记录才执行

1. 核对签收记录、恢复期限和现场状态仍一致；持有 G6 的入口栅栏。最后一份同源备份可恢复，原作业/数据不移动；新版本/两份独立 plist/解释器已按托管说明私下暂存但未加载。无任一步证据则停止。
2. **首次接管，不是 CLI 升级。** 由值守员用登录用户的 `gui/<uid>`，用 `launchctl bootout <域>/<已核对的旧 Label>` 依次卸载旧 Node、旧 Core；逐项确认已卸载。再用 `launchctl bootstrap <域> <已核对的新 plist 绝对路径>` 启动 `com.studiolo.core`。用 `scripts/studioloctl --json core status` 核对新 PID/真实运行 SHA、原 DB head、`127.0.0.1:8000` 健康；失败时不启动新 Node。不同时运行两套 Core 或用同一身份启动两个 Node，不改签名、桌面更新源或网关路由。
3. Core 通过后才启动 `com.studiolo.agent-node`。用 `scripts/studioloctl --json node status` 和 `studioloctl --json doctor` 验证新 PID/运行 SHA、原节点身份及 Core 侧**切换后推进**的心跳；验证控制台、既有客户端只读连接恢复，再撤入口栅栏。后续同 schema 版本才先跑 `upgrade --dry-run`，人工复核并在本机确认 `upgrade --target both --to "$APPROVED_SHA"`；成功以 `result=verified` 加运行证据为准，不能把 `already_current_on_disk` 或 dry-run 当验收。

**回退条件。** 任一步失败、心跳缺失或达到预定截止时间，停止推进、维持栅栏，用独立通道核查。仅在数据库 head＋结构指纹和 Node 本地库结构与基线一致、作业状态可证时，卸载已启动的托管作业，使用之前保存且已核对的旧 plist 按 **Core 健康 → 原 Node 新心跳** 恢复旧代码；不覆盖生产数据，不清空队列。若结构变化或证据不足，**不要启动不兼容的旧 Core，也不要 downgrade 或把备份回灌正式库**；保留现场，先在隔离恢复环境制定明确的数据保留/修复方案。对接管后的 CLI 故障，`previous_code_verified` 表示已验证代码回退；`manual_recovery_required` 则保留维护请求、备份与 transaction journal，不重试或手动放开栅栏。

记录：每个门槛的 PASS/FAIL/UNKNOWN、复核时间、值守员、核准提交、失效时间和可回退条件（不写秘密）。仓库测试未验证正式 Mac 的停机、排空、生产 ACL、备份或恢复。
