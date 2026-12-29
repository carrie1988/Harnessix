---
doc_type: deployment-design
status: current
version: 12
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - product_runtime
  - product_ui
  - observability
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/product_runtime/test_preflight.py
  - tests/product_runtime/test_config_cli.py
  - tests/host/test_telemetry.py
supersedes: []
---

# Harnessix Code 诊断

## 1. 诊断顺序

1. 界面中按 `F1` 查看当前错误的原因与处理办法。
2. 不能启动时，运行 `harnessix code doctor`。
3. 需要提交问题时，运行 `harnessix data diagnostics`。
4. 需要查看每一步的耗时与用量时，配置 OpenTelemetry。

## 2. 启动检查

```bash
harnessix code doctor /absolute/workspace --json
```

检查配置、模型密钥是否存在、沙箱、容器镜像、工作区、状态目录与已有数据的版本。它只读取信息，不修改文件，也不访问网络。
必需的检查全部通过时退出码为 0，否则为 2。启动产品时会再执行一次同样的检查。

它不能证明模型账户、网络与额度可用；用 `harnessix model-smoke` 发送一次真实请求来确认。

只检查模型配置：

```bash
harnessix config diagnose --config /absolute/config.json --profile primary
```

## 3. 诊断信息

```bash
harnessix data diagnostics /absolute/workspace --output diagnostics.json
```

内容包括版本、平台、启动检查结果，以及各会话的状态、错误码与用量；不含路径、提示词、模型的回复与工具内容。

## 4. 链路与指标

默认不发送。设置接收地址后，服务会发送每次模型调用与工具调用的耗时、令牌数与是否成功，不含对话与代码：

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
harnessix code
```

接收地址不可用时不影响任务，退出时会多等最多 5 秒。详见 [观测](../modules/observability.md)。

## 5. 常见错误

| 错误码 | 含义 | 处理 |
|---|---|---|
| `product_config_missing` | 还没有配置 | 运行 `harnessix code configure` |
| `product_config_permissions` | 配置文件可以被其他用户读取 | 把权限改为 `0600`，所有者改为自己 |
| `product_config_version_unsupported` | 配置由其他版本写入 | 重新运行 `harnessix code configure` |
| `self_hosted_key_too_short` | 自行部署的服务，密钥少于 16 个字符 | 换用更长的密钥 |
| `bubblewrap_not_installed` | Linux 没有安装沙箱程序 | 安装 `bubblewrap` |
| `bubblewrap_namespaces_denied` | 系统禁止普通用户创建命名空间 | 按系统文档允许，或在已经隔离的容器中运行 |
| `seatbelt_nested_unavailable` | 正在另一个沙箱中运行 | 在普通终端中启动 |
| `product_state_busy` | 另一个进程正在使用这个工作区 | 退出它 |
| `product_state_version_unsupported` | 数据由其他版本写入 | 见 [升级说明](upgrade-and-rollback.md) |
| `budget_exceeded` | 本轮达到调用次数或令牌上限 | 继续对话，或调高上限 |
| `product_internal_failure` | 没有归类的内部错误 | 重新启动；仍然出现时提交诊断信息 |

服务的标准输出只用于协议；启动失败的原因以 JSON 写在标准错误的最后一行。

## 6. 提交问题时可以附上的内容

可以：版本、平台、错误码、`harnessix data diagnostics` 的输出。

不要附上：API Key、状态目录与备份、会话导出文件、包含代码的截图。

## 7. 源码与测试

- 启动检查：[`src/harnessix/product_runtime/preflight.py`](../../src/harnessix/product_runtime/preflight.py)、[`tests/product_runtime/test_preflight.py`](../../tests/product_runtime/test_preflight.py)
- 错误说明：[`src/harnessix/product_ui/error_help.py`](../../src/harnessix/product_ui/error_help.py)、[`tests/product_ui/test_error_help_f1.py`](../../tests/product_ui/test_error_help_f1.py)
- 诊断信息：[`src/harnessix/product_ui/data_cli.py`](../../src/harnessix/product_ui/data_cli.py)、[`tests/product_ui/test_data_cli.py`](../../tests/product_ui/test_data_cli.py)
