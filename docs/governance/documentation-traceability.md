---
doc_type: governance
status: current
version: 82
code_revision: e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1
owners:
  - core
modules:
  - documentation
related_adrs:
  - docs/adr/0077-versioned-documentation-contract-and-gates.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/governance/test_documentation_policy.py
  - tests/governance/test_generated_specs.py
supersedes: []
---

# Harnessix Code 文档、源码与测试追踪矩阵

## 1. 目标

每个源码包都有一份说明当前行为的文档和一组测试；从任何一方都能找到另外两方。文档与代码不一致时，以代码和测试为准，并
立即改正文档。

## 2. 系统级资料

| 关注点 | 当前事实 | 决策与研究 |
|---|---|---|
| 产品边界 | [产品章程](../product-charter.md)、[路线图](../roadmap.md) | [ADR 0005](../adr/0005-evolve-to-harnessix-code.md) |
| 总体架构 | [总体架构](../architecture.md)、[源码阅读地图](../guides/source-reading-map.md) | [ADR 0214](../adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md) |
| 安全 | [威胁模型](../threat-model.md)、[沙箱](../modules/sandbox.md) | [研究索引](../research/README.md) |
| 观测 | [观测](../modules/observability.md) | 同上 |
| 测试与评测 | [测试与评测规范](../testing-and-evals.md)、[验证证据](../validation/README.md) | 同上 |
| 部署与运维 | [部署](../deployment.md)、[安装](../operations/installation.md)、[配置](../operations/configuration.md)、[恢复](../operations/recovery.md)、[诊断](../operations/diagnostics.md) | 同上 |
| 编码与文档规范 | [编码规范](coding-standard.md)、[文档规范](documentation-standard.md) | [ADR 0077](../adr/0077-versioned-documentation-contract-and-gates.md) |

## 3. 源码包

| 源码包 | 职责 | 文档 | 测试 |
|---|---|---|---|
| [app_server](../../src/harnessix/app_server/) | 协议服务 | [app-server.md](../modules/app-server.md) | [tests/app_server](../../tests/app_server/) |
| [coding](../../src/harnessix/coding/) | 编程 Agent | [coding.md](../modules/coding.md) | [tests/coding](../../tests/coding/) |
| [domain](../../src/harnessix/domain/) | 基础类型 | [domain.md](../modules/domain.md) | [tests/unit](../../tests/unit/) |
| [host](../../src/harnessix/host/) | 会话、任务执行与数据库 | [host.md](../modules/host.md) | [tests/host](../../tests/host/) |
| [models](../../src/harnessix/models/) | 模型连接 | [models.md](../modules/models.md) | [tests/models](../../tests/models/) |
| [product_config](../../src/harnessix/product_config/) | 配置文件与执行配置 | [product-config.md](../modules/product-config.md) | [tests/product_config](../../tests/product_config/) |
| [product_runtime](../../src/harnessix/product_runtime/) | 启动前检查与组装 | [product-runtime.md](../modules/product-runtime.md) | [tests/product_runtime](../../tests/product_runtime/) |
| [product_state](../../src/harnessix/product_state/) | 状态目录、备份与恢复 | [product-state.md](../modules/product-state.md) | [tests/product_state](../../tests/product_state/) |
| [product_ui](../../src/harnessix/product_ui/) | 终端界面 | [product-ui.md](../modules/product-ui.md) | [tests/product_ui](../../tests/product_ui/) |
| [protocol](../../src/harnessix/protocol/) | 公开合同与编码 | [protocol.md](../modules/protocol.md) | [tests/protocol](../../tests/protocol/) |
| [sandbox](../../src/harnessix/sandbox/) | 命令的读写范围 | [sandbox.md](../modules/sandbox.md) | [tests/coding](../../tests/coding/) |
| [sdk](../../src/harnessix/sdk/) | 协议客户端 | [sdk.md](../modules/sdk.md) | [tests/app_server](../../tests/app_server/) |
| [smoke](../../src/harnessix/smoke/) | 用真实模型检查安装 | [smoke.md](../modules/smoke.md) | [tests/smoke](../../tests/smoke/) |

不随产品发布的代码：

| 目录 | 职责 | 文档 | 测试 |
|---|---|---|---|
| [benchmarks](../../benchmarks/) | 工程题与多语言评测 | [测试与评测规范](../testing-and-evals.md) | [tests/evaluation](../../tests/evaluation/) |
| [integrations](../../integrations/) | Harbor 等外部评测的接入 | [评测接入](../operations/evaluation-integrations.md) | [tests/integrations](../../tests/integrations/) |

## 4. 根级模块

| 源码 | 职责 | 文档 |
|---|---|---|
| [__init__.py](../../src/harnessix/__init__.py) | 公开名称 | [总体架构](../architecture.md) |
| [__main__.py](../../src/harnessix/__main__.py) | `python -m harnessix` | [协议服务](../modules/app-server.md) |
| [cli.py](../../src/harnessix/cli.py)、[exec_cli.py](../../src/harnessix/exec_cli.py) | 命令行入口 | [终端界面](../modules/product-ui.md) |
| [agent_cli.py](../../src/harnessix/agent_cli.py) | 无人值守客户端 | [协议服务](../modules/app-server.md) |
| [licensing.py](../../src/harnessix/licensing.py) | 许可信息 | [产品章程](../product-charter.md) |

## 5. 完整的标准

一份模块文档满足以下条件才算完整：

1. 状态为 `current`，写明职责与不负责的内容；
2. 有架构图，以及主要流程的时序图或状态图；
3. 写明接口、失败处理、安全边界与限制；
4. 链接到源码与测试，链接有效；
5. 没有把计划写成已有的功能。

历史设计、已删除模块的决策与验证证据保留在 `docs/adr`、`docs/changes`、`docs/research` 与 `docs/validation` 中，只用于追溯，
不代表当前行为。
