---
doc_type: module-design
status: current
version: 21
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - protocol
related_adrs:
  - docs/adr/0009-app-server-protocol.md
  - docs/adr/0070-agent-protocol-v1-boundaries.md
  - docs/adr/0072-durable-interaction-and-pull-live-stream.md
  - docs/adr/0100-protocol-frame-and-handshake-publication.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/protocol/test_codec.py
  - tests/protocol/test_contracts.py
  - tests/protocol/test_schemas.py
  - tests/protocol/test_rejection_protocol_v2.py
  - tests/app_server/test_handshake_protocol_v2.py
supersedes: []
---

# 公共协议（protocol）模块设计

## 模块摘要

[`src/harnessix/protocol`](../../src/harnessix/protocol/) 定义客户端与服务之间传输的全部数据：请求与响应、握手、各方法的
参数与结果、公开事件。界面、`harnessix exec`、SDK 与协议服务都只依赖这一份合同。

- 上游：[`product-ui`](product-ui.md)、[`sdk`](sdk.md)、[`app-server`](app-server.md)、[`coding`](coding.md)。
- 下游：只有 [`domain`](domain.md) 的基础类型。
- 不负责：执行请求，见 [`app-server`](app-server.md)；保存事件，见 [`host`](host.md)。

## 需求背景

客户端与服务是两个进程，可能由不同的人编写，也可能中途断开。双方需要对每个字段的含义与上限有相同的理解，服务也不能
因为一条异常的输入而崩溃或泄露内容。

## 设计目标

1. 输入在进入业务之前完成全部检查，失败时只返回固定的说明，不回显原文。
2. 已经发布的字段只增加、不改变含义，旧客户端可以忽略新字段。
3. 与 Agent 核心、数据库和界面框架无关，更换其中任何一个都不改变协议。

## 架构

```mermaid
flowchart LR
    IN[一行 JSON] --> CO[codec<br/>长度、编码、重复字段、嵌套深度]
    CO --> CT[contracts<br/>逐字段校验]
    CT --> SV[协议服务]
    SV --> EV[公开事件与结果]
    EV --> CL[客户端]
```

| 文件 | 内容 |
|---|---|
| [`contracts.py`](../../src/harnessix/protocol/contracts.py) | 全部数据合同 |
| [`codec.py`](../../src/harnessix/protocol/codec.py) | 把一行输入解码成请求或通知 |
| [`live_streams.py`](../../src/harnessix/protocol/live_streams.py) | 思考、生成进度与压缩进度三种预览的编号与格式 |
| [`tool_names.py`](../../src/harnessix/protocol/tool_names.py) | 工具对外显示的名称 |
| [`host_notices.py`](../../src/harnessix/protocol/host_notices.py) | 自动给模型的提示的固定开头 |
| [`wrap_up.py`](../../src/harnessix/protocol/wrap_up.py) | “请收尾”的固定用语 |
| [`artifact_limits.py`](../../src/harnessix/protocol/artifact_limits.py) | 审批时读取完整差异的上限 |

## 握手时序

```mermaid
sequenceDiagram
    participant C as 客户端
    participant S as 协议服务
    C->>S: initialize（协议版本 2.0、客户端编号、上限、能否显示预览）
    S-->>C: 可用方法、生效的上限、没有启动的 MCP 服务
    C->>S: notifications/initialized
    C->>S: 其他请求
```

生效的上限是双方给出的值中较小的一个：单条消息字节数、同时处理的请求数、排队的响应数、每页事件数。

## 接口与合同

各方法的用途见 [`app-server`](app-server.md)。事件是持久数据，按游标读取：

| 事件 | 含义 |
|---|---|
| `thread_created`、`thread_forked`、`thread_archived` | 会话的创建、分叉与归档 |
| `turn_started`、`turn_state_changed` | 一轮对话开始与状态变化 |
| `item_started`、`item_finished` | 一条记录开始与结束，内容以结束时为准 |
| `usage_updated` | 一次模型调用的用量 |

记录的种类有用户消息、回复、思考摘要、工具调用、工具结果、审批、计划与错误。工具结果有四种结论：成功、失败、已取消，
以及不能确认是否已经执行。

预览（`PublicItemDelta`）不保存，只在生成期间显示，丢失不影响结果。

`skippedMcpTools` 与工具结果中的 `actionId` 为兼容已有客户端保留，现在总是为空。

## 失败处理

| 情况 | 处理 |
|---|---|
| 不是 UTF-8、不是合法 JSON、含重复字段或非有限数值 | `parse_error` |
| 空行、过长、多行、顶层不是对象 | `invalid_request` |
| 参数不符合合同 | `invalid_params`，只给出字段位置 |
| 协议版本不是 2.0 | `unsupported_protocol_version` |

## 安全

- 错误说明是固定文字，不含收到的内容。
- 嵌套深度、集合大小与字符串长度都有上限，避免一条输入耗尽内存。
- 合同中没有密钥、内部路径与数据库编号。

## 测试

- [`tests/protocol/test_codec.py`](../../tests/protocol/test_codec.py)：异常输入。
- [`tests/protocol/test_contracts.py`](../../tests/protocol/test_contracts.py)、[`tests/protocol/test_schemas.py`](../../tests/protocol/test_schemas.py)：字段规则，以及与已发布的 JSON Schema 一致。
- [`tests/app_server/test_handshake_protocol_v2.py`](../../tests/app_server/test_handshake_protocol_v2.py)：握手与版本协商。

## 源码阅读顺序

1. [`contracts.py`](../../src/harnessix/protocol/contracts.py)：从 `InitializeParams` 开始，再看各方法与公开事件。
2. [`codec.py`](../../src/harnessix/protocol/codec.py)
3. [`live_streams.py`](../../src/harnessix/protocol/live_streams.py)

## 限制

- 只支持协议版本 2.0，不支持一次发送多个请求。
- 服务不会主动向客户端发送请求或通知，客户端通过 `events/next` 等待。
