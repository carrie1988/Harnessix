---
doc_type: module-design
status: current
version: 23
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - app_server
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/app_server/test_server.py
  - tests/app_server/test_stdio.py
  - tests/app_server/test_agent_cli.py
  - tests/app_server/test_subprocess_transport.py
supersedes: []
---

# 协议服务（app_server）模块设计

## 模块摘要

[`src/harnessix/app_server`](../../src/harnessix/app_server/) 在标准输入输出上提供 Agent Protocol：一行一个 JSON
请求，一行一个响应。界面、`harnessix exec` 与 SDK 都通过它使用 Agent。

- 上游：协议客户端，合同见 [`protocol`](protocol.md)。
- 下游：[`host`](host.md) 的 `Engine` 与 `Store`。
- 不负责：启动与配置，见 [`product-runtime`](product-runtime.md)。

## 需求背景

客户端会断线、重复发送、停止读取或同时发出多个请求。同一个请求重复到达时不能执行两次，一个等待事件的请求不能挡住
其他请求。

## 设计目标

1. 所有改动都带请求编号，重复时返回原来的结果，编号相同而内容不同时拒绝。
2. 事件从数据库读取，断线后可以从任意位置继续；实时预览只是补充，丢失不影响结果。
3. 密钥不会进入协议，内部错误不会把原文带出去。

## 架构

```mermaid
flowchart LR
    IO[stdio<br/>读写帧、并发上限] --> SV[server<br/>握手、校验、分派、检查密钥]
    SV --> AP[service<br/>会话、各轮、审批、事件]
    AP --> EN[host.Engine]
    AP --> ST[host.Store]
    AP --> DK[coding.Desk<br/>审批、插话、预览]
```

`AgentApplicationService` 是界面与 Agent 之间唯一的连接处。

## 一轮对话的时序

```mermaid
sequenceDiagram
    participant C as 客户端
    participant S as 协议服务
    participant H as host
    C->>S: turn/start（请求编号）
    S->>H: 登记这一轮，提交任务
    S-->>C: 已受理
    loop 直到结束
        C->>S: events/next（游标）
        S-->>C: 新事件与实时预览
    end
    C->>S: approval/respond
    S->>H: 把决定交给正在等待的调用
```

`events/next` 没有新事件时等待，由新事件或预览立即唤醒。

## 接口

| 方法 | 说明 |
|---|---|
| `initialize` | 协商协议版本、上限与预览能力 |
| `thread/create`、`get`、`list`、`resume`、`fork`、`archive` | 会话 |
| `turn/start`、`retry`、`resume`、`cancel`、`steer` | 各轮对话；`steer` 是执行过程中追加说明 |
| `approval/respond` | 回答审批，需要带上审批内容的摘要 |
| `events/replay`、`events/next` | 读取已有事件；等待新事件 |
| `artifact/read` | 读取审批时显示的差异 |

## 失败处理

| 情况 | 处理 |
|---|---|
| 请求编号重复，内容相同 | 返回原来的结果 |
| 请求编号重复，内容不同 | `idempotency_conflict` |
| 审批已有其他决定 | `approval_closed` |
| 从已经清理的一轮分叉 | `turn_context_expired` |
| 响应超过协商的大小 | 要求客户端缩小每页数量 |
| 客户端停止读取 | 断开连接并停止服务 |
| 内部错误 | 只返回固定的错误码与说明 |

## 安全

- 只能访问启动时指定的工作区。
- 请求或响应中出现正在使用的密钥时拒绝。
- 审批只接受人作出的决定，不接受系统保留的名称。

## 测试

- [`tests/app_server/test_server.py`](../../tests/app_server/test_server.py)、[`tests/app_server/test_stdio.py`](../../tests/app_server/test_stdio.py)：协议、并发、重复请求与崩溃后继续。
- [`tests/app_server/test_agent_cli.py`](../../tests/app_server/test_agent_cli.py)、[`tests/app_server/test_subprocess_transport.py`](../../tests/app_server/test_subprocess_transport.py)：无人值守命令与子进程连接。

## 源码阅读顺序

1. [`service.py`](../../src/harnessix/app_server/service.py)：全部操作。
2. [`server.py`](../../src/harnessix/app_server/server.py)、[`handshake.py`](../../src/harnessix/app_server/handshake.py)
3. [`stdio.py`](../../src/harnessix/app_server/stdio.py)、[`frames.py`](../../src/harnessix/app_server/frames.py)
4. 命令行客户端：[`agent_cli.py`](../../src/harnessix/agent_cli.py)、[`__main__.py`](../../src/harnessix/__main__.py)

## 限制

- 一个服务只接受一个客户端连接。
- Agent 向用户提问的能力没有启用，`question/respond` 返回 `question_not_enabled`。
- 实时预览只保存在内存中，重新连接后不能补看。
