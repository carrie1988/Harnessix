---
doc_type: module-design
status: current
version: 93
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - product_ui
related_adrs:
  - docs/adr/0072-durable-interaction-and-pull-live-stream.md
  - docs/adr/0078-product-shell-and-recoverable-client-state.md
  - docs/adr/0127-host-stdio-mcp-with-per-server-trust.md
  - docs/adr/0128-host-command-approval-rules.md
  - docs/adr/0148-interactive-run-time-checkpoint-and-wrap-up.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/product_ui/test_app.py
  - tests/product_ui/test_controller.py
  - tests/product_ui/test_controller_interactions.py
  - tests/product_ui/test_recoverable_session.py
  - tests/product_ui/test_projection.py
  - tests/product_ui/test_approval_rules.py
  - tests/product_ui/test_time_checkpoint.py
  - tests/product_ui/test_wrap_up.py
  - tests/product_ui/test_stdio_product.py
supersedes: []
---

# 产品界面（product_ui）模块设计

## 模块摘要

[`src/harnessix/product_ui`](../../src/harnessix/product_ui/) 是 `harnessix code` 的终端界面，以及配置、MCP、Skill、数据管理等
命令。界面在自己的进程中运行，通过协议使用 Agent。

- 上游：用户。
- 下游：[`sdk`](sdk.md)、[`protocol`](protocol.md)、[`product-config`](product-config.md)。
- 不负责：执行工具、保存会话。界面退出或崩溃不影响已经保存的内容。

## 需求背景

用户要随时知道 Agent 在做什么、花了多少，并对有影响的操作作出决定。服务可能中途断开，界面不能因此丢失内容，也不能重复
发出命令。

## 设计目标

1. 显示的内容全部由公开事件得出，重新连接后完全一致。
2. 用户批准的就是将要执行的：审批带有内容摘要，内容变化后原来的决定无效。
3. 命令的编号在发送之前保存，不确定是否成功时用原编号确认，不重复执行。
4. 界面始终可以响应，读取与等待都在后台进行。

## 架构

```mermaid
flowchart LR
    K[按键与输入] --> A[app<br/>布局与弹窗]
    A -->|意图| C[controller<br/>依次执行]
    C --> S[session<br/>连接、恢复、命令编号]
    S --> P[Agent 协议]
    P -->|事件| J[projection<br/>得出视图]
    J --> R[rendering、tool_summary<br/>转换成文字]
    R --> V[main_view、transcript_pane]
    S <--> F[(state_store<br/>游标与未确认的命令)]
```

界面只发出意图，由控制器在一个任务中依次执行，因此不需要加锁；控制器每次发布一份不可变的快照。

## 一次审批的时序

```mermaid
sequenceDiagram
    participant S as 协议服务
    participant C as 控制器
    participant U as 用户
    S-->>C: 审批事件（内容摘要、差异编号）
    C->>S: 读取完整差异
    C->>C: 核对长度与摘要；符合已保存的规则时自动批准
    C-->>U: 显示操作、参数与差异
    U->>C: 批准、拒绝或在本会话允许
    C->>S: 决定与内容摘要
```

## 主要部分

| 部分 | 文件 |
|---|---|
| 启动、参数与预检 | [`cli.py`](../../src/harnessix/product_ui/cli.py)、[`startup_failure.py`](../../src/harnessix/product_ui/startup_failure.py) |
| 界面与弹窗 | [`app.py`](../../src/harnessix/product_ui/app.py)、[`main_view.py`](../../src/harnessix/product_ui/main_view.py)、[`interaction_screens.py`](../../src/harnessix/product_ui/interaction_screens.py) |
| 控制与连接 | [`controller.py`](../../src/harnessix/product_ui/controller.py)、[`session.py`](../../src/harnessix/product_ui/session.py)、[`state_store.py`](../../src/harnessix/product_ui/state_store.py) |
| 视图与文字 | [`projection.py`](../../src/harnessix/product_ui/projection.py)、[`rendering.py`](../../src/harnessix/product_ui/rendering.py)、[`tool_summary.py`](../../src/harnessix/product_ui/tool_summary.py) |
| 审批 | [`approval_automation.py`](../../src/harnessix/product_ui/approval_automation.py)、[`approval_rules.py`](../../src/harnessix/product_ui/approval_rules.py)、[`command_rules.py`](../../src/harnessix/product_ui/command_rules.py) |
| 费用与节奏 | [`cost_estimate.py`](../../src/harnessix/product_ui/cost_estimate.py)、[`turn_budget.py`](../../src/harnessix/product_ui/turn_budget.py)、[`turn_pacing.py`](../../src/harnessix/product_ui/turn_pacing.py) |
| 完成后的核对 | [`verification.py`](../../src/harnessix/product_ui/verification.py) |
| 其他命令 | [`configure_cli.py`](../../src/harnessix/product_ui/configure_cli.py)、[`mcp_cli.py`](../../src/harnessix/product_ui/mcp_cli.py)、[`skills_cli.py`](../../src/harnessix/product_ui/skills_cli.py)、[`data_cli.py`](../../src/harnessix/product_ui/data_cli.py)、[`approvals_cli.py`](../../src/harnessix/product_ui/approvals_cli.py) |

按键与各命令的用法见[用户手册](../operations/user-manual.md)。

## 接口与状态

- `ProductControllerState`：界面显示的全部内容，不可变，每次变化编号加一。
- 控制器的阶段：创建 → 启动 → 就绪 → 关闭；连接中断时为中断，用户重新连接后回到就绪。
- 客户端状态文件只保存游标、选中的会话与未确认命令的编号，不含对话内容。

## 审批规则

| 操作 | 默认 | 可以自动通过的方式 |
|---|---|---|
| 修改文件 | 每次询问 | 在本会话自动接受修改 |
| 沙箱外的命令 | 每次询问 | 内置的只读命令；用户保存的命令前缀 |
| MCP 与联网工具 | 每次询问 | 本会话内工具与参数完全相同；报错后重新询问 |

## 失败处理

| 情况 | 处理 |
|---|---|
| 服务中断 | 提示重新连接；重新连接后从保存的游标继续 |
| 模型没有做完就停下 | 显示一行“已提示它继续”；其余自动给模型的提示只说明现状，不显示 |
| 命令结果不明 | 用原编号查询，不重新执行 |
| 差异无法读取或摘要不符 | 不能批准，只能拒绝 |
| 一轮失败 | 显示原因与处理办法，按 F1 看详细说明 |
| MCP 服务没有启动 | 状态栏提示，按 F1 看原因 |
| 依赖缺失或损坏 | 提示运行 `uv tool upgrade --reinstall harnessix`，按原来的来源重装；`uv tool install harnessix` 会从 PyPI 装回旧核心 |

模型服务的错误显示固定的中文说明，不回显服务返回的内容。

## 安全

- 首次在一个目录中使用时要求用户确认信任。
- 工具输出中的终端控制字符在显示之前去除。
- 命令是否只读只按文字判断，无法确定时交给用户；Windows 上按 PowerShell 的语法判断。

## 测试

- [`tests/product_ui/test_controller.py`](../../tests/product_ui/test_controller.py)、[`tests/product_ui/test_controller_interactions.py`](../../tests/product_ui/test_controller_interactions.py)：控制与审批。
- [`tests/product_ui/test_recoverable_session.py`](../../tests/product_ui/test_recoverable_session.py)：断线、重复与恢复。
- [`tests/product_ui/test_app.py`](../../tests/product_ui/test_app.py)：真实按键与显示。
- [`tests/product_ui/test_stdio_product.py`](../../tests/product_ui/test_stdio_product.py)：启动真实的服务进程。

## 源码阅读顺序

1. [`cli.py`](../../src/harnessix/product_ui/cli.py)：`_open_interface`
2. [`controller.py`](../../src/harnessix/product_ui/controller.py)、[`session.py`](../../src/harnessix/product_ui/session.py)
3. [`projection.py`](../../src/harnessix/product_ui/projection.py)、[`rendering.py`](../../src/harnessix/product_ui/rendering.py)
4. [`interactions.py`](../../src/harnessix/product_ui/interactions.py)、[`approval_automation.py`](../../src/harnessix/product_ui/approval_automation.py)

## 限制

- 一个工作区同时只能打开一个界面。
- 费用按官方价格估算，只包括已核对的模型，不是账单。
- 实时预览在断线期间不能补看，完成后的内容不受影响。
