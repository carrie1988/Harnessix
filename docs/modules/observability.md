---
doc_type: module-design
status: current
version: 5
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - observability
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/host/test_telemetry.py
supersedes: []
---

# 观测（observability）设计

## 模块摘要

链路与指标使用 AgentWeft 的 `configure_export`，Harnessix 没有自己的观测代码。
[`product_runtime/cli.py`](../../src/harnessix/product_runtime/cli.py) 在服务启动时调用它一次。旧版的 `harnessix.observability`
包已经删除。

## 需求背景

出现问题时，需要知道一轮对话经过了哪些模型调用与工具、各用了多久、消耗多少令牌。这些数据不能包含用户的代码与对话。

## 设计目标

1. 默认不发送任何数据；用户配置接收地址后才发送。
2. 不包含对话、代码、文件内容与密钥。
3. 接收端不可用时不影响任务。

## 架构与数据流

```mermaid
flowchart LR
    A[模型调用与工具] --> F[AgentWeft 与 LangChain 的埋点]
    F --> Q[有上限的发送队列]
    Q -->|OTLP over HTTP| C[用户的 Collector]
    A --> E[(任务事件<br/>本机数据库)]
```

链路与指标用于观察性能；任务事件才是对话的记录，保存在本机，不会发送。

## 接口

使用 OpenTelemetry 的标准环境变量：

| 环境变量 | 作用 |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | 接收地址，没有设置时不发送 |
| `OTEL_EXPORTER_OTLP_HEADERS` | 认证信息 |

服务名是 `harnessix`，版本是产品版本。每次模型调用的片段带有 `gen_ai.usage.input_tokens` 与输出令牌数，每次工具调用的
片段带有工具名与是否成功。

## 失败与超时

- 发送在后台进行；队列满时丢弃新的片段。
- 退出时最多用 5 秒发送剩余数据，因此接收地址不可达时退出会多等 5 秒。

## 安全

- 片段中没有对话与代码，由测试用一段特殊文字确认。
- LangSmith 始终关闭，即使用户的环境变量打开了它；否则对话会被上传。

## 测试

[`tests/host/test_telemetry.py`](../../tests/host/test_telemetry.py)：执行真实的一轮，检查片段、用量与指标，确认不含正文；确认 LangSmith 关闭。

## 源码阅读顺序

1. [`product_runtime/cli.py`](../../src/harnessix/product_runtime/cli.py) 中的 `_serve`
2. AgentWeft 的 `agentweft.adapters.observability`

## 限制

- 只有 `harnessix agent-server` 发送数据，界面进程不发送。
- 不发送费用，只有令牌数。
