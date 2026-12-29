---
doc_type: governance-index
status: current
version: 154
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - documentation
related_adrs:
  - docs/adr/0077-versioned-documentation-contract-and-gates.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/governance/test_documentation_policy.py
supersedes: []
---

# Harnessix Code 文档中心

## 1. 从哪里开始

| 你想做什么 | 先读 |
|---|---|
| 安装并完成第一个任务 | [Beta 快速上手](operations/beta-quickstart.md) |
| 日常使用 | [用户手册](operations/user-manual.md) |
| 从 0.10.0b65 或更早的版本升级 | [升级说明](operations/upgrade-and-rollback.md) |
| 了解产品的范围 | [产品章程](product-charter.md)、[路线图](roadmap.md) |
| 理解现在的实现 | [总体架构](architecture.md)，再按[源码阅读地图](guides/source-reading-map.md)阅读 |
| 修改代码 | [编码规范](governance/coding-standard.md)、[测试与评测规范](testing-and-evals.md) |
| 发布新版本 | [发布流程](operations/release.md) |

Harnessix 目前是预览版，不是正式商用版本。Agent 的核心使用 dcode，任务、检查点、审批与观测由 AgentWeft 提供，见
[ADR 0214](adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md)。

## 2. 使用与运维

| 主题 | 文档 |
|---|---|
| 安装 | [安装与制品](operations/installation.md)、[平台与运行环境](operations/platforms.md) |
| 配置 | [配置参考](operations/configuration.md)、[自托管模型](operations/self-hosted-models.md)、[K100 本地模型](operations/local-model-k100.md) |
| 扩展 | [使用 MCP](operations/mcp.md)、[使用 Skills](operations/skills.md) |
| 出现问题时 | [故障恢复](operations/recovery.md)、[诊断](operations/diagnostics.md) |
| 整体部署 | [部署与运维](deployment.md) |
| 验证模型接入 | [模型冒烟](model-smoke.md) |
| 评测 | [评测接入](operations/evaluation-integrations.md)、[黄金评测集](operations/golden-eval-set.md) |

## 3. 当前事实源

下面的文档描述现在的代码；与代码不一致时以代码和测试为准，并立即改正文档。

| 主题 | 文档 |
|---|---|
| 系统结构 | [总体架构](architecture.md) |
| 安全 | [威胁模型](threat-model.md) |
| 自研与复用的边界 | [自研与复用边界](build-vs-buy.md) |
| 质量 | [测试与评测规范](testing-and-evals.md) |

各模块的设计：

| 模块 | 职责 |
|---|---|
| [coding](modules/coding.md) | 编程 Agent：提示词、工具、审批规则、MCP、Skill，以及对 dcode 的补充 |
| [host](modules/host.md) | 会话、任务执行、审批、检查点与内嵌数据库 |
| [sandbox](modules/sandbox.md) | 命令的读写范围与系统沙箱 |
| [models](modules/models.md) | 模型连接、代理、错误与用量 |
| [app-server](modules/app-server.md) | 协议服务与无人值守客户端 |
| [protocol](modules/protocol.md) | 公开合同与编码 |
| [sdk](modules/sdk.md) | Python 客户端 |
| [product-ui](modules/product-ui.md) | 终端界面与命令行 |
| [product-config](modules/product-config.md) | 产品配置与执行配置 |
| [product-runtime](modules/product-runtime.md) | 启动前检查与组装 |
| [product-state](modules/product-state.md) | 状态目录、备份与恢复 |
| [observability](modules/observability.md) | 观测 |
| [smoke](modules/smoke.md) | 模型冒烟 |
| [domain](modules/domain.md) | 共用的基础类型 |

源码、文档与测试的对应关系见[追踪矩阵](governance/documentation-traceability.md)。

## 4. 决策与研究

- [ADR 索引](adr/README.md)：为什么这样选择，以及哪些决策仍在起作用；
- [源码研究索引](research/README.md)、[研究计划](research-plan.md)：参考项目的冻结证据，不是产品合同；
- [验证证据索引](validation/README.md)：特定版本、环境与输入下的结果，不能外推。

## 5. 治理

[治理入口](governance/README.md)列出全部规范、自动检查与模板。

文档状态：`current` 与标注的代码版本一致；`draft`、`reviewing` 尚未完成评审；`historical` 只描述历史；`superseded` 已被取代；
`deprecated` 停止使用。

## 6. 历史资料

以下文档描述旧核心或更早的实现，只用来了解来历，不能作为当前行为的依据。其中的源码在 `maintenance/0.10` 分支。

| 版本 | 资料 |
|---|---|
| 0.1 | [Worker 与 PostgreSQL](m1-worker-postgresql.md)、[可观测性](m1-observability.md)、[Action Contract](action-contract.md)、[Action 生命周期](action-lifecycle.md)、[Action Plane](subsystems/action-plane.md)、[归档手册](operations/legacy-action-archive.md) |
| 0.3～0.4 | [Agent Runtime Kernel](m03-runtime-kernel.md)、[Model Runtime](m04-model-runtime.md) |
| 0.5 | [Coding Tool Runtime](m05-coding-tools.md)、[完整历史](m05-coding-tools-milestone-history.md) |
| 0.6 | [Context 与会话](m06-context-and-sessions.md)、[窗口规划](compaction-window-planning.md)、[压缩运行时](compaction-runtime-and-windows.md)、[摘要账本](compaction-attempt-ledger.md)、[Thread 生命周期](thread-lifecycle.md)、[重试与切换](turn-retry-and-provider-switch.md) |
| 0.7～0.8 | [可信执行与交付](m07-trusted-execution-and-delivery.md)、[产品运行时与扩展](m08-product-runtime-and-extensions.md)、[完整历史](m08-product-runtime-and-extensions-milestone-history.md) |
| 0.9 | [可维护性治理](m09-code-maintainability.md)、[首发范围收敛](changes/m09-to-v1-release-scope-convergence.md)、[单人先导](operations/pilot-beta.md)、[真实 Provider 基线](operations/provider-suite-baseline.md) |
| 汇总 | [测试](testing-and-evals-milestone-history.md)、[部署](deployment-milestone-history.md)、[README](readme-milestone-history.md) |

[`docs/changes/`](changes/) 保存各次重大变更当时的设计。
