---
doc_type: source-reading-guide
status: current
version: 21
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - documentation
  - coding
  - host
  - app_server
  - product_runtime
  - product_ui
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/host/test_turns.py
  - tests/app_server/test_server.py
  - tests/product_ui/test_stdio_product.py
supersedes: []
---

# Harnessix Code 源码阅读地图

先读 [总体架构](../architecture.md)，再按问题选择下面的一条路线。每条路线从入口开始，最后一项是最能说明行为的测试。

## 1. 目录

```text
src/harnessix/
├── cli.py, exec_cli.py, agent_cli.py   # 命令行入口与无人值守客户端
├── product_ui/                         # 终端界面
├── sdk/, protocol/, app_server/        # 客户端、公开合同、协议服务
├── product_runtime/                    # 启动前检查与组装
├── host/                               # 会话、任务执行、内嵌数据库
├── coding/                             # 编程 Agent（dcode 加上产品的约束）
├── sandbox/                            # 命令能读写什么
├── product_config/, product_state/     # 配置；状态目录、备份与恢复
├── models/, smoke/, domain/            # 模型连接、安装检查、基础类型
└── licensing.py
benchmarks/                             # 评测，不随产品发布
integrations/                           # Harbor 等外部评测的接入
```

测试目录与源码包同名。

## 2. 启动

1. [`src/harnessix/cli.py`](../../src/harnessix/cli.py)：子命令分派。
2. [`src/harnessix/product_ui/cli.py`](../../src/harnessix/product_ui/cli.py)：确定工作区、配置与状态目录，启动服务子进程。
3. [`src/harnessix/product_runtime/cli.py`](../../src/harnessix/product_runtime/cli.py)、[`src/harnessix/product_runtime/server.py`](../../src/harnessix/product_runtime/server.py)：预检、独占目录、组装。
4. [`src/harnessix/product_runtime/preflight.py`](../../src/harnessix/product_runtime/preflight.py)：每一项检查。
5. [`tests/product_runtime/test_agent_server_process.py`](../../tests/product_runtime/test_agent_server_process.py)：真实子进程。

## 3. 一轮对话从提交到结束

1. [`src/harnessix/protocol/contracts.py`](../../src/harnessix/protocol/contracts.py)、[`src/harnessix/app_server/server.py`](../../src/harnessix/app_server/server.py)：请求与分派。
2. [`src/harnessix/app_server/service.py`](../../src/harnessix/app_server/service.py)：`start_turn` 登记并提交。
3. [`src/harnessix/host/store.py`](../../src/harnessix/host/store.py)、[`src/harnessix/host/engine.py`](../../src/harnessix/host/engine.py)：一轮对应一个 AgentWeft 任务。
4. [`src/harnessix/coding/agent.py`](../../src/harnessix/coding/agent.py)：`CodingAgent` 组装 dcode 与四个中间件。
5. [`src/harnessix/coding/transcript.py`](../../src/harnessix/coding/transcript.py)、[`src/harnessix/host/timeline.py`](../../src/harnessix/host/timeline.py)：事件怎样写入与转换。
6. [`tests/host/test_turns.py`](../../tests/host/test_turns.py)。

## 4. 审批与修改文件

1. [`src/harnessix/coding/actions.py`](../../src/harnessix/coding/actions.py)：每个工具是否需要审批。
2. [`src/harnessix/coding/supervision.py`](../../src/harnessix/coding/supervision.py)：`ToolSupervision._edit` 与 `_ask`。
3. [`src/harnessix/coding/desk.py`](../../src/harnessix/coding/desk.py)：等待用户的决定。
4. [`src/harnessix/product_ui/approval_rules.py`](../../src/harnessix/product_ui/approval_rules.py)、[`src/harnessix/product_ui/command_rules.py`](../../src/harnessix/product_ui/command_rules.py)：界面中的自动批准规则。
5. [`src/harnessix/coding/undo.py`](../../src/harnessix/coding/undo.py)：撤销。

## 5. 中断与恢复

1. [`src/harnessix/host/postgres.py`](../../src/harnessix/host/postgres.py)：宿主被强行结束时，守护进程停止数据库。
2. [`src/harnessix/host/engine.py`](../../src/harnessix/host/engine.py)：`running_engine` 接管没有结束的任务。
3. [`src/harnessix/coding/supervision.py`](../../src/harnessix/coding/supervision.py)：`_execute` 先登记再执行，已经开始的调用不重做。
4. [`scripts/host_benchmark.py`](../../scripts/host_benchmark.py)：`restarts` 场景。

## 6. 沙箱

1. [`src/harnessix/sandbox/confinement.py`](../../src/harnessix/sandbox/confinement.py)：`Boundary`、`seatbelt`、`bubblewrap`。
2. [`src/harnessix/coding/machine.py`](../../src/harnessix/coding/machine.py)：文件工具与命令使用同一个范围。
3. [`src/harnessix/host/workplace.py`](../../src/harnessix/host/workplace.py)：执行配置怎样变成范围。
4. [`tests/coding/test_confinement.py`](../../tests/coding/test_confinement.py)：越界与逃逸的攻击用例。

## 7. 模型连接

1. [`src/harnessix/host/models.py`](../../src/harnessix/host/models.py)：配置到模型。
2. [`src/harnessix/coding/chat.py`](../../src/harnessix/coding/chat.py)：预览、重试、参数修复；[`src/harnessix/coding/compatible_chat.py`](../../src/harnessix/coding/compatible_chat.py)：各家的思考参数。
3. [`src/harnessix/models/silence.py`](../../src/harnessix/models/silence.py)：静默时限。
4. [`tests/coding/test_chat.py`](../../tests/coding/test_chat.py)。

## 8. 界面

1. [`src/harnessix/product_ui/app.py`](../../src/harnessix/product_ui/app.py)、[`src/harnessix/product_ui/controller.py`](../../src/harnessix/product_ui/controller.py)：界面只产生意图，控制器负责请求。
2. [`src/harnessix/product_ui/session.py`](../../src/harnessix/product_ui/session.py)、[`src/harnessix/product_ui/projection.py`](../../src/harnessix/product_ui/projection.py)：由事件得出界面状态，断线后继续。
3. [`tests/product_ui/test_stdio_product.py`](../../tests/product_ui/test_stdio_product.py)、[`tests/product_ui/test_tui_recovery.py`](../../tests/product_ui/test_tui_recovery.py)。

## 9. 评测

1. [`benchmarks/engineering/suite.py`](../../benchmarks/engineering/suite.py)：10 道工程题。
2. [`benchmarks/multilingual/suite.py`](../../benchmarks/multilingual/suite.py)：多语言真实仓库题，新旧版本配对。
3. [`benchmarks/steps.py`](../../benchmarks/steps.py)：由事件得出逐步记录。

## 10. 按问题查找

| 问题 | 从这里开始 |
|---|---|
| 重复发送请求为什么没有创建两轮 | `AgentApplicationService._start` |
| 模型没做完就停下怎么办 | `coding/continuing.py` |
| 为什么 7 天前的一轮不能分叉 | `host/retention.py` |
| 命令为什么看不到某个环境变量 | `sandbox/confinement.py` 的 `_INHERITED` |
| 上下文什么时候压缩 | `ProductStartup.context_tokens` |
| 错误码属于哪一类 | `domain/errors.py` 的 `failure_category` |
