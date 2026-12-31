---
doc_type: product-charter
status: current
version: 8
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - product
  - documentation
related_adrs:
  - docs/adr/0005-evolve-to-harnessix-code.md
  - docs/adr/0062-local-first-v1-commercial-boundary.md
  - docs/adr/0063-windows-v1-platform-support.md
  - docs/adr/0064-agpl-and-commercial-dual-licensing.md
  - docs/adr/0081-single-coding-agent-product-boundary.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/governance/test_repository_policy.py
supersedes: []
---

# Harnessix Code 产品章程

## 1. 产品定义

**Harnessix Code** 是面向真实软件工程任务的生产级 Coding Agent：本地优先、模型无关、安全可控、可恢复、可审计、可评测、可扩展。Agent 核心采用开源的 dcode，任务的持久化、恢复、观测与评测采用 AgentWeft；界面、协议、SDK、审批规则、沙箱策略和会话数据管理由 Harnessix 独立设计和实现。选择这一结构的原因见 [ADR 0214](adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md)。

它面向真实软件仓库完成理解、规划、修改、命令执行、验证、审查和结果交付，并把模型推理、上下文管理、工具执行、权限审批、会话恢复和副作用治理纳入同一个可观测、可测试的运行时。1.0不是POC、功能演示或仅供二次开发的Runtime库，而是能够正式安装、升级、诊断和长期使用的商业版本。

仓库名、Python 包名和 CLI 命令继续使用 `Harnessix` / `harnessix`。原有的 Action HTTP/Worker 产品已经退役。它对副作用的要求仍然有效：有副作用的操作先登记再执行，中断后不重复执行，由 Agent 先检查现状再继续。

## 2. 目标用户

第一阶段目标用户是：

- 希望在macOS本地代码仓库中长期使用可控Coding Agent的独立开发者；
- 需要接入不同模型供应商，又不希望业务绑定单一模型 SDK 的团队；
- 对命令执行、文件写入、网络访问和外部系统副作用有审计与审批要求的工程团队；
- 需要研究和扩展 Agent Loop、Context、Tool、Sandbox、MCP、Skills 的 Agent 工程师。

## 3. 1.0产品形态与规模边界

1.0采用以下约束：

- 本地优先，首版本交付macOS、Linux和Windows（2026-11-10用户决定）；Beta先在macOS和Linux开放，Windows须在1.0前完成同等验收；Windows上的命令不加沙箱、逐条批准；
- 提供CLI/TUI、无界面的App Server和Python Agent SDK；
- 单个 Workspace 对应一个明确的文件系统边界；
- 支持交互式会话和一次性 Headless 任务；
- 保留OpenAI-compatible与Anthropic两类Adapter和统一契约；正式模型支持按有限认证白名单，首发至少一份真实配置认证；
- 支持读取、搜索、通用进程、多文件事务修改、Shell、Git、测试、Checkpoint和Rollback闭环；
- 支持持久会话、恢复、取消、审批和上下文压缩；
- 支持本机stdio MCP（用户逐个信任，工具调用走审批）、项目指令和Skills；Hooks不在1.0范围（2026-11-10用户决定）；远端HTTP MCP及OAuth进入1.1+；
- 支持Host安全级别与至少一种Container隔离执行后端；
- 高风险文件、进程、Git和外部副作用由统一的审批规则与副作用登记治理；首发Git交付止于本地审查/Commit，公网Push由用户在Agent外执行。
- 首发采用统一Wheel通道、有限的macOS、Linux、Windows版本/架构、手动停机升级和同机同用户数据库/Key备份；多安装器、自动更新和跨机Key迁移不作为发布前置条件。

当前范围、逐项处置和六个发布工作包以[首发范围收敛计划](changes/m09-to-v1-release-scope-convergence.md)为准；[ADR 0106](adr/0106-v1-release-scope-and-risk-based-gates.md)保留原范围决策。延期能力不能以实验性名义继续开放已知危险入口。

2026-10-09曾把Linux/Windows交付移出首发；2026-11-10用户决定产品化须三平台全面支持，R4/R5/R6恢复按三平台矩阵执行，见[路线图](roadmap.md)第12节。已实现的跨平台代码和历史测试继续沿用，历史验收证据不自动继承到新候选。
当前最高优先为BETA-001真实登录密码整改与测试验收的完整任务闭环，其次为macOS安装交付及其余R3/R4收口；不把R3/R4整体关闭或R4原生组件完成设为BETA-001启动前置。
Mac支持资格按具体OS/CPU架构的原生证据逐项核定，不默认覆盖Intel与Apple Silicon。R3原完整20 Trial及原评分/限制、Mac安全/恢复和Beta真实业务验收等非平台门槛不变；当前R4未完成，商业发布仍为**NO-GO**。

1.0面向大量相互独立的macOS本地终端实例，规模能力体现为发行物可重复安装、兼容升级、稳定运行、故障恢复、问题诊断和质量回归，不表示集中式多租户SaaS。原Windows原生Workspace、Git、Process、CLI与WSL2的支持边界作为历史决策保留，不构成当前交付承诺。IDE、Web、远程Sandbox、云任务、多租户控制面和大规模分布式调度进入1.x候选范围，但核心协议和执行端口不得阻断后续演进。原产品与平台边界见[ADR 0062](adr/0062-local-first-v1-commercial-boundary.md)和[ADR 0063](adr/0063-windows-v1-platform-support.md)。

## 4. 核心价值

### 4.1 完整 Coding Agent 闭环

Harnessix Code 必须能够独立完成：

```text
理解请求 → 探索仓库 → 制定或调整计划 → 调用工具
→ 修改代码 → 运行验证 → 根据结果继续迭代 → 交付变更摘要
```

Agent 循环使用 dcode，任务的持久化与恢复使用 AgentWeft（[ADR 0214](adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md)）；审批规则、沙箱范围与公开协议由 Harnessix 自己决定，不受上游变化影响。

### 4.2 生产级执行安全

对文件写入、Shell、网络访问和外部系统操作进行分级处理：

- 只读操作走低开销执行路径，但仍保留结构化事件；
- Workspace 内写操作必须可生成 Diff、可审批、可取消；
- Shell 具备超时、输出限制、进程树终止和资源清理；
- 外部不可逆操作须经用户审批，执行前先登记，记录持久保存；
- 不确定副作用不得盲目重试，必须进入显式对账流程。

### 4.3 可恢复、可解释、可评测

- Thread、Turn、Item 和运行事件可持久化；
- 进程退出后能够恢复到明确状态；
- Context 的来源、裁剪和压缩结果可检查；
- Tool Call、审批、执行结果和最终代码 Diff 可追踪；
- 通过确定性 Fake Provider、Transcript Replay 和真实仓库 Eval 防止回归。

### 4.4 Provider 与客户端解耦

- Agent Runtime 面向统一模型事件，而不是供应商原始响应；
- App Server 面向版本化协议，而不是绑定某个 CLI/TUI；
- Provider、Tool、Sandbox、Session Store 和扩展机制均通过稳定端口接入。

## 5. 明确不做

1.0不做以下事情：

- 不复制通用工作流引擎；
- 不以复杂多 Agent 拓扑代替可靠的单 Agent Loop；
- 不把 RAG、向量数据库或长期记忆作为 Coding Agent 的默认前提；
- 不追求一次支持所有模型、IDE 和操作系统；
- 不在1.0同时建设远程执行、多租户、计费和分布式调度控制面；
- 不把 Prompt 中的文字约束冒充真正的权限隔离；
- 不承诺任意外部系统上的 Exactly Once；
- 不直接复制参考项目实现代码；任何代码复用必须满足许可证和归属要求，研究记录固定版本、来源和独立架构决策。

社区版按照`AGPL-3.0-only`发布，版权所有者保留独立商业授权能力。代码许可证不授予项目名称和Logo的品牌权利；历史MIT版本、贡献权利链、商业授权和第三方通知分别由仓库治理文件约束，见[ADR 0064](adr/0064-agpl-and-commercial-dual-licensing.md)。

## 6. 产品成功标准

Harnessix Code 1.0 必须满足：

1. 能在非示例仓库中完成“理解—规划—多文件修改—执行—测试—审查—Git交付”的闭环；
2. 支持交互式与 Headless 两种运行方式；
3. 保留至少两个Provider Adapter家族的统一契约；至少一份线上配置通过正式认证，其余不宣称商用模型支持；
4. 支持会话恢复、用户取消、Tool 超时和上下文压缩；
5. 具备Workspace边界、通用进程监督、命令审批、网络策略、Secret最小化注入和至少一种隔离执行后端；
6. 支持本机stdio MCP（用户逐个信任，工具调用走审批）、项目指令和Skills；Hooks不在1.0范围；
7. 有稳定、版本化的 App Server 协议；
8. 有单元、契约、集成、端到端、故障注入和真实仓库 Eval；
9. 提供按macOS、Linux、Windows版本/架构验收的原生核心流程、统一安装、当前认证候选升级、同机备份恢复、卸载、配置、诊断和安全文档；
10. 提供用户数据导出、删除、保留及诊断脱敏能力；
11. 使用既有固定Task Pack达到运行前冻结的真实质量门槛；报告Usage、时延、人工干预及显式适用的估算费用，未知不能报零；
12. 复用仍适用的已关闭Soak，补受影响故障/安全回归；小批真实Beta和同一候选完整必要门禁通过。

## 7. 项目能力摘要

项目完成后应能够被准确描述为：

> 基于开源 Agent 核心 dcode 与 AgentWeft 框架实现的本机 Coding Agent 产品：独立设计并实现终端界面、会话协议与 SDK、权限审批、命令沙箱策略、会话管理和备份恢复；有副作用的操作先登记再执行，中断后不重复执行；质量由自动化测试和预先冻结计划的对比评测把关。

这一定义说明了产品的完整能力，也区分了复用的部分和 Harnessix 自己实现的部分。

## 附：许可证提示的源码说明（2026-11-29）

[`licensing.py`](../src/harnessix/licensing.py)补全了文档字符串，`harnessix license`的输出与本文第5节的许可边界不变。
