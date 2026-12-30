---
doc_type: system-architecture
status: current
version: 92
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - architecture
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/host/test_turns.py
  - tests/app_server/test_server.py
  - tests/governance/test_module_layers.py
supersedes: []
---

# Harnessix Code 总体架构

## 1. 摘要

Harnessix Code 是在用户电脑上运行的编程 Agent：用户选择模型，每一步受控。它由三部分组成：

| 部分 | 来源 | 内容 |
|---|---|---|
| 产品 | Harnessix | 界面、命令行、协议、SDK、配置、审批规则、沙箱策略 |
| Agent | dcode | 提示词、工具、上下文压缩、Skill、MCP、模型循环 |
| 运行底座 | AgentWeft | 可恢复任务、检查点、事件、观测、评测 |

选择这一结构的原因见 [ADR 0214](adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md)。

## 2. 目标与非目标

目标：

1. 改文件前看到差异，命令在沙箱中执行，沙箱之外的操作由用户批准。
2. 服务被强行结束后，从检查点继续，不重复有副作用的操作。
3. 界面、命令行与 SDK 使用同一个协议、同一份会话。
4. 通用能力使用上游实现，自己只写产品特有的部分。

非目标：多用户服务、远程执行、在本机之外保存会话。

## 3. 系统上下文

```mermaid
flowchart LR
    U[用户] --> UI[终端界面<br/>harnessix code]
    U --> EX[无人值守<br/>harnessix exec]
    APP[其他程序] --> SDK[Python SDK]
    UI & EX & SDK <-->|Agent Protocol<br/>标准输入输出| SV[harnessix agent-server]
    SV --> LLM[用户配置的模型服务]
    SV --> WS[(工作区)]
    SV --> MCP[用户信任的 MCP 服务]
    SV --> PG[(内嵌 PostgreSQL)]
    SV -.可选.-> OT[用户的 OpenTelemetry Collector]
```

每个工作区一个服务进程、一个数据库。界面退出时服务也停止；没有结束的任务在下次启动后继续。

## 4. 分层与依赖

```mermaid
flowchart TB
    subgraph clients[客户端]
        product_ui
        cli[cli、exec_cli、agent_cli]
        sdk
    end
    subgraph service[服务]
        product_runtime --> app_server
        app_server --> host
        host --> coding
        coding --> sandbox
    end
    subgraph base[基础]
        product_config
        product_state
        models
        domain
    end
    clients --> protocol
    service --> protocol
    service --> base
```

依赖只能从上到下，没有循环；[`scripts/readability_report.py`](../scripts/readability_report.py) 与
[`tests/governance/test_module_layers.py`](../tests/governance/test_module_layers.py) 检查这一点。

| 包 | 职责 | 说明 |
|---|---|---|
| `product_ui` | 终端界面 | [文档](modules/product-ui.md) |
| `sdk` | 协议客户端 | [文档](modules/sdk.md) |
| `protocol` | 公开合同与编码 | [文档](modules/protocol.md) |
| `app_server` | 协议服务 | [文档](modules/app-server.md) |
| `product_runtime` | 启动前检查与组装 | [文档](modules/product-runtime.md) |
| `host` | 会话、任务执行与数据库 | [文档](modules/host.md) |
| `coding` | 编程 Agent | [文档](modules/coding.md) |
| `sandbox` | 命令的读写范围 | [文档](modules/sandbox.md) |
| `product_config` | 配置文件与执行配置 | [文档](modules/product-config.md) |
| `product_state` | 状态目录、备份与恢复 | [文档](modules/product-state.md) |
| `models` | 模型连接 | [文档](modules/models.md) |
| `smoke` | 用真实模型检查安装是否可用 | [文档](modules/smoke.md) |
| `domain` | 错误、摘要、文件锁等基础类型 | [文档](modules/domain.md) |

包的公开名称由 [`src/harnessix/__init__.py`](../src/harnessix/__init__.py) 给出。

界面与 Agent 只在 [`app_server/service.py`](../src/harnessix/app_server/service.py) 的 `AgentApplicationService` 相接。替换
任何一边都不影响另一边。

## 5. 启动流程

1. 客户端启动 `harnessix agent-server` 子进程。
2. 预检：配置、模型密钥、沙箱、数据版本。只读取，不修改。
3. 独占状态目录，启动数据库，连接 MCP 服务。
4. 清理过期内容，启动引擎，接管上次没有结束的任务。
5. 握手，协商协议上限与预览能力。

任何一步失败都会释放已经启动的资源，并给出稳定的错误码。

## 6. 一轮对话

```mermaid
sequenceDiagram
    participant C as 客户端
    participant S as app_server
    participant H as host 与 AgentWeft
    participant A as coding 与 dcode
    participant M as 模型
    C->>S: turn/start
    S->>H: 登记并提交任务
    H->>A: 执行，或从检查点继续
    loop 直到模型给出答复
        A->>M: 对话与工具
        M-->>A: 文字或工具调用
        opt 修改文件或沙箱外的操作
            A-->>C: 审批请求与差异
            C->>A: 决定
        end
        A->>A: 执行工具，写入事件与检查点
    end
    A-->>C: 结束
```

- 一轮对话对应 AgentWeft 的一个任务；会话由多个任务按顺序组成，后一个从前一个的检查点继续。
- 实时预览在进程内推送，丢失不影响结果；事件写入数据库，可以从任意位置重读。

## 7. 数据与保留期限

| 数据 | 位置 | 保留 |
|---|---|---|
| 会话、各轮、事件 | 内嵌数据库 | 一直保留 |
| 检查点、供撤销的修改 | 内嵌数据库 | 7 天；每个会话最近一轮的检查点始终保留 |
| 审批时显示的差异 | 内嵌数据库 | 到过期时间 |
| 产品配置、执行配置 | `~/.harnessix` | 由用户管理 |
| 过长的命令输出、缓存 | 工作区的私有目录 | 由沙箱中的命令使用 |

## 8. 失败、取消与恢复

| 情况 | 处理 |
|---|---|
| 服务被强行结束、断电 | 下次启动从检查点继续；已经开始的命令不重做，告诉模型先检查现状 |
| 界面断开 | 服务取消正在执行的各轮后退出；等待审批的保留 |
| 模型服务故障 | 重试，之后改用备用模型 |
| 达到次数、令牌或时长上限 | 本轮失败，会话可以继续 |
| 用户取消 | 停止正在执行的命令及其子进程 |

## 9. 安全

| 边界 | 措施 |
|---|---|
| 模型给出的命令 | 在系统沙箱中执行：不能联网，看不到凭据与其他工作区 |
| 沙箱外的命令、联网工具、MCP 工具 | 每次由用户批准 |
| 模型密钥 | 只在服务进程的内存中，不进入命令、记录与协议 |
| 观测数据 | 默认不发送；发送的内容不含对话与代码 |
| 数据库 | 只监听本机套接字，仅本人可以访问 |

详细分析见 [威胁模型](threat-model.md)。

## 10. 观测与评测

- 链路与指标使用 AgentWeft 的导出功能，见 [观测](modules/observability.md)。
- 评测使用 `agentweft_eval`：`benchmarks/engineering` 是 10 道工程题，`benchmarks/multilingual` 是多语言真实仓库题，
  新旧版本配对运行。见 [测试与评测](testing-and-evals.md)。
- 性能基准是 [`scripts/host_benchmark.py`](../scripts/host_benchmark.py)：多步、多轮、多会话与强行结束后重启。

## 11. 平台

| 平台 | 状态 |
|---|---|
| macOS | 支持，使用 Seatbelt |
| Linux，glibc 2.34 以上 | 支持，使用 bubblewrap；也可以在已经隔离的容器中运行 |
| Windows | 预览，没有沙箱，命令由用户批准 |

需要 Python 3.14。

## 12. 源码阅读顺序

1. [`coding/contracts.py`](../src/harnessix/coding/contracts.py)：一轮对话的输入与结果。
2. [`app_server/service.py`](../src/harnessix/app_server/service.py)：界面能做的全部操作。
3. [`host/engine.py`](../src/harnessix/host/engine.py)：怎样使用 AgentWeft。
4. [`coding/agent.py`](../src/harnessix/coding/agent.py)、
   [`coding/supervision.py`](../src/harnessix/coding/supervision.py)：怎样使用与约束 dcode。
5. [`sandbox/confinement.py`](../src/harnessix/sandbox/confinement.py)：命令能做什么。

## 13. 限制

- 多个会话同时执行时，吞吐受一个处理器核心限制。
- 没有跨多个文件的原子修改。
- 旧版本的会话与备份不能读取。
- AgentWeft 从 GitHub 按提交安装，因此 Harnessix 也只在 GitHub 上发布，不发布到 PyPI。
