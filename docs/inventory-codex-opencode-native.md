# Codex / OpenCode 接口清单

> 对应 `docs/spec-codex-opencode-native.md`。状态：✅ 已接 · 🟡 部分 · ⬜ 未接 · N/A 不接。阶段：P0 正确性 · P1 核心对等 · P2 扩展 · P3 长尾。

本机基线：Codex 0.171.0（110 ClientRequest / 10 ServerRequest / 87 ServerNotification）；OpenCode 1.19.6（162 paths）。

> OpenCode 清单基于 1.19.6。2.x 独有端点（如 `/api/info`、`/api/session/{id}/form/*`、`/api/session/{id}/event`）不在 1.19.6 OpenAPI 中，规格 6.2/6.5/6.7 已单独说明；升级 2.x 后需重新抓 OpenAPI 快照并补表。


## 1. Codex


### 1.1 ClientRequest（110）


#### account（13）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| account/gatewayOAuth/cancel | ⬜ | P2 | 账号管理；仅 rateLimits/read 已接 |
| account/gatewayOAuth/login | ⬜ | P2 | 账号管理；仅 rateLimits/read 已接 |
| account/gatewayOAuth/read | ⬜ | P2 | 账号管理；仅 rateLimits/read 已接 |
| account/login/cancel | ⬜ | P2 | 取消登录 |
| account/login/start | ⬜ | P2 | 本地登录 |
| account/logout | ⬜ | P2 | 登出 |
| account/rateLimitResetCredit/consume | ⬜ | P2 | 账号管理；仅 rateLimits/read 已接 |
| account/rateLimits/read | ✅ | P1 | 同步阻塞，6s 超时 |
| account/read | ⬜ | P2 | 登录/plan 状态 |
| account/securitySetup/read | ⬜ | P2 | 账号管理；仅 rateLimits/read 已接 |
| account/sendAddCreditsNudgeEmail | ⬜ | P2 | 账号管理；仅 rateLimits/read 已接 |
| account/usage/read | ⬜ | P2 | 账号管理；仅 rateLimits/read 已接 |
| account/workspaceMessages/read | ⬜ | P2 | 账号管理；仅 rateLimits/read 已接 |

#### app（3）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| app/installed | N/A | N/A | 应用连接器，不在产品范围 |
| app/list | N/A | N/A | 应用连接器，不在产品范围 |
| app/read | N/A | N/A | 应用连接器，不在产品范围 |

#### command（4）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| command/exec | N/A | N/A | Studiolo 自带终端 |
| command/exec/resize | N/A | N/A | Studiolo 自带终端 |
| command/exec/terminate | N/A | N/A | Studiolo 自带终端 |
| command/exec/write | N/A | N/A | Studiolo 自带终端 |

#### config（4）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| config/batchWrite | ⬜ | P2 | 配置读取/受控写入 |
| config/mcpServer/reload | ⬜ | P2 | 配置读取/受控写入 |
| config/read | ⬜ | P2 | 配置读取/受控写入 |
| config/value/write | ⬜ | P2 | 配置读取/受控写入 |

#### configRequirements（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| configRequirements/read | ⬜ | P2 | 配置约束读取 |

#### experimentalFeature（2）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| experimentalFeature/enablement/set | N/A | N/A | 内部实验开关 |
| experimentalFeature/list | N/A | N/A | 内部实验开关 |

#### externalAgentConfig（4）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| externalAgentConfig/detect | N/A | N/A | 其他 agent 配置导入 |
| externalAgentConfig/import | N/A | N/A | 其他 agent 配置导入 |
| externalAgentConfig/import/readHistories | N/A | N/A | 其他 agent 配置导入 |
| externalAgentConfig/import/recordHistory | N/A | N/A | 其他 agent 配置导入 |

#### feedback（2）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| feedback/save | N/A | N/A | 反馈上传 |
| feedback/upload | N/A | N/A | 反馈上传 |

#### fs（9）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| fs/copy | N/A | N/A | Studiolo 自带文件面板 |
| fs/createDirectory | N/A | N/A | Studiolo 自带文件面板 |
| fs/getMetadata | N/A | N/A | Studiolo 自带文件面板 |
| fs/readDirectory | N/A | N/A | Studiolo 自带文件面板 |
| fs/readFile | N/A | N/A | Studiolo 自带文件面板 |
| fs/remove | N/A | N/A | Studiolo 自带文件面板 |
| fs/unwatch | N/A | N/A | Studiolo 自带文件面板 |
| fs/watch | N/A | N/A | Studiolo 自带文件面板 |
| fs/writeFile | N/A | N/A | Studiolo 自带文件面板 |

#### fuzzyFileSearch（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| fuzzyFileSearch | N/A | N/A | Studiolo 自带搜索 |

#### hooks（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| hooks/list | N/A | N/A | hook 内省，无 UI |

#### initialize（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| initialize | ✅ | P0 | 握手 |

#### marketplace（3）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| marketplace/add | N/A | N/A | 插件市场 |
| marketplace/remove | N/A | N/A | 插件市场 |
| marketplace/upgrade | N/A | N/A | 插件市场 |

#### mcpServer（3）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| mcpServer/oauth/login | ⬜ | P2 | MCP 调用/资源/OAuth |
| mcpServer/resource/read | ⬜ | P2 | MCP 调用/资源/OAuth |
| mcpServer/tool/call | ⬜ | P2 | MCP 调用/资源/OAuth |

#### mcpServerStatus（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| mcpServerStatus/list | ⬜ | P1 | MCP 状态列表 |

#### model（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| model/list | ✅ | P0 | 模型列表 |

#### modelProvider（4）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| modelProvider/capabilities/read | ⬜ | P2 | provider 配置/能力 |
| modelProvider/config/write | ⬜ | P2 | provider 配置/能力 |
| modelProvider/default/set | ⬜ | P2 | provider 配置/能力 |
| modelProvider/list | ⬜ | P2 | provider 配置/能力 |

#### permissionProfile（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| permissionProfile/list | ⬜ | P2 | 权限档位列表 |

#### plugin（12）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| plugin/install | ⬜ | P3 | 插件管理 |
| plugin/installed | ⬜ | P3 | 插件管理 |
| plugin/list | ⬜ | P3 | 插件管理 |
| plugin/read | ⬜ | P3 | 插件管理 |
| plugin/reconcile | ⬜ | P3 | 插件管理 |
| plugin/share/checkout | ⬜ | P3 | 插件管理 |
| plugin/share/delete | ⬜ | P3 | 插件管理 |
| plugin/share/list | ⬜ | P3 | 插件管理 |
| plugin/share/save | ⬜ | P3 | 插件管理 |
| plugin/share/updateTargets | ⬜ | P3 | 插件管理 |
| plugin/skill/read | ⬜ | P3 | 插件管理 |
| plugin/uninstall | ⬜ | P3 | 插件管理 |

#### review（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| review/start | ⬜ | P2 | 代码审查 |

#### skills（3）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| skills/config/write | ⬜ | P2 | 技能列表/配置 |
| skills/extraRoots/set | ⬜ | P2 | 技能列表/配置 |
| skills/list | ⬜ | P2 | 技能列表/配置 |

#### thread（27）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| thread/approveGuardianDeniedAction | ⬜ | P3 | guardian |
| thread/archive | ✅ | P1 | 归档 |
| thread/attachment/add | ⬜ | P2 | 附件 |
| thread/attachment/list | ⬜ | P2 | 附件 |
| thread/attachment/remove | ⬜ | P2 | 附件 |
| thread/attachmentOwner/list | ⬜ | P3 | 附件 |
| thread/compact/start | ✅ | P1 | 压缩 |
| thread/delete | ⬜ | P1 | 删除 |
| thread/fork | ⬜ | P2 | 分支 |
| thread/goal/clear | ⬜ | P3 | 目标 |
| thread/goal/get | ⬜ | P3 | 目标 |
| thread/goal/set | ⬜ | P3 | 目标 |
| thread/inject_items | ⬜ | P3 | 注入 item |
| thread/items/list | ⬜ | P1 | item 分页 |
| thread/list | ✅ | P0 | 列表 |
| thread/loaded/list | ⬜ | P3 | 已加载 thread |
| thread/metadata/update | ⬜ | P3 | 元数据 |
| thread/name/set | ✅ | P1 | 重命名 |
| thread/read | ✅ | P0 | 读取 |
| thread/resume | ✅ | P0 | excludeTurns 分页；错误分类待补 |
| thread/revert | ⬜ | P2 | 回滚 |
| thread/section/move | N/A | N/A | Studiolo 自管分组 |
| thread/shellCommand | ⬜ | P3 | shell 命令 |
| thread/start | ✅ | P0 | 新建 |
| thread/turns/list | ✅ | P0 | 分页历史 |
| thread/unarchive | ⬜ | P1 | 取消归档 |
| thread/unsubscribe | ⬜ | P3 | 退订 |

#### threadSection（4）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| threadSection/create | N/A | N/A | Studiolo 自管分组 |
| threadSection/delete | N/A | N/A | Studiolo 自管分组 |
| threadSection/list | N/A | N/A | Studiolo 自管分组 |
| threadSection/update | N/A | N/A | Studiolo 自管分组 |

#### turn（3）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| turn/interrupt | ✅ | P0 | 中断 |
| turn/start | ✅ | P0 | 发送 |
| turn/steer | ⬜ | P1 | 插话 |

#### windowsSandbox（2）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| windowsSandbox/readiness | N/A | N/A | Windows 专属 |
| windowsSandbox/setupStart | N/A | N/A | Windows 专属 |

### 1.2 ServerRequest（10）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| account/chatgptAuthTokens/refresh | ⬜ | P2 | 仅 SIWC 模式 |
| applyPatchApproval | 🟡 | P1 | legacy 枚举 approved/denied，当前错 |
| attestation/generate | N/A | N/A | 无设备证明需求 |
| execCommandApproval | 🟡 | P1 | 同上 |
| item/commandExecution/requestApproval | 🟡 | P0 | 通配返回 decision，形状对但未精确路由 |
| item/fileChange/requestApproval | 🟡 | P0 | 同上 |
| item/permissions/requestApproval | ⬜ | P0 | 必须回 permissions+scope，当前错形状 |
| item/tool/call | ⬜ | P3 | 动态工具，未启用 |
| item/tool/requestUserInput | ⬜ | P0 | 必须回 answers，当前错形状 |
| mcpServer/elicitation/request | ⬜ | P1 | 必须回 action+content |

### 1.3 ServerNotification（87）


#### account（4）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| account/gatewayOAuth/changed | N/A | N/A | 企业网关 |
| account/login/completed | ⬜ | P2 | 登录完成 |
| account/rateLimits/updated | ⬜ | P1 | 额度缓存失效 |
| account/updated | ✅ | P1 | 已接 |

#### app（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| app/list/updated | N/A | N/A | 应用连接器 |

#### autoApprovalReview（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| autoApprovalReview/strictReviewRequired | ⬜ | P2 | 自动审批 |

#### command（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| command/exec/outputDelta | ⬜ | P1 | 命令输出 |

#### configWarning（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| configWarning | ⬜ | P2 | 配置告警 |

#### deprecationNotice（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| deprecationNotice | ⬜ | P2 | 废弃提示 |

#### error（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| error | ⬜ | P0 | willRetry/codexErrorInfo |

#### externalAgentConfig（2）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| externalAgentConfig/import/completed | N/A | N/A | 配置导入 |
| externalAgentConfig/import/progress | N/A | N/A | 配置导入 |

#### fs（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| fs/changed | N/A | N/A | Studiolo 文件面板 |

#### fuzzyFileSearch（2）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| fuzzyFileSearch/sessionCompleted | N/A | N/A | Studiolo 搜索 |
| fuzzyFileSearch/sessionUpdated | N/A | N/A | Studiolo 搜索 |

#### guardianWarning（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| guardianWarning | ⬜ | P2 | guardian |

#### hook（2）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| hook/completed | N/A | N/A | hook |
| hook/started | N/A | N/A | hook |

#### item（14）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| item/agentMessage/delta | ✅ | P0 | 已接 |
| item/autoApprovalReview/completed | ⬜ | P2 | 自动审批 |
| item/autoApprovalReview/started | ⬜ | P2 | 自动审批 |
| item/commandExecution/outputDelta | ✅ | P0 | 已接 |
| item/commandExecution/terminalInteraction | ⬜ | P1 | 终端交互 |
| item/completed | ✅ | P0 | 已接 |
| item/fileChange/outputDelta | ✅ | P1 | 已接（deprecated） |
| item/fileChange/patchUpdated | ⬜ | P1 | 实时 patch |
| item/mcpToolCall/progress | ⬜ | P1 | MCP 进度 |
| item/plan/delta | ⬜ | P1 | 计划增量 |
| item/reasoning/summaryPartAdded | ⬜ | P1 | 摘要分段 |
| item/reasoning/summaryTextDelta | ✅ | P1 | 已接 |
| item/reasoning/textDelta | ⬜ | P1 | 完整思考 |
| item/started | ✅ | P0 | 已接 |

#### mcpServer（3）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| mcpServer/event/stream/notification | ⬜ | P2 | MCP 流 |
| mcpServer/oauthLogin/completed | ⬜ | P2 | MCP OAuth |
| mcpServer/startupStatus/updated | ⬜ | P1 | MCP 状态 |

#### model（3）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| model/rerouted | ⬜ | P2 | 模型路由 |
| model/safetyBuffering/updated | ⬜ | P3 | 安全缓冲 |
| model/verification | ⬜ | P2 | 模型校验 |

#### modelProvider（2）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| modelProvider/authRecoveryCompleted | ⬜ | P2 | provider 恢复 |
| modelProvider/authRecoveryStarted | ⬜ | P2 | provider 恢复 |

#### process（2）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| process/exited | ⬜ | P3 | 进程 |
| process/outputDelta | ⬜ | P3 | 进程 |

#### project（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| project/changed | ⬜ | P3 | 项目 |

#### remoteControl（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| remoteControl/status/changed | ⬜ | P3 | 远程控制 |

#### serverRequest（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| serverRequest/resolved | ⬜ | P0 | 清理 pending |

#### skills（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| skills/changed | ⬜ | P2 | 技能变化 |

#### thread（33）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| thread/archived | ⬜ | P1 | 归档 |
| thread/attachment/updated | ⬜ | P2 | thread 长尾 |
| thread/closed | ⬜ | P1 | 关闭 |
| thread/compacted | ⬜ | P2 | deprecated |
| thread/deleted | ⬜ | P1 | 删除 |
| thread/environment/connected | ⬜ | P3 | 环境 |
| thread/environment/disconnected | ⬜ | P3 | 环境 |
| thread/goal/cleared | ⬜ | P3 | 目标 |
| thread/goal/updated | ⬜ | P3 | 目标 |
| thread/name/updated | ⬜ | P1 | 重命名 |
| thread/prediction/updated | ⬜ | P2 | thread 长尾 |
| thread/project/updated | ⬜ | P2 | thread 长尾 |
| thread/queue/changed | ⬜ | P2 | 队列 |
| thread/readState/changed | ⬜ | P2 | thread 长尾 |
| thread/realtime/closed | ⬜ | P2 | thread 长尾 |
| thread/realtime/error | ⬜ | P2 | thread 长尾 |
| thread/realtime/item/completed | ⬜ | P2 | thread 长尾 |
| thread/realtime/item/started | ⬜ | P2 | thread 长尾 |
| thread/realtime/item/transcript/delta | ⬜ | P2 | thread 长尾 |
| thread/realtime/itemAdded | ⬜ | P2 | thread 长尾 |
| thread/realtime/outputAudio/delta | ⬜ | P2 | thread 长尾 |
| thread/realtime/sdp | ⬜ | P2 | thread 长尾 |
| thread/realtime/started | ⬜ | P2 | thread 长尾 |
| thread/realtime/transcript/delta | ⬜ | P2 | thread 长尾 |
| thread/realtime/transcript/done | ⬜ | P2 | thread 长尾 |
| thread/reverted | ⬜ | P2 | 回滚 |
| thread/search/partial | ⬜ | P2 | thread 长尾 |
| thread/section/changed | ⬜ | P2 | thread 长尾 |
| thread/settings/updated | ⬜ | P2 | 设置 |
| thread/started | ⬜ | P2 | thread 长尾 |
| thread/status/changed | ⬜ | P1 | 状态 |
| thread/tokenUsage/updated | ✅ | P0 | 已接 |
| thread/unarchived | ⬜ | P1 | 取消归档 |

#### turn（5）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| turn/completed | ✅ | P0 | 已接 |
| turn/diff/updated | ✅ | P1 | 已接 |
| turn/moderationMetadata | ⬜ | P3 | 内容审核 |
| turn/plan/updated | ✅ | P1 | 已接；items 恒空 |
| turn/started | ⬜ | P1 | 运行态 |

#### warning（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| warning | ⬜ | P1 | 告警 |

#### windows（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| windows/worldWritableWarning | N/A | N/A | Windows 专属 |

#### windowsSandbox（1）

| 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|
| windowsSandbox/setupCompleted | N/A | N/A | Windows 专属 |

## 2. OpenCode（162 paths）

| Path | 方法 | 状态 | 阶段 | 说明 |
|---|---|---|---|---|
| /agent | GET | ✅ | P1 | 当前已用 |
| /api/agent | GET | ✅ | P1 | 当前已用 |
| /api/command | GET | N/A | N/A | Studiolo 命令面板 |
| /api/credential/{credentialID} | DELETE,PATCH | ⬜ | P2 |  |
| /api/event | GET | ⬜ | P1 | 2.x 全局流；volatile |
| /api/fs/find | GET | ⬜ | P2 |  |
| /api/fs/list | GET | ⬜ | P2 |  |
| /api/fs/read/* | GET | ⬜ | P2 |  |
| /api/health | GET | ✅ | P0 | 健康探测 |
| /api/integration | GET | N/A | N/A | 集成管理 |
| /api/integration/attempt/{attemptID} | DELETE,GET | ⬜ | P2 |  |
| /api/integration/attempt/{attemptID}/complete | POST | ⬜ | P2 |  |
| /api/integration/{integrationID} | GET | ⬜ | P2 |  |
| /api/integration/{integrationID}/connect/key | POST | ⬜ | P2 |  |
| /api/integration/{integrationID}/connect/oauth | POST | ⬜ | P2 |  |
| /api/location | GET | N/A | N/A | 位置信息 |
| /api/model | GET | ✅ | P0 | 模型列表 |
| /api/permission/request | GET | ⬜ | P2 |  |
| /api/permission/saved | GET | ⬜ | P2 |  |
| /api/permission/saved/{id} | DELETE | ⬜ | P2 |  |
| /api/provider | GET | ⬜ | P1 | provider 列表 |
| /api/provider/{providerID} | GET | ⬜ | P2 |  |
| /api/pty | GET,POST | N/A | N/A | Studiolo 终端 |
| /api/pty/{ptyID} | DELETE,GET,PUT | ⬜ | P2 |  |
| /api/pty/{ptyID}/connect | GET | ⬜ | P2 |  |
| /api/pty/{ptyID}/connect-token | POST | ⬜ | P2 |  |
| /api/question/request | GET | ⬜ | P2 |  |
| /api/reference | GET | N/A | N/A | 引用 |
| /api/session | GET,POST | 🟡 | P1 | v2 会话；当前只部分 |
| /api/session/active | GET | ⬜ | P2 | 活跃会话 |
| /api/session/{sessionID} | GET | 🟡 | P1 | v2 会话详情 |
| /api/session/{sessionID}/agent | POST | ✅ | P1 | 当前已用 |
| /api/session/{sessionID}/compact | POST | ⬜ | P1 | 压缩 |
| /api/session/{sessionID}/context | GET | ⬜ | P1 | 上下文 |
| /api/session/{sessionID}/event | GET | ⬜ | P1 | per-session SSE |
| /api/session/{sessionID}/history | GET | ⬜ | P1 | 历史对账 |
| /api/session/{sessionID}/interrupt | POST | ✅ | P0 | 当前已用 |
| /api/session/{sessionID}/message | GET | ⬜ | P2 | v2 消息 |
| /api/session/{sessionID}/message/{messageID} | GET | ⬜ | P2 | v2 单条 |
| /api/session/{sessionID}/model | POST | ✅ | P1 | 当前已用 |
| /api/session/{sessionID}/permission | GET,POST | ⬜ | P1 | v2 权限列表 |
| /api/session/{sessionID}/permission/{requestID} | GET | ⬜ | P1 | v2 单条 |
| /api/session/{sessionID}/permission/{requestID}/reply | POST | 🟡 | P0 | 字段应为 reply，不是 decision |
| /api/session/{sessionID}/prompt | POST | ✅ | P0 | 当前已用 |
| /api/session/{sessionID}/question | GET | ⬜ | P0 | v2 提问 |
| /api/session/{sessionID}/question/{requestID}/reject | POST | ⬜ | P0 | v2 拒绝 |
| /api/session/{sessionID}/question/{requestID}/reply | POST | ⬜ | P0 | v2 回答 |
| /api/session/{sessionID}/revert/clear | POST | ⬜ | P2 | 回滚清理 |
| /api/session/{sessionID}/revert/commit | POST | ⬜ | P2 | 回滚提交 |
| /api/session/{sessionID}/revert/stage | POST | ⬜ | P2 | 回滚暂存 |
| /api/session/{sessionID}/wait | POST | ⬜ | P2 | 等待完成 |
| /api/skill | GET | ⬜ | P2 | 技能 |
| /auth/{providerID} | DELETE,PUT | ⬜ | P2 | provider 认证 |
| /command | GET | N/A | N/A | Studiolo 命令面板 |
| /config | GET,PATCH | ⬜ | P2 | 配置 |
| /config/providers | GET | ⬜ | P2 | provider 配置 |
| /event | GET | ✅ | P0 | 1.x SSE |
| /experimental/capabilities | GET | ⬜ | P2 | 能力探测 |
| /experimental/console | GET | N/A | N/A | 内部控制台 |
| /experimental/console/orgs | GET | N/A | N/A | 内部控制台 |
| /experimental/console/switch | POST | N/A | N/A | 内部控制台 |
| /experimental/control-plane/move-session | POST | N/A | N/A | 控制面 |
| /experimental/project/{projectID}/copy | DELETE,POST | N/A | N/A | 项目复制 |
| /experimental/project/{projectID}/copy/generate-name | POST | N/A | N/A | 项目复制 |
| /experimental/project/{projectID}/copy/refresh | POST | N/A | N/A | 项目复制 |
| /experimental/resource | GET | N/A | N/A | 内部资源 |
| /experimental/session | GET | N/A | N/A | 内部会话 |
| /experimental/session/{sessionID}/background | POST | N/A | N/A | 内部会话 |
| /experimental/tool | GET | N/A | N/A | 内部工具 |
| /experimental/tool/ids | GET | N/A | N/A | 内部工具 |
| /experimental/workspace | GET,POST | N/A | N/A | 内部工作区 |
| /experimental/workspace/adapter | GET | N/A | N/A | 内部工作区 |
| /experimental/workspace/status | GET | N/A | N/A | 内部工作区 |
| /experimental/workspace/sync-list | POST | N/A | N/A | 内部工作区 |
| /experimental/workspace/warp | POST | N/A | N/A | 内部工作区 |
| /experimental/workspace/{id} | DELETE | N/A | N/A | 内部工作区 |
| /experimental/worktree | DELETE,GET,POST | N/A | N/A | Studiolo worktree |
| /experimental/worktree/reset | POST | N/A | N/A | Studiolo worktree |
| /file | GET | N/A | N/A | Studiolo 文件面板 |
| /file/content | GET | N/A | N/A | Studiolo 文件面板 |
| /file/status | GET | N/A | N/A | Studiolo 文件面板 |
| /find | GET | N/A | N/A | Studiolo 搜索 |
| /find/file | GET | N/A | N/A | Studiolo 搜索 |
| /find/symbol | GET | N/A | N/A | Studiolo 搜索 |
| /formatter | GET | N/A | N/A | 格式化 |
| /global/config | GET,PATCH | ⬜ | P2 | 全局配置 |
| /global/dispose | POST | ⬜ | P2 | 托管生命周期 |
| /global/event | GET | ⬜ | P1 | 全局事件 |
| /global/health | GET | ✅ | P0 | 健康探测 |
| /global/upgrade | POST | N/A | N/A | 升级由 Studiolo 管理 |
| /instance/dispose | POST | ⬜ | P2 | 实例生命周期 |
| /log | POST | N/A | N/A | 客户端日志 |
| /lsp | GET | N/A | N/A | LSP |
| /mcp | GET,POST | ✅ | P1 | MCP 列表 |
| /mcp/{name}/auth | DELETE,POST | ⬜ | P2 | MCP 认证 |
| /mcp/{name}/auth/authenticate | POST | ⬜ | P2 | MCP 认证 |
| /mcp/{name}/auth/callback | POST | ⬜ | P2 | MCP 认证 |
| /mcp/{name}/connect | POST | ⬜ | P2 | MCP 连接 |
| /mcp/{name}/disconnect | POST | ⬜ | P2 | MCP 断开 |
| /path | GET | N/A | N/A | 路径信息 |
| /permission | GET | ⬜ | P1 | 全局权限列表 |
| /permission/{requestID}/reply | POST | 🟡 | P0 | 字段应为 reply |
| /project | GET | N/A | N/A | Studiolo 项目管理 |
| /project/current | GET | N/A | N/A | Studiolo 项目管理 |
| /project/git/init | POST | N/A | N/A | Studiolo git |
| /project/{projectID} | PATCH | N/A | N/A | Studiolo 项目 |
| /project/{projectID}/directories | GET | N/A | N/A | Studiolo 项目 |
| /provider | GET | ✅ | P0 | 当前已用 |
| /provider/auth | GET | ⬜ | P2 | provider 认证 |
| /provider/{providerID}/oauth/authorize | POST | ⬜ | P2 | OAuth |
| /provider/{providerID}/oauth/callback | POST | ⬜ | P2 | OAuth |
| /pty | GET,POST | N/A | N/A | Studiolo 终端 |
| /pty/shells | GET | N/A | N/A | Studiolo 终端 |
| /pty/{ptyID} | DELETE,GET,PUT | N/A | N/A | Studiolo 终端 |
| /pty/{ptyID}/connect | GET | N/A | N/A | Studiolo 终端 |
| /pty/{ptyID}/connect-token | POST | N/A | N/A | Studiolo 终端 |
| /question | GET | ⬜ | P0 | 1.x 提问列表 |
| /question/{requestID}/reject | POST | ⬜ | P0 | 1.x 拒绝 |
| /question/{requestID}/reply | POST | ⬜ | P0 | 1.x 回答 |
| /session | GET,POST | ✅ | P0 | 1.x 创建/列表 |
| /session/status | GET | ⬜ | P1 | 会话状态 |
| /session/{sessionID} | DELETE,GET,PATCH | ✅ | P1 | 1.x 读取/重命名/删除 |
| /session/{sessionID}/abort | POST | ✅ | P0 | 1.x 中断 |
| /session/{sessionID}/children | GET | ⬜ | P2 | 子会话 |
| /session/{sessionID}/command | POST | N/A | N/A | Studiolo 命令面板 |
| /session/{sessionID}/diff | GET | ⬜ | P1 | diff |
| /session/{sessionID}/fork | POST | ⬜ | P2 | 分支 |
| /session/{sessionID}/init | POST | N/A | N/A | 初始化 |
| /session/{sessionID}/message | GET,POST | ✅ | P0 | 1.x 发送/历史 |
| /session/{sessionID}/message/{messageID} | DELETE,GET | ⬜ | P2 | 单条消息 |
| /session/{sessionID}/message/{messageID}/part/{partID} | DELETE,PATCH | ⬜ | P2 | 消息 part |
| /session/{sessionID}/permissions/{permissionID} | POST | ⬜ | P1 | 权限 |
| /session/{sessionID}/prompt_async | POST | 🟡 | P2 | 异步 prompt |
| /session/{sessionID}/revert | POST | ⬜ | P2 | 回滚 |
| /session/{sessionID}/share | DELETE,POST | N/A | N/A | 分享 |
| /session/{sessionID}/shell | POST | N/A | N/A | shell |
| /session/{sessionID}/summarize | POST | ⬜ | P1 | 摘要/压缩 |
| /session/{sessionID}/todo | GET | ⬜ | P1 | 待办 |
| /session/{sessionID}/unrevert | POST | ⬜ | P2 | 取消回滚 |
| /skill | GET | ⬜ | P2 | 技能 |
| /sync/history | POST | N/A | N/A | 内部同步 |
| /sync/replay | POST | N/A | N/A | 内部同步 |
| /sync/start | POST | N/A | N/A | 内部同步 |
| /sync/steal | POST | N/A | N/A | 内部同步 |
| /tui/append-prompt | POST | N/A | N/A | TUI 专属 |
| /tui/clear-prompt | POST | N/A | N/A | TUI 专属 |
| /tui/control/next | GET | N/A | N/A | TUI 专属 |
| /tui/control/response | POST | N/A | N/A | TUI 专属 |
| /tui/execute-command | POST | N/A | N/A | TUI 专属 |
| /tui/open-help | POST | N/A | N/A | TUI 专属 |
| /tui/open-models | POST | N/A | N/A | TUI 专属 |
| /tui/open-sessions | POST | N/A | N/A | TUI 专属 |
| /tui/open-themes | POST | N/A | N/A | TUI 专属 |
| /tui/publish | POST | N/A | N/A | TUI 专属 |
| /tui/select-session | POST | N/A | N/A | TUI 专属 |
| /tui/show-toast | POST | N/A | N/A | TUI 专属 |
| /tui/submit-prompt | POST | N/A | N/A | TUI 专属 |
| /vcs | GET | N/A | N/A | Studiolo git |
| /vcs/apply | POST | N/A | N/A | Studiolo git |
| /vcs/diff | GET | N/A | N/A | session diff |
| /vcs/diff/raw | GET | N/A | N/A | session diff |
| /vcs/status | GET | N/A | N/A | Studiolo git |

## 3. 统计

- Codex ClientRequest：{'⬜': 61, '✅': 13, 'N/A': 36}
- Codex ServerRequest：{'P2': 1, 'P1': 3, 'N/A': 1, 'P0': 4, 'P3': 1}
- Codex ServerNotification：{'N/A': 11, '⬜': 65, '✅': 11}
- OpenCode paths：{'✅': 16, 'N/A': 73, '⬜': 68, '🟡': 5}