---
doc_type: governance-index
status: current
version: 39
code_revision: ffdc6415dbc4d648b730556e06ad3ebc4d5bcedd
owners:
  - core
modules:
  - documentation
  - architecture
related_adrs: []
related_tests:
  - tests/governance/test_documentation_policy.py
supersedes: []
---

# Harnessix Code 架构决策记录索引

## 1. 文档定位

本目录保存长期架构决策的背景、候选方案、选择和后果。ADR回答“为什么这样选择”，不替代当前模块设计、
外部契约或运维手册。判断当前源码行为时，应从本页“当前事实源”进入对应模块设计，再用ADR追溯决策原因。

截至标注代码版本，共有97份编号ADR，均已接受。DOC-1.5迁移保持前76份决策正文不变，只增加标准元数据、可解析状态、
迁移前最近维护的代码版本和源码测试责任域；ADR 0077～0091继续定义文档门禁、可恢复终端产品、Preflight/原生只读端口、默认Trusted Action组合、单一Coding Agent产品边界、多仓库Eval Suite、不可变Task Pack和可恢复Suite Runner、版本化工程数据集、正式Task Pack Case Adapter、确定性完整离线Suite组合、受控真实Provider完整Suite、本地Agent传输生命周期、共库Plan-first维护与备份恢复，以及Action Owner Fence和有界Reconcile边界。

## 2. 状态语义

| YAML状态 | ADR语义 | 使用规则 |
|---|---|---|
| `current` | 决策已接受且没有被后续ADR整体取代 | 可作为设计理由；当前行为仍以模块设计和契约为准 |
| `reviewing` | 提议仍在评审 | 不得作为已实现能力依据 |
| `superseded` | 后续ADR明确整体取代本决策 | 保留历史并双向登记取代关系 |
| `deprecated` | 决策保留兼容背景但禁止新实现采用 | 新增实现不得继续依赖 |

当前94份已接受ADR没有发现被后续ADR**整体**取代的记录；ADR 0092已随0.9.3d三平台正式负载验收接受；当前发布仍要求对应Revision的新证据。ADR 0005的macOS/Linux平台条款由
ADR 0063扩展到Windows，但其本地优先产品方向仍有效，因此两者均保持`current`；后续若发生整体取代，必须
同时更新旧ADR的YAML状态、新ADR的`supersedes`和本索引。

## 3. 决策到实现的阅读路径

```mermaid
flowchart LR
    Need[需求与约束] --> Research[冻结源码研究]
    Research --> ADR[ADR决策理由]
    ADR --> Change[历史变更设计]
    Change --> Module[现行模块设计]
    Module --> Source[源码与合同]
    Source --> Test[测试与验证证据]
```

ADR中的版本号、阶段状态和测试数字只对应当时决策背景。现行结构、失败语义、未实现范围和测试入口以
[文档中心](../README.md)、[总体架构](../architecture.md)与[追踪矩阵](../governance/documentation-traceability.md)为准。

## 4. 决策目录

### 4.1 基础架构与产品方向

当前事实源：[产品章程](../product-charter.md)、[总体架构](../architecture.md)、[自研与复用边界](../build-vs-buy.md)。

| 编号 | 决策 | 状态说明 |
|---|---|---|
| 0001 | [采用 Python-first Runtime](0001-python-first-runtime.md) | 接受 |
| 0002 | [将 `UNKNOWN` 作为一等结果](0002-unknown-first-class.md) | 接受 |
| 0003 | [使用 Journal 状态实现持久化 Worker Queue](0003-database-backed-worker-queue.md) | 接受 |
| 0004 | [在 Action 快照中持久化 W3C Trace Context](0004-durable-trace-context.md) | 接受 |
| 0005 | [将 Harnessix 演进为 Harnessix Code](0005-evolve-to-harnessix-code.md) | 接受；平台范围由ADR 0063扩展 |

### 4.2 Agent Kernel、Session与公共边界

当前事实源：[Agent](../modules/agent.md)、[Session](../modules/session.md)、[Protocol](../modules/protocol.md)、[Observability](../modules/observability.md)。

| 编号 | 决策 | 状态说明 |
|---|---|---|
| 0006 | [采用 Thread、Turn、Item 与 AgentEvent 领域模型](0006-thread-turn-item-event-model.md) | 接受 |
| 0007 | [采用持久边界驱动的 Agent Loop 与分层取消](0007-agent-loop-and-cancellation.md) | 接受 |
| 0008 | [采用模型无关的流式 Provider Event](0008-provider-event-model.md) | 接受 |
| 0009 | [App Server v1 使用标准 JSON-RPC 2.0 与 stdio JSONL](0009-app-server-protocol.md) | 接受 |
| 0010 | [SQLite Event Log、事务投影与保守恢复](0010-session-store-and-recovery.md) | 接受 |
| 0011 | [0.3 Kernel 使用进程内宿主与初始聚合投影](0011-kernel-host-and-initial-projection.md) | 接受 |
| 0012 | [持久审批检查点与显式继续](0012-durable-approval-checkpoint.md) | 接受 |
| 0013 | [Kernel 语义契约、诊断与存储验收](0013-kernel-contracts-and-telemetry.md) | 接受 |

### 4.3 Model Runtime、用量、成本与Smoke

当前事实源：[Models](../modules/models.md)、[Smoke](../modules/smoke.md)、[Session](../modules/session.md)。

| 编号 | 决策 | 状态说明 |
|---|---|---|
| 0014 | [首个 OpenAI-compatible Provider](0014-openai-compatible-provider.md) | 接受 |
| 0015 | [第二类 Provider 与用量演进边界](0015-anthropic-provider.md) | 接受 |
| 0016 | [模型尝试账本与累计用量事实](0016-model-attempt-ledger.md) | 接受 |
| 0017 | [实际 SDK 的尝试与用量映射](0017-provider-attempt-usage.md) | 接受 |
| 0018 | [版本化 Token 价格与可重算成本报告](0018-versioned-token-cost.md) | 接受 |
| 0019 | [受控模型 Smoke 与白名单诊断](0019-controlled-model-smoke.md) | 接受 |
| 0020 | [响应计费元数据与尝试绑定](0020-observed-billing-context.md) | 接受 |
| 0021 | [并发 Session 初始化的 WAL 切换边界](0021-session-wal-initialization.md) | 接受 |
| 0183 | [sessions.db上的连接等锁最多60秒](0183-session-database-connections-wait-up-to-sixty-seconds-for-a-lock.md) | 评审中 |
| 0190 | [可读性门禁只校验策略，以整改后的状态为基线且规则只能收紧](0190-the-readability-gate-checks-the-policy-not-a-snapshot.md) | 评审中 |
| 0191 | [时点型文档可以引用历史上存在过的代码路径](0191-point-in-time-documents-may-reference-removed-code-paths.md) | 评审中 |
| 0192 | [未接入产品的功能移出主干，以标签归档](0192-parked-features-leave-main-and-stay-under-an-archive-tag.md) | 评审中 |
| 0193 | [公共词汇定义在domain包](0193-shared-vocabulary-lives-in-the-domain-package.md) | 评审中 |
| 0194 | [SQLite连接只有一个入口](0194-one-entry-point-for-sqlite-connections.md) | 评审中 |
| 0195 | [product_config里自成一体的功能簇收进子包](0195-product-config-clusters-become-sub-packages.md) | 评审中 |
| 0196 | [评测代码只保留工程任务包这一条链](0196-evaluation-code-keeps-only-the-engineering-task-pack-chain.md) | 评审中 |
| 0197 | [内核去掉受管副本Patch端口与六个没人打开的开关](0197-the-kernel-loses-the-managed-patch-ports-and-six-switches.md) | 评审中 |
| 0198 | [Thread模型与归约规则独立成包](0198-thread-model-and-reducers-become-their-own-package.md) | 评审中 |
| 0199 | [词汇模块只依赖词汇模块](0199-vocabulary-modules-import-only-vocabulary-modules.md) | 评审中 |
| 0200 | [beta阶段不兼容旧数据：当前格式冻结，旧数据只读拒绝并给出处理办法](0200-beta-drops-old-data-compatibility.md) | 评审中 |
| 0201 | [模型协议种类只在models包内登记](0201-provider-kinds-are-registered-only-in-the-models-package.md) | 评审中 |
| 0202 | [内核门面只做委托：按生命周期拆出协作者，行为开关收进一个选项对象](0202-kernel-facade-delegates-to-lifecycle-collaborators.md) | 评审中 |
| 0203 | [product_config按职责拆成四个包，包间依赖单向](0203-product-config-splits-into-four-packages.md) | 评审中 |
| 0204 | [选择性网络出口移出主干，合同形状保留](0204-selective-network-egress-leaves-main.md) | 评审中 |
| 0205 | [仓库Skill目录在原生沙箱内只读可见](0205-workspace-skills-stay-readable-inside-the-native-sandbox.md) | 评审中 |
| 0206 | [工作区保护名称只有一份定义](0206-protected-workspace-names-have-one-definition.md) | 评审中 |
| 0207 | [工具只经一个网关进入内核：直接层与受管层](0207-tools-enter-the-kernel-through-one-gateway.md) | 评审中 |
| 0209 | [MCP工具按需加载：会话开始只列名称，模型用tool_search加载要用的工具](0209-mcp-tools-load-on-demand.md) | 评审中 |
| 0210 | [Skill的两项读取工具走工具网关的直接层](0210-skill-tools-run-in-the-direct-tier.md) | 评审中 |
| 0211 | [环境变量文件在每个通道都只指`.env`与`.env.*`](0211-environment-files-are-env-and-env-dot-in-every-channel.md) | 评审中 |
| 0212 | [启动恢复遇到未知结果时结束那一轮，不让启动失败](0212-startup-recovery-ends-a-turn-with-an-unknown-result.md) | 评审中 |
| 0213 | [只读结果超过单个工具结果上限时只让那一次调用失败](0213-an-oversized-read-result-fails-only-that-call.md) | 评审中 |
| 0214 | [Agent 核心换成 dcode，运行底座换成 AgentWeft](0214-agent-core-is-dcode-on-the-agentweft-runtime.md) | 评审中 |
| 0022 | [百炼单次计价验收的证据边界](0022-bailian-price-validation.md) | 接受；真实计价证据仍待路线图0.9.6关闭 |

### 4.4 Coding Tool、Patch、Process与效果恢复

当前事实源：[Tools](../modules/tools.md)、[Artifacts](../modules/artifacts.md)、[Patches](../modules/patches.md)、[Processes](../modules/processes.md)。

| 编号 | 决策 | 状态说明 |
|---|---|---|
| 0023 | [工作区绑定与首批只读编码工具](0023-workspace-read-tools.md) | 接受 |
| 0024 | [有界搜索与 Artifact 归属拆片](0024-bounded-search-and-artifact-scope.md) | 接受 |
| 0025 | [可信工具执行作用域与旧端口兼容](0025-trusted-tool-execution-scope.md) | 接受 |
| 0026 | [同一 Session 事务发布有界 Artifact](0026-transactional-artifacts.md) | 接受 |
| 0027 | [先准备精确 Patch，再开放受控写入](0027-prepared-patch-and-write-admission.md) | 接受 |
| 0028 | [受管副本内的持久单文件 Patch 执行](0028-managed-patch-execution.md) | 接受 |
| 0029 | [受管 Patch 的调用绑定与 Agent 接入顺序](0029-managed-patch-agent-bridge.md) | 接受 |
| 0030 | [Kernel 写准入、持久审批与双账本恢复](0030-kernel-managed-patch-admission.md) | 接受 |
| 0031 | [多文件计划、部分效果与有界结构化 Diff](0031-patch-batches-and-structured-diff.md) | 接受 |
| 0032 | [整组事务预留与持久审批](0032-durable-batch-reservation-and-approval.md) | 接受 |
| 0033 | [整组一次性消费、部分效果与只核对恢复](0033-batch-consumption-and-effect-recovery.md) | 接受 |
| 0034 | [整组调用桥接与 Kernel 接入边界](0034-batch-call-bridge-and-kernel-integration.md) | 接受 |
| 0035 | [Kernel 整组审批、效果与跨账本恢复](0035-kernel-batch-approval-and-recovery.md) | 接受 |
| 0036 | [真实整组差异报告与归档准入](0036-batch-diff-documents-and-artifact-admission.md) | 接受 |
| 0037 | [整组差异报告的事务发布](0037-batch-diff-transaction-publication.md) | 接受 |
| 0038 | [受信宿主进程生命周期与有界捕获](0038-host-process-lifecycle.md) | 接受 |
| 0039 | [复用Action Plane的持久命令准入](0039-process-action-plane-admission.md) | 接受 |
| 0040 | [Agent进程调用的单一审批权威与恢复Saga](0040-agent-process-action-saga.md) | 接受 |
| 0041 | [Process输出Artifact契约与事务发布](0041-process-output-artifact.md) | 接受 |
| 0042 | [Process跨库恢复、等待取消与SDK闭环](0042-process-saga-recovery-and-cancellation.md) | 接受 |
| 0043 | [Git只读反馈与宿主测试Profile](0043-git-and-controlled-test-feedback.md) | 接受 |

### 4.5 Coding Eval、真实Campaign与交付

当前事实源：[Evals](../modules/evals.md)、[Delivery](../modules/delivery.md)、[测试与Eval规范](../testing-and-evals.md)。

| 编号 | 决策 | 状态说明 |
|---|---|---|
| 0044 | [Coding Eval任务、证据与确定性评分基线](0044-coding-eval-contract-and-grader.md) | 接受 |
| 0045 | [历史缺陷任务物化与宿主隐藏检查](0045-historical-eval-materialization-and-checks.md) | 接受 |
| 0046 | [历史任务的Agent Runtime、审批、Worker与评分编排](0046-historical-eval-runtime-orchestration.md) | 接受 |
| 0047 | [Coding Eval多试验计划与可重算证据](0047-coding-eval-campaign-evidence.md) | 接受 |
| 0048 | [受控真实Coding Eval Campaign执行](0048-controlled-real-eval-campaign-execution.md) | 接受 |
| 0049 | [版本化Coding Eval Token预算](0049-versioned-eval-token-budget.md) | 接受 |
| 0050 | [模型可纠正的工具参数校验反馈](0050-model-correctable-tool-validation.md) | 接受 |
| 0051 | [版本化公开Coding Eval最终回答契约](0051-versioned-eval-final-answer-contract.md) | 接受 |
| 0052 | [Coding Eval受控变更包与显式合入](0052-controlled-eval-change-delivery.md) | 接受 |
| 0053 | [Tool有界并发与统一错误分类](0053-tool-concurrency-and-error-taxonomy.md) | 接受 |
| 0082 | [采用计划先行的多仓库Eval Suite与脱敏Transcript证据](0082-multi-repository-eval-suite-and-transcript-evidence.md) | 接受；0.9.2a～e及总项已关闭 |
| 0083 | [采用内置不可变Coding Eval Task Pack与固定无网检查Profile](0083-built-in-immutable-coding-eval-task-pack.md) | 接受；0.9.2b已由CI 35461708961验收并关闭 |
| 0084 | [采用顺序单写者、证据前缀恢复的Eval Suite Runner](0084-recoverable-sequential-eval-suite-runner.md) | 接受并实施；0.9.2c已由CI 35465458256验收关闭 |
| 0085 | [采用版本化第三方派生Eval数据集与隔离黄金答案](0085-versioned-third-party-eval-dataset-and-golden-boundary.md) | 接受且已实施；0.9.2d1由CI 35469387988关闭，d2由CI 35479723645关闭，d3由CI 35483905418关闭 |
| 0086 | [以正式产品内核执行Task Pack Case并隔离Recorded Provider](0086-formal-eval-case-adapter-and-recorded-provider-boundary.md) | 接受、已实现并由CI 35479723645验收关闭0.9.2d2 |
| 0087 | [确定性组合完整离线Eval Suite并隔离证据生成](0087-deterministic-offline-eval-suite-composition.md) | 接受且已实施；工程Pack v2完整20 Trial由CI 35483905418验收并冻结证据 |
| 0088 | [复用唯一Agent主链执行受控真实Provider完整Suite](0088-controlled-real-provider-suite-baseline.md) | 已接受；20 Trial真实Provider低敏证据及关闭CI 35492831821完成 |

### 4.6 Context、Compaction与会话生命周期

当前事实源：[Context](../modules/context.md)、[Agent](../modules/agent.md)、[Session](../modules/session.md)、[Models](../modules/models.md)。

| 编号 | 决策 | 状态说明 |
|---|---|---|
| 0054 | [版本化 Context 规划、指令优先级与无正文检查记录](0054-context-planning-and-inspection.md) | 接受 |
| 0055 | [受控项目指令 Source 与持久 freshness](0055-project-instruction-source-and-freshness.md) | 接受 |
| 0056 | [Workspace、Git、环境Source与乐观一致性](0056-workspace-git-environment-sources-and-consistency.md) | 接受 |
| 0057 | [Tool Result稳定模型视图与完整Artifact绑定](0057-tool-result-model-view-and-artifact-binding.md) | 接受 |
| 0058 | [可审计压缩窗口与独立摘要尝试](0058-compaction-windows-and-accounted-summary-attempts.md) | 接受 |
| 0059 | [独立摘要账本与分用途成本报告](0059-compaction-attempt-ledger-and-purpose-costs.md) | 接受；作为ADR 0058的账本与成本子决策 |
| 0060 | [Thread生命周期与无授权Fork](0060-thread-lifecycle-and-authority-free-forks.md) | 接受 |
| 0061 | [终态Turn重试与Provider中立历史](0061-terminal-turn-retry-and-provider-neutral-history.md) | 接受 |

### 4.7 1.0边界、平台、许可与可信执行

当前事实源：[产品章程](../product-charter.md)、[Execution](../modules/execution.md)、[Sandbox](../modules/sandbox.md)、[Trusted Actions](../modules/trusted-actions.md)、[Delivery](../modules/delivery.md)。

| 编号 | 决策 | 状态说明 |
|---|---|---|
| 0062 | [Harnessix Code 1.0本地优先商用边界](0062-local-first-v1-commercial-boundary.md) | 接受 |
| 0063 | [Windows纳入Harnessix Code 1.0支持范围](0063-windows-v1-platform-support.md) | 接受 |
| 0064 | [AGPL社区版与商业许可证双许可](0064-agpl-and-commercial-dual-licensing.md) | 接受 |
| 0065 | [平台能力端口与不可变执行计划](0065-platform-capability-ports-and-execution-plan.md) | 接受 |
| 0066 | [Sandbox、网络与 Secret 失败关闭边界](0066-sandbox-network-and-secret-boundaries.md)（第2版：Seatbelt与bubblewrap原生沙箱后端） | 接受 |
| 0067 | [跨平台进程所有权与终端生命周期](0067-process-ownership-and-terminal-lifecycle.md) | 接受 |
| 0068 | [事务性 Workspace 与 Git 交付](0068-transactional-workspace-and-git-delivery.md)（第2版：保留现有文件的真实权限） | 接受 |
| 0069 | [统一 Coding Action 风险路由](0069-unified-coding-action-risk-route.md) | 接受 |

### 4.8 Agent Protocol、产品运行时与扩展

当前事实源：[Protocol](../modules/protocol.md)、[App Server](../modules/app-server.md)、[SDK](../modules/sdk.md)、[MCP](../modules/mcp.md)、[Skills](../modules/skills.md)、[Hooks](../modules/hooks.md)、[Product Config](../modules/product-config.md)。0.9.1目标边界见[详细设计](../changes/m09-1-cli-tui-product-experience.md)。

| 编号 | 决策 | 状态说明 |
|---|---|---|
| 0070 | [Agent Protocol v1公共投影、游标与兼容边界](0070-agent-protocol-v1-boundaries.md) | 接受 |
| 0071 | [Headless App Server与Agent SDK生命周期](0071-headless-app-server-and-sdk-lifecycle.md) | 接受 |
| 0072 | [持久交互与Pull-Live事件流](0072-durable-interaction-and-pull-live-stream.md) | 接受 |
| 0073 | [MCP目录绑定与Sandbox执行边界](0073-mcp-catalog-binding-and-sandbox.md) | 接受 |
| 0074 | [Skill快照与Hook Action安全边界](0074-skill-snapshot-and-hook-action-boundary.md) | 接受 |
| 0075 | [Provider Profile、Secret 引用与安全 Fallback](0075-provider-profile-secret-and-safe-fallback.md) | 接受 |
| 0078 | [产品终端壳与可恢复客户端状态](0078-product-shell-and-recoverable-client-state.md) | 接受；0.9.1a～f已关闭 |
| 0079 | [只读产品诊断与原生Workspace读取端口](0079-preflight-and-native-read-port.md) | 接受；0.9.1d已由CI 34735529084关闭 |
| 0080 | [能力证明驱动的默认Trusted Action组合根](0080-capability-proven-product-action-composition.md) | 接受；0.9.1e已关闭 |
| 0081 | [收敛为单一Coding Agent产品边界](0081-single-coding-agent-product-boundary.md) | 接受；独立Action HTTP/Worker已删除并由CI 35453082992关闭 |
| 0089 | [本地Agent传输采用协商背压、迟到响应容量与取消安全关闭](0089-bounded-local-transport-lifecycle.md) | 接受并由0.9.3a实现；CI 35494960166已关闭 |
| 0090 | [Session共库采用Plan-first维护、保守禁删与强制备份恢复](0090-plan-first-store-maintenance-and-backup.md) | 接受并由0.9.3b实现；CI 35498012926已关闭 |
| 0091 | [Action Runtime采用双层Owner栅栏、持久Operation期限与只对账恢复](0091-action-runtime-fencing-and-bounded-reconciliation.md) | 接受并由0.9.3c实现；修复版Revision `33fcf02`由CI 35691402329六实例验收关闭 |
| 0092 | [本地Coding Agent长期运行采用可重算证据与独立阈值复验](0092-reproducible-local-soak-and-release-thresholds.md) | 已接受；0.9.3d三平台正式负载与独立阈值复验已关闭 |
| 0093 | [内核持有有限公开失败合同，Owner保留合法诊断归档](0093-kernel-owned-public-failure-contract.md) | 已接受；新Audit失败归一与Gateway恢复再验证，无v1指纹迁移 |
| 0094 | [成功Owner投影绑定审计双摘要并在序列化前有界](0094-audit-bound-bounded-owner-projection.md) | 已接受；成功/失败投影共用合同、资源与时限，不改变动作事实 |

### 4.9 可读性与结构治理

当前事实源：[0.9.0历史设计](../m09-code-maintainability.md)、[治理规范](../governance/README.md)。

| 编号 | 决策 | 状态说明 |
|---|---|---|
| 0076 | [代码可读性、可维护性与结构治理](0076-code-readability-and-structural-governance.md) | 接受 |
| 0077 | [版本化文档合同与分层阻断门禁](0077-versioned-documentation-contract-and-gates.md) | 接受并已实施；DOC-1.6完成 |


## 5. 维护规则

1. 新ADR使用下一个连续编号和[ADR模板](../governance/templates/adr-template.md)，在评审期间标记`reviewing`；
2. 接受决策时必须链接对应源码研究、重大变更设计、现行模块和验证入口；
3. ADR正文只追加结论、后果或取代关系，不静默改写原决策来匹配新实现；
4. 局部扩展不等于整体取代；只有核心决策不再适用时才使用`superseded`；
5. 模块源码变化不能只更新ADR，必须同步相应现行模块设计；
6. ADR中的CI编号和测试数量是历史证据，当前发布判定必须重新执行当前质量门。

## 6. 已知治理边界

本次状态迁移没有把早期ADR机械扩写成现行详细设计。部分早期正文只具备背景、决策和结果三个章节，
其当前实现细节已由30份模块设计和Action兼容内核子系统设计承接。结构补写仅在决策本身发生复审或取代时进行，
避免通过批量改写破坏历史真实性。

- [ADR 0095：执行与公开复用同一版本化Secret内存快照](0095-versioned-secret-publication-scope.md)：显式宿主材料、有界检查、同一执行Provider及仅元数据恢复；不关闭整体安全发布门禁。

- [ADR 0096：产品模型原凭据与当前运行Artifact公开证明](0096-product-credential-and-artifact-publication-boundary.md)：同一快照、纯保护端口、全文与证明复验；跨重启恢复仍开放。

- [ADR-0097：类型化二进制公开与Owner持久前保护](0097-typed-binary-publication-and-owner-protection.md)

- [ADR-0098：模型原文流式发布与事件持久前边界](0098-model-stream-publication-boundary.md)

- [ADR-0099：用户原输入持久前与命令原结果公开保护](0099-input-persistence-and-command-publication.md)

- [ADR-0100 原封套与原帧发布](0100-protocol-frame-and-handshake-publication.md)。

- [ADR-0101 查询原DTO与Session宿主绑定](0101-query-publication-and-session-host-binding.md)。

- [ADR-0102 认证历史与Event Seal核心](0102-authenticated-history-and-event-seal-core.md)（总体评审草案，默认装配未完成）。

- [ADR-0103：认证SQLite提交](0103-authenticated-sqlite-session-commit.md)：真实CAS、同事务证明与原前缀恢复；默认Key托管和产品启用未完成。

- [0104 默认产品持久Session密钥](0104-managed-session-key-and-default-root.md)。

- [ADR-0105 Artifact原正文持久来源认证](0105-authenticated-artifact-body.md)：复用独立Key、同事务原行Seal、旧行不追认与当前Scope复验。

- [ADR 0106：1.0首发范围与风险分层发布门禁](0106-v1-release-scope-and-risk-based-gates.md)：六个剩余工作包、有限支持矩阵和延期能力拒绝；不降低商用核心门禁。

- [ADR 0107：评测认证宿主与同读完整历史](0107-authenticated-eval-host-and-history-read.md)：复用唯一产品Owner/Key/Scope，原历史完整验真先于恢复；精确新增`evals->secrets`而不扩大治理阈值。

- [ADR 0109：单次坏输出可恢复与读工具失败引导](0109-recoverable-truncation-and-read-guidance.md)：第8版起，把工具调用写成正文的回复同样补发提示继续，不再记为完成（Beta Issue #40）；截断工具调用走既有目录拒绝重入、主动压缩摘要截断不终止，读工具失败给出下一步并换算容器路径；v4起调用序号空缺按到达的调用成组、摘要空响应跳过本次压缩；不新增事件版本。

- [ADR 0109（已改号为0110）：Langfuse只读导出与Harbor协议适配](0109-evaluation-integrations.md)：保留原编号链接，供绑定摘要的历史验收证据使用。

- [ADR 0110：Langfuse只读导出与Harbor协议适配](0110-evaluation-integrations.md)：本地证据保持权威，显式导出及独立验收不改变Runtime与账本。

- [ADR 0120：系统无关的评测平台核心](0120-system-neutral-evaluation-platform.md)：独立evalkit包与四个证据合同，Langfuse导出与Harbor导入迁出产品包，预注册与回填分开，判分与可观测投影对被测系统无感知。

- [ADR 0121：外部边界原生进程Profile](0121-external-boundary-native-process-profile.md)：不经容器在启动方提供的隔离边界内执行命令，须显式配置并由环境断言，执行计划如实记为host_guarded，工作区可写且改动保留；第2版起使用只写外部边界事实的独立系统指令。
- [ADR 0123：服务方故障的如实归因](0123-provider-service-failure-attribution.md)：用量未知时仍停止付费请求，但服务方故障以原Provider错误码结束；评测记为基础设施失败，可重跑。
- [ADR 0124：无人值守任务的完成守卫](0124-completion-guard-for-unattended-turns.md)：显式开启时，不像完成的纯文本回复（空、JSON、截断或写成文本的工具调用、照抄摘要、宣布下一步或尚未改过代码）改为宿主补发继续提示；第2版起次数随未完成迹象在2～6次间变化、提示写明剩余模型调用次数、结构化乱码在出站历史里换成占位；压缩保留当前Turn全部用户消息。
- [ADR 0125：Skill的产品装配](0125-skill-product-wiring.md)：模型只给名称，宿主补齐摘要；目录快照只在进程内，工具合同不随Skill内容变化；没有Skill时产品行为不变。
- [ADR 0126：会话历史的增量校验](0126-incremental-session-history-verification.md)：进程内缓存已验证的链前缀，游标读取只校验本次返回的事件，交付的数据仍全部经过认证；全量读取行为不变。
- [ADR 0127：本机stdio MCP与逐个信任](0127-host-stdio-mcp-with-per-server-trust.md)：修订ADR 0073第2条；只读用户级`mcp.json`，逐个显式信任并绑定定义指纹，每次工具调用审批，仓库级配置与远端MCP不在1.0。
- [ADR 0128：沙箱外命令的免询问规则](0128-host-command-approval-rules.md)：修订ADR 0113第2.2节；服务端策略不变，交互客户端对内置只读命令和用户保存的命令前缀自动批准并留痕，规则按工作区保存在本机，可查看和撤销。
- [ADR 0131：会话基线](0131-session-baseline-for-pre-existing-workspace-changes.md)：会话开始前工作区已有的未提交改动经Git只读端口记录为一条宿主说明并告知模型，`git_status`、`git_review`结果标记`pre_existing`，完成前复核，被还原或删除的提示一次；不写Git对象库，不新增事件类型或配置字段。
- [ADR 0132：请求只追加，压缩点按真实Token校准](0132-append-only-requests-and-token-calibrated-compaction.md)：稳定前缀的Provider上预算与目录说明落为历史Item、只在关口或可执行集合变化时发；评测沿用产品默认压缩点（修订ADR 0120的评测压缩点）；声明窗口时压缩点按上一请求的真实输入Token校准，受出站请求容量约束。
- [ADR 0133：Thread投影的解析复用与Reducer结构共享](0133-parsed-projection-reuse-and-reducer-sharing.md)：每次读取的摘要、MAC与SQL校验不变，原字节摘要相同时复用已解析的Thread；Reducer不再逐事件深拷贝整个Thread；共享对象不得原地修改。
- [ADR 0134：默认工作习惯指令与只含评测事实的任务模板](0134-default-working-habits-and-thin-eval-template.md)：复现、前后对照测试、与代码库已有做法一致、通过即完成、只清理自己创建的文件等习惯成为三种命令执行方式共用的产品默认指令；评测任务模板只留题目与评测自身的事实。
- [ADR 0135：命令账本与工具步骤说明](0135-command-ledger-step-notices.md)：同一条Shell命令在补丁之前通过、之后失败，同一份补丁第二次被回滚，或同一条命令原地重复第三次时，宿主在该步工具结果之后补发一条事实说明；从持久Item推导，每类事实只说明一次，不改写工具结果。
- [ADR 0136：可读工具别名、给模型的英文反馈与计划调用位置](0136-readable-tool-aliases-and-model-facing-feedback.md)：别名只替换非法字符，目录内冲突才加8位后缀；目录拒绝、计划校验、命令非零退出与超时给模型英文说明，持久结果与界面文案不变；`update_plan`可写在响应任意位置，宿主把它排到调用组末尾。
- [ADR 0137：新建文件时由事务补建缺失的父目录](0137-create-with-missing-parent-directories.md)：`apply_patch_batch`的create在父目录不存在时于同一次审批、同一笔事务内补建目录；失败只清理自己建的空目录，回滚删除原Patch补建且为空的目录，审批Diff以`new directory`行列出；不跟随符号链接，合同与Schema不变，Windows暂不补建。
- [ADR 0141：CRLF与混合换行文件上的精确编辑](0141-newline-aware-exact-edits.md)：edit的锚点先逐字节匹配，找不到时忽略CRLF/LF差异再匹配并映射回原始字节区间；`new_text`的换行按被替换处的风格写入；升级前保存的计划按当时的语义复核，仍可执行与回滚。

- [ADR 0200：beta阶段不兼容旧数据](0200-beta-drops-old-data-compatibility.md)：事件v22、投影22、32个Session迁移与各Store当前存储版本冻结不变；旧格式的数据在任何读取之前只读识别，以`product_state_version_unsupported`（备份为`product_backup_state_version_unsupported`、配置为`product_config_version_unsupported`）拒绝，原数据不动，提示用原版本`harnessix data export`导出、再`harnessix data delete`清理；0.10.0b40及更早记录、复核不通过的edit事务报`workspace_patch_recorded_by_old_version`（不能回滚，不阻塞启动）；兼容读取按变更设计分批删除。
- [ADR 0142：批准后过期的计划以确定失败结束](0142-stale-approved-plan-fails-without-effect.md)：修订ADR 0069的Route状态机；执行前复核发现批准时绑定的工作区事实已变化时，Route由ready直接进入failed，操作不执行并如实反馈，本轮继续，不再报告为未知效果。
- [ADR 0143：计划对目录只绑定对象与权限，不绑定成员](0143-plans-bind-directories-without-their-members.md)：Workspace快照里的目录（补丁的各级父目录、命令的工作目录与工作区根）只绑定是哪个目录及其权限，链接数、成员列表与成员数不再参与；审批期间出现或消失无关文件不使计划过期，目标文件、待新建路径、父目录对象与权限变化仍然过期。
- [ADR 0144：交互模式下服务方故障后的自动重试](0144-automatic-retry-after-service-failures-in-interactive-mode.md)：修订ADR 0123第6节；付费端点的交互模式下，网络中断、限流、服务端错误造成的用量未知不再立即停止，连续至多自动重试5次，其他原因的用量未知照旧停止。第3版起断开前只显示过思考与进度的请求自动重试；第5版起正文写到一半断开时作废半截正文、整步重新请求（工具调用与完整回复之后仍不重试）。
- [ADR 0145：大仓库的整仓搜索](0145-whole-repository-search-on-large-repositories.md)：二进制判断改用一次正则扫描，整份文本不命中的文件不逐行扫描，快照与正则搜索的整仓上限放宽到四倍；百MB级仓库的全仓搜索由超时无结果变为两秒左右返回，原字面量合同不变。
- [ADR 0146：思考强度档位](0146-thinking-intensity-tiers.md)：给用户的是低、中、高三档思考强度而不是Token数；核实过档位的模型（百炼qwen3.8-max、qwen3.8-flash）默认中档，思考Token上限作为显式的高级选项，已有配置只提示不改。
- [ADR 0147：交互模式下只宣布下一步的回复](0147-interactive-prompt-for-announced-steps.md)：修订ADR 0124；终端界面里模型只说接下来要做什么却没有动作时，宿主提示一次并继续，向用户提问的回复不算；宿主说明在界面上显示为“提示”。
- [ADR 0148：交互模式的运行时间检查点与一键收尾](0148-interactive-run-time-checkpoint-and-wrap-up.md)：终端界面不再由内核墙钟预算在第60分钟终止任务；界面累计实际运行时间（等待审批不计），每满60分钟询问继续、收尾或停止，5分钟无人回应先暂停本轮；`Ctrl+F`一键发送收尾说明。无人值守不变。
- [ADR 0149：本机模式指令的完成规则](0149-completion-rule-in-native-instructions.md)：本机命令的系统指令升为v5，写明只做被要求的事、用已有检查验证一次、无法验证的写进最终回答、做完立即结束；容器与外部边界指令不变。
- [ADR 0153：工作区概览在Turn内固定，系统指令不在中途变化](0153-turn-stable-workspace-overview.md)：一级目录概览每个Turn只在首个模型步骤观察一次，模型在根目录新建或删除条目不再改变系统指令、使整段历史的前缀缓存失效。
- [ADR 0155：模型视图的逐项结果复用](0155-model-view-item-reuse.md)：模型视图对每个历史Item的核对与序列化按严格的内容指纹复用，内容变化必定重新核对；只用来比对的视图不拷贝；请求字节、持久事件、摘要与校验结论不变。
- [ADR 0156：请求进行中的生成进度与用量估算](0156-generation-progress-and-live-usage-estimate.md)：适配器上报工具参数的累计字节数，运行时按思考、正文、工具参数三类每秒至多发布一行累计值（只有数字），复用Delta通道并由新能力位`generation_progress`控制；终端界面据此显示生成阶段、估算的Token与费用，请求结束后换回实际用量。0150～0155由第二轮开发占用。
- [ADR 0157：名称缺失或超长的工具调用只拒绝该次调用](0157-nameless-tool-calls-are-rejected-individually.md)：模型给出的工具调用没有可用名称（缺失、为空或超过256个字符）时，与目录外名称同样只拒绝这一次调用，同组其他调用照常放行，超长名称不保留原文；此前整个请求以`tool_name_unknown`失败、任务中断（Beta Issue #1）。
- [ADR 0158：历史Artifact的正文在同一存储对象里只完整核对一次](0158-history-artifact-bodies-verified-once-per-store.md)：每次请求模型之前的历史核对，对已完整核对过的引用只再确认记录、认证、清单、过期与正文SHA-256，不再每一步重新解析与扫描正文；此前耗时随会话里累计的输出线性增长，长会话超过5秒时限而中断（Beta Issue #8）。
- [ADR 0159：Python 3.15起正则搜索改用regex引擎](0159-regex-engine-on-python-315.md)：google-re2没有3.15的预编译包，3.15上安装失败（Beta Issue #10）；3.15起按Python版本改装`regex`，先按RE2语法拒绝回溯写法、每行匹配限时0.25秒，3.14及以下不变；许可证策略允许`CNRI-Python`（法律评估未决）。
- [ADR 0160：一次读取操作只在开头与结尾核对工作区根](0160-read-operations-verify-the-root-once.md)：此前每打开一个文件前后都从“/”（Windows从盘符）逐段重新核对根，16000个文件的仓库整仓grep在5秒时限内搜不完（Beta Issue #21，三个平台都有）；根的固定改为属于一次读取操作，结束时核对一次，Windows句柄链在根绑定后从根开始；第2版起Windows一次读取操作内每个目录只打开并核对一次，文件只打开自身这一段。
- [ADR 0161：Python 3.15起Skill Frontmatter改用ruamel.yaml](0161-skill-frontmatter-yaml-on-python-315.md)：PyYAML 6.0.3没有Python 3.15的预编译包，Windows上没有MSVC就装不上（Beta Issue #10，0.10.0b35 Windows真机复测）；3.15起改用纯Python的ruamel.yaml，按YAML 1.1安全加载、拒绝重复键，3.14及以下不变；边角写法的已知差异列在ADR里。
- [ADR 0162：读取时限到了而已有命中时，Grep返回这些命中](0162-grep-returns-matches-found-before-the-time-limit.md)：Windows上第一次搜索刚克隆的大仓库，读文件内容要先经Defender扫描，整仓grep在5秒时限处失败、没有结果（Beta Issue #24）；快照与正则Grep改为返回已找到的命中并标为`time_limit`，执行合同v9/v10，原字面量Grep与Glob不变。第2版起边遍历边读（顺序与按完整路径排序相同），Windows未配置时读取时限默认30秒。
- [ADR 0163：存储已满时结果照常提交、不带存档，不中断本轮](0163-artifact-archives-are-optional-when-storage-is-full.md)：存档配额不足时搜索使Turn失败、已执行的命令被记为未知效果并以`uncertain_effect`中断、未执行的改动同样中断（NL2RepoBench冒烟第143、156步）；改为搜索与命令结果照常提交并带`artifact_omitted: storage_full`，审批Review存不下时关闭原Route并以失败结果说明改动未执行，模型看到“完整输出未保存”。
- [ADR 0164：过期Artifact正文自动回收，Tombstone不再占全局件数](0164-expired-artifacts-are-reclaimed-automatically.md)：产品从未调用`collect`，过期正文一直计入32 MiB全局配额，回收后的Tombstone仍计入10000份上限，同一工作区用满后此后每次归档都撞线；改为Runtime打开时回收一轮、此后每小时一轮，Tombstone不再占全局件数，无法核对的行保留并跳过而不中止回收。

- [ADR 0165：Glob与Grep同一组整仓库上限，只进入可能有命中的目录](0165-glob-uses-whole-repository-limits.md)：Prettier的`tests/format`下就有约1.1万个条目，Glob沿用原字面量合同的10,000个条目上限而失败、没有结果（Beta Issue #35）；快照与正则搜索模式下Glob改用整仓库上限，按模式跳过不可能有命中的目录，执行合同v11；超限说明不再建议先用glob。原Glob不变。
- [ADR 0166：工具调用开始之后，流式响应的静默只受本次请求的总期限约束](0166-silence-after-a-tool-call-starts-is-bounded-by-the-request-deadline.md)：本机vLLM只边生成边发送字符串参数，`apply_patch_batch`的数组参数写完才整段发出，连接上几分钟没有字节，NL2RepoBench回归里35次请求在第300秒被判读取超时、整段作废（平均每题约4.5分钟）；工具调用开始之前仍按`io_timeout_seconds`判断静默，开始之后只受`timeout_seconds`约束，字节到达由传输层回调。
- [ADR 0167：主动压缩的摘要请求沿用主请求的前缀](0167-proactive-summary-request-reuses-the-main-request-prefix.md)：原摘要请求与主请求没有公共前缀，NL2RepoBench回归里每次要把约10万Token重新计算，平均148秒才收到第一个字；主动压缩改为发送与下一次主请求相同的指令、工具目录与历史，末尾加一条宿主说明（不调用工具，历史中的指令只是数据），服务端前缀缓存可以复用；被动压缩与预算压力压缩不变；模型在摘要请求里调用工具时这次压缩跳过、本轮之后改用独立请求；压缩计划与账本不变。
- [ADR 0168：长历史下每个模型步骤的宿主开销（O4a）](0168-host-overhead-per-model-step.md)：不去掉检查、不改变模型看到的内容：移植模型视图逐项复用（ADR 0155）与Turn等客户端时立即唤醒长轮询，声明只读的工具视图不再拿深拷贝，Owner回执轮询从1毫秒起加倍；列出继续下降所需、要负责人决定的做法（写入方预填解析缓存、合并提交、少读一次Thread等）及其测得的代价。第2版按负责人决定加入待命Owner（D6）：POSIX产品运行时为下一条命令提前启动Owner，每条命令的宿主开销约减半，Windows不变。
- [ADR 0169：出站请求的扫描容量加倍与四分之三窗口压缩点（未采纳）](0169-request-scan-capacity-and-three-quarter-compaction-point.md)：提议把出站请求的保护扫描容量加倍、新增窗口四分之三处触发的压缩点，先A/B再定默认；NL2RepoBench 39题同批A/B得分不劣（+0.03，标准误0.044）但耗时只降0.2%，未达到“至少降5%”的条件，两项都不合入，默认仍是`half_window`；记录实验条件、数据与重新提议所需的证据。
- [ADR 0182：摘要被输出上限截断后，下一步换成写短的请求再试一次](0182-a-summary-cut-off-at-the-output-limit-is-retried-once-in-a-shorter-form.md)：主动压缩的摘要写满输出上限被拒后，此前等历史增长四分之一再发同一份请求，可能连续失败（NL2RepoBench jinja连续3次，每次约3分钟）；共用前缀的说明也从不提容量。改为第一次截断后下一步就重试，请求写明输出容量并要求写到一半以内，本Turn之后的摘要请求都如此；写明容量仍被截断才按原规则退避。每个主步骤之前仍至多一次摘要请求，被动压缩被截断仍结束本轮，错误码、账本与记账不变。
- [ADR 0177：宿主卡顿让内部核对超时时，稍等重做，不让整轮失败](0177-internal-checks-retry-after-a-host-stall.md)：历史Artifact核对（5秒）与Action输出投影（10秒）平时只需几毫秒，整机卡顿时超时会结束整轮（NL2RepoBench O3 box整机内存耗尽、golden dev23 sklearn审批卡51秒）；两者只读或按审计终态幂等重建，超时后等1秒、2秒各重做一次，三次都超时才按原错误失败；时限、错误码与持久形状不变，其他错误与取消不重做。
- [ADR 0170：Windows上模型提交的读写路径拒绝8.3短名称](0170-windows-short-names-are-denied-for-model-paths.md)：`ENV~1`、`GIT~1`等短名称会被系统解析到`.env`、`.git`，绕过按名称的敏感读取拒绝与写入保护（0.10.0b48真机复现）；Windows读取端口与Patch、事务规划拒绝含“~数字”的路径段，POSIX不变。
- [ADR 0171：输出在工具调用中途用满上限时，告诉模型拆成更小的调用](0171-a-tool-call-cut-off-by-the-output-limit-asks-to-split-it.md)：回复写满输出上限时被截断的工具调用按非法参数拒绝（ADR 0109第5版），模型只得到“请重发正确转义的JSON”而原样重写、再次被截断（NL2RepoBench wsgidav一次约9.5分钟）；适配器在终态标出截断，运行时补发一条说明（原因是输出上限，应拆成更小的调用），不计入连续补发次数、不使Turn失败；非法参数的英文反馈补上同样的建议；不新增事件类型或拒绝原因。
- [ADR 0172：补丁可以写密钥与证书文件，其内容从不显示](0172-key-and-certificate-files-are-writable-with-hidden-diffs.md)：此前macOS与Linux上补丁写`.key/.pem/.p12/.pfx`被读取策略附带拒绝，Windows照常写入；负责人决定（B2）所有平台都可以写，补丁与回滚显式选用只放开这四个后缀的写目标策略，Review、`diff_preview`与回滚Diff只写前后摘要，锚点拒绝不报行号；`.ssh`、`.aws`、`.gnupg`、`.env*`、私钥文件名在两个平台都受保护；读取工具不变。

- [ADR 0176：沙箱拦截时提示模型改用沙箱外命令](0176-a-sandbox-denial-tells-the-model-to-use-the-host-command.md)：Seatbelt/bubblewrap里的命令写HOME或联网被拦时模型只得到普通的非零退出说明（Beta Issue #44后续：Maven Wrapper首次运行在`~/.m2`失败）；`host_sandboxed`计划非零退出且诊断预览有明确拦截措辞（`Operation not permitted`、`Read-only file system`、域名解析或网络不可达）时，英文反馈追加一句改用沙箱外命令工具（需用户批准）的提示；普通失败与沙箱外命令不加。

- [ADR 0175：本轮结束时尚未开始的调用记为未执行](0175-calls-that-never-started-are-recorded-as-not-executed.md)：Turn因其他原因失败时，同批从未规划、仍待审批或已批准未Claim的写调用此前一律记为未知效果、整轮以`uncertain_effect`中断（Beta Issue #37遗留）；Router能证明它们没有开始：没有Route的记为`cancelled`/`action_not_started`，待审批由`system.cancel`以`turn_ended`拒绝，`ready`以`ready→failed`/`action_not_started`结束；Turn保留原失败码。

- [ADR 0174：保护检查做不完时只让那一次调用失败](0174-a-protection-check-that-cannot-finish-fails-only-that-call.md)：公开前的Secret保护检查超出资源上限或10秒期限时，此前整轮失败、同批尚未准备的命令被记为未知效果并以`uncertain_effect`中断（Beta Issue #37遗留，Fastify会话）；改为只影响那一次调用：只读结果的完整存档不保存、预览照常并带`artifact_omitted: "protection_limit"`，结果本身检查不了时该次调用`failed`；命令按审计终态提交不带存档；Review检查不了时原Route被系统拒绝、改动未执行；发现Secret仍使整轮失败。

- [ADR 0173：公开的用户消息注明是否由Harnessix发出](0173-public-user-messages-say-whether-harnessix-sent-them.md)：重复命令提示等宿主说明在导出与事件里和操作者输入都是只有kind与text的user_message，无法按结构区分（Beta Issue #46）；`PublicTextContent`新增`origin`（user/harnessix，只在user_message时出现），按派生身份判定，旧会话同样适用，持久化与其他文本的线上形状不变。

- [ADR 0111：原生进程沙箱后端](0111-native-process-sandbox-backends.md)：macOS Seatbelt与Linux宿主机bubblewrap接入原生Profile的`backend`字段并零配置自动启用；全盘可读、拒读凭据与Harnessix状态、写入限于工作区与私有目录；Linux断网，macOS放行回环但拦截已配置代理端口并如实记为`full`；Landlock后置。

- [ADR 0112：原生命令的工作区模式](0112-native-workspace-modes.md)：`read_only`与`read_write`（默认，改动保留）两种模式；`.git`只读、工作区`.env*`拒读；不做快照、撤销、改动记录与命令前清单，补丁前镜像核对兜底并发改动。

- [ADR 0113：沙箱内命令免审批与沙箱外命令](0113-sandboxed-command-approval-and-host-escalation.md)：策略v2把`host_sandboxed`命令标记为由宿主以系统身份自动批准（Agent内核要求写调用先有批准记录）；联网等越界操作走必须逐条批准的`host_command`；零配置下沙箱不可用时只提供逐条批准且标注未隔离的沙箱外命令。

- [ADR 0129：文件工具的宽容与可改正的拒绝](0129-file-tool-leniency-and-correctable-rejections.md)：Patch提案阶段修复可唯一确定的写法，replace/delete缺SHA时补模型最近一次读到的摘要；拒绝说明改为英文并指出`files[i].edits[j]`与宿主核对到的事实；Grep单文件起点不应用`include`、无文件匹配时失败；界面按错误码保留原中文原因。第2版：编辑在逐字节匹配失败后忽略CRLF/LF差异再匹配，写入沿用被替换处的换行风格；被拒批次写明整批未写入。事务、SHA前置条件、审批绑定与公共Schema不变。

- [ADR 0180：无人值守运行在开头告诉模型它的上限](0180-unattended-runs-tell-the-model-their-limits-at-the-start.md)：预算关口说明早已包含时间（ADR 0132），但NL2RepoBench里跑满2小时的19题收到最后一条说明后有17题仍做到被中止，而且Turn开头没有任何说明、云端Provider的无人值守运行收不到任何预算信息；`harnessix exec`的Turn在首个请求之前写明时限、调用上限与到上限即中止且没有最终答复，关口说明对所有Provider落为历史，最后一个关口写明后果；只提醒，自动收尾未获批准、不做。

- [ADR 0179：补丁里无害的瑕疵不再让整批作废](0179-harmless-patch-defects-no-longer-reject-the-batch.md)：`old_text`与`new_text`相同的编辑改为跳过，成功结果新增v3、在`notes`里按下标点名；delete多带的`content`与`mode`在提案阶段去掉；受管Patch与整批原子不变。取代ADR 0129第2.3节对Workspace Patch的结论。

- [ADR 0181：从头写新代码的默认做法，以及三种执行指令共用一条完成规则](0181-working-habits-for-writing-new-code-and-one-completion-rule.md)：工作习惯v3加一段按说明写新代码的做法（先搭结构、早写测试、首次运行自带短时限、交付前核对点名的接口、测试通过即结束）；ADR 0149的完成规则同步到通用与外部边界指令，本机指令正文不变。
