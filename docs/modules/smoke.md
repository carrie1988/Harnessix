---
doc_type: module-design
status: current
version: 5
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - smoke
related_adrs:
  - docs/adr/0019-controlled-model-smoke.md
  - docs/adr/0201-provider-kinds-are-registered-only-in-the-models-package.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/smoke/test_runner.py
  - tests/smoke/test_cli.py
supersedes: []
---

# 模型验收（smoke）模块设计

## 模块摘要

[`src/harnessix/smoke`](../../src/harnessix/smoke/) 实现 `harnessix model-smoke`：用真实的模型服务完成一个固定的小任务，
确认地址、密钥、流式输出、工具调用与审批都能正常工作。

- 上游：用户在接入新的模型服务时运行。
- 下游：[`product-runtime`](product-runtime.md) 的完整产品，不另写一套执行过程。
- 不负责：评价模型的能力，见[测试与评测](../testing-and-evals.md)。

## 需求背景

模型服务都声称兼容同一种接口，实际常在用量、工具调用和流式结束方式上有差别。这些差别到真实任务中才暴露，代价很高。

## 设计目标

1. 用一次很小的真实调用发现问题，花费有上限。
2. 执行路径与正式使用完全相同，通过就说明产品可以使用这个服务。
3. 没有明确允许时，不读取配置，也不访问网络。
4. 报告只有枚举与计数，可以直接交给别人排查。

## 架构与时序

```mermaid
sequenceDiagram
    participant U as 用户
    participant S as model-smoke
    participant P as 完整的产品
    participant M as 模型服务
    U->>S: --config 文件 --allow-network
    S->>P: 在临时工作区启动
    P->>M: 固定的要求
    M-->>P: 回复或工具调用
    S->>P: 停止后重新启动
    S->>P: 批准之前的写入（approval 场景）
    S->>P: 从头读取记录，与之前比较
    S-->>U: 一行 JSON 报告
```

## 场景

| 场景 | 要求 | 模型调用次数 |
|---|---|---|
| `text` | 原样输出固定内容 | 1 |
| `tool` | 读取一个文件并输出内容 | 2 |
| `approval` | 写入一个文件；批准之前重新启动产品 | 2 |

## 接口与合同

- 配置 `harnessix.model-smoke-config/v1`：接口种类、地址、模型名称、保存密钥的环境变量名、场景与上限。总 Token 上限默认
  65,536：系统提示词与工具说明每次约占一万。
- 报告 `harnessix.model-smoke-report/v1`：结论 `reason`、对话状态、失败类别、调用次数、用量与各项核对结果。
- 退出码：0 通过；1 没有通过；2 参数或配置无效，或没有允许联网；130 被用户中断。

全部核对都成立时结论才是 `passed`，报告自身也会校验这一点。

## 失败处理

| 情况 | 结论 |
|---|---|
| 没有 `--allow-network` | `network_not_enabled`，不读取配置文件 |
| 配置无效 | `configuration_invalid` |
| 模型服务报错或超时 | `runtime_failed`，附本产品定义的错误码 |
| 执行完成但内容、用量或次数不符 | `check_failed` |

## 安全

- 配置中只写环境变量的名称，运行期间关闭全部日志，避免密钥或服务返回的内容出现在终端。
- 工作区是临时目录，结束后删除。

## 测试

- [`tests/smoke/test_runner.py`](../../tests/smoke/test_runner.py)：三个场景、重新启动与各种失败。
- [`tests/smoke/test_cli.py`](../../tests/smoke/test_cli.py)：参数、退出码与不回显。

## 源码阅读顺序

1. [`contracts.py`](../../src/harnessix/smoke/contracts.py)
2. [`runner.py`](../../src/harnessix/smoke/runner.py)
3. [`cli.py`](../../src/harnessix/smoke/cli.py)

## 限制

- 只确认能够使用，不说明模型适合编程任务。
- 每次运行会产生少量费用。
