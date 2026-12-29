---
doc_type: module-design
status: current
version: 8
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - product_runtime
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/product_runtime/test_server.py
  - tests/product_runtime/test_preflight.py
  - tests/product_runtime/test_agent_server_process.py
  - tests/product_runtime/test_config_cli.py
supersedes: []
---

# 产品运行时（product_runtime）模块设计

## 模块摘要

[`src/harnessix/product_runtime`](../../src/harnessix/product_runtime/) 把用户的配置变成一个正在运行的服务：启动前检查、
读取配置、独占状态目录、组装 Agent 与引擎，然后通过标准输入输出处理请求。

- 上游：界面、`harnessix exec` 与 SDK 启动 `harnessix agent-server` 子进程。
- 下游：[`host`](host.md)、[`coding`](coding.md)、[`app-server`](app-server.md)、[`product-state`](product-state.md)。
- 不负责：任何业务行为，只决定用什么配置、按什么顺序启动。

## 需求背景

启动失败的原因很多：没有配置、密钥缺失、沙箱不能使用、数据来自旧版本、另一个进程正在使用。用户需要在改动任何文件
之前知道原因与解决办法。

## 设计目标

1. 预检只读取信息，不修改文件，不访问网络。
2. 预检之后配置发生变化时拒绝启动。
3. 启动的资源按相反的顺序释放，收到终止信号时也一样。
4. 错误只包含稳定的错误码与固定说明，不含配置内容。

## 架构与启动时序

```mermaid
sequenceDiagram
    participant C as 客户端
    participant R as product_runtime
    participant S as product_state
    participant H as host
    C->>R: harnessix agent-server
    R->>R: 核对数据版本，执行预检
    R->>S: 独占状态目录
    R->>H: 启动数据库
    R->>R: 连接用户信任的 MCP 服务
    R->>H: 启动引擎，接管没有结束的任务
    R-->>C: 等待握手
    C->>R: 输入结束或终止信号
    R->>H: 停止引擎、MCP 服务与数据库
```

## 接口与合同

| 名称 | 说明 |
|---|---|
| `harnessix agent-server` | 启动服务，参数见 `--help` |
| `harnessix config` | 离线检查配置，可以使用时退出码为 0，否则为 2 |
| `preflight.run_product_preflight` | 全部检查，`harnessix doctor` 使用同样的结果 |
| `server.ProductStartup` | 启动所需的内容 |
| `server.running_product` | 组装并启动，供测试直接使用 |

每项检查分为必需与建议两种。必需的没有通过时拒绝启动，错误码就是这项检查的原因。

## 上下文长度

`ProductStartup.context_tokens` 取主模型与备用模型中最短的窗口，换算成 dcode 所需的数值，使它在用户选择的位置压缩。
有模型没有说明窗口长度时，由 dcode 决定。

## 失败与取消

| 情况 | 处理 |
|---|---|
| 预检没有通过 | 以该项的错误码退出，不修改任何文件 |
| 预检后配置变化 | `product_config_changed` |
| 调用方指定的配置与实际不同 | 拒绝启动 |
| MCP 服务连接失败 | 不影响启动，握手结果中告诉客户端 |
| 终止信号 | 取消正在执行的各轮，停止数据库与 MCP 服务后退出 |

## 安全

- 密钥只从环境变量读取，不接受命令行参数与配置文件中的明文。
- 命令看不到模型密钥；协议的输入输出中出现正在使用的密钥时拒绝。
- 只连接用户明确信任的 MCP 服务。

## 测试

- [`tests/product_runtime/test_server.py`](../../tests/product_runtime/test_server.py)：组装与完整的一轮对话。
- [`tests/product_runtime/test_agent_server_process.py`](../../tests/product_runtime/test_agent_server_process.py)：真实子进程、终止信号与错误输出。
- [`tests/product_runtime/test_preflight.py`](../../tests/product_runtime/test_preflight.py)、[`tests/product_runtime/test_config_cli.py`](../../tests/product_runtime/test_config_cli.py)：检查与命令。

## 源码阅读顺序

1. [`cli.py`](../../src/harnessix/product_runtime/cli.py)
2. [`server.py`](../../src/harnessix/product_runtime/server.py)：`run_product_stdio` 与 `running_product`
3. [`preflight.py`](../../src/harnessix/product_runtime/preflight.py)、
   [`diagnosis.py`](../../src/harnessix/product_runtime/diagnosis.py)

## 限制

- 一个工作区同一时间只能运行一个服务。
- 修改配置后需要重新启动。
