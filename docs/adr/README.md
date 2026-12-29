---
doc_type: governance-index
status: current
version: 40
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - documentation
  - architecture
related_adrs:
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/governance/test_documentation_policy.py
supersedes: []
---

# Harnessix Code 架构决策记录索引

## 1. 怎样使用

ADR 记录长期架构决策的背景、候选方案、选择与后果，回答“为什么这样选择”。当前行为以[总体架构](../architecture.md)与
[模块设计](../README.md#3-当前事实源)为准，再用 ADR 追溯原因。

**[ADR 0214](0214-agent-core-is-dcode-on-the-agentweft-runtime.md) 把 Agent 核心换成 dcode、运行底座换成 AgentWeft，并删除了
自研的执行内核、工具、审批账本、补丁、进程监督、MCP、Skill、上下文压缩、会话存储与评测包。** 在它之前、只涉及这些实现的
决策已经没有对应的代码，作为历史理由保留；与它冲突的，以它为准。这些实现的源码在 `maintenance/0.10` 分支。

## 2. 状态

| YAML 状态 | 含义 | 份数 |
|---|---|---|
| `current` | 决策已接受，没有被整体取代 | 109 |
| `reviewing` | 仍在评审 | 76 |
| `draft` | 草案 | 4 |
| `superseded` | 已被后续 ADR 整体取代，或改号后只保留原链接 | 1 |
| `deprecated` | 未采纳或停止使用 | 1 |

状态只说明决策是否被接受，不表示对应的实现仍然存在。

## 3. 仍在起作用的决策

现行代码或模块设计仍以这些决策为依据；其中涉及旧核心内部结构的部分，以右侧的文档为准。

| 主题 | ADR | 现行文档 |
|---|---|---|
| 产品边界与发布 | [0005](0005-evolve-to-harnessix-code.md)、[0062](0062-local-first-v1-commercial-boundary.md)、[0063](0063-windows-v1-platform-support.md)、[0064](0064-agpl-and-commercial-dual-licensing.md)、[0081](0081-single-coding-agent-product-boundary.md)、[0106](0106-v1-release-scope-and-risk-based-gates.md) | [产品章程](../product-charter.md)、[发布流程](../operations/release.md) |
| 核心与运行底座 | [0214](0214-agent-core-is-dcode-on-the-agentweft-runtime.md) | [总体架构](../architecture.md)、[编程能力](../modules/coding.md)、[宿主](../modules/host.md) |
| 协议、服务与 SDK | [0009](0009-app-server-protocol.md)、[0070](0070-agent-protocol-v1-boundaries.md)、[0071](0071-headless-app-server-and-sdk-lifecycle.md)、[0072](0072-durable-interaction-and-pull-live-stream.md)、[0089](0089-bounded-local-transport-lifecycle.md)、[0100](0100-protocol-frame-and-handshake-publication.md)、[0173](0173-public-user-messages-say-whether-harnessix-sent-them.md) | [协议](../modules/protocol.md)、[App Server](../modules/app-server.md)、[SDK](../modules/sdk.md) |
| 终端界面 | [0078](0078-product-shell-and-recoverable-client-state.md)、[0148](0148-interactive-run-time-checkpoint-and-wrap-up.md) | [终端界面](../modules/product-ui.md) |
| 配置与模型 | [0075](0075-provider-profile-secret-and-safe-fallback.md)、[0146](0146-thinking-intensity-tiers.md)、[0201](0201-provider-kinds-are-registered-only-in-the-models-package.md)、[0203](0203-product-config-splits-into-four-packages.md)、[0019](0019-controlled-model-smoke.md) | [配置](../modules/product-config.md)、[模型](../modules/models.md)、[冒烟](../modules/smoke.md) |
| 沙箱、审批与 MCP | [0111](0111-native-process-sandbox-backends.md)、[0113](0113-sandboxed-command-approval-and-host-escalation.md)、[0121](0121-external-boundary-native-process-profile.md)、[0127](0127-host-stdio-mcp-with-per-server-trust.md)、[0128](0128-host-command-approval-rules.md) | [沙箱](../modules/sandbox.md)、[威胁模型](../threat-model.md) |
| 质量治理 | [0076](0076-code-readability-and-structural-governance.md)、[0077](0077-versioned-documentation-contract-and-gates.md)、[0190](0190-the-readability-gate-checks-the-policy-not-a-snapshot.md)、[0191](0191-point-in-time-documents-may-reference-removed-code-paths.md)、[0194](0194-one-entry-point-for-sqlite-connections.md) | [治理规范](../governance/README.md) |

## 4. 维护规则

1. 新 ADR 使用下一个连续编号与[ADR 模板](../governance/templates/adr-template.md)，评审期间标记 `reviewing`；
2. 接受决策时链接对应的研究、变更设计、模块设计与测试；
3. 正文只追加结论、后果或取代关系，不改写原决策来迎合新的实现；
4. 只有核心决策不再适用时才使用 `superseded`，并同时更新旧 ADR 的状态、新 ADR 的 `supersedes` 与本索引；
5. 源码变化必须更新模块设计，不能只更新 ADR；
6. ADR 中的 CI 编号、版本与测试数量是历史证据，不能用来判断当前版本能否发布。

## 5. 全部决策

### 5.1 基础架构与产品方向

| 编号 | 决策 | 状态 |
|---|---|---|
| 0001 | [采用 Python-first Runtime](0001-python-first-runtime.md) | 已接受 |
| 0002 | [将 `UNKNOWN` 作为一等结果](0002-unknown-first-class.md) | 已接受 |
| 0003 | [使用 Journal 状态实现持久化 Worker Queue](0003-database-backed-worker-queue.md) | 已接受 |
| 0004 | [在 Action 快照中持久化 W3C Trace Context](0004-durable-trace-context.md) | 已接受 |
| 0005 | [将 Harnessix 演进为 Harnessix Code](0005-evolve-to-harnessix-code.md) | 已接受 |

### 5.2 执行内核、会话与公共边界

| 编号 | 决策 | 状态 |
|---|---|---|
| 0006 | [采用 Thread、Turn、Item 与 AgentEvent 领域模型](0006-thread-turn-item-event-model.md) | 已接受 |
| 0007 | [采用持久边界驱动的 Agent Loop 与分层取消](0007-agent-loop-and-cancellation.md) | 已接受 |
| 0008 | [采用模型无关的流式 Provider Event](0008-provider-event-model.md) | 已接受 |
| 0009 | [App Server v1 使用标准 JSON-RPC 2.0 与 stdio JSONL](0009-app-server-protocol.md) | 已接受 |
| 0010 | [SQLite Event Log、事务投影与保守恢复](0010-session-store-and-recovery.md) | 已接受 |
| 0011 | [0.3 Kernel 使用进程内宿主与初始聚合投影](0011-kernel-host-and-initial-projection.md) | 已接受 |
| 0012 | [持久审批检查点与显式继续](0012-durable-approval-checkpoint.md) | 已接受 |
| 0013 | [Kernel 语义契约、诊断与存储验收](0013-kernel-contracts-and-telemetry.md) | 已接受 |

### 5.3 模型、用量、成本与冒烟

| 编号 | 决策 | 状态 |
|---|---|---|
| 0014 | [首个 OpenAI-compatible Provider](0014-openai-compatible-provider.md) | 已接受 |
| 0015 | [第二类 Provider 与用量演进边界](0015-anthropic-provider.md) | 已接受 |
| 0016 | [模型尝试账本与累计用量事实](0016-model-attempt-ledger.md) | 已接受 |
| 0017 | [实际 SDK 的尝试与用量映射](0017-provider-attempt-usage.md) | 已接受 |
| 0018 | [版本化 Token 价格与可重算成本报告](0018-versioned-token-cost.md) | 已接受 |
| 0019 | [受控模型 Smoke 与白名单诊断](0019-controlled-model-smoke.md) | 已接受 |
| 0020 | [响应计费元数据与尝试绑定](0020-observed-billing-context.md) | 已接受 |
| 0021 | [并发 Session 初始化的 WAL 切换边界](0021-session-wal-initialization.md) | 已接受 |
| 0022 | [百炼单次计价验收的证据边界](0022-bailian-price-validation.md) | 已接受 |

### 5.4 编程工具、补丁、进程与恢复

| 编号 | 决策 | 状态 |
|---|---|---|
| 0023 | [工作区绑定与首批只读编码工具](0023-workspace-read-tools.md) | 已接受 |
| 0024 | [有界搜索与 Artifact 归属拆片](0024-bounded-search-and-artifact-scope.md) | 已接受 |
| 0025 | [可信工具执行作用域与旧端口兼容](0025-trusted-tool-execution-scope.md) | 已接受 |
| 0026 | [同一 Session 事务发布有界 Artifact](0026-transactional-artifacts.md) | 已接受 |
| 0027 | [先准备精确 Patch，再开放受控写入](0027-prepared-patch-and-write-admission.md) | 已接受 |
| 0028 | [受管副本内的持久单文件 Patch 执行](0028-managed-patch-execution.md) | 已接受 |
| 0029 | [受管 Patch 的调用绑定与 Agent 接入顺序](0029-managed-patch-agent-bridge.md) | 已接受 |
| 0030 | [Kernel 写准入、持久审批与双账本恢复](0030-kernel-managed-patch-admission.md) | 已接受 |
| 0031 | [多文件计划、部分效果与有界结构化 Diff](0031-patch-batches-and-structured-diff.md) | 已接受 |
| 0032 | [整组事务预留与持久审批](0032-durable-batch-reservation-and-approval.md) | 已接受 |
| 0033 | [整组一次性消费、部分效果与只核对恢复](0033-batch-consumption-and-effect-recovery.md) | 已接受 |
| 0034 | [整组调用桥接与 Kernel 接入边界](0034-batch-call-bridge-and-kernel-integration.md) | 已接受 |
| 0035 | [Kernel 整组审批、效果与跨账本恢复](0035-kernel-batch-approval-and-recovery.md) | 已接受 |
| 0036 | [真实整组差异报告与归档准入](0036-batch-diff-documents-and-artifact-admission.md) | 已接受 |
| 0037 | [整组差异报告的事务发布](0037-batch-diff-transaction-publication.md) | 已接受 |
| 0038 | [受信宿主进程生命周期与有界捕获](0038-host-process-lifecycle.md) | 已接受 |
| 0039 | [复用Action Plane的持久命令准入](0039-process-action-plane-admission.md) | 已接受 |
| 0040 | [Agent进程调用的单一审批权威与恢复Saga](0040-agent-process-action-saga.md) | 已接受 |
| 0041 | [Process输出Artifact契约与事务发布](0041-process-output-artifact.md) | 已接受 |
| 0042 | [Process跨库恢复、等待取消与SDK闭环](0042-process-saga-recovery-and-cancellation.md) | 已接受 |
| 0043 | [Git只读反馈与宿主测试Profile](0043-git-and-controlled-test-feedback.md) | 已接受 |

### 5.5 编程评测与交付

| 编号 | 决策 | 状态 |
|---|---|---|
| 0044 | [Coding Eval任务、证据与确定性评分基线](0044-coding-eval-contract-and-grader.md) | 已接受 |
| 0045 | [历史缺陷任务物化与宿主隐藏检查](0045-historical-eval-materialization-and-checks.md) | 已接受 |
| 0046 | [历史任务的Agent Runtime、审批、Worker与评分编排](0046-historical-eval-runtime-orchestration.md) | 已接受 |
| 0047 | [Coding Eval多试验计划与可重算证据](0047-coding-eval-campaign-evidence.md) | 已接受 |
| 0048 | [受控真实Coding Eval Campaign执行](0048-controlled-real-eval-campaign-execution.md) | 已接受 |
| 0049 | [版本化Coding Eval Token预算](0049-versioned-eval-token-budget.md) | 已接受 |
| 0050 | [模型可纠正的工具参数校验反馈](0050-model-correctable-tool-validation.md) | 已接受 |
| 0051 | [版本化公开Coding Eval最终回答契约](0051-versioned-eval-final-answer-contract.md) | 已接受 |
| 0052 | [Coding Eval受控变更包与显式合入](0052-controlled-eval-change-delivery.md) | 已接受 |
| 0053 | [Tool有界并发与统一错误分类](0053-tool-concurrency-and-error-taxonomy.md) | 已接受 |
| 0082 | [采用计划先行的多仓库Eval Suite与脱敏Transcript证据](0082-multi-repository-eval-suite-and-transcript-evidence.md) | 已接受 |
| 0083 | [采用内置不可变Coding Eval Task Pack与固定无网检查Profile](0083-built-in-immutable-coding-eval-task-pack.md) | 已接受 |
| 0084 | [采用顺序单写者、证据前缀恢复的Eval Suite Runner](0084-recoverable-sequential-eval-suite-runner.md) | 已接受 |
| 0085 | [采用版本化第三方派生Eval数据集与隔离黄金答案](0085-versioned-third-party-eval-dataset-and-golden-boundary.md) | 已接受 |
| 0086 | [以正式产品内核执行Task Pack Case并隔离Recorded Provider](0086-formal-eval-case-adapter-and-recorded-provider-boundary.md) | 已接受 |
| 0087 | [确定性组合完整离线Eval Suite并隔离证据生成](0087-deterministic-offline-eval-suite-composition.md) | 已接受 |
| 0088 | [复用唯一Agent主链执行受控真实Provider完整Suite](0088-controlled-real-provider-suite-baseline.md) | 已接受 |

### 5.6 上下文、压缩与会话生命周期

| 编号 | 决策 | 状态 |
|---|---|---|
| 0054 | [版本化 Context 规划、指令优先级与无正文检查记录](0054-context-planning-and-inspection.md) | 已接受 |
| 0055 | [受控项目指令 Source 与持久 freshness](0055-project-instruction-source-and-freshness.md) | 已接受 |
| 0056 | [Workspace、Git、环境Source与乐观一致性](0056-workspace-git-environment-sources-and-consistency.md) | 已接受 |
| 0057 | [Tool Result稳定模型视图与完整Artifact绑定](0057-tool-result-model-view-and-artifact-binding.md) | 已接受 |
| 0058 | [可审计压缩窗口与独立摘要尝试](0058-compaction-windows-and-accounted-summary-attempts.md) | 已接受 |
| 0059 | [独立摘要账本与分用途成本报告](0059-compaction-attempt-ledger-and-purpose-costs.md) | 已接受 |
| 0060 | [Thread生命周期与无授权Fork](0060-thread-lifecycle-and-authority-free-forks.md) | 已接受 |
| 0061 | [终态Turn重试与Provider中立历史](0061-terminal-turn-retry-and-provider-neutral-history.md) | 已接受 |

### 5.7 1.0 边界、平台、许可与可信执行

| 编号 | 决策 | 状态 |
|---|---|---|
| 0062 | [Harnessix Code 1.0本地优先商用边界](0062-local-first-v1-commercial-boundary.md) | 已接受 |
| 0063 | [Windows纳入Harnessix Code 1.0支持范围](0063-windows-v1-platform-support.md) | 已接受 |
| 0064 | [AGPL社区版与商业许可证双许可](0064-agpl-and-commercial-dual-licensing.md) | 已接受 |
| 0065 | [平台能力端口与不可变执行计划](0065-platform-capability-ports-and-execution-plan.md) | 已接受 |
| 0066 | [Sandbox、网络与 Secret 失败关闭边界](0066-sandbox-network-and-secret-boundaries.md) | 已接受 |
| 0067 | [跨平台进程所有权与终端生命周期](0067-process-ownership-and-terminal-lifecycle.md) | 已接受 |
| 0068 | [事务性 Workspace 与 Git 交付](0068-transactional-workspace-and-git-delivery.md) | 已接受 |
| 0069 | [统一 Coding Action 风险路由](0069-unified-coding-action-risk-route.md) | 已接受 |

### 5.8 协议、产品运行时与扩展

| 编号 | 决策 | 状态 |
|---|---|---|
| 0070 | [Agent Protocol v1公共投影、游标与兼容边界](0070-agent-protocol-v1-boundaries.md) | 已接受 |
| 0071 | [Headless App Server与Agent SDK生命周期](0071-headless-app-server-and-sdk-lifecycle.md) | 已接受 |
| 0072 | [持久交互与Pull-Live事件流](0072-durable-interaction-and-pull-live-stream.md) | 已接受 |
| 0073 | [MCP目录绑定与Sandbox执行边界](0073-mcp-catalog-binding-and-sandbox.md) | 已接受 |
| 0074 | [Skill快照与Hook Action安全边界](0074-skill-snapshot-and-hook-action-boundary.md) | 已接受 |
| 0075 | [Provider Profile、Secret 引用与安全 Fallback](0075-provider-profile-secret-and-safe-fallback.md) | 已接受 |
| 0078 | [产品终端壳与可恢复客户端状态](0078-product-shell-and-recoverable-client-state.md) | 已接受 |
| 0079 | [只读产品诊断与原生Workspace读取端口](0079-preflight-and-native-read-port.md) | 已接受 |
| 0080 | [能力证明驱动的默认Trusted Action组合根](0080-capability-proven-product-action-composition.md) | 已接受 |
| 0081 | [收敛为单一Coding Agent产品边界](0081-single-coding-agent-product-boundary.md) | 已接受 |
| 0089 | [本地Agent传输采用协商背压、迟到响应容量与取消安全关闭](0089-bounded-local-transport-lifecycle.md) | 已接受 |
| 0090 | [Session共库采用Plan-first维护、保守禁删与强制备份恢复](0090-plan-first-store-maintenance-and-backup.md) | 已接受 |
| 0091 | [Action Runtime采用双层Owner栅栏、持久Operation期限与只对账恢复](0091-action-runtime-fencing-and-bounded-reconciliation.md) | 已接受 |
| 0092 | [以独立负载、可重算证据和预先冻结阈值验收本地Coding Agent长期运行](0092-reproducible-local-soak-and-release-thresholds.md) | 已接受 |
| 0093 | [内核持有有限公开失败合同，Owner保留合法诊断归档](0093-kernel-owned-public-failure-contract.md) | 已接受 |
| 0094 | [成功Owner投影绑定审计双摘要并在序列化前有界](0094-audit-bound-bounded-owner-projection.md) | 已接受 |

### 5.9 可读性与文档治理

| 编号 | 决策 | 状态 |
|---|---|---|
| 0076 | [代码可读性、可维护性与结构治理](0076-code-readability-and-structural-governance.md) | 已接受 |
| 0077 | [版本化文档合同与分层阻断门禁](0077-versioned-documentation-contract-and-gates.md) | 已接受 |

### 5.10 Secret、公开边界与会话认证（0095–0108）

| 编号 | 决策 | 状态 |
|---|---|---|
| 0095 | [执行与公开复用同一版本化Secret内存快照](0095-versioned-secret-publication-scope.md) | 已接受 |
| 0096 | [产品模型原凭据与当前运行Artifact公开证明](0096-product-credential-and-artifact-publication-boundary.md) | 已接受 |
| 0097 | [类型化二进制公开与Owner持久前保护](0097-typed-binary-publication-and-owner-protection.md) | 已接受 |
| 0098 | [模型原文流式发布与事件持久前边界](0098-model-stream-publication-boundary.md) | 已接受 |
| 0099 | [用户原输入持久前与命令原结果公开保护](0099-input-persistence-and-command-publication.md) | 已接受 |
| 0100 | [原封套准入、完整响应字节与纯握手候选](0100-protocol-frame-and-handshake-publication.md) | 已接受 |
| 0101 | [查询原DTO公开边界和同一Session宿主绑定](0101-query-publication-and-session-host-binding.md) | 已接受 |
| 0102 | [认证历史边界与Event Seal核心](0102-authenticated-history-and-event-seal-core.md) | 草案 |
| 0103 | [认证SQLite新事实与派生投影](0103-authenticated-sqlite-session-commit.md) | 草案 |
| 0104 | [默认产品独立本机持久Session密钥](0104-managed-session-key-and-default-root.md) | 草案 |
| 0105 | [Artifact原正文使用独立Session Key持久认证](0105-authenticated-artifact-body.md) | 草案 |
| 0106 | [1.0首发范围与风险分层发布门禁](0106-v1-release-scope-and-risk-based-gates.md) | 已接受 |
| 0107 | [评测复用产品认证宿主与同读完整历史](0107-authenticated-eval-host-and-history-read.md) | 已接受 |

### 5.11 评测、沙箱与任务效果（0109–0135）

| 编号 | 决策 | 状态 |
|---|---|---|
| 0109 | [（已改号）Langfuse只读导出与Harbor协议适配](0109-evaluation-integrations.md) | 已被取代 |
| 0109 | [单次坏输出可恢复与读工具失败引导](0109-recoverable-truncation-and-read-guidance.md) | 已接受 |
| 0110 | [Langfuse只读导出与Harbor协议适配](0110-evaluation-integrations.md) | 已接受 |
| 0111 | [原生进程沙箱后端（Seatbelt 与 bubblewrap）](0111-native-process-sandbox-backends.md) | 已接受 |
| 0112 | [原生命令的工作区模式](0112-native-workspace-modes.md) | 已接受 |
| 0113 | [沙箱内命令免审批与沙箱外命令](0113-sandboxed-command-approval-and-host-escalation.md) | 已接受 |
| 0120 | [系统无关的评测平台核心](0120-system-neutral-evaluation-platform.md) | 评审中 |
| 0121 | [外部边界原生进程Profile](0121-external-boundary-native-process-profile.md) | 评审中 |
| 0123 | [服务方故障的如实归因](0123-provider-service-failure-attribution.md) | 评审中 |
| 0124 | [无人值守任务的完成守卫](0124-completion-guard-for-unattended-turns.md) | 评审中 |
| 0125 | [Skill的产品装配](0125-skill-product-wiring.md) | 评审中 |
| 0126 | [会话历史的增量校验](0126-incremental-session-history-verification.md) | 评审中 |
| 0127 | [本机stdio MCP与逐个信任](0127-host-stdio-mcp-with-per-server-trust.md) | 评审中 |
| 0128 | [沙箱外命令的免询问规则](0128-host-command-approval-rules.md) | 评审中 |
| 0129 | [文件工具：能唯一确定的意图直接成功，其余拒绝一次就能改对](0129-file-tool-leniency-and-correctable-rejections.md) | 评审中 |
| 0131 | [会话基线：记录并保护会话开始前已有的未提交改动](0131-session-baseline-for-pre-existing-workspace-changes.md) | 评审中 |
| 0132 | [请求只追加，压缩点按真实Token校准](0132-append-only-requests-and-token-calibrated-compaction.md) | 评审中 |
| 0133 | [Thread投影的解析复用与Reducer结构共享](0133-parsed-projection-reuse-and-reducer-sharing.md) | 评审中 |
| 0134 | [默认工作习惯指令与只含评测事实的任务模板](0134-default-working-habits-and-thin-eval-template.md) | 评审中 |
| 0135 | [命令账本与工具步骤说明](0135-command-ledger-step-notices.md) | 评审中 |

### 5.12 产品体验与可靠性（0136–0189）

| 编号 | 决策 | 状态 |
|---|---|---|
| 0136 | [可读工具别名、给模型的英文反馈与计划调用位置](0136-readable-tool-aliases-and-model-facing-feedback.md) | 评审中 |
| 0137 | [新建文件时由事务补建缺失的父目录](0137-create-with-missing-parent-directories.md) | 评审中 |
| 0141 | [CRLF与混合换行文件上的精确编辑](0141-newline-aware-exact-edits.md) | 评审中 |
| 0142 | [批准后过期的计划以确定失败结束](0142-stale-approved-plan-fails-without-effect.md) | 评审中 |
| 0143 | [计划对目录只绑定对象与权限，不绑定成员](0143-plans-bind-directories-without-their-members.md) | 评审中 |
| 0144 | [交互模式下服务方故障后的自动重试](0144-automatic-retry-after-service-failures-in-interactive-mode.md) | 评审中 |
| 0145 | [大仓库的整仓搜索](0145-whole-repository-search-on-large-repositories.md) | 评审中 |
| 0146 | [思考强度档位](0146-thinking-intensity-tiers.md) | 评审中 |
| 0147 | [交互模式下只宣布下一步的回复](0147-interactive-prompt-for-announced-steps.md) | 评审中 |
| 0148 | [交互模式的运行时间检查点与一键收尾](0148-interactive-run-time-checkpoint-and-wrap-up.md) | 评审中 |
| 0149 | [本机模式指令的完成规则](0149-completion-rule-in-native-instructions.md) | 评审中 |
| 0153 | [工作区概览在Turn内固定，系统指令不在中途变化](0153-turn-stable-workspace-overview.md) | 评审中 |
| 0155 | [模型视图的逐项结果复用](0155-model-view-item-reuse.md) | 评审中 |
| 0156 | [请求进行中的生成进度与用量估算](0156-generation-progress-and-live-usage-estimate.md) | 评审中 |
| 0157 | [名称缺失或超长的工具调用只拒绝该次调用](0157-nameless-tool-calls-are-rejected-individually.md) | 评审中 |
| 0158 | [历史Artifact的正文在同一存储对象里只完整核对一次](0158-history-artifact-bodies-verified-once-per-store.md) | 评审中 |
| 0159 | [Python 3.15起正则搜索改用regex引擎](0159-regex-engine-on-python-315.md) | 评审中 |
| 0160 | [一次读取操作只在开头与结尾核对工作区根](0160-read-operations-verify-the-root-once.md) | 评审中 |
| 0161 | [Python 3.15起Skill Frontmatter改用ruamel.yaml](0161-skill-frontmatter-yaml-on-python-315.md) | 评审中 |
| 0162 | [读取时限到了而已有命中时，Grep返回这些命中](0162-grep-returns-matches-found-before-the-time-limit.md) | 评审中 |
| 0163 | [存储已满时结果照常提交、不带存档，不中断本轮](0163-artifact-archives-are-optional-when-storage-is-full.md) | 评审中 |
| 0164 | [过期Artifact正文自动回收，Tombstone不再占全局件数](0164-expired-artifacts-are-reclaimed-automatically.md) | 评审中 |
| 0165 | [Glob与Grep同一组整仓库上限，只进入可能有命中的目录](0165-glob-uses-whole-repository-limits.md) | 评审中 |
| 0166 | [工具调用开始之后，流式响应的静默只受本次请求的总期限约束](0166-silence-after-a-tool-call-starts-is-bounded-by-the-request-deadline.md) | 评审中 |
| 0167 | [主动压缩的摘要请求沿用主请求的前缀](0167-proactive-summary-request-reuses-the-main-request-prefix.md) | 评审中 |
| 0168 | [长历史下每个模型步骤的宿主开销（O4a）](0168-host-overhead-per-model-step.md) | 评审中 |
| 0169 | [出站请求的扫描容量加倍与四分之三窗口压缩点（未采纳）](0169-request-scan-capacity-and-three-quarter-compaction-point.md) | 已停用 |
| 0170 | [Windows上模型提交的读写路径拒绝8.3短名称](0170-windows-short-names-are-denied-for-model-paths.md) | 评审中 |
| 0171 | [输出在工具调用中途用满上限时，告诉模型拆成更小的调用](0171-a-tool-call-cut-off-by-the-output-limit-asks-to-split-it.md) | 评审中 |
| 0172 | [补丁可以写密钥与证书文件，其内容从不显示](0172-key-and-certificate-files-are-writable-with-hidden-diffs.md) | 评审中 |
| 0173 | [公开的用户消息注明是否由Harnessix发出](0173-public-user-messages-say-whether-harnessix-sent-them.md) | 评审中 |
| 0174 | [保护检查做不完时只让那一次调用失败](0174-a-protection-check-that-cannot-finish-fails-only-that-call.md) | 评审中 |
| 0175 | [本轮结束时尚未开始的调用记为未执行](0175-calls-that-never-started-are-recorded-as-not-executed.md) | 评审中 |
| 0176 | [沙箱拦截时提示模型改用沙箱外命令](0176-a-sandbox-denial-tells-the-model-to-use-the-host-command.md) | 评审中 |
| 0177 | [宿主卡顿让内部核对超时时，稍等重做，不让整轮失败](0177-internal-checks-retry-after-a-host-stall.md) | 评审中 |
| 0179 | [补丁里无害的瑕疵不再让整批作废](0179-harmless-patch-defects-no-longer-reject-the-batch.md) | 评审中 |
| 0180 | [无人值守运行在开头告诉模型它的上限](0180-unattended-runs-tell-the-model-their-limits-at-the-start.md) | 评审中 |
| 0181 | [从头写新代码的默认做法，以及三种执行指令共用一条完成规则](0181-working-habits-for-writing-new-code-and-one-completion-rule.md) | 评审中 |
| 0182 | [摘要被输出上限截断后，下一步换成写短的请求再试一次](0182-a-summary-cut-off-at-the-output-limit-is-retried-once-in-a-shorter-form.md) | 评审中 |
| 0183 | [sessions.db上的连接等锁最多60秒](0183-session-database-connections-wait-up-to-sixty-seconds-for-a-lock.md) | 评审中 |

### 5.13 结构治理与核心更换（0190 起）

| 编号 | 决策 | 状态 |
|---|---|---|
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
| 0209 | [MCP工具按需加载：会话开始只列名称，模型用`tool_search`加载要用的工具](0209-mcp-tools-load-on-demand.md) | 评审中 |
| 0210 | [Skill的两项读取工具走工具网关的直接层](0210-skill-tools-run-in-the-direct-tier.md) | 评审中 |
| 0211 | [环境变量文件在每个通道都只指`.env`与`.env.*`](0211-environment-files-are-env-and-env-dot-in-every-channel.md) | 评审中 |
| 0212 | [启动恢复遇到未知结果时结束那一轮，不让启动失败](0212-startup-recovery-ends-a-turn-with-an-unknown-result.md) | 评审中 |
| 0213 | [只读结果超过单个工具结果上限时只让那一次调用失败](0213-an-oversized-read-result-fails-only-that-call.md) | 评审中 |
| 0214 | [Agent 核心换成 dcode，运行底座换成 AgentWeft](0214-agent-core-is-dcode-on-the-agentweft-runtime.md) | 已接受 |
