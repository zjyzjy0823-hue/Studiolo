# SPEC · 补一个洞：点开已结束的 Run 只显示「暂无任务详情」

## 现象（已实测）

`docs/spec-universe-orch-projection.md` 只要求「对 running 的 Run 拉详情」，结果：

- 运行中的 Run 点开正常：`任务 3 个 · 尝试 2 次` + 每个任务一行 + [打开会话] ✅
- **已结束的 Run 点开只有一句「暂无任务详情」** ❌ —— 用户点了个寂寞

## 要改成

**按需拉取（lazy）**，不要预取：

1. 用户点开一颗 Run 行星时，如果这颗 Run 还没有 `tasks` 数据 → 调 `getRun(id)` 拉一次
2. 拉到后写进缓存（沿用现有的 runs 数据源），弹层自动刷新出任务列表
3. 同一个 Run 只拉一次（失败可重试，不要无限重试）
4. 加载中显示「加载任务…」，不要显示「暂无任务详情」
5. 「暂无任务详情」只在**真的没有任务**（tasks 为空数组）时出现

现有的 5 秒轮询**保持不变**（只轮 running 的）。

## 禁止

- ❌ 不预取全部 Run 详情（50 个 Run = 50 个请求）
- ❌ 不改 backend/agent-node
- ❌ 不改渲染器
- ❌ 不 commit

## 门禁

```bash
npm run test:fleet && npm run test:font-scale && npm run build
```

## 报告

改动文件 + 行号 + 三项门禁输出。
