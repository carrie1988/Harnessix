---
doc_type: governance-index
status: current
version: 153
code_revision: b182cf658dba40930bc8c8e0dc2123183da18dbd
owners:
  - core
modules:
  - documentation
  - product_ui
related_adrs:
  - docs/adr/0077-versioned-documentation-contract-and-gates.md
  - docs/adr/0078-product-shell-and-recoverable-client-state.md
  - docs/adr/0079-preflight-and-native-read-port.md
  - docs/adr/0080-capability-proven-product-action-composition.md
  - docs/adr/0081-single-coding-agent-product-boundary.md
  - docs/adr/0082-multi-repository-eval-suite-and-transcript-evidence.md
  - docs/adr/0083-built-in-immutable-coding-eval-task-pack.md
  - docs/adr/0084-recoverable-sequential-eval-suite-runner.md
  - docs/adr/0085-versioned-third-party-eval-dataset-and-golden-boundary.md
  - docs/adr/0086-formal-eval-case-adapter-and-recorded-provider-boundary.md
  - docs/adr/0087-deterministic-offline-eval-suite-composition.md
  - docs/adr/0088-controlled-real-provider-suite-baseline.md
  - docs/adr/0089-bounded-local-transport-lifecycle.md
  - docs/adr/0090-plan-first-store-maintenance-and-backup.md
  - docs/adr/0091-action-runtime-fencing-and-bounded-reconciliation.md
  - docs/adr/0092-reproducible-local-soak-and-release-thresholds.md
related_tests:
  - tests/product_state/test_product_state_restore.py
  - tests/governance/test_documentation_policy.py
  - tests/product_config/test_action_contracts.py
  - tests/product_actions/test_action_catalog.py
  - tests/product_config/test_action_config_runtime.py
  - tests/product_actions/test_action_runtime.py
  - tests/trusted_actions/test_router.py
  - tests/trusted_actions/test_agent_gateway.py
  - tests/agent/test_trusted_action_runtime.py
  - tests/protocol/test_projection.py
  - tests/evals/test_suite_execution.py
  - tests/governance/test_generated_specs.py
  - tests/product_ui/test_state_store.py
  - tests/product_ui/test_projection.py
  - tests/evals/test_task_pack.py
  - tests/evals/test_engineering_task_pack.py
  - tests/integration/test_task_pack_profiles.py
  - tests/evals/test_task_pack_execution.py
  - tests/integration/test_task_pack_execution.py
  - tests/evals/test_task_pack_suite.py
  - tests/evals/test_offline_suite_runner.py
  - tests/evals/test_suite_evidence.py
  - tests/product_ui/test_recoverable_session.py
  - tests/product_ui/test_controller.py
  - tests/product_ui/test_app.py
  - tests/evals/test_suite.py
  - tests/product_ui/test_interactions.py
  - tests/product_ui/test_app_interactions.py
  - tests/product_ui/test_stdio_product.py
  - tests/product_actions/test_action_recovery.py
supersedes: []
---

# Harnessix Code 文档中心

## 1. 文档用途

本页是Harnessix Code正式资料的统一入口。文档按“当前事实、历史决策、研究证据、验证证据”分层，避免读者通过里程碑历史拼接当前实现。

当前产品实现已经完成路线图0.1～0.9.2范围，但仍不是1.0正式商用版本。0.9.1f3已物理删除独立Action HTTP/Worker实现，保留历史Session只读兼容和旧数据库离线归档。0.9.2完成多仓库Suite/Transcript、不可变Task Pack、可恢复Runner、正式Case Adapter、3仓10 Case/20 Trial离线与真实Provider基线；关闭Revision `6dd391a`由[CI 35492831821](https://github.com/carrie1988/Harnessix/actions/runs/35492831821)完成六实例验收。固定北京模型Suite记录81次模型请求、318,478输入Token、12,148输出Token和CNY 1.46828完整已知成本，严格任务成功与测试通过均为0/20；[真实Provider证据](validation/provider-engineering-2026-09-20-v1/README.md)按原始失败冻结。0.9.3a已由CI 35494960166关闭；0.9.3b实现Revision `cb3f3ea`已由[CI 35498012926](https://github.com/carrie1988/Harnessix/actions/runs/35498012926)完成六实例验收。0.9.3c增加Action双层Owner、Operation期限、只对账恢复与跨Store扫描，修复版Revision `33fcf02`本地`make check`为3597 passed、32 skipped，并由[CI 35691402329](https://github.com/carrie1988/Harnessix/actions/runs/35691402329)完成六实例验收。完整Soak、三平台发行物、安全供应链、Dogfooding和Provider能力矩阵属于0.9.3d～0.9.6后续工作。

## 1.1 当前商用发布计划

当前未完成的0.9～1.0工作已按[首发范围收敛总体与详细计划](changes/m09-to-v1-release-scope-convergence.md)重审，
以R1～R6为执行队列。远端MCP/OAuth、公网Push、全模型/计价矩阵、通用维护平台和自动更新后置；
已实现功能的安全、原生三平台核心链、真实编码质量、权利和受控Beta不降低。
本节是当前范围；下表及历史固定验证记录中的更广开放项不自动成为首发前置条件。

[原 prepared 审批历史只读详设](changes/m09-r4-git-prepared-approval-history.md)将原完整认证事实与执行权分开，
不启用默认 Git 写入；[单人先导手册](operations/pilot-beta.md)用于受控试用准备，独立 Beta 门槛保持。
首个真实需求已登记为[BETA-001：登录密码保护](operations/pilot-tasks/001-login-password-protection.md)，
从初始源码独立副本执行，原目录禁止写入；当前尚未运行，不计自主编码或 Beta 成功。

[阶段无关用户观察复核](changes/m09-r4-git-user-observation.md#10-阶段无关的原观察只读复核)
与模块接口边界（该节已随内置Git交付移出主干，见标签`archive/parked-features-b62`）说明 B3 必需只读依赖及共享 helper 的工作区实现：
显式原 Session/transactions/ports，prepare 保留 pending Call，collector 保留原窗口；不重收集、写 CAS 或生成批准。
[专项证据发布入口](validation/git-user-observation-verification-2026-10-07-v1/README.md)的结论以实际发布原件为准；
[approved-link 草案](changes/m09-r4-git-approved-link.md)保持 `draft`，不代表完整 B3 认证或上线，B4/B7、同步响应性 P1 与 approved Writer 均未闭合。

[最终修改反馈详设](changes/m09-r3-final-patch-feedback.md)说明多次成功Patch后必须重新完成全部必需检查的评分误接受整改；原真实成绩不重写。[验证报告](validation/r3-final-feedback-order-2026-10-07-v1/README.md)区分源码、安装回归与真实质量。

功能主线优先处理真实编码质量、核心安全恢复、Windows原生编码和安装升级。

[匹配完整备份回退顺序详设](changes/m09-r4-matching-backup-rollback-order.md)说明当前规范Wheel的安装PASS与回退FAIL区别，
以及新恢复身份、候选Runtime重开禁区、旧版精确读取集合和失败保留规则；
[当前候选实际验证](validation/matching-backup-rollback-2026-10-08-v1/README.md)完成本机及同一规范Wheel三平台有限生命周期，原失败保留。
不以该子项代替真实编码、消费者平台或商用全部门禁。
许可证/权利链等治理工作低优先并行，不阻挡功能研发；必要发行处置仍在正式发布前完成。
当前R4增量见[Windows原生NTFS文件事务与默认审批写链](changes/m09-r4-windows-native-file-transactions.md)，
固定源码与原生专项证据见[验证报告](validation/windows-native-file-transactions-2026-09-28-v1/README.md)；
其中源码、数据结构、原生句柄时序、恢复伪代码及测试位置集中给出；候选实现不等于三平台商用验收。

R1已补[认证容量与旧式维护安全边界](changes/m09-r1-store-maintenance-safety.md)：
原投影Seal先于解析，认证Store拒绝旧式GC/Restore，旧式候选恢复先预检并结算原工作线程。
完整认证产品备份/Key、三平台恢复及其他R1门禁仍未关闭。

Container执行的当前补充见[资源能力准入与启动前复核](changes/m09-r1-container-resource-admission.md)：
固定资源字段、严格Docker/Podman判定、Profile省略、MCP连接前复核及取消结算；资源不可用不回退Host。
[固定源码专项验收](validation/container-resource-admission-2026-09-29-v1/README.md)包含原失败、双Python回归、
真实Linux资源限制及同一新Wheel三平台安装生命周期；不替代真实编码、版本升级或Beta。

R3已补[正式产品Context、编码指令与自动压缩统一装配](changes/m09-r3-product-context-composition.md)：
默认产品与正式Task Pack采用同一Factory，来源读取复用POSIX FD/Windows Handle安全端口。
离线回归、默认装配或API鉴权不替代完整真实任务质量验收，历史0/20保持原样。

[可信文件快照与受管修改详设](changes/m09-r3-trusted-file-snapshot.md)说明默认read_file 2.x的
完整原始摘要、分页兼容、POSIX/Windows端口、有界失败及真实产品SDK审批链。
[统一验证目录](validation/trusted-file-snapshot-2026-09-28-v1/README.md)保留原独立FAIL、目录观察确定性复现、
后继固定源码984通过/13跳过、结构化资料与实际渲染图；不宣称真实质量或商用发布已通过。

[R3有限真实评测请求预算详设](changes/m09-r3-verification-request-budget.md)说明原预算Owner、
发送前预留、费用未知停止、双层恢复绑定及正式Adapter/Runner接线；验证宿主保护不等于账户硬上限，
不扩大首发计价范围，也不替代完整真实任务结果。

[付费验证宿主源码准入详设](changes/m09-r3-provider-source-origin-preflight.md)补齐声明根、实际脚本根、
包入口来源和Git干净状态检查；[统一验证报告](validation/provider-source-checkout-2026-10-08-v1/README.md)
区分路径替身回归与实际隔离源码副本验证，不把源码准入当作模型质量、Docker或商用验收。

[当前 Workspace 一致性复验](validation/r3-workspace-coherence-2026-10-08-v1/README.md)
保留 VirtioFS 下的原子替换失败；切换后的实际 gRPC FUSE 挂载通过六项一致性检查及十个固定 Profile。
后继[真实 Suite 停止记录](validation/r3-workspace-coherence-2026-10-08-v1/real-suite-stop.json)
确认第二次模型请求为 `tool_name_unknown`，完整 Usage 不满足现行 Guard 的成功结算要求。
新未知预留保持，尚无新质量报告；环境通过与 R3 质量、Beta、商用验收分开。

## 2. 推荐阅读路径

### 2.1 首次了解项目

1. [产品章程](product-charter.md)：目标用户、产品价值、1.0边界与非目标；
2. [总体架构](architecture.md)：当前组件、数据与控制流、持久化、安全及失败恢复；
3. [设计与开发路线图](roadmap.md)：已完成能力、未完成切片和发布门槛；
4. [源码阅读地图](guides/source-reading-map.md)：从CLI入口追踪到Agent、Model、Context、Tool和持久化；
5. [测试与Eval规范](testing-and-evals.md)：行为如何被确定性测试、故障注入和真实任务证明。

### 2.2 阅读当前源码

| 阅读目标 | 起点 | 下一步 |
|---|---|---|
| 产品启动与协议 | [源码阅读地图：产品启动](guides/source-reading-map.md#4-产品启动与装配主链) | `cli → product_config → app_server → protocol` |
| Agent Loop与状态 | [Agent Runtime模块设计](modules/agent.md) | `agent → session → models/context/tools` |
| 文件修改和执行 | [Managed Patch Runtime模块设计](modules/patches.md) | `patches → agent/artifacts`，再阅读`sandbox/workspace → delivery` |
| 执行授权与审批 | [Execution Plan模块设计](modules/execution.md) | `execution → trusted_actions/processes/sandbox/delivery` |
| 进程与终端监督 | [Process Runtime模块设计](modules/processes.md) | `processes → execution/workspace/secrets/sandbox`，区分兼容Saga与跨平台Supervisor |
| Sandbox隔离与网络 | [Sandbox模块设计](modules/sandbox.md) | `sandbox/contracts → capabilities/network → container/process_runtime`，区分合同库、显式装配与默认产品能力 |
| Secret解析与输出防泄漏 | [Secrets模块设计](modules/secrets.md) | `domain/product_config/execution → secrets/provider → process/sandbox/models → redaction/guard`，区分引用、明文作用域和发布边界 |
| 统一Trusted Action路由 | [Trusted Actions模块设计](modules/trusted-actions.md) | `binding/invocation → resource/policy → execution/approval → audit/executor/reconcile`，再追踪MCP、Skill、Hook与Git Push适配 |
| Workspace路径、快照与租约 | [Workspace模块设计](modules/workspace.md) | `paths/contracts → POSIX/Windows observation → snapshot/verify → lease`，再追踪Execution、Trusted Action、Delivery、Sandbox和Skill消费者 |
| Workspace与Git交付 | [Delivery模块设计](modules/delivery.md) | `desired files → transaction/snapshot/blob/diff → POSIX publish`或`managed worktree → checkpoint → deterministic commit → separately approved push` |
| Trusted Action Runtime | [Trusted Actions模块设计](modules/trusted-actions.md)、[Execution Plan模块设计](modules/execution.md)、[Process Runtime模块设计](modules/processes.md)与[0.9.3c详细设计](changes/m09-3c-action-runtime-fencing-and-recovery.md) | `gateway → router → owner/operation → policy/approval → executor/reconcile`，这是当前Coding Agent副作用治理主链；独立Action HTTP/Worker保持删除 |
| 已删除Action服务 | [0.9.1f收敛设计](changes/m09-1f-single-product-runtime-convergence.md)、[归档手册](operations/legacy-action-archive.md)与[历史Action Plane设计](subsystems/action-plane.md) | 仅用于Git历史审计、旧数据库离线归档和历史事件兼容理解，不得作为新增集成或部署入口 |
| MCP扩展 | [MCP模块设计](modules/mcp.md) | `target → connection/catalog → trusted policy/definition → gateway → trusted_actions`；重点区分目录事实、权限事实、Pre-send/After-send、UNKNOWN和默认产品未装配 |
| Skill扩展 | [Skill模块设计](modules/skills.md) | `source → catalog → progressive load/resource → action gateway`；重点区分内容包、Root/Manifest绑定、早期审计缺口、Secret发布边界和默认产品未装配 |
| Hook扩展 | [Hook模块设计](modules/hooks.md) | `definition/grant → registry → dispatch/matcher → hook run → trusted action → 双账本`；重点区分捕获时授权、Action执行Timeout、恢复和默认产品未装配 |
| 受控Provider验证 | [Smoke模块设计](modules/smoke.md) | `network gate → strict config → fixed scenario → Agent/SQLite/Replay → whitelist report`；重点区分Token边界、金额未知、配置对象安全与端点—凭据未绑定 |
| Eval与发布证据 | [Evals模块设计](modules/evals.md) | `task pack/catalog → deterministic suite composition → materialization → fixed profile → agent run → grader → campaign → suite`；0.9.2a～e均已验收，工程Pack v2的20 Trial固定Container离线证据已[冻结](validation/offline-engineering-2026-09-20-v2/README.md)，固定北京模型真实Suite也已完成20/20 Trial并以0/20严格成功率[冻结证据](validation/provider-engineering-2026-09-20-v1/README.md)；边界见[详细设计](changes/m09-2e-controlled-real-provider-baseline.md)、[ADR 0088](adr/0088-controlled-real-provider-suite-baseline.md)及[运维手册](operations/provider-suite-baseline.md)，方法读[测试与Eval规范](testing-and-evals.md)，证据谱系读[验证证据索引](validation/README.md) |
| Trace、Metric与日志 | [Observability模块设计](modules/observability.md) | `core port → no-op/OTel adapter → Agent/Provider/Trusted Action`；再读`agent/telemetry.py`的故障隔离 |
| Agent Protocol与恢复 | [Protocol模块设计](modules/protocol.md) | `contracts → codec → projection → request ledger`；再读App Server的握手、路由与命令顺序 |
| App Server连接与应用编排 | [App Server模块设计](modules/app-server.md) | `stdio → server → service → runtime/session`；重点区分连接、命令账本、领域事实、Live Delta与关闭生命周期 |
| Python SDK边界 | [SDK模块设计](modules/sdk.md) | 以Agent Protocol为唯一公共客户端；再读Transport并发、取消和错误边界 |
| 可恢复终端产品 | [Product UI终端产品模块设计](modules/product-ui.md) | `contracts → state_store → projection → session → controller → rendering → app/cli`；重点区分持久事实、类型化Intent、Textual View和stdio组合根 |
| Product Config与安全Fallback | [Product Config模块设计](modules/product-config.md)、[Product Runtime模块设计](modules/product-runtime.md) | `product_config`的`contracts → codec → store`，再读`product_runtime`的`provider_bundle → server → cli`；重点区分源/语义摘要、零暴露切换、CAS与启动事务 |

26个生产源码包、6个根级生产模块、当前相关资料和测试入口见[文档—源码—测试追踪矩阵](governance/documentation-traceability.md)。

### 2.3 参与重大变更

R3新增[Profile观测分类与证据缺失停止详设](changes/m09-r3-profile-observation-and-evidence-stop.md)，
区分未执行参数拒绝、实际检查失败和未知效果；原中断记录保留，未取得修复后的完整真实质量成绩。

[同一剩余额度的单次Suite切换](changes/m09-r3-same-cap-suite-rebinding.md)保留原授权及完整请求前缀，
只承接已用后的余额，旧Reader及旧Suite拒绝；实现和实际授权登记、真实质量成绩分别验收。

Git 产品接线已有原成功 Patch 来源、[只读 HEAD 基准](changes/m09-r4-product-git-baseline.md)、
[完整 U 观察/复核](changes/m09-r4-git-user-observation.md)、Core2/Review、Checkpoint 准备及 prepared 认证/审批历史的内部组件，
实际接口与未装配范围以模块设计（该节已随内置Git交付移出主干，见标签`archive/parked-features-b62`）为准。
[原基准验证](validation/git-baseline-2026-09-30-v1/README.md)只覆盖该固定阶段，不替代后继组件证据；
原组件库 Commit/Checkpoint、只读依赖或历史 approved 事实均不能视为默认产品写流程已接通。

1. 阅读[文档工程规范](governance/documentation-standard.md)；
2. 使用[重大变更设计模板](governance/templates/change-design-template.md)形成评审材料；
3. 长期取舍使用[ADR模板](governance/templates/adr-template.md)；
4. 实现完成后使用[模块设计模板](governance/templates/module-design-template.md)同步当前事实；
5. 将源码符号、测试函数、失败恢复和验证证据加入追踪关系；
6. 门禁通过后才更新路线图完成状态。

## 3. 当前事实源

| 主题 | 当前事实源 | 责任边界 |
|---|---|---|
| 产品定位 | [产品章程](product-charter.md) | 用户、价值、1.0范围与非目标 |
| 交付顺序 | [路线图](roadmap.md) | 切片、依赖、状态和验收门槛 |
| 系统当前结构 | [总体架构](architecture.md) | 系统上下文、模块边界、主流程和当前限制 |
| Agent Runtime | [Agent Runtime模块设计](modules/agent.md) | Thread/Turn/Item/Event、Agent Loop、交互、取消、Retry、Trusted Action Gateway与恢复 |
| Session | [Session模块设计](modules/session.md) | Event Log、Snapshot、CAS、Fork、迁移、重建、Runtime Owner，以及共库容量、Plan、Backup和Restore |
| Context | [Context模块设计](modules/context.md) · [源码逐层解读](modules/context-code-reading.md) | Source优先级、预算、模型历史视图、Compaction账本和活动窗口 |
| Model Runtime | [Model Runtime模块设计](modules/models.md) | Provider端口、流状态机、Attempt、Usage、Billing和Cost |
| Artifact | [Artifact模块设计](modules/artifacts.md) | 有界正文、原子发布、分页、完整性验证、TTL和回收 |
| Coding Tool Runtime | [Coding Tool Runtime模块设计](modules/tools.md) | Workspace只读文件/搜索/Git、可信Scope、并发、取消和Artifact捕获 |
| Managed Patch Runtime | [Managed Patch Runtime模块设计](modules/patches.md) | 精确计划、受管副本、单文件/批次审批、持久执行、恢复和Diff Artifact |
| Execution Plan | [Execution Plan模块设计](modules/execution.md) | v1/v2不可变计划、环境/Secret摘要、能力与Sandbox绑定、Policy/Approval和SQLite检查点 |
| Process Runtime | [Process Runtime模块设计](modules/processes.md) | POSIX/Windows进程树Owner、pipe/PTY、Lease/CAS、输出脱敏、取消及重启恢复；兼容Action Saga单独说明 |
| Domain | [Domain模块设计](modules/domain.md) | 当前跨模块共享枚举、基础错误与历史Action状态只读兼容边界 |
| Sandbox | [Sandbox模块设计](modules/sandbox.md) | 严格合同、能力探测、固定Container argv、DNS快照、受管出口、Process监督、Profile持久化及真实平台证据边界 |
| Secrets | [Secrets模块设计](modules/secrets.md) | 三套引用合同、环境Provider、短生命周期作用域、常见编码Pattern、流式脱敏、结构化Guard和跨模块装配缺口 |
| Trusted Actions | [Trusted Actions模块设计](modules/trusted-actions.md) | 宿主Binding、规范资源、默认风险Policy、Execution/Approval、Route Hash链、Agent Gateway、UNKNOWN/Reconcile和扩展能力端口 |
| Workspace | [Workspace模块设计](modules/workspace.md) | 跨平台逻辑路径、选择资源Snapshot、POSIX/Windows对象安全观察、Secure Reader、执行前校验和SQLite Fencing Lease |
| Delivery | [Delivery模块设计](modules/delivery.md) | Workspace Transaction、私有Blob、完整Diff、POSIX可恢复发布、Git Worktree/Checkpoint/Commit和单独批准Push |
| Evals | [Evals模块设计](modules/evals.md) | 历史任务、私有物化、Agent运行、固定评分、Campaign、Suite/Transcript证据、内置Task Pack、正式Case Adapter、成本、Compaction语义评测和专用单文件交付 |
| Observability | [Observability模块设计](modules/observability.md) | 内部端口、No-op/OTel适配、W3C持久传播、信号目录、日志、Agent安全包装、故障与隐私边界 |
| Agent Protocol | [Protocol模块设计](modules/protocol.md) | JSON-RPC v1、严格解码、公共投影、Trusted Action兼容映射、Replay/Delta、命令幂等账本和Schema边界 |
| App Server | [App Server模块设计](modules/app-server.md) | 单连接握手、方法分派、应用服务、后台Turn、持久Replay、Live Delta、Scoped Artifact与stdio并发关闭 |
| SDK | [SDK模块设计](modules/sdk.md) | Agent双Transport、严格Response/Result、协商方法及消息/Replay上限；不存在Action HTTP客户端 |
| Product UI终端产品 | [Product UI终端产品模块设计](modules/product-ui.md) | Client State、发送前Command分配、纯投影、连接代际、单Actor Controller、Plan/Tool、Approval/Question、Diff证据、Usage/Cost未知、Cancel/Steer、错误自助和stdio冷恢复；0.9.1c三平台CI通过并关闭 |
| Product Config | [Product Config模块设计](modules/product-config.md) | 配置合同、严格编解码、Secret引用、配置库的快照与CAS、配置向导 |
| Product State | [Product State模块设计](modules/product-state.md) | 状态目录的独占锁、Session签名密钥、停机备份与验真、整体恢复、旧数据预检 |
| Product Actions | [Product Actions模块设计](modules/product-actions.md) | 能力证明、同源的目录与Router注册、命令与补丁的执行器、Action运行时的生命周期与启动恢复 |
| Product Runtime | [Product Runtime模块设计](modules/product-runtime.md) | 启动前检查、Profile选择、离线诊断、安全Fallback、Agent上下文与工具视图、产品启动事务与命令行 |
| 旧Action HTTP API | [API模块历史设计](modules/api.md) | 源码已删除；本文只用于Git历史审计，不是当前模块设计 |
| 旧Framework Adapter | [Adapter模块历史设计](modules/adapters.md) | 源码已删除；本文只用于Git历史审计，不得作为新增依赖 |
| 旧Action Policy/Executor/Storage | [Policy](modules/policy.md)、[Executors](modules/executors.md)、[Storage](modules/storage.md)历史设计 | 源码已删除；旧数据库处置统一使用归档手册 |
| MCP | [MCP模块设计](modules/mcp.md) | 受管Target、不可变目录、Schema边界、SQLite状态、调用前漂移、Trusted Action、UNKNOWN/Reconcile和只读stdio Server |
| Skill | [Skill模块设计](modules/skills.md) | 本地来源、Frontmatter、目录摘要、渐进加载、安全Reader、无正文访问账本、Action Gateway、Secret与提示注入边界 |
| Hook | [Hook模块设计](modules/hooks.md) | Definition/Grant/Registry、精确Matcher、Blocking/Advisory、确定Run、双账本、Timeout/取消、Interrupted恢复和产品接线边界 |
| Smoke | [Smoke模块设计](modules/smoke.md) | 显式网络门禁、严格配置、固定场景、请求/Token边界、审批重开、Replay、白名单报告和Provider认证边界 |
| 旧Action Plane | [Action Plane历史设计](subsystems/action-plane.md) | 已删除体系的冻结历史资料；治理语义已由Trusted Action Runtime承接 |
| 历史外部Action契约 | [Action Contract](action-contract.md) | 已删除HTTP/Worker合同的冻结历史资料 |
| 历史Action状态与恢复 | [Action生命周期](action-lifecycle.md) | 已删除Journal状态机的冻结历史资料 |
| 安全模型 | [威胁模型](threat-model.md) | 资产、信任边界、攻击面和缓解措施 |
| 部署与运维 | [部署总入口](deployment.md) | 当前部署面、拓扑、持久状态、安全约束和六类运维资料入口 |
| 测试与Eval | [测试与Eval规范](testing-and-evals.md) | 当前测试分层、故障注入、Eval指标和发布判定；历史运行数字不在本文维护 |
| 验证证据 | [验证证据索引](validation/README.md) | 固定Revision、环境、预算、结果、脱敏边界和证据谱系 |
| 现行模块设计 | [追踪矩阵](governance/documentation-traceability.md) | DOC-1迁移期间的模块覆盖状态和目标路径 |

里程碑文档描述某个版本切片的交付增量，不再作为单个模块当前实现的唯一事实源。

## 4. 里程碑设计

| 版本 | 设计资料 | 主要能力 |
|---|---|---|
| 0.1/M1 | [Action Plane Worker与PostgreSQL](m1-worker-postgresql.md)、[可观测性](m1-observability.md) | 历史增量；Action Contract、Policy、Approval、Journal、Worker |
| 0.3 | [Agent Runtime Kernel](m03-runtime-kernel.md) | 历史增量；Thread/Turn/Item/Event、Agent Loop、Session与恢复 |
| 0.4 | [Model Runtime](m04-model-runtime.md) | 历史增量；Provider事件、尝试/用量/成本、Smoke |
| 0.5 | [Coding Tool Runtime历史索引](m05-coding-tools.md)与[完整历史](m05-coding-tools-milestone-history.md) | 读取、Artifact、Patch、Process、Git、Eval与交付 |
| 0.6 | [Context与持久会话](m06-context-and-sessions.md) | 历史增量；Context Source、压缩、Thread生命周期和Retry |
| 0.7 | [可信执行与工程交付](m07-trusted-execution-and-delivery.md) | 历史增量；跨平台端口、Sandbox、Secret、Process、Workspace与Delivery |
| 0.8 | [产品运行时与扩展历史索引](m08-product-runtime-and-extensions.md)与[完整历史](m08-product-runtime-and-extensions-milestone-history.md) | Protocol、App Server、SDK、MCP、Skill、Hook和Provider配置 |
| 0.9.0 | [代码可维护性治理](m09-code-maintainability.md) | 历史增量；代码说明、职责拆分、复杂度与依赖基线 |
| 0.9.1 | [CLI/TUI产品体验详细设计](changes/m09-1-cli-tui-product-experience.md)；[0.9.1c完整领域交互详细设计](changes/m09-1c-domain-interactions.md)；[0.9.1d配置与Windows只读链详细设计](changes/m09-1d-configuration-preflight-windows-read.md)；[0.9.1e默认Trusted Action组合详细设计](changes/m09-1e-default-trusted-action-composition.md)；[0.9.1f单一产品收敛](changes/m09-1f-single-product-runtime-convergence.md) | 已关闭；a～f全部子切片通过对应全矩阵CI，f3由[CI 35453082992](https://github.com/carrie1988/Harnessix/actions/runs/35453082992)验收 |
| 0.9.2 | [Eval Suite与Transcript基线详细设计](changes/m09-2-eval-suite-and-transcript-baseline.md)、[0.9.2c可恢复Suite Runner详细设计](changes/m09-2c-recoverable-suite-runner.md)、[0.9.2d多仓库离线基线详细设计](changes/m09-2d-multi-repository-offline-baseline.md)、[0.9.2e真实Provider基线详细设计](changes/m09-2e-controlled-real-provider-baseline.md) | 已关闭；离线20/20与真实Provider 20/20执行证据均已冻结，关闭Revision `6dd391a`由[CI 35492831821](https://github.com/carrie1988/Harnessix/actions/runs/35492831821)完成六实例验收 |
| 0.9.3 | [可靠性与性能详细设计](changes/m09-3-reliability-and-performance.md)、[六场景Soak设计](changes/m09-3d-soak-and-performance-evidence.md)、[证据索引](validation/README.md) | 已登记关闭；长会话、多Thread、Artifact增长、SDK容量、完整产品重启、Action恢复均有三平台基线、预冻结Profile与第二独立PASS；关闭Revision `6685982`由[CI 36123848005](https://github.com/carrie1988/Harnessix/actions/runs/36123848005)验收。固定工程场景不外推为C端规模或SLA，历史失败保留。 |
| 0.9.4 | [安全与供应链总体详设](changes/m09-4-security-and-supply-chain.md)、[可复现SBOM](changes/m09-4b-reproducible-sbom.md)、[计划错误信任边界](changes/m09-4a-plan-error-trust-boundary.md)、[Gateway回调错误边界](changes/m09-4a-gateway-callback-error-boundary.md)、[结构化失败结果](changes/m09-4a-returned-failure-boundary.md)、[有界成功Owner投影](changes/m09-4a-success-output-projection-boundary.md)、[执行器原始返回预算](changes/m09-4a-executor-output-budget.md)、[原始返回冻结报告](validation/executor-output-2026-09-27-v1/README.md)、[Owner投影冻结报告](validation/owner-projections-2026-09-27-v1/README.md)、[结构化失败冻结报告](validation/returned-failures-2026-09-27-v1/README.md)、[Gateway专项冻结报告](validation/gateway-errors-2026-09-27-v1/README.md)、[治理合同导入](changes/m09-4b-governance-contract-import-boundary.md)、[有界Secret扫描](changes/m09-4b-bounded-secret-scan.md)、[跨平台夹具](changes/m09-4b-secret-fixture-portability.md)、[Archive许可证据](changes/m09-4b-archive-license-evidence.md)、[扫描验证报告](validation/secret-scan-2026-09-27-v1/README.md)、[许可及夹具冻结报告](validation/license-evidence-2026-09-27-v1/README.md)、[前序阶段证据](validation/security-governance-2026-09-27-v1/README.md) | 进行中；0601ede六作业CI成功，Windows编码/合同导入整改已验证；Secret v2本地3996 passed/32 skipped及干净源码Wheel/sdist通过，747fe9b CI五成功/Windows夹具失败，6677e54后台CI的Windows/macOS/文档/容器作业成功，Python许可门禁12件违规失败、另一Python作业取消，不称全矩阵成功。Gateway新增57项异常/取消/真实集成专项通过，结构化失败结果已建立有限公开合同及正式诊断工件边界；成功Owner投影已补双摘要、正式DTO、序列化前预算和时限/取消；原始返回已补封套预算与完整后置期限，有效成功JSON公开权限和其他边界仍开放。许可证v2绑定全部777件，pywin32 12件受限正文冲突保持发布阻断；安装输入及首发攻击回归仍开放，不标记0.9.4完成；远端MCP按ADR 0106延期1.1+。 |

0.6专题历史设计包括[窗口规划](compaction-window-planning.md)、[Compaction运行时与活动窗口](compaction-runtime-and-windows.md)、[摘要尝试账本](compaction-attempt-ledger.md)、[Thread生命周期](thread-lifecycle.md)和[Turn Retry/Provider切换](turn-retry-and-provider-switch.md)。这些资料解释对应切片的形成过程；当前行为统一由Context、Agent、Session、Models和Artifacts模块设计维护。

### 4.1 根目录聚合文档角色

| 文档 | 角色 | 是否维护当前事实 | 使用限制 |
|---|---|---|---|
| [总体架构](architecture.md) | 系统级现行设计 | 是 | 维护组件、主链、状态、数据、安全和部署边界，不展开每个类的全部细节 |
| [路线图](roadmap.md) | 规划与完成证据索引 | 是 | 只管理范围、依赖、状态和验收，不充当模块设计 |
| [产品章程](product-charter.md) | 产品目标与发布边界 | 是 | 不描述易变化的实现细节 |
| [Action Contract](action-contract.md) | 冻结历史契约 | 否 | 只解释删除前HTTP/Worker合同，不得作为当前集成依据 |
| [Action生命周期](action-lifecycle.md) | 冻结历史契约 | 否 | 只解释删除前Journal状态机，不替代当前Trusted Action或Agent生命周期 |
| [威胁模型](threat-model.md) | 统一风险登记 | 是 | 模块缓解措施应链接到现行模块设计和测试 |
| [测试与Eval规范](testing-and-evals.md) | 质量规范聚合入口 | 是 | 只定义跨模块测试策略、Eval指标、证据生命周期和发布判定 |
| [测试里程碑历史](testing-and-evals-milestone-history.md) | 冻结的历史验收记录 | 否 | 保留阶段数字与失败演进，不作为当前测试策略或发布状态 |
| [部署与运维](deployment.md) | 运维聚合入口 | 是 | 只维护拓扑、跨组件硬约束和安装/配置/升级/恢复/诊断/平台入口 |
| [部署里程碑历史](deployment-milestone-history.md) | 冻结的旧版本部署记录 | 否 | 保留0.3～0.8当时命令和升级证据，不作为当前手册 |
| [README里程碑历史](readme-milestone-history.md) | 2026-11前的项目README | 否 | 保留各里程碑实现记录，不作为当前功能或状态事实源 |
| `m03`～`m09`里程碑文档 | 历史增量设计 | 否 | 用于解释某阶段交付，不作为当前模块事实的唯一来源 |
| [ADR索引](adr/README.md) | 决策历史 | 否 | 解释为什么选择，不重复当前实现全文 |
| [源码研究索引](research/README.md) | 参考源码证据 | 否 | 不能直接成为Harnessix的产品契约 |
| [验证目录](validation/) | 特定版本证据 | 否 | 结论不得外推到未记录的平台、Provider或输入 |

## 5. 架构决策和源码研究

- [ADR索引](adr/README.md)：记录90份长期决策的状态、背景、候选方案、选择和后果；
- [源码研究计划](research-plan.md)：定义参考版本、研究问题和clean-room边界；
- [源码研究索引](research/README.md)：Codex、OpenCode、Claude Code及Provider接入等35份冻结或评审中参考证据及访问日期；
- [自研与复用边界](build-vs-buy.md)：第三方依赖、许可证和自研边界。

ADR回答“为什么这样选择”，源码研究回答“参考实现有什么证据”，二者都不替代当前模块设计。

## 6. 测试、部署和验证证据

- [测试与Eval规范](testing-and-evals.md)：当前测试策略与发布门槛；
- [测试里程碑历史](testing-and-evals-milestone-history.md)：DOC-1.5前冻结的阶段验收记录；
- [受控模型Smoke指南](model-smoke.md)；
- [部署与运维](deployment.md)：当前部署拓扑和统一入口；
- [用户手册](operations/user-manual.md)、[发布流程](operations/release.md)、[使用 MCP](operations/mcp.md)；
- [安装与制品](operations/installation.md)、[配置参考](operations/configuration.md)、[接入自托管模型](operations/self-hosted-models.md)、[使用 Skills](operations/skills.md)、[Beta快速上手](operations/beta-quickstart.md)、[升级与回退](operations/upgrade-and-rollback.md)；
- [故障恢复](operations/recovery.md)、[诊断与可观测性](operations/diagnostics.md)、[平台与运行环境](operations/platforms.md)、[真实Provider完整Suite运维](operations/provider-suite-baseline.md)、[黄金评测集](operations/golden-eval-set.md)；
- [验证证据索引](validation/README.md)：真实Provider Smoke与Coding Eval证据谱系；
- [威胁模型](threat-model.md)。

验证证据绑定特定代码、环境和输入，不应被解释为所有模型、平台或用户任务均已通过。

## 7. 文档治理

- [治理入口](governance/README.md)；
- [文档工程规范](governance/documentation-standard.md)；
- [DOC-1.0全量盘点](governance/documentation-inventory.md)；
- [文档—源码—测试追踪矩阵](governance/documentation-traceability.md)；
- [整改待办](governance/documentation-remediation-backlog.md)；
- [DOC-1.0机器基线](baselines/documentation-doc1.0-start.json)。
- [文档策略v1](../governance/documentation-policy-v1.json)与[文档检查器](../scripts/documentation_check.py)：自动门禁合同和实现入口。

DOC-1.1已建立本导航、总体架构和源码阅读主链；DOC-1.2已完成Agent Runtime与早期Action Plane两份黄金样例。DOC-1.3的19个Coding Agent主链模块已全部完成；DOC-1.4已完成Protocol、App Server、SDK、Product Config、API、Adapter、MCP、Skill、Hook与Smoke。API、Adapter和Action Plane源码已按ADR 0081删除，对应资料冻结为退役历史文档；当前产品事实由Trusted Actions及Agent主链模块承接。DOC-1.5已完成测试/验证证据、六类运维资料、里程碑/0.6专题设计、ADR和源码研究职责治理。DOC-1.6已交付版本化策略、全库检查器、源码差异同步、公共合同漂移检查和三平台CI门禁。

## 8. 文档状态说明

新增或重写的正式文档使用以下状态：

- `draft`：未完成评审；
- `reviewing`：正在评审；
- `current`：与标注代码版本一致；
- `historical`：只描述历史增量；
- `superseded`：已被明确取代；
- `deprecated`：仍保留兼容背景但不应继续采用。

仓库内Markdown均受DOC-1.6严格门禁约束。文档是否可作为现行依据仍必须同时核对YAML状态、`code_revision`、当前模块设计和验证证据，不能仅凭正文中的“完成”字样判断。

- [正式来源成功正文合同与内联投影详设](changes/m09-4a-builtin-success-contracts.md)：共享DTO、计划绑定、发布前校验及保留效果事实；custom和整体发布权限不追认关闭。

- [正式来源成功合同与内联投影验收](validation/builtin-success-2026-09-27-v1/README.md)：固定实现输入、旧版负例、专项/完整回归及未关闭范围。

- [自定义成功正文公开合同详设](changes/m09-4a-custom-success-contract.md)：显式字段授权、完整描述指纹、MCP独立出口与旧终态兼容。
- [自定义成功合同验收](validation/custom-success-2026-09-27-v1/README.md)：固定实现、独立旧版负例/旧SQLite重开、专项与完整回归；Secret值和整体发布仍阻断。

- [版本化Secret公开保护详设](changes/m09-4a-versioned-secret-publication.md)：同一执行/保护快照、有界值/键/规范JSON、取消和仅元数据恢复。
- [版本化Secret验收](validation/secret-publication-2026-09-27-v1/README.md)：实际Runtime/MCP、产品快照/生命周期、原版本负例及发布开放范围。

- [产品模型凭据与Artifact公开详设](changes/m09-4a-product-publication-boundary.md)：原Profile材料快照、完整JSONL、同事务Epoch、旧正文失败语义与源码测试映射。

- [产品公开边界验收](validation/product-publication-2026-09-27-v1/README.md)：46新增专项、独立27版迁移、当前Epoch边界与完整回归冻结。

- [正式二进制公开与持久前保护详设](changes/m09-4a-typed-binary-output-publication.md)：按用途解码、共享预算、Owner v2保护专用封套及效果元数据恢复。
- [ADR-0097](adr/0097-typed-binary-publication-and-owner-protection.md)：正式二进制合同与原目标环境边界。
- [类型化二进制验收](validation/typed-binary-publication-2026-09-28-v1/README.md)：独立旧版、真实本机Owner、产品消费链与固定测试树，不宣称整体0.9完成。

- [模型流式文本与事件持久前保护详设](changes/m09-4a-model-text-publication.md)：原文安全前缀、步骤预算、事件批次和完整请求检查。
- [ADR-0098](adr/0098-model-stream-publication-boundary.md)：不关闭历史授权或整体生产发布。

- [模型文本验收报告](validation/model-text-publication-2026-09-28-v1/README.md)：真实SDK流式、独立旧版及用户输入持久缺口分开记录。

- [Artifact正文持久来源认证总体与详设](changes/m09-4a-authenticated-artifact-body.md)：独立Key用途域、Migration 0030、四图、原字节字段、同事务签发、读侧授权及失败/恢复。
- [ADR-0105](adr/0105-authenticated-artifact-body.md)与[源码研究](research/authenticated-artifact-body.md)：原Epoch与持久MAC边界、参考源码事实和独立取舍。
- [固定版本验收](validation/authenticated-artifact-2026-09-28-v1/README.md)：新行跨重启、旧行拒绝、篡改、当前Scope及平台/发行边界。

- [完整产品停机备份与原来源验真详设](changes/m09-r1-product-state-backup.md)：六库、原Key、CAS/Process、根外可信回执、闭合路径、只读Reader、取消结算及不可覆盖发布。
- [固定备份验证资料](validation/product-state-backup-2026-09-28-v1/README.md)：真实默认产品、原文件漂移、SHM生命周期、发布确认丢失、独立检出和Wheel字节证明；完整恢复及R1/R4仍开放。

- [完整停机恢复、耐久Journal与显式回退详设](changes/m09-r1-product-state-restore.md)：
  原来源/Key、有界候选、整体目录身份状态机、启动前保护、稳定ID和原目录保留；三平台实际恢复及R1整体仍开放。
- [完整恢复固定源码与独立验证](validation/product-state-restore-2026-09-28-v1/README.md)：
  双Python专项和八目录回归、原失败、实际Wheel、三幅渲染图、Manifest与Review Packet统一归档。

## 原生Windows Git读取设计

[Windows Git读取、取消回收与原状态融合详设](changes/m09-r4-windows-native-git-read.md)
给出源码研究、架构、流程/时序/数据流、Plan/Lease数据、辅助程序拒绝、部署和测试映射。
实现候选不等于完整Windows或1.0商用验收；许可证等分发材料继续保持低优先级并行处置。

## 严格输入反馈与原生就绪验证

[严格输入安全字段反馈详设](changes/m09-r3-safe-tool-argument-feedback.md)从原真实Session的
Artifact字段缺少证据出发，说明静态字段来源、失败与恢复、双Provider历史和严格能力边界。
不自动修正、不隐藏重试、不回显模型参数，也不将离线修正链路代替真实任务质量。
诊断、实际测试与开放风险见[统一交付包](validation/tool-argument-feedback-2026-09-30-v1/README.md)。

### Chat终态诊断与Windows产品状态夹具

[Chat终态详设](changes/m09-r3-chat-terminal-diagnostics.md)只在原Attempt失败消息记录封闭校验原因，
不保存模型正文、不放宽协议、不改预算或自动重试；原无正文请求的具体根因仍未知。
正式SDK与实际Session关联1376通过、1跳过，不能替代真实20 Trial质量验收。

固定`850c7ba`的Windows输入反馈/Git/四取消模式焦点138通过、5跳过；
完整备份/恢复109通过、1项SETUP错误，Job失败。原生就绪探针旧Rename取得Win32分享冲突32，
新闭文件/独立标记通过，不回推旧未保存stderr。
[测试观测边界修正](changes/m09-r1-single-child-reaper.md#9-原生结果与产品测试观测边界)
去除五秒观察者对后台Turn的取消耦合，复用公开SDK状态；全部恢复断言与产品超时不变。
专项原件、Review Packet与开放门禁见[统一验证包](validation/chat-terminal-diagnostics-2026-09-30-v1/README.md)。
真实费用核对、完整Suite、消费者Windows11、独立Beta、权利及同候选正式发布继续开放。

专项最后受测源码全量5886通过、108跳过；完整治理297项独立通过，范围重叠不累加。
三份Model文件与实际内部RC Wheel字节一致；新候选原生结果尚未取得，不继承旧Job通过。

固定`65d7323`的原生两项观察者实验及原未决恢复均通过，但112项组合步骤在79项通过后被CI进程期限截断。
[完整集合分组](changes/m09-r1-single-child-reaper.md#10-原生验收进程分组与完整性)只调整37/75编排，
所有112项、恢复断言、原步骤保护和产品期限保留；完整原生门禁尚未通过。
[安装手册](operations/installation.md)现行操作使用预览版0.10.0b64及哈希锁定源码外环境，原历史版本事实不改写。


[正式Git Review详设](changes/m09-r4-git-review.md)与[组件验收](validation/git-review-2026-10-07-v1/README.md)
定义完整新审阅、原认证Artifact与审批回指；默认Git业务写入及商业验收仍未完成。

## Git 同步响应性研究

[研究及完整设计](research/git-checkpoint-cooperation.md)说明原检查点到同Task协作的候选机制、不可让出段和失败语义；[限定验证](validation/git-checkpoint-cooperation-2026-10-07-v1/README.md)记录实际SDK仍有20秒占用，不作为默认产品或商用性能通过。

[原安装产品成本归因](research/git-prepared-cost-attribution.md)与[固定验证](validation/git-prepared-cost-attribution-2026-10-07-v1/README.md)定位高频认证成本；不把插桩负控通过作为响应性或商用完成。

## R3 类型化拒绝与 Agent Protocol 2.0

[完整详细设计](changes/m09-r3-unknown-tool-recovery.md)定义整组结构先验、无执行能力拒绝、原预算纠正、
认证Session v21/Fork v2、旧合同冻结及Server/SDK/UI配套升级。固定Wire、取消/超时/硬退出和安装态回归
仅证明该链路，不替代真实编码Trial、R4默认Git完整写链或商用验收。

- [R3类型化拒绝、Protocol 2.0与安装态闭环交付](validation/r3-rejection-runtime-2026-10-08-v1/README.md)：同一Wheel、完整适用回归、原失败及未关闭质量门禁。
