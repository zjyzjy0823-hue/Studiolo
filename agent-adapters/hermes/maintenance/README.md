# Hermes 原生 WebSocket 维护闸门（隔离原型）

针对 [Hermes Agent v0.23.6](https://github.com/NousResearch/hermes-agent/releases/tag/v0.23.6) 的源代码补丁。未改 Hermes 上游分支，也未接入 `studioloctl` 的生产升级流程。

Hermes 原来的外部暂停标记覆盖不了所有入口。我们用原生的一次性票据连到真实 WebSocket：旧标记显示暂停后，新连接仍能提交任务，且新旧任务都能返回回执。因此不能拿那个标记、活动列表为空或 `pause-for-update` 作为整个网关已经安全停工的凭证。

## 隔离演练

在全新的测试目录解压官方 v0.23.6 源码；使用有 Hermes 服务端依赖及 `websockets>=15` 的测试 Python。不要对正在运行的 Hermes 安装目录应用补丁。

```bash
ARTIFACT=/path/to/Studiolo/agent-adapters/hermes/maintenance
HERMES_QA=/path/to/disposable/hermes-agent-0.23.6

git -C "$HERMES_QA" apply --check "$ARTIFACT/hermes-agent-v0.23.6-canonical-maintenance.patch"
git -C "$HERMES_QA" apply "$ARTIFACT/hermes-agent-v0.23.6-canonical-maintenance.patch"
python "$ARTIFACT/native_gateway_qa.py" "$HERMES_QA"
```

测试会为子进程创建临时 `HOME` 与 `HERMES_HOME`、清除继承的凭据，仅监听回环地址。只有模型执行被替换成确定的测试响应。测试使用真正的 Hermes 网关 WebSocket 处理器、票据校验、审批、队列和 SQLite 回执。验证冷启动、原连接、重新认证后的连接、独立审批回执、暂停期间拒绝新会话/任务/工单等写操作，以及解除后的恢复。临时票据由测试进程内的上游票据组件签发，不测试服务启动与系统 Unix socket。兼容依赖若在另一个测试虚拟环境，可用 `--dependency-path` 指定其 `site-packages`。

## 本机协议和范围

- 仅在 POSIX 且显式设置 `HERMES_STUDIOLO_CANONICAL_MAINTENANCE=1` 时启用。不改变原有 `.drain_request.json` 的语义，不新增远程维护接口。
- 控制文件在网关启动时固定的 `HERMES_HOME/.studiolo-maintenance/` 下：目录权限 `0700`，同一用户拥有，父目录不可由其他人写入。原子替换 `canonical.request.json`，写入 `{"nonce":"<32 位小写十六进制随机数>"}`，权限 `0600`。网关在开始监听前先观察一次，随后持续观察。只在等待同一 nonce 的新状态后把闸门视为生效。
- 显式解除是原子替换 `canonical.release.json` 为当前请求的同一 nonce，权限同为 `0600`。两个文件都要保留。初次测试开启也需要一对匹配的文件。旧标记、移除文件、目录消失、格式错误、检查卡住或控制器退出都不会自动放开。
- `canonical.status.json` 是仅限所有者的局部诊断：有 PID、当前网关实例、nonce、时间、`canonicalAdmitting: false`、`scope: "canonical-ws"` 和始终为假的 `wholeGatewayProven`。它不提供空闲证明。先前已经进入处理的 RPC 或队列仍可完成，不能因看到这份状态就中断进程。
- 挡住会话权威 WebSocket 上的新提交、新会话、新任务及未核实效果的 RPC。允许读已有会话的回执和重连到已有会话，保留对应审批、澄清以及已有 worker 的回执通道。已分配 worker 的新子任务预留与新委派请求不在允许清单内。所有这些调用继续经过 Hermes 原有鉴权。
- 独立 Dashboard/旧版独立 WebSocket、REST/API、消息平台、原生定时任务、插件、后台进程和同一用户的其他进程不在这份局部证明内。未经逐入口验收，**正式 Core 或 Node 不得据此放行一键升级**。

## 专用原生文本网关（第二份补丁）

先应用原生 WebSocket 补丁，再应用 `hermes-agent-v0.23.6-managed-native.patch`。第二份补丁增加
`python -m gateway.studiolo_managed_native`；仅接受私有、单一的 `studiolo-native-hermes`
新目录、被固定的本机文本模型和无工具配置。普通 `hermes gateway run` 不会自动切换。

专用入口不启动消息平台、REST/API、旧 Dashboard、Cron、插件/外部进程字典或后台接单循环。
只允许本机控制 socket 颁发的同用户一次性票据连接原生 WebSocket。旧历史不能执行该配置
之外的任务。每个新会话和提示词还会重新核对目录与配置。鉴权之外的旧入口和工具请求在
正常运行时也拒绝。暂停时在途请求仍可完成，保存于 SQLite 的回执可在重连/重启后读取。

状态另带 `managedNativeIdle`、`nativeControlVerified`、`scope: "managed-native-loopback-text-v1"`。
只有跟踪中的操作、运行时任务和 SQLite 的排队/执行中/未知记录都已经结清，才报告这个
隔离范围内的空闲。控制失联、观测不可靠或设置有变化不得推断可重启。状态仍写
`wholeGatewayProven: false`；`studioloctl` 不使用它放行生产升级。现有 Node 的
Dashboard 票据方式保持默认，现有 Hermes 配置和功能迁移没有在这里验收。

```bash
git -C "$HERMES_QA" apply --check "$ARTIFACT/hermes-agent-v0.23.6-managed-native.patch"
git -C "$HERMES_QA" apply "$ARTIFACT/hermes-agent-v0.23.6-managed-native.patch"
python "$ARTIFACT/managed_native_qa.py" "$HERMES_QA"
python "$ARTIFACT/managed_native_qa.py" "$HERMES_QA" --native-process
```

第一条测试在隔离进程里使用真正的 Hermes 会话队列、HTTP 模型客户端、SQLite 和原生
WebSocket，只用合成回环模型；测试覆盖拒绝其他入口、忙时不报闲、保持维护状态跨运行时
重启、旧回执可查及显式解除恢复。第二条再使用真正的本机 Unix socket 和完整启动入口；
没有该能力时拒绝启动，不能将组件测试替代它。两者都重建临时 HOME、清空继承的凭据，
不启动或操作正式服务。

### Studiolo Node 显式接入

只在另建的专用原生文本环境中，可在 Node 本地配置添加（路径为示例）：

```json
{
  "allowedRoots": ["/home/me/studiolo-text-workspace"],
  "providers": {
    "hermes": {
      "transport": "ws",
      "wsManagedNative": {
        "profileHome": "/home/me/studiolo-native-hermes",
        "workspace": "/home/me/studiolo-text-workspace"
      }
    }
  }
}
```

`profileHome` 必须由同一系统用户拥有，不可以加入 `allowedRoots`，也不能与任何工作区
重叠。Node 验证私有 socket 的对端系统 UID、单一专用 profile、运行实例和 epoch，使用一次性
票据连接数字回环地址，不跟随跳转、不使用 HTTP 票据，也不回退 Dashboard。仅支持固定模型
的文本会话及历史，无附件、工具、模型切换、worktree 或原生 Cron。旧配置不设此字段即可保留原行为；
不要把 `wsUrl`、`wsPort`、`serveUrl`、`wsControlSocket`、任何 Dashboard 票据、API Key
或 `hermesMedia` 同此专用模式混配。

加入 Node 的测试需同一测试 venv 具备 `agent-node/requirements.txt` 的依赖：

```bash
python "$ARTIFACT/managed_native_qa.py" "$HERMES_QA" --native-process --node-dispatch
```

这条命令启动真正的 `python -m agent_node` 与专用 Hermes 原生进程。隔离夹具只提供 Core
协议收发端和合成回环模型，不代表实际 Core 验收；真实检查 Node 开会话、派发文本、维护中拒接
新会话、已接任务正常结束，以及在 Hermes 更换实例后仍能读取 Node 派单的原始终态回执和历史。
省略 `--native-process` 只验证进程内组件，使用测试签票，不能代替 Unix socket 或生产验收。
