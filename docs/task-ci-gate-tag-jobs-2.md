# 续跑 · 修正 tag-only 判定（第一版太宽，会漏检桌面构建）

## 现状（已完成，保留不动）

`scripts/validate-release.py` 已改：`ci_status()` 取 `headBranch`，按 `is_tag_run = ^v\d` 决定是否要求 tag-only job；`tests/test_validation_tooling.py` 新增 `ci_run(head_branch)` 帮助函数与 tag 用例，11 项测试通过。
**这些改动在工作区，不要推翻、不要重写整个函数。**

## 缺陷（实测发现，必须修）

第一版用「job 块里出现 `refs/tags/` 就算 tag-only」，把两个**本来每次都要跑**的 job 误判成 tag-only：

```
required（branch run）: [... 不含 desktop-windows / desktop-macos / release-manifest]
不要求（误判）: ['desktop-macos', 'desktop-windows', 'release-manifest']
```

原因（`ci.yml` 实测行号）：

| 行 | 位置 | 内容 | 误判 |
|---|---|---|---|
| 232 / 341 | `desktop-windows` / `desktop-macos` 的**某个 step** | `if: startsWith(github.ref, 'refs/tags/v')`（只影响上传 Release） | ❌ 不该算 |
| 253 | `desktop-macos` 的 **job 级** `if` | `github.event_name == 'workflow_dispatch' \|\| (push && (refs/heads/main \|\| refs/tags/v))` | ❌ 不该算（main 也跑） |
| 357 | `release-manifest` 的 **job 级** `if` | `startsWith(github.ref, 'refs/tags/v')` | ✅ 只有它算 |

## 正确规则

1. **只看 job 级 `if:`** —— job 块内第一条 4 空格缩进（`^    if:`）的行；step 里的 `^        if:` 一律不看。
2. job 级 `if` 的值**同时**满足下面三条才算 tag-only：
   - 含 `refs/tags/`
   - **不含** `refs/heads/`
   - **不含** `workflow_dispatch`
3. 其余逻辑保持第一版（`is_tag_run` 时要求全部 job；比较基于 `<job> (<matrix>)` 的基名；`skipped` 不视为成功；真实失败的 job 一律阻塞）。

## 追加测试（必须加）

在 `tests/test_validation_tooling.py` 增加一个**用真实 workflow 文件**的用例（不要 mock ci.yml）：

- 读 `ROOT/.github/workflows/ci.yml`，用与实现同样的解析（或调用一个从 `ci_status` 抽出的纯函数 `required_jobs(workflow_text, is_tag_run)`）断言：
  - branch run：必需集**包含** `desktop-windows`、`desktop-macos`、`agent-node-and-edge`、`validation-impact`…
  - branch run：**只**排除 `release-manifest`
  - tag run：必需集包含全部 job
- 保留现有 fake-run 用例（branch skipped release-manifest → PASS；tag skipped → FAIL，success → PASS）。

如果为了让测试可断言而把「解析 + 判定」抽成纯函数（如 `required_jobs_for(workflow_text, is_tag_run)`），可以；`ci_status()` 必须调用它，不允许测试和实现各写一套。

## 禁止

1. 不改 `ci.yml`、不改其它脚本、不改产品代码
2. 不 commit

## 门禁

```bash
cd ~/Projects/Nexa-LumaDock && .venv/bin/python -m unittest discover -s tests -p "test_validation_tooling.py"
```
必须 OK（数量以实际为准，说明清楚）。

并附真实数据自检（不联网）：
```bash
.venv/bin/python - <<'PY'
import importlib, sys, pathlib
sys.path.insert(0, "scripts")
m = importlib.import_module("validate-release")
txt = pathlib.Path(".github/workflows/ci.yml").read_text()
print("branch:", sorted(m.required_jobs_for(txt, False)))
print("tag:", sorted(m.required_jobs_for(txt, True)))
PY
```

预期：`branch` 只有 `release-manifest` 不在；`tag` 是全部（含 `release-manifest`）。

## 交付格式

同上一轮（改动文件、门禁真实输出、与任务书不一致处）。
