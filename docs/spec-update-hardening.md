# 规格：更新链路加固（客户端哈希校验 + 发版脚本按版本选包 + 测试与 CI 补漏）

> 背景：`test:updater-android` 用例 7 在干净检出上必红（依赖被 gitignore 的 `dist-release/`，还硬编码了 0.9.13 APK 的 size/hash）。顺着查下去发现两个真实缺陷：
> 1. `scripts/make-latest-json.mjs` 选 APK 只取目录里第一个 `*_arm64-release.apk`，**不校验版本**——实测请求 `0.9.14` 返回的是 `0.9.13` 的 url/size/sha256。
> 2. 手机端下载完**从不校验** `manifest.sha256`，只要 feed 与 `/apk` 不同步就会「提示新版 → 装到旧包」且无任何报错。
>
> 本批四项改动全部只在这 4 个文件里，**不要动其它任何文件**。

## 任务 1（P1）：客户端下载后校验 sha256

**文件**：`src/composables/useUpdater.ts`

位置：Android 分支里 `fullBytes` 组装完成之后、`// Chunked Base64` 之前（当前约 `:338`）。

旧 feed 不带摘要时继续兼容；带摘要时宁可拒绝安装，也不能让未经验证的包落盘。回归用例见 [Android 更新测试](../tests/updater-android.test.mjs)。

## 任务 2（P2）：发版脚本按版本精确选 APK

**文件**：`scripts/make-latest-json.mjs`，只改 `generateAndroidManifest()`

现状（错误行为）：

```js
const candidate = entries.find(e => e.endsWith('_arm64-release.apk'))
```

要求的判定顺序：

1. 显式传了 `--apk`：使用它；但文件名必须包含 `_${version}_`，否则 `throw new Error(...)` 说明版本与文件名不一致
2. 未传 `--apk` 且有 `releaseDir`：
   - 收集 `entries.filter(e => e.endsWith('_arm64-release.apk'))`
   - **空集合 → 返回 `null`**（桌面-only 发版，保持现有「跳过 android.json」行为，main() 继续 warn）
   - 非空 → 精确匹配 `e.endsWith('_${version}_arm64-release.apk')`
   - 一个都没匹配上 → `throw new Error`，文案要带上「目录里有哪些版本」和「请求的是哪个版本」，让发版人一眼看懂
3. 不要用 `.find()` 兜底取第一个

注意：`main()` 已经有 `try/catch` + `process.exit(1)`，抛错会自动变成失败退出，不要额外改 `main()`。

## 任务 3（P2）：测试改成自带输入 + 补边界用例

**文件**：`tests/updater-android.test.mjs`

发版脚本与客户端共同使用离线、临时生成的 APK 样本，不依赖以往的正式包。

## 任务 5（可选，1 行）

`src/composables/useUpdater.ts:286` 的

```ts
const downloadUrl = ANDROID_APK_PROXY || currentUpdate.url || (currentUpdate.rawJson?.url as string)
```

后面两个分支是死代码（常量恒为真）。改成显式写法并加一行注释说明「Android 固定走代理，manifest.url 不参与下载」，不要改变行为。

## 不要做

- 不要动 `src/pages/**`、`components/**`、`backend/**`、`agent-node/**`、`src-tauri/**`
- 不要动 `dist-release/`、`.gitignore`、`package.json`
- 不要改 `ANDROID_FEED_URL` / `ANDROID_APK_PROXY` 的值
- 不要 commit / push / 切分支

## 验收（必须自己跑，回贴真实输出）

- `git status --short`：只应出现 `scripts/make-latest-json.mjs`、`src/composables/useUpdater.ts`、`tests/updater-android.test.mjs`、`.github/workflows/ci.yml`（外加未跟踪的 node_modules）

## 报告格式

1. 四项各自的 `文件:行号` + 改动摘要
2. 验收的真实输出（数字来自实际执行）
3. 若发现规格与代码冲突，先说明再按最接近原意实现
