---
doc_type: module-design
status: current
version: 16
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - sdk
related_adrs:
  - docs/adr/0070-agent-protocol-v1-boundaries.md
  - docs/adr/0071-headless-app-server-and-sdk-lifecycle.md
  - docs/adr/0072-durable-interaction-and-pull-live-stream.md
  - docs/adr/0089-bounded-local-transport-lifecycle.md
related_tests:
  - tests/app_server/test_sdk_client.py
  - tests/app_server/test_subprocess_transport.py
  - tests/app_server/test_agent_cli.py
  - tests/product_ui/test_recoverable_session.py
supersedes: []
---

# Python SDK 模块设计

## 模块摘要

[`src/harnessix/sdk`](../../src/harnessix/sdk/) 是协议的 Python 客户端。其他程序用它在自己的进程中使用 Harnessix：
启动服务、创建会话、提交要求、回答审批、读取事件。

- 上游：[`product-ui`](product-ui.md)、`harnessix exec`、用户自己的程序。
- 下游：[`protocol`](protocol.md) 的数据合同。
- 不负责：断线后自动重连，见 [`product-ui`](product-ui.md) 的 `session`；业务判断。

## 需求背景

直接读写子进程的标准输入输出容易出错：一方不读取会使双方都停住，取消等待不等于取消任务，子进程异常退出时所有等待的
请求都应该立即失败。这些问题需要一次解决，不能让每个使用者各写一遍。

## 设计目标

1. 每个协议方法对应一个异步方法，参数与结果都有类型。
2. 发送之前按握手结果检查方法与大小，不合格的请求不发出。
3. 一个连接出错后不再使用，所有等待中的请求得到同一个原因。
4. 关闭时先让子进程自行结束，超时后再终止，不留下进程。

## 架构

```mermaid
flowchart LR
    U[使用者] --> C[AgentClient<br/>方法、参数与结果校验]
    C --> T{{传输方式}}
    T --> P[SubprocessAgentTransport<br/>启动并管理子进程]
    T --> I[InProcessAgentTransport<br/>同一进程，用于测试]
    P --> S[harnessix agent-server]
```

## 一次请求的时序

```mermaid
sequenceDiagram
    participant U as 使用者
    participant C as AgentClient
    participant T as 子进程传输
    U->>C: start_turn（请求编号）
    C->>C: 检查方法与消息大小
    C->>T: 写入一行
    T-->>C: 按编号取回响应
    C-->>U: 校验后的结果
```

## 接口

| 名称 | 说明 |
|---|---|
| `AgentClient` | `initialize`、会话与各轮的操作、`respond_approval`、`replay_events`、`next_events`、`watch_thread` |
| `SubprocessAgentTransport` | 启动 `harnessix agent-server` 并通信 |
| `InProcessAgentTransport` | 直接调用同一进程中的服务 |
| `read_event_page` | 一页事件过大时自动减半重读 |
| `AgentSDKError` | 唯一的错误类型：稳定的 `code`、说明、能否重试 |

会改变状态的方法都要求调用方给出 `request_id`。不确定是否成功时，用相同的编号再发一次即可，不会执行两次。

## 失败与取消

| 情况 | 处理 |
|---|---|
| 子进程退出或输出无法解析 | 全部等待中的请求失败，说明中附带错误输出的末尾 |
| 取消一次等待 | 只停止等待，任务仍在执行；停止任务用 `cancel_turn` |
| 响应与请求编号不符 | `invalid_response`，连接不再使用 |
| 请求过大，或使用了没有协商的方法 | 不发送，直接报错 |

## 安全

- 密钥通过子进程的环境变量传递，不出现在命令行与协议中。
- `SubprocessTransportSnapshot` 供诊断使用，不含命令行与消息内容。

## 编码

服务进程总是以 UTF-8 模式运行（`PYTHONUTF8=1`）。Windows 默认使用系统代码页，dcode 按它读取命令输出，中文会变成乱码。

## 测试

- [`tests/app_server/test_sdk_client.py`](../../tests/app_server/test_sdk_client.py)：参数、结果与错误。
- [`tests/app_server/test_subprocess_transport.py`](../../tests/app_server/test_subprocess_transport.py)：真实子进程的启动、异常退出与关闭。

## 源码阅读顺序

1. [`agent_client.py`](../../src/harnessix/sdk/agent_client.py)
2. [`request.py`](../../src/harnessix/sdk/request.py)、[`response.py`](../../src/harnessix/sdk/response.py)
3. [`subprocess.py`](../../src/harnessix/sdk/subprocess.py)
4. [`event_pages.py`](../../src/harnessix/sdk/event_pages.py)、[`errors.py`](../../src/harnessix/sdk/errors.py)

## 限制

- 只有异步接口。
- 一个连接对应一个服务进程，一个服务进程对应一个工作区。
