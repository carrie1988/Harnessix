---
doc_type: test-and-eval-design
status: current
version: 2
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - smoke
  - models
related_adrs:
  - docs/adr/0019-controlled-model-smoke.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/smoke
supersedes: []
---

# 模型冒烟

接入新的模型服务时，用 `harnessix model-smoke` 确认它能与 Harnessix 一起工作：流式输出、用量、工具调用、审批，以及重新启动后继续。
它启动完整的产品，在临时工作区中完成一个固定的小任务，不接触你的仓库。

它不评价模型的能力，见[测试与评测规范](testing-and-evals.md)。实现见[模块设计](modules/smoke.md)。

## 1. 配置

在工作区之外创建一个 JSON 文件，只写保存密钥的环境变量的名称：

```json
{
  "provider": "openai_chat",
  "base_url": "https://provider.invalid/v1",
  "model": "replace-with-model-id",
  "api_key_env": "MODEL_API_KEY",
  "scenario": "text",
  "output_token_parameter": "max_tokens"
}
```

| 字段 | 说明 |
|---|---|
| `provider` | `openai_chat` 或 `anthropic` |
| `base_url` | HTTPS 地址，或本机地址 |
| `model` | 模型名称，原样传给服务 |
| `api_key_env` | 保存密钥的环境变量的名称 |
| `scenario` | 执行的场景，默认 `text`，见第 2 节 |
| `output_token_parameter` | 只用于 `openai_chat`：服务使用的参数名，`max_completion_tokens`（默认）或 `max_tokens` |
| `max_output_tokens` | 每次回复的上限，默认 128，最大 512 |
| `max_tokens` | 整个场景的上限，默认与最大值都是 65,536；系统提示词与工具说明每次约占一万 |
| `timeout_seconds` | 整个场景的时限，默认 30，最大 60 |

有未知字段、重复字段，或文件超过 16 KiB 时拒绝。思考内容也计入输出上限，默认开启思考的模型可能需要调大 `max_output_tokens`。

## 2. 执行

```bash
harnessix model-smoke --config smoke.json                  # 不联网，也不读取配置
harnessix model-smoke --config smoke.json --allow-network  # 执行，会产生少量费用
```

| 场景 | 内容 | 模型调用次数 |
|---|---|---|
| `text` | 原样输出固定内容 | 1 |
| `tool` | 读取一个文件并输出内容 | 2 |
| `approval` | 新建一个文件；批准之前重新启动产品 | 2 |

三个场景分别执行。`approval` 会自动批准这一次写入，文件在临时工作区中。失败时不重试。

## 3. 看懂结果

标准输出是一行 JSON，只有枚举与计数，不含地址、模型名称、提示词与服务返回的内容，可以直接交给别人排查。

| `reason` | 含义 | 退出码 |
|---|---|---|
| `passed` | 全部核对都成立 | 0 |
| `check_failed` | 执行完成，但内容、用量、次数或重新启动后的记录不符 | 1 |
| `runtime_failed` | 模型服务报错、超时，或产品没有启动；`provider_failure` 是错误码 | 1 |
| `internal_error` | 其他错误 | 1 |
| `configuration_invalid` | 配置无法读取或不合法时退出码为 2；没有设置密钥的环境变量时为 1 | 1 或 2 |
| `network_not_enabled` | 没有 `--allow-network` | 2 |
| `cancelled` | 用户中断 | 130 |

常见的 `check_failed`：

- `usage_complete` 为 `false`：服务没有在流中返回用量，Harnessix 无法按令牌限制任务。
- `content_verified` 为 `false`：模型没有照原样输出，可以换一个场景再试。
- `tool_calls` 不符：模型没有调用工具，或调用了多次。

## 4. 限制

- 通过只说明这个地址、模型与参数可以使用，不能推广到其他模型或地区。
- 报告不含费用；用量是服务报告的数字。
- 临时目录在正常结束时删除，进程被强行结束时可能留下。

以前对百炼的真实验证见[验证记录](validation/bailian-2026-09-03.md)，它使用旧核心。
