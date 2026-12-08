# D09：Windows + Android 更新候选包离线预检

用途：正式发布前，检查一份本地留样。即使构建已经绿了，Windows 丢了安装包、Android 代理还在返回上版 APK，或者更新源指向错的版本，都不能算这次候选包通过。

## 准备留样

把下面文件放进一个单独、静止的目录（例如被 Git 忽略的 `dist-release/preflight/`）。版本格式为稳定版 `X.Y.Z`。所有输入都是本地常规文件，工具不访问任何 URL。

```text
preflight/
  SHA256SUMS.txt                        # 从可信构建记录取得，不要用待检查的下载件现场反算、替代
  release/
    Studiolo_X.Y.Z_x64-setup.exe
    Studiolo_X.Y.Z_x64-setup.exe.sig
    Studiolo_X.Y.Z_arm64-release.apk
  channel/
    latest.json                         # 该桌面更新源的响应正文
    android.json                        # 该移动更新源的响应正文
    windows-download.exe                # 此次桌面更新实际下载端点的响应字节
    android-proxy.apk                   # 此次移动更新实际 /apk 代理的响应字节
```

`SHA256SUMS.txt` 使用常规 `sha256sum` 格式（64 位十六进制、两个空格或“空格 + 星号”、文件名），至少包含上面三个发布文件，不能有重复条目。签名摘要负责证明留样没有换成另一份签名文件；工具不会替代客户端做平台验签。发布包、已知摘要、渠道响应应来自各自的独立来源。把同一个文件手工复制成两份只能测试脚本，不能证明渠道已正确上线。不要保存授权头、账号信息或带有凭证的 URL。

## 运行和解读

```bash
python scripts/verify_release_candidate.py \
  --stage dist-release/preflight --version 0.9.19 \
  --asset-base-url https://assets.example.invalid/releases/v0.9.19
```

示例域名不提供文件；将预期地址（来自发布配置，不从待测清单反推）换成候选包所在目录。若 Android 清单使用独立的包目录，再指定 `--android-asset-base-url`。两个 URL 都只参与精确比较。Android 的清单 URL 与下载代理是两项独立证据，不能用清单代替代理返回的字节。

结果为 JSON，`status: PASS` 仅表示这份快照中两个平台全部符合预期。失败为 `BLOCKED`、退出码 1；分平台列原因，共用摘要清单无效时平台标为 `NOT_RUN`。可以修复问题后重跑；每次都会重新读取和计算，不缓存“通过”，也不修改快照。**此结果不代表签名证书有效、包确由指定提交构建、正式更新源当前可用、原生客户端发现并成功安装、回滚或 macOS 验收。**

若同时出具仓库的源码验收报告，可把同一个快照传给现有入口：

```bash
python scripts/validate-release.py --json \
  --staged-release dist-release/preflight \
  --asset-base-url https://assets.example.invalid/releases/v0.9.19
```

组合报告从所检代码版本取得期望版本号。所选预检不通过时，即使源码检查和 CI 全绿，`releaseReady` 也必须为 false。没有选择快照时，旧的源码门禁保持兼容，但明确输出 `source-validation-only`、`releaseCandidate.status: NOT_RUN`，不能当包或发布证明。这两个入口都不会发布资产。

离线回归（含“代理同长度旧包 → 阻断 → 换回正确包 → 恢复通过”、签名仍在但安装包丢失、清单错版、摘要缺失等）：

```bash
python -m unittest discover -s tests -p test_validation_tooling.py
```

要复验更新源的响应正文而不接触任何真实服务，可运行 `python tests/release-candidate-channel.smoke.py`（需 Node 和本机环回端口）。它调用仓库现有清单生成器，用临时 HTTP 镜像模拟桌面包 404 和手机代理返回同长度旧包，再把实际响应交给预检命令。演练使用合成字节，既不安装程序，也不验证公网或签名。
