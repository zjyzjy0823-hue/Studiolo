# 任务 · 修复发布门禁的 tag-only job 判定

## 问题（已复现，别重新推导）

`scripts/validate-release.py:62-77` 的 `ci_status()`：

```python
required_jobs = set(re.findall(r"^  ([\w-]+):\s*$", (ROOT / ".github/workflows/ci.yml").read_text(), re.M))
completed_jobs = {job["name"].split(" (")[0].strip() for job in run["jobs"] if job["conclusion"] == "success"}
passed = bool(required_jobs) and required_jobs <= completed_jobs and ...
```

`ci.yml:355` 的 `release-manifest` 带 `if: startsWith(github.ref, 'refs/tags/v')`，普通 push 时被 skip。
跳过的 job 不进 `completed_jobs` → **非 tag 的 CI 永远判 FAIL**，发布门禁永远不可能 PASS。

复现：
```bash
cd ~/Projects/Nexa-LumaDock && .venv/bin/python -m unittest discover -s tests -p "test_validation_tooling.py"
# FAIL: test_ci_requires_exact_commit_and_all_jobs_success —— 'FAIL' != 'PASS'
```
该失败在合并前的 `049bb92` 上同样存在，属既有缺陷。

## 要做的事（只改这两个文件）

1. `scripts/validate-release.py`
   - 解析 `ci.yml` 时区分「无条件 job」与「tag-only job」：按 2 空格缩进的 job 块切分（从 `^  <name>:` 到下一个同级 key 或文件尾），块内出现 `refs/tags/` 即视为 tag-only。
   - `ci_status()` 取 run 的 `headBranch`（`gh run view --json` 增加该字段）：像 tag（正则 `^v\d`）的 run 要求**全部** job；否则只要求**非 tag-only** job。
   - 其余判定不变：`headSha` 必须等于 head、`workflowName` 必须是 `CI`、`run.conclusion == success`、所有 job（不含 skipped）success。
   - 不要放宽「skipped 视为成功」，也不要吞掉其它 job 的失败。

2. `tests/test_validation_tooling.py`
   - 现有 `test_ci_requires_exact_commit_and_all_jobs_success`：假 payload 补上 `release-manifest`（`conclusion: "skipped"`），断言**普通分支 run 仍为 PASS**（证明 skip 的 tag-only job 不再阻塞）。
   - 新增一个用例：`headBranch` 为 `v0.9.16` 时，`release-manifest` skipped → `FAIL`；success → `PASS`。
   - 不要削弱其它断言（`other` head 抛 `ValueError`、失败 job → `FAIL` 等）。

## 禁止

1. 不改 `.github/workflows/ci.yml`（不要为了过测试去删 tag 条件）
2. 不改其它脚本、不改产品代码
3. 不加依赖、不 commit、不改版本号

## 门禁

```bash
cd ~/Projects/Nexa-LumaDock && .venv/bin/python -m unittest discover -s tests -p "test_validation_tooling.py"
```
必须 `Ran 11 tests ... OK`（10 旧 + 1 新；若你选择参数化，说明实际数量）。

另外自检一次真实数据（不联网也能跑的部分）：
```bash
.venv/bin/python -c "import json,subprocess,sys; sys.path.insert(0,'scripts'); import importlib; m=importlib.import_module('validate-release'); print(m.ci_status(None,'head'))"
```
应输出 `{'status': 'NOT_RUN', ...}`。

## 交付格式

```
## 改动文件
- path:line — 一句话
## 门禁结果
- 命令 → 实际输出最后几行
## 与任务书不一致 / 已知缺口
- 无 / 逐条
## 若中途无法继续
- 停在哪一步、下一步
```
