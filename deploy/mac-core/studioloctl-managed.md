# macOS：什么部署可以执行 `studioloctl upgrade`

这不是把旧的 `~/Studiolo` 强行改造为托管部署的安装脚本。仓库原有两份 plist 直接使用同一 checkout；这样的机器可以查询状态，**不能原地切分支、更新或回滚**。下面是申请人工接管前的约定，适用于已经完成接管的**单机、单个已注册 Node、用户级 launchd、回环 PostgreSQL 和 Core**。不要为了通过检查关闭签名验证、清除 Node 身份、禁用 RLS 或临时打开外网端口。

## 操作者实际使用的入口

```text
studioloctl status
studioloctl doctor
studioloctl upgrade --target both --to vX.Y.Z --dry-run
studioloctl upgrade --target both --to vX.Y.Z
studioloctl rollback --target node
studioloctl rollback --target core
```

`vX.Y.Z` 是占位，必须是运维人员**事先**映射到本机受信完整提交的确切标签，也可直接给出已批准的 40 位小写 Git SHA。没有 latest/分支匹配、在线拉取、下载执行或 `--yes`。在安装主机的前台交互终端，核对显示的组件和新旧 SHA，键入指令显示的完整确认短语。Core 和 Node 可以一次确认一起升级；只回退一个组件时，命令只能选最近一次经验证的历史版本。服务与前台桌面应用无关。

**预演不是绿灯。** 它只检查运行证据及静态发布约束，不会暂停接单、写数据库、读取备份密码或执行切换。通过后还须实际取得 Node 的持续空闲证明和可恢复备份；证据不足会停止。运维 MCP 只报告状态与预演。不要设置可远程执行的运维 shell。

## 现有 Mac 的只读诊断

`status` 和 `doctor` 也能识别已注册的旧 `ai.riri.studiolo-core` / `ai.riri.studiolo-agent-node` LaunchAgent，以及 `~/Projects/Nexa-LumaDock`、`~/Projects/Studiolo` 下的受支持运行位置。查询使用 launchd、进程工作目录及受进程归属校验的本机健康接口。磁盘 Git 提交**不等于运行提交**；未发布独立版本号的 Node 不会借用 Core 版本。对旧 Core 的通配监听只允许读取本机健康结果，不视为满足托管升级要求。

Node 的 `core_link: loopback_connected` 说明两端进程之间存在相互对应的本机 TCP 连接，**不是应用心跳**。没有明确配置旧版只读观察器时，心跳与数据库修订可显示未知，不会借用生产应用、超级用户、备份账号或 Node 密钥。`doctor` 在这些证据不足时退出非零。任何受识别的旧部署都仍会拒绝 `upgrade --dry-run` 和实际由此 CLI 升级；不会自动接管或改配置。

旧安装可由运维人员单独选择启用观察器。仅当确定本机使用对应数据库和唯一有效 Node 时，在 `~/.studiolo/ctl-legacy-observer/`（0700）准备 `profile.json` 和专用 `pgpass`（均 0600、不可为链接）。清单仅包含 `node_id`（原已注册 UUID）、`bin_dir`（受支持的版本化 Homebrew 路径，或用户 Applications 下版本化 Postgres.app 的 bin）、`port`、`database`、`user`。连接固定为本机回环。角色仅需连接、所需 schema 使用权，以及对 `alembic_version.version_num` 和 `agent_nodes` 的 `id/runtime_status/last_seen_at/revoked_at` 的只读权限，不授予 token 列权限。CLI 会拒用高权限、带有角色成员关系或写权限等不合格的账号；缺少这些读取权限或无法唯一确定节点，都只会报告未知。不要为了使诊断变绿而另行放宽 RLS。该清单不会被托管执行流程接受，不能用作接管或升级批准。

## 人工接管时需要准备的东西

备份并验证旧系统后，选择维护窗口，独立确认现有 Node 和 provider 没有在执行工作，再迁移 launchd 配置。**此版本不会帮你中止旧任务、首次停机、迁移身份、部署依赖、填凭据或删除旧 checkout。** 原始 Node token、工作区配置、密钥、数据库、日志及 blob 路径全部保存在发布副本外。没有可靠的维护窗口或恢复演练时保留旧部署。

采用登录账号的真实主目录（不接受通过 `HOME` 覆盖目标）：

```text
~/.studiolo-core/
  node-config.json                       # 原有身份，0600；coreUrl 为 http://127.0.0.1:8000
  data/                                  # 保留原数据
  ctl/                                   # 0700
    profile.json                         # 本机明确批准的版本清单，0600
    backup.pgpass                        # 仅本机，0600（如启用）
    observer.pgpass                      # 可选：独立最小权限只读角色，0600
    releases/<完整 Git SHA>/              # 恰好 backend/ 和 agent-node/ 两棵代码树
    current/core -> ../releases/<SHA>    # 各自独立的指针，目标均为整个发布目录
    current/node -> ../releases/<SHA>
    runtimes/core/bin/python             # 已准备的固定 venv；不是发布内的 .venv
    runtimes/node/bin/python
    state/                               # 0700，控制器日志与在途事务，不可给 Agent 写
    backups/                             # 0700，使用受保护/加密的本地卷
```

`ctl` 和上述一级目录均须属于当前账号、权限 0700；配置、回执和转储 0600。发布树只能有普通文件和目录，无符号/硬链接、共享写权限、.git、.venv、.env 或 __pycache__。稳定运行时、凭据、用户数据不放进代码树。只接受该登录账号 `~/Library/LaunchAgents/{com.studiolo.core,com.studiolo.agent-node}.plist`（各 0600）。保持独立 Label，均 `RunAtLoad=true`、`KeepAlive=true`。以原 plist 为基础，只把工作目录和解释器改为上图的固定位置：

| 项目 | Core | Node |
| --- | --- | --- |
| WorkingDirectory | `…/ctl/current/core/backend` | `…/ctl/current/node/agent-node` |
| ProgramArguments | `…/ctl/runtimes/core/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log` | `…/ctl/runtimes/node/bin/python -m agent_node --config /Users/<账号>/.studiolo-core/node-config.json` |
| 环境 | `STUDIOLO_MODE=core`，`DATABASE_URL` 为原有同一个回环 PostgreSQL 库，`STUDIOLO_DATA_DIR` 为上图 data；保留原密钥 | `STUDIOLO_CTL_STATE_DIR` 必须为上图 state 的绝对路径；使用原 Node token 与独立的 allowedRoots，不能指向 .studiolo-core 或其祖先 |
| 共同要求 | 两个 job 都设 `PYTHONDONTWRITEBYTECODE=1`；不可用其他环境变量改写 Python/PG 连接或注入代码 | 同左 |

必须使用**实际展开的绝对路径**。固定 Python 已安装原有 requirements；若新旧依赖清单不同，v1 拒绝自动切换。Core 仅支持 `http://127.0.0.1:8000/api/health`，备份连接必须匹配**实际已加载**的 Core 配置；主库、证书、数据路径均不自动改写。Node 已在用的 `~/.studiolo/agent-node/{chat-commands,orch-dispatches}.sqlite3`、`~/.hermes/studiolo-node/session_events.db` 保持原位。不是全盘备份：外部工作区文件、blob、密钥、PostgreSQL 全集群角色/口令等另按原有方案保护。

清单**结构示例**（占位值不能用于真实发布）：

```json
{
  "format": 1,
  "node_id": "<已注册 Node 的完整 UUID>",
  "postgres": {
    "bin_dir": "/opt/homebrew/opt/postgresql@16/bin",
    "port": 5432, "database": "studiolo", "user": "<本地备份账号>",
    "use_passfile": true, "observer_user": "<独立只读账号，可省略>"
  },
  "tags": {"vX.Y.Z": "<40位完整提交>"},
  "releases": {
    "<40位完整提交>": {
      "tree_sha256": "<64位发布树摘要>",
      "schema_head": "<该代码唯一的 Alembic head>",
      "core_version": "<该 Core /api/health 的语义版本>"
    }
  }
}
```

当前版和拟升级版都要录入。只允许标准 Homebrew 前缀的 versioned PostgreSQL 14–18 bin 目录（Intel 为 `/usr/local/opt/postgresql@16/bin`），还要有和源数据库匹配的 PostgreSQL 工具/扩展。备份角色需要读全库并能读受 FORCE RLS 保护的所有行，不能为了通过备份改应用角色或数据库行策略。只读角色若配置过宽则状态报告显示未知，不会借用备份账号查询。权限与角色应由数据库维护者配置，切勿把口令写进清单、命令行、对话、工单或 MCP。

**如何得到可信摘要：**先独立核对发布来源和精确 Git 对象（按项目既有签名/审核流程）；从已核对的对象在干净私密暂存目录导出 `git -c tar.umask=0022 archive <完整SHA> -- backend agent-node`，仅解包本地可信归档。用本运维工具的 `ops.studioloctl.managed.digest_release(导出目录)` 和 `migration_head(导出目录)` 计算清单。摘要包括排序的相对路径、文件/目录类型、可执行位和文件字节；再以相同方式核对实际部署副本，录入显式 tag 映射。**不要仅对来源不明的已安装目录算摘要后就把它加入信任清单。**

## 切换、失败与恢复

1. 获得本机明确确认后重新核对计划、解释器、有效 launchd 配置、配置文件及运行 PID/cwd。Core 升级前要求数据库中仅有这个有效的已注册 Node，避免断开其他设备的工作。
2. 持有维护锁及新的一次性请求，要求实际 **Node 进程**持续关闭新工作入口，且用匹配 PID、Node 身份、当前随机数和新鲜时间证明空闲。非托管 Node、旧版 daemon、忙碌/失联、外部 provider 活动不可证实都不能继续。尤其 Hermes WS、OpenCode、OpenClaw 等独立网关**没有全局排空能力，v1 不自动更新**；不要用“当前没消息”或手写回执绕过。不要把 .studiolo-core、其祖先或控制器文件开放为工作区。
3. 涉及 Core 时完整导出 PostgreSQL，并在**全新、临时、隔离的回环 PostgreSQL 实例**严格恢复，核对迁移头、数据库结构、表/序列等证据。普通行级安全账号可能失败，这是保护，不是可忽略的告警。涉及 Node 时用 SQLite backup API 读取已知本地库并运行完整性检查（每库等待至多 65 秒）。所有完成的备份文件为 **0600 且自身不加密**；预先准备 FileVault/同等受控存储。原有加密定期备份不受影响。
4. 只有完成上述检查才依次卸载对应的独立 launchd job、原子切换指针、重新加载同一份配置。`both` 是 **Core 先，确认新 PID 的正确回环健康响应，且原 Node 重新连接、心跳获 Core 侧观察后，才切换 Node**。Node 再次证明自身身份、空闲与真实新心跳后放开接单。只更新 Node 不会重新启动 Core 或转储/写入生产 PostgreSQL；只更新 Core 不会重启 Node，但这个 Node 的接单会短暂停顿。
5. V1 只支持相同的 Alembic 迁移定义与实际 head；新增/修改迁移或无法识别的结构，必须做单独迁移及恢复彩排，不能用 `--force`。健康失败时，只有证明数据库/本地存储结构与切换前一致、作业身份与维护栅栏仍有证据，才自动恢复 **代码指针**并重新验收，返回失败而不是把回退当作升级成功。永不自动降级数据库、恢复生产库或轮换 Node token。
6. `no_service_changed`：没有重启，撤销了本次请求。`previous_code_verified`：升级失败，但原版本重新通过了健康/心跳验证。`manual_recovery_required`：证据不足，保留当前指针、`state/transaction.json`、维护请求和已完成备份。停止重试；维护者先核对 journal 中的阶段/两个指针、实际服务 PID、Live DB head 和 schema、Node 身份/任务及备份可恢复性。在独立数据库演练、确认代码兼容及两个服务的健康/心跳之前，不删除日志或放开维护栅栏。需要变更数据库时采用单独获批的恢复流程，不用 rollback 命令或脚本覆盖生产数据。

Linux 隔离测试可以验证事务/备份/拒绝路径；无法据此声称某台真实 Mac 已迁移、升级或验收。首次接管仍应在单独的 Mac 维护窗口演练。
