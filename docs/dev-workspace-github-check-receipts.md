# PR 和 CI 回执：离线归属验收（D08 第一步）

现有 Diff 面板的批注、撤销和本地提交保持不变。新增的是 **GitHub.com Actions 运行状态的归属校验**，还没有接入产品按钮、GitHub Webhook、PR 创建、日志下载、推送或合并。本工具不访问网络、不读取令牌、不修改仓库，也不用于发布门禁。

从可信读源单独取得目标 PR 的 `base.repo.id`、`number` 和当前 `head.sha`，不要从待校验的运行记录反推。将 [GitHub Actions Workflow Runs REST 响应](https://docs.github.com/en/rest/actions/workflow-runs) 保存为本地 JSON，再使用装有项目后端依赖的 Python：

```sh
python scripts/project-pr-checks.py --repository-id 123 --pr 42 \
  --head 1111111111111111111111111111111111111111 workflow-runs.json
```

接受单个运行对象、运行对象数组或带 `workflow_runs` 的 REST 列表。逐条输出与输入顺序对应的 `dispositions`：

- `accepted`：运行仓库 ID、PR 关联中的基础仓库 ID 和 PR 编号、运行与关联的完整 head SHA 均对应同一个目标。
- `unmatched`：其他仓库、无可核实的 PR 关联，或不是 `pull_request` 运行。当前不接纳 `push`、`pull_request_target`，也不拿分支名、同 SHA 的另一 PR 或合并提交代替证据。GitHub 省略关联的 fork 运行不会强行匹配。
- `stale`：PR 已换 head、旧运行尝试、迟到的旧状态，或者同一尝试已完成后重发的非完成状态。
- `duplicate`：同运行、同尝试、同状态和结论；较新的相同状态只推进观测时间，不产生另一条回执。
- `conflict` / `invalid`：身份或结果矛盾、格式不完整等；保留上一条观察但顶层标记 `ambiguous` 并返回退出码 1，不拿它宣称通过。退出码 0 只是解析/归属过程无歧义，**不是 CI 全绿**，也可能没有匹配回执。

每个运行 ID 分开记；较新的 `run_attempt` 替代同运行 ID 的旧尝试，旧尝试即使迟到也不能覆盖。取消、失败、跳过与成功保留为不同结论。报告只保留归属和状态字段，不复制标题、评论、账号、日志内容或输入 URL。后续可信读端应重新核对 repo ID 后，用 `run_id` + `run_attempt` 读指定尝试的日志，而不是看「最近一次」运行。

此切片目前只有进程内投影和离线命令，不提供跨重启存储与投递幂等。事件接入时要从可信来源核验身份，按租户事务性保存绑定、去重记录和回执。PR 换 head 后创建新的投影，未经核验的任意 JSON 不能作为 GitHub 真实回执。产品显示前仍需在测试仓库验收真实 PR、两次推送、迟到/重复事件、原工单定位和权限隔离。
