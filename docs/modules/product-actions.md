---
doc_type: module-design
status: current
version: 4
code_revision: ef091fc009605d89098764040fd24395604097c8
owners:
  - core
modules:
  - product_actions
related_adrs:
  - docs/adr/0210-skill-tools-run-in-the-direct-tier.md
  - docs/adr/0203-product-config-splits-into-four-packages.md
  - docs/adr/0080-capability-proven-product-action-composition.md
  - docs/adr/0091-action-runtime-fencing-and-bounded-reconciliation.md
  - docs/adr/0097-typed-binary-publication-and-owner-protection.md
  - docs/adr/0111-native-process-sandbox-backends.md
  - docs/adr/0113-sandboxed-command-approval-and-host-escalation.md
  - docs/adr/0121-external-boundary-native-process-profile.md
  - docs/adr/0168-host-overhead-per-model-step.md
related_tests:
  - tests/product_actions/test_action_catalog.py
  - tests/product_actions/test_action_runtime.py
  - tests/product_actions/test_action_recovery.py
  - tests/product_actions/test_action_user_interruptions.py
  - tests/product_actions/test_process_action.py
  - tests/product_actions/test_command_profile.py
  - tests/product_actions/test_native_process_profile.py
  - tests/product_actions/test_native_process_action.py
  - tests/product_actions/test_native_sandbox_profile.py
  - tests/product_actions/test_native_sandbox_action.py
  - tests/product_actions/test_native_host_command.py
  - tests/product_actions/test_command_rules.py
  - tests/product_actions/test_product_patch_rollback.py
  - tests/product_actions/test_secret_scope_composition.py
  - tests/product_actions/test_task_dependencies.py
  - tests/product_actions/test_upgraded_owner_stale_plan.py
  - tests/product_actions/test_artifact_storage_full.py
  - tests/product_actions/test_call_admission.py
  - tests/product_actions/test_compact_workspace_patch.py
  - tests/product_actions/test_grep_snapshot_patch.py
  - tests/product_actions/test_mcp_product.py
  - tests/product_actions/test_old_version_patch_rollback.py
  - tests/product_actions/test_patch_call_repair.py
  - tests/product_actions/test_patch_key_certificate_files.py
  - tests/product_actions/test_patch_missing_parents.py
  - tests/product_actions/test_patch_newlines.py
  - tests/product_actions/test_patch_precondition_rejection.py
  - tests/product_actions/test_patch_protected_paths.py
  - tests/product_actions/test_patch_result_feedback.py
  - tests/product_actions/test_process_diagnostic_preview.py
  - tests/product_actions/test_profile_argument_feedback.py
  - tests/product_actions/test_protection_limit_per_call.py
  - tests/product_actions/test_stale_approved_plan.py
  - tests/product_actions/test_unstarted_calls_not_executed.py
  - tests/product_actions/test_windows_host_command.py
  - tests/integration/test_product_process_profile.py
  - tests/governance/test_vocabulary_layer.py
supersedes: []
---

# Product Actions模块设计

> **来源说明**：本包由`harnessix.product_config`按职责拆出
> （[ADR 0203](../adr/0203-product-config-splits-into-four-packages.md)，
> [变更设计](../changes/refactor-product-config-split.md)）。第1～12节按拆包后的包边界编写；第13节的专题设计与
> 第14节的增量记录原样移自[Product Config模块设计](product-config.md)，只调整了标题层级，描述的行为没有变化。
> 测试仍在`tests/product_config/`目录下。
>
> **范围说明**：产品侧的内置Git交付装配（来源与基准绑定、Checkpoint准备、审批关联、Git Review等）不在1.0范围内，
> 其源码与测试已自主干移除并保留在标签`archive/parked-features-b62`；决策见
> [ADR 0192](../adr/0192-parked-features-leave-main-and-stay-under-an-archive-tag.md)。第13节里与Git交付有关的专题
> 记录的是当时的设计。

## 1. 模块摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/product_actions`](../../src/harnessix/product_actions/) |
| 职责 | 把Action配置里的命令、进程、补丁与扩展能力装配成受控的Trusted Action并执行：探测并证明每个能力；由同一份能力事实构造能力报告、工具目录、Router注册与Agent Gateway；持有Action各Store、Process Owner与扩展连接的生命周期；启动时做跨Store恢复扫描并只对账地结算在途Route；实现容器命令、本机沙箱命令与沙箱外命令的执行器；补丁的审批Review、归属核对与回滚；Skill与本机MCP接入统一的Action入口 |
| 非职责 | 不定义Action配置的合同、解码与存储（`action_contracts`、`action_codec`、`action_store`在[Product Config](product-config.md)）；不负责状态目录的锁、备份与恢复（见[Product State](product-state.md)）；不启动Agent与stdio服务、不做启动预检（见[Product Runtime](product-runtime.md)）；不实现Router的审批与持久状态机（见[Trusted Actions](trusted-actions.md)）、进程监管（见[Processes](processes.md)）、沙箱后端（见[Sandbox](sandbox.md)）与补丁事务（见[Delivery](delivery.md)） |
| 使用者 | `product_runtime`（`server.py`打开Action运行时，`preflight/actions.py`做无状态诊断）、`product_ui`（命令前缀规则与只读命令识别、Skill清单）、评测包（`packages/harnessix-evals`）与基准脚本 |
| 依赖 | 四个产品包里只导入`product_config`（Action配置合同、Shell规则、MCP配置与状态）与`product_state`（状态目录Owner）；其余是`trusted_actions`、`execution`、`processes`、`sandbox`、`delivery`、`artifacts`、`session`、`thread`、`tools`、`secrets`、`skills`、`mcp`、`context`、`workspace`、`agent`与`domain`，实测边登记在可读性策略的`approved_package_dependencies` |
| 持久化 | 本包不定义表结构；它打开并持有状态目录下的执行计划库、Action审计库、Workspace事务库与Lease库、Process Owner的租约库，并把恢复扫描与启动恢复报告交给调用方写入`product-config.db` |
| 公共入口 | [`action_runtime.open_default_product_action_runtime`](../../src/harnessix/product_actions/action_runtime.py)、[`action_composition.build_product_action_composition`](../../src/harnessix/product_actions/action_composition.py)、[`action_diagnostics.diagnose_product_actions`](../../src/harnessix/product_actions/action_diagnostics.py) |

## 2. 需求背景

模型能做的每一件有副作用的事——运行命令、改文件、回滚、调用扩展工具——都必须经过同一个受审批、可恢复的Action
入口。配置只说“允许哪些Profile”；真正决定一个能力能不能展示给模型的，是本机此刻能否证明它（容器引擎与镜像、
沙箱后端、Owner、Secret版本）。这部分装配与执行代码原先和配置合同、状态运维、组合根放在同一个`product_config`
包里，占了其中四分之一以上的模块，边界只能靠文件名前缀辨认。拆出之后，本包只向下依赖配置与状态两个包，
组合根（`product_runtime`）是它唯一的产品层调用方。

## 3. 设计目标与非目标

目标：

1. **能力先证明后公开**：只有探测通过的能力进入目录；能力报告、展示给模型的工具描述与Router注册出自同一份事实；
2. **诊断与运行同源**：`doctor`用同一套Binding与探测证据，但不打开任何Store、不注册Router、不启动进程；
3. **一个Owner**：Action运行时借用产品状态Owner，独立使用时取同一把根外锁，不建立第二套互斥；
4. **启动只对账**：上次进程留下的在途Route先按上一份活动配置结算——中断的收敛为未知，未知的逐个对账，任何效果
   都不重新执行；结算不完就不启动；
5. **凭据有作用域**：容器Profile声明的凭据读入一个作用域，执行与输出公开检查共用，装配失败或关闭时释放；
6. **失败关闭**：能力不可用时在报告里记为省略并给出原因码，不降级到更宽的执行方式。

非目标：不提供任意Shell的默认开放；不在运行中热替换Action配置；不替Router做审批决定；不自动重放效果未知的Action。

## 4. 模块上下文与架构

```mermaid
flowchart TB
    Server["product_runtime.server"] --> Runtime["action_runtime 生命周期与恢复"]
    Preflight["product_runtime.preflight"] --> Diagnostics["action_diagnostics 无状态诊断"]
    Runtime --> Owner["action_owner 借用状态Owner"]
    Owner --> State["product_state.state_owner"]
    Runtime --> Recovery["action_recovery 跨Store扫描"]
    Runtime --> Composition["action_composition 能力组合"]
    Diagnostics --> Composition
    Composition --> Catalog["action_catalog 目录与Router注册"]
    Composition --> Process["process_action / native_process / host_process_action 执行器"]
    Composition --> Patch["workspace_patch_review / workspace_rollback"]
    Runtime --> Extensions["extension_composition Skill与MCP"]
    Composition --> ActionConfig["product_config.action_contracts"]
    Catalog --> Router["trusted_actions Router"]
    Process --> Supervisor["processes Supervisor与sandbox"]
```

**图示说明：** 箭头是调用或导入方向。`action_runtime`是有状态的入口，`action_diagnostics`是无状态的入口，两者都经过
`action_composition`得到同一组Descriptor与Binding。执行器把模型提交的公共参数换成冻结的执行计划，交给Router审批后由
Process Supervisor或宿主直接执行。`product_runtime`导入本包，本包不导入它。

| 模块 | 职责 |
|---|---|
| [`action_runtime.py`](../../src/harnessix/product_actions/action_runtime.py)、[`action_runtime_types.py`](../../src/harnessix/product_actions/action_runtime_types.py) | 一次产品启动里Action各Store、Process Owner与能力组合的统一生命周期；`ProductActionRuntimeOwner`是交给调用方的只读视图 |
| [`action_owner.py`](../../src/harnessix/product_actions/action_owner.py) | `product_action_runtime_lock`：已有产品Owner时只借用，独立调用时取同一把根外锁 |
| [`action_recovery.py`](../../src/harnessix/product_actions/action_recovery.py) | `scan_product_action_recovery`：核对执行计划、审计、会话、Process与Artifact之间的引用 |
| [`action_composition.py`](../../src/harnessix/product_actions/action_composition.py)、[`action_catalog.py`](../../src/harnessix/product_actions/action_catalog.py)、[`action_diagnostics.py`](../../src/harnessix/product_actions/action_diagnostics.py) | 由同一份能力事实构造报告、目录、Router注册与Gateway；不创建运行状态的能力诊断 |
| [`process_profile.py`](../../src/harnessix/product_actions/process_profile.py)、[`process_tool.py`](../../src/harnessix/product_actions/process_tool.py)、[`process_command.py`](../../src/harnessix/product_actions/process_command.py)、[`process_action.py`](../../src/harnessix/product_actions/process_action.py)、[`task_dependencies.py`](../../src/harnessix/product_actions/task_dependencies.py) | 固定容器Process Profile：能力探测、模型工具合同、严格输入、执行器与输出发布、任务依赖目录 |
| [`native_process.py`](../../src/harnessix/product_actions/native_process.py)、[`native_process_text.py`](../../src/harnessix/product_actions/native_process_text.py)、[`native_sandbox.py`](../../src/harnessix/product_actions/native_sandbox.py)、[`host_process_action.py`](../../src/harnessix/product_actions/host_process_action.py) | 原生命令Profile、工具说明文字、本机沙箱的证明与启动准备、宿主直接执行的执行器 |
| [`sandbox_approval.py`](../../src/harnessix/product_actions/sandbox_approval.py)、[`command_rules.py`](../../src/harnessix/product_actions/command_rules.py) | 沙箱内命令的系统自动批准；沙箱外命令的只读识别与命令前缀规则 |
| [`workspace_patch_review.py`](../../src/harnessix/product_actions/workspace_patch_review.py)、[`workspace_patch_source.py`](../../src/harnessix/product_actions/workspace_patch_source.py)、[`workspace_patch_source_contracts.py`](../../src/harnessix/product_actions/workspace_patch_source_contracts.py)、[`workspace_rollback.py`](../../src/harnessix/product_actions/workspace_rollback.py) | 补丁的审批Review与分页Diff、成功补丁的归属核对、回滚的会话归属与审批Diff |
| [`extension_composition.py`](../../src/harnessix/product_actions/extension_composition.py)、[`skill_composition.py`](../../src/harnessix/product_actions/skill_composition.py)、[`skill_diagnostics.py`](../../src/harnessix/product_actions/skill_diagnostics.py)、[`mcp_composition.py`](../../src/harnessix/product_actions/mcp_composition.py) | 本机MCP接入统一的Action入口；Skill目录与直接层工具（ADR 0210）；Skill诊断清单 |

## 5. 核心流程与时序

### 5.1 启动装配

```mermaid
sequenceDiagram
    participant S as product_runtime.server
    participant R as action_runtime
    participant O as action_owner
    participant C as action_composition
    participant T as Router
    S->>R: open_default_product_action_runtime(候选配置, 恢复配置, root_owner)
    R->>O: 借用产品状态Owner（或独立取锁）
    R->>R: 打开各Store与Process Owner，探测全部Profile
    R->>C: 按恢复配置装配
    C->>T: 注册已验证的定义
    R->>R: 跨Store恢复扫描，结算在途Route
    R->>C: 候选配置不同时另建候选组合，核对在途Binding仍注册
    R->>R: 打开Skill与MCP扩展
    R-->>S: ProductActionRuntimeOwner（组合、恢复报告、扫描结果、扩展）
```

退出上下文时按相反顺序关闭全部资源。`ProductActionRuntimeOwner`只是视图，底层Store、Process Owner、Gateway与扩展
连接都由这个上下文持有。

### 5.2 在途Route的恢复

```mermaid
sequenceDiagram
    participant R as action_runtime
    participant X as action_recovery
    participant T as Router
    participant P as Process Owner
    R->>X: scan_product_action_recovery(plans, audit, sessions, artifacts, supervisor)
    X->>P: 没有对应Route的未终结Lease逐个对账
    X-->>R: 扫描报告（只有计数与摘要）
    alt 计划不一致、会话引用缺失或有孤儿Process
        R--xR: product_action_recovery_integrity
    else 可以继续
        R->>T: running 与 reconciling 的Route标为 unknown
        R->>T: 对每条 unknown 的Route逐个 reconcile
        alt 全部结算
            R-->>R: 启动恢复报告
        else 仍有效果未知的Route
            R--xR: product_action_recovery_incomplete
        end
    end
```

扫描只有两处写入：审计里有Route而执行计划库缺少对应计划时补存该计划；Process Owner里有未终结的Lease却没有对应
的在途命令Route时对该Lease对账。其余只计数。新配置删掉或改动了在途Route所用的Profile时，启动以
`product_action_recovery_binding_unavailable`失败。

## 6. 接口、合同与数据结构

| 入口 | 调用者 | 合同要点 |
|---|---|---|
| `open_default_product_action_runtime(...)` | `product_runtime.server`、评测包 | 异步上下文管理器；交出`ProductActionRuntimeOwner`；先结算旧Route再发布候选目录 |
| `build_product_action_composition(...)` | `action_runtime`、测试宿主 | 返回`ProductActionComposition`（`report`、`catalog`、`gateway`、`approval_responder`）；探测结果须与配置里的Profile一一对应 |
| `diagnose_product_actions(config, platform, secrets, workspace)` | `product_runtime.preflight` | 返回绑定到配置的能力报告；单个能力不可用不抛出，记为省略并给原因码 |
| `scan_product_action_recovery(...)` | `action_runtime` | 返回带摘要的完整性汇总；不重放任何效果 |
| `product_action_runtime_lock(state_root, root_owner)` | `action_runtime` | 借用或取得状态目录Owner；有未决恢复时拒绝 |
| `open_product_extensions(...)`、`product_extension_sources(...)` | `action_runtime`、`product_runtime.server` | 发现并打开Skill与已信任的本机MCP Server |
| `command_rules`的`simple_command`、`read_only_paths`、`rule_prefix`、`rule_matches`、`rule_label` | 执行器、`product_ui` | 纯函数：命令文本的免询问判定 |

Action配置与能力报告的合同（`ProductActionConfigV1`、Process Profile、原生Profile、能力证据）在
`harnessix.product_config.action_contracts`，Schema由`scripts/generate_specs.py`生成到`spec/`并冻结；本包定义的是
模型工具的输入合同（`RunProfileInput`、`RunCommandInput`、`HostCommandInput`）与修改来源合同
（`WorkspacePatchSourceReference`）。执行计划、审批与效果的合同分别见Execution与Trusted Actions模块设计。

## 7. 失败、恢复、取消与超时

| 场景 | 错误码或状态 | 处理 |
|---|---|---|
| 取不到状态锁 | `action_runtime_busy`、`action_runtime_owner_unavailable` | 启动失败，不等待 |
| 状态目录有未决的整体恢复 | `product_state_restore_pending` | 先完成或回退恢复 |
| 能力探测不通过 | 报告里记为省略，带原因码 | 该工具不展示给模型；不降级到宿主执行 |
| 扫描发现无法修复的引用 | `product_action_recovery_integrity` | 启动失败，等待人工核对 |
| 在途Route的Binding没有注册 | `product_action_recovery_binding_unavailable` | 恢复被删掉的Profile后重启 |
| 结算后仍有效果未知的Route | `product_action_recovery_incomplete` | 启动不继续；不自动重放 |
| 启动前就确定没有执行的命令 | `process_preflight_failed` | 归为确定未执行，本轮可以继续 |
| 命令超时、取消或进程宿主失联 | 由Process Owner与Router结算为终态或`unknown` | `unknown`在下次启动时对账 |

每条命令的执行期限、取消与输出预算由Profile冻结在执行计划里；本包的执行器不延长期限，也不在Lease之外创建进程。

## 8. 安全与信任边界

- 模型只能提交公共参数（Profile选择器、命令文本、补丁内容）；镜像、挂载、资源上限、网络与环境由宿主Profile冻结，
  参数经严格解码，任何多余字段都拒绝。
- 审批显示与执行计划绑定的是用户命令本身；宿主补上的固定前后缀（如PowerShell的退出码处理）只出现在交给Shell的参数里。
- 沙箱内命令可由系统自动批准（ADR 0113），沙箱外命令按“只读命令”与用户保存的命令前缀规则决定是否询问（ADR 0128）；
  规则只做文本判定，不扩大Profile允许的范围。
- 容器Profile的凭据只在已验证时读入作用域；命令输出落盘与公开之前经过同一作用域的遮蔽检查。
- 回滚与补丁归属核对要求修改来自同一会话的成功调用；工作区根相同不构成读取其他会话事务的权限。
- 本机MCP Server只有用户确认过当前定义指纹才启动，工具以“每次审批”接入；Skill工具只读。
- `mcp_composition.mcp_host_target`给每个本机MCP Server的建立连接与首次读取工具列表各120秒（`_STARTUP_TIMEOUT_SECONDS`，ADR 0127第2版），首次运行要下载包的Server不再必然超时。

## 9. 测试与验证

本包的测试在[`tests/product_actions/`](../../tests/product_actions/)；补丁与命令两组测试共用的产品组合夹具在
`test_product_patch_rollback.py`与`test_process_action.py`里，经SDK或stdio服务跑完整产品的同名场景放在
`tests/product_runtime/`。

| 范围 | 测试 |
|---|---|
| 目录与组合同源 | [`test_action_catalog.py`](../../tests/product_actions/test_action_catalog.py)、[`test_secret_scope_composition.py`](../../tests/product_actions/test_secret_scope_composition.py) |
| 生命周期与恢复 | [`test_action_runtime.py`](../../tests/product_actions/test_action_runtime.py)、[`test_action_recovery.py`](../../tests/product_actions/test_action_recovery.py)、[`test_upgraded_owner_stale_plan.py`](../../tests/product_actions/test_upgraded_owner_stale_plan.py)、[`test_action_user_interruptions.py`](../../tests/product_actions/test_action_user_interruptions.py) |
| 容器命令 | [`test_process_action.py`](../../tests/product_actions/test_process_action.py)、[`test_command_profile.py`](../../tests/product_actions/test_command_profile.py)、[`test_task_dependencies.py`](../../tests/product_actions/test_task_dependencies.py)、[`tests/integration/test_product_process_profile.py`](../../tests/integration/test_product_process_profile.py) |
| 本机沙箱与沙箱外命令 | [`test_native_process_profile.py`](../../tests/product_actions/test_native_process_profile.py)、[`test_native_process_action.py`](../../tests/product_actions/test_native_process_action.py)、[`test_native_sandbox_profile.py`](../../tests/product_actions/test_native_sandbox_profile.py)、[`test_native_sandbox_action.py`](../../tests/product_actions/test_native_sandbox_action.py)、[`test_native_host_command.py`](../../tests/product_actions/test_native_host_command.py) |
| 免询问规则 | [`test_command_rules.py`](../../tests/product_actions/test_command_rules.py) |
| 补丁与回滚 | [`test_product_patch_rollback.py`](../../tests/product_actions/test_product_patch_rollback.py) |
| 模块只在新位置、包间依赖单向 | [`test_vocabulary_layer.py`](../../tests/governance/test_vocabulary_layer.py)、[`test_readability_policy.py`](../../tests/governance/test_readability_policy.py) |

容器与本机沙箱的真实执行依赖宿主环境（容器引擎、Seatbelt或bubblewrap），本机不具备时相应测试跳过或失败于环境，
不构成对这些后端的验收；Windows行为以实机为准。

## 10. 源码阅读顺序

`action_runtime.py`（`open_default_product_action_runtime`）→ `action_owner.py` → `action_recovery.py` →
`action_composition.py`（`build_product_action_composition`）→ `action_catalog.py` → `action_diagnostics.py` →
`process_profile.py` → `process_tool.py` → `process_action.py` → `native_process.py` → `native_sandbox.py` →
`host_process_action.py` → `sandbox_approval.py` → `command_rules.py` → `workspace_patch_review.py` →
`workspace_patch_source.py` → `workspace_rollback.py` → `extension_composition.py` → `skill_composition.py` →
`mcp_composition.py`。

## 11. 限制与风险

- 三个符号仍在可读性策略的超限批准清单里：`action_composition._compose_product_actions`、
  `process_action.ProductProcessActionExecutor`与`task_dependencies.TaskDependencyEnvironments`；拆包没有改动它们；
- `product_ui`为复用命令前缀规则与Skill清单而导入本包，这两处是纯函数与只读诊断，不经过Action运行时；
- 本包依赖的下层包多（Router、执行计划、进程、沙箱、交付、Artifact、会话、扩展），其中任何一个的合同变化都会
  波及这里的装配；
- 第13节里Git交付相关的专题对应的源码已移出主干，仅作设计记录保留。

## 12. 变更记录

| 文档版本 | 日期 | 变更摘要 |
|---:|---|---|
| 4 | 2026-12-07 | `ProductMcp.skipped`记下连上的Server跳过的工具，`_connect`记个数警告（ADR 0127第3版） |
| 3 | 2026-12-07 | Skill工具不再注册到Router，`open_product_skills`交出直接层来源`SkillAgentTools`，受管网关只剩MCP（ADR 0210） |
| 2 | 2026-12-06 | 本包的测试由`tests/product_config/`移到`tests/product_actions/`（只移动文件并改写引用，用例不变）；`related_tests`列出本目录的全部测试文件 |
| 1 | 2026-12-05 | 由`harnessix.product_config`拆出本包（ADR 0203）：26个模块原名移入，行为不变；专题设计与增量记录由Product Config模块设计移入 |

## 13. 专题设计

以下各小节原样移自Product Config模块设计，按主题排列；小节里的“本模块”“Product Config”指拆包之前的包。

### 0.9.1e1 Action合同、能力目录与默认Artifact组合

#### 需求与边界

0.9.1e1解决的是“产品广告什么，Router就必须能以同一绑定执行什么”以及“大结果如何在默认产品中安全分页”两个前置问题。
本切片不读取Action配置文件、不注册Patch/Process，也不改变Product Config v2；新增合同是独立版本面，避免为尚未稳定的高风险
执行配置触发既有模型配置迁移。

#### 组件与字段

| 源码/类型 | 重点字段 | 约束与用途 |
|---|---|---|
| [`action_contracts.py`](../../src/harnessix/product_config/action_contracts.py) `ProductProcessProfile` | `container_engine`、`image`、`program`、`arguments`、`network_mode`、资源上限、`secret_refs` | Engine必须为绝对路径，镜像必须绑定SHA-256，v1网络固定`none`，参数和Secret引用有界、排序、唯一且不含Secret值 |
| 同上 `ProductActionConfigV1` | `workspace_patch_enabled`、`process_profiles`、`config_sha256` | Patch功能门和固定Profile形成独立规范摘要；Profile按ID排序且唯一 |
| 同上 `ProductActionCapabilityEvidence` | `status`、`reason_code`、`binding_digest`、`executor_evidence_digest`、`expires_at` | `verified`必须同时持有两个摘要，`omitted`不得持有；有效期最多600秒 |
| 同上 `ProductActionCapabilityReport` | `config_sha256`、`capabilities`、`created_at`、`report_sha256` | 报告绑定精确Action配置并按能力ID排序唯一；创建时间必须落在每项证据有效区间内 |
| [`action_catalog.py`](../../src/harnessix/product_actions/action_catalog.py) `ProductActionCatalog` | `report`、`entries`、派生Descriptors | Verified集合必须与Entry集合精确相等；Schema、Tool Fingerprint、Binding和Evidence逐项闭合 |

四份合同由[`generate_specs.py`](../../scripts/generate_specs.py)生成并提交到[`spec`](../../spec/)；严格往返、摘要防篡改、
非法Profile、诚实省略和目录漂移分别由[`test_action_contracts.py`](../../tests/product_config/test_action_contracts.py)与
[`test_action_catalog.py`](../../tests/product_actions/test_action_catalog.py)覆盖。

#### 目录构造与安装时序

```mermaid
sequenceDiagram
    participant B as Product Builder
    participant C as ProductActionCatalog
    participant R as Capability Report
    participant T as TrustedActionRouter
    B->>C: report + ordered entries
    C->>R: strict round-trip and verified set
    C->>C: verify binding/schema/fingerprint/evidence
    B->>C: install(router)
    C->>C: reject expired evidence
    C->>T: assert harnessix.product namespace empty
    C->>T: register_many(all definitions)
    T->>T: validate all, publish registry once
    C->>T: read exact installed bindings
    C->>C: observed == expected
```

`ProductActionCatalog`属于产品组合层，因此放在`product_config`并单向依赖通用Router；若下沉到`trusted_actions`，会让领域路由
反向依赖产品配置并制造依赖环。`definitions()`返回深复制的模型描述，调用者不能通过修改返回值改变目录内部事实。

#### 默认Artifact所有权

[`run_product_stdio`](../../src/harnessix/product_runtime/server.py)在Session初始化后创建唯一`SQLiteArtifactStore`，并把同一实例注入
`CodingToolRuntime`、`AgentRuntime`和`ScopedProtocolArtifactReader`。产品只有在这三个消费者均构造成功后才激活配置并开放stdio。
初始化能力因此真实包含`artifact/read`与`artifactPages=true`，正文读取仍需重新验证Thread、Workspace Scope、Artifact摘要及Session
反向引用，客户端不能提交Scope。

```mermaid
flowchart LR
    Session[(sessions.db)] --> Artifact[SQLiteArtifactStore]
    Artifact --> Tools[CodingToolRuntime]
    Artifact --> Agent[AgentRuntime]
    Artifact --> Reader[ScopedProtocolArtifactReader]
    Reader --> Protocol[artifact/read]
```

#### 失败、恢复与兼容

- 目录任一Entry无效、重复，任一Verified/Omitted证据过期、报告来自未来，或命名空间被占用时，在公开部分注册前失败关闭；
- `register_many`先验证全集，再一次替换内存注册表，避免半安装；
- Artifact Reader构造失败时stdio不开放，已持久Session/Artifact事实不删除；
- Product Config v2、既有迁移、Provider Fallback和三平台只读合同不变；
- Windows只获得与平台中立的Artifact分页，不获得Patch、Process、Delivery或Git写能力；
- e1完整实施流程、规划崩溃窗口和后续e2～e5边界见[0.9.1e详细设计](../changes/m09-1e-default-trusted-action-composition.md)。

### 默认统一Action产品组合（0.9.1e3～e4）

[`build_product_action_composition`](../../src/harnessix/product_actions/action_composition.py)是当前唯一正式产品组合函数。它把
Workspace Patch能力和每个固定Process Profile的探测结果转换为同一份`ProductActionCapabilityReport`、同一个
`ProductActionCatalog`和同一个`RouterBackedAgentActionGateway`。原先只转调它、留给e3专项测试的兼容函数
`build_workspace_patch_composition`已于2026-11-30删除，测试直接调用本函数。

Patch在本机安全文件能力成立时生成`apply_patch_batch`及`rollback_workspace_patch`；POSIX需安全文件端口，
Windows需原生本地NTFS准入。不满足本机端口时两者均生成`omitted/platform_not_supported`。Process按Profile逐项探测，任一Engine、镜像、Owner、Sandbox、资源或Secret证据失败只省略
该Profile，不影响已经验证的Patch或其他Profile。Report和Catalog都按Capability ID稳定排序，并在Router批量注册前断言Verified
集合与Entry集合精确相等。

[`open_default_product_action_runtime`](../../src/harnessix/product_actions/action_runtime.py)使用一个`AsyncExitStack`拥有Execution Plan
Store、Action Audit Store、Delivery Store、Workspace Lease Store和可选平台Process Supervisor。只有配置包含Profile时才创建
Supervisor并执行阻塞能力探测；Agent Runtime退出后先关闭Gateway，再关闭Supervisor和Store。`run_product_stdio`在全部组件进入
生命周期后才激活Product Config并开放stdio。

```text
state-root/
├── session-auth/
│   └── key.v1                    # 独立原身份与认证Key，不进入诊断包
├── sessions.db
├── execution-plans.db
├── action-audit.db
├── workspace-leases.db
├── workspace-transactions/
│   ├── transactions.db
│   └── blobs/
└── process-owner/                # 仅配置Process Profile时创建
    ├── process-leases.db
    └── runs/<process-id>/
```

Gateway的规划上下文按Tool选择：Patch使用固定Workspace的`host_guarded`能力；Process使用Verified Owner的
`container_strong` Sandbox、Engine Capability、固定环境及Secret版本。Review Provider也按Tool绑定，Patch与回滚生成Diff；Process
使用`presentation=process`且不得携带Diff。这个分派关闭了“多Tool Gateway仍把Process交给Patch Review”的组合错误。

### 固定Container Process默认链（0.9.1e4已验收）

Process公共输入限制为固定`profile`和有界`selectors`。宿主在
[`process_profile.py`](../../src/harnessix/product_actions/process_profile.py)中重新证明Container Engine文件身份、平台Owner能力、镜像
Repo Digest、无网络只读Sandbox、资源上限及Secret版本；失败返回稳定省略原因，不降级到Host Shell。

工具名已确定Profile（`run_profile.<id>`、`exec_command.<id>`、`host_command.<id>`），`profile`可省略，
传入时必须等于固定ID（2026-11-10起，`product-process/v2`、`product-command/v2`、`native-command/v2`、
`host-command/v2`；见[R3变更说明第8节](../changes/m09-r3-trusted-input-feedback.md)）。
`selectors`可省略或为空数组；策略`none`广告`maxItems=0`，`bounded_test_selector`保持32。
原严格Decoder、Selector安全验证、镜像与程序绑定不变；省略的`profile`不序列化，显式`null`仍被拒绝。
描述及Schema进入原Fingerprint，旧Binding不得复用新目录或新批准。
无效输入沿Trusted规划前安全反馈持久化；修正调用仍需要精确独立审批。
共同合同、源码链及SDK拒绝/修正/批准/取消/重开验证见
[完整详设](../changes/m09-r3-trusted-input-feedback.md)。这不是实际模型遵循率验收。

[`process_action.py`](../../src/harnessix/product_actions/process_action.py)从公共参数确定性派生`ContainerExecutionSpec`，复核Action Route
中的Tool Binding、资源、Workspace、Environment、Sandbox、Capability和Secret Binding，再经`ContainerProcessRuntime`执行。
只有能证明Lease不存在的确定性前置失败才返回`failed/process_preflight_failed`；取消或副作用不可证明先进入`unknown`，恢复只查
Process Ledger并Reconcile，不再次调用`run`。非零退出、超时和输出上限是具有稳定错误码的可证明终态。

```mermaid
flowchart LR
    Config[Action Config Profiles] --> Owner[Action Runtime Owner]
    Owner --> Probe[Engine / Image / Owner / Secret Probe]
    Probe -->|verified| Catalog[统一Catalog]
    Probe -->|omitted| Report[省略事实]
    Catalog --> Gateway[按Tool Context / Review / Output]
    Gateway --> Router[Policy / Approval / Audit]
    Router --> Executor[ProductProcessActionExecutor]
    Executor --> Runtime[ContainerProcessRuntime]
    Runtime --> Ledger[(Process Lease与输出摘要)]
    Ledger --> Artifact[action_output JSONL]
    Artifact --> Result[Session Tool Result引用]
```

终态正文由Owner按Lease中的stdout/stderr摘要重建，再由
[`action_output_store.py`](../../src/harnessix/artifacts/action_output_store.py)查询优先发布。Router Audit只保存公开摘要Hash和Artifact
SHA-256，Session只保存公共摘要及Artifact引用。Artifact发布再次校验Thread、Turn、Call、Workspace Scope、批准的Process ID和
正文摘要；提交确认丢失时返回原收据，不重复插入或刷新TTL。

`run_product_stdio(action_config=...)`已经持有Profile探测、Definition安装和Supervisor生命周期；缺省配置仍不包含Profile，因此
现有CLI不会在e5安全加载外部Action Config前隐式扩大权限。专项测试覆盖危险Selector、能力证明与省略、前置失败、非零退出、
超时、输出上限、取消后Reconcile不重放、Agent审批、Artifact提交确认丢失及Server目录接线。Linux Container CI还执行
[`test_product_process_profile.py`](../../tests/integration/test_product_process_profile.py)，使用固定Digest镜像验证批准后真实运行、只读
Workspace和输出分页。[CI 35434198163](https://github.com/carrie1988/Harnessix/actions/runs/35434198163)已完成Linux
Python 3.12/3.13、macOS、Windows、PostgreSQL、固定镜像Container和Documentation七任务验收，本切片据此关闭。

### Action配置、Doctor与启动恢复Owner（0.9.1e5）

#### 安全加载与无状态诊断

[`action_codec.py`](../../src/harnessix/product_config/action_codec.py)复用`codec.py`的`decode_bounded_config_json`和
`read_product_config_bytes`，因此Product与Action两个JSON合同具有相同字节、深度、节点、重复键、UTF-8和POSIX私有文件边界。
省略路径时构造版本化内建配置；显式路径失败不会降级内建配置。`ProductActionConfigSnapshot`同时保存原始来源摘要和规范配置摘要，
不保存Secret值。

[`preflight_actions.py`](../../src/harnessix/product_runtime/preflight/actions.py)先加载配置，再调用
[`diagnose_product_actions`](../../src/harnessix/product_actions/action_diagnostics.py)。Patch诊断复用正式`workspace_patch_binding`；
Process诊断通过`AttestedProductProcessProfile`验证Owner能力、Engine、固定镜像、Sandbox、资源和Secret版本，但不构造
`ContainerProcessRuntime`、不创建Lease Store、不执行Profile命令。文件/目录错误属于Required；单项能力`omitted`属于Advisory，
允许产品保持只读启动。

#### SQLite数据模型与原子CAS

```mermaid
erDiagram
    PRODUCT_CONFIG_SNAPSHOTS ||--o| PRODUCT_CONFIG_ACTIVE : points_to
    PRODUCT_ACTION_CONFIG_SNAPSHOTS ||--o| PRODUCT_ACTION_CONFIG_ACTIVE : points_to
    PRODUCT_CONFIG_EVENTS ||--o| PRODUCT_CONFIG_EVENT_HEAD : chains_to
    PRODUCT_ACTION_CONFIG_EVENTS ||--o| PRODUCT_ACTION_CONFIG_EVENT_HEAD : chains_to
    PRODUCT_ACTION_CONFIG_SNAPSHOTS ||--o{ PRODUCT_ACTION_RECOVERY_REPORTS : identifies
    PRODUCT_ACTION_CONFIG_SNAPSHOTS ||--o{ PRODUCT_ACTION_RECOVERY_SCANS : observes
```

[`SQLiteProductRuntimeConfigStore`](../../src/harnessix/product_config/action_store.py)是现有`SQLiteProductConfigStore`的产品运行时扩展，
不改变后者的公共导出。`activate_runtime`在一个`BEGIN IMMEDIATE`事务内验证两条事件链、确保两个快照、读取两个活动指针并校验
所有发生变化的CAS前提；任一冲突回滚Product和Action两侧。重复启动相同组合不产生第二个激活事件。

#### Owner与恢复顺序

`run_product_stdio`通过私有`_ProductRuntimeStartup`把验证完成的配置、Profile、Action快照、根目录、Git路径和Secret Provider传给
`_serve_product_stdio`。后者先读取上一活动Action快照，再打开[`ProductActionRuntimeOwner`](../../src/harnessix/product_actions/action_runtime.py)：

1. 上一配置构造恢复Router和完整Binding；
2. 所有产品来源`running/reconciling` Route持久转为`unknown`；
3. 每个`unknown`只Reconcile一次；任何仍未知结果阻止启动；
4. 上一配置与候选不同才构造第二个候选Router；
5. 候选必须精确承接仍在`pending_approval/ready`的Binding；
6. 保存摘要绑定恢复报告，构造Agent Runtime，最后原子激活双配置并开放stdio。

外部Action文件在Preflight后被重新安全读取，并与报告摘要核对；文件替换为另一个合法配置同样失败。上一配置的Process Profile需要
当前宿主继续提供原Engine、镜像、Owner、Sandbox和Secret版本证明，直至旧Route结算完成。该保守条件避免为了恢复而创建弱化
Executor或向新Binding迁移旧批准。

#### 测试定位

| 关注点 | 测试 |
|---|---|
| 安全读取、双CAS、Hash链 | [`test_action_config_runtime.py`](../../tests/product_config/test_action_config_runtime.py) |
| 冷启动恢复且不执行 | [`test_action_runtime.py`](../../tests/product_actions/test_action_runtime.py) |
| Doctor只读、能力省略、目录隔离 | [`test_preflight.py`](../../tests/product_runtime/test_preflight.py) |
| 真实Server顺序、Action切换、预检漂移 | [`test_server_and_cli.py`](../../tests/product_runtime/test_server_and_cli.py) |
| CLI与环境变量透传 | [`tests/product_ui/test_cli.py`](../../tests/product_ui/test_cli.py) |
| JSON Schema确定生成 | [`test_schemas.py`](../../tests/product_config/test_schemas.py) |

### 产品Action双层Owner与恢复扫描（0.9.3c）

[`open_default_product_action_runtime`](../../src/harnessix/product_actions/action_runtime.py)现在先取得
[`product_action_runtime_lock`](../../src/harnessix/product_actions/action_owner.py)，再打开Execution Plan、Action Audit、Workspace
Transaction、Workspace Lease和可选Process Supervisor。Action Audit以`require_runtime_owner=True`打开，并立即取得第二层持久
Generation Fence。外层锁避免不同Store各自打开后才发现竞争，内层Fence阻止旧宿主迟到提交Action事实。

现行外层互斥已前移到默认Server的目录准备之前，并放在Root之外；Action子生命周期借用同一
`ProductStateOwner`，独立Action调用则取得同一根外锁。原根内锁不再使用，详见[全状态Owner](../changes/m09-r1-product-state-ownership.md)。

跨Store扫描读取Session和Artifact索引。组合根因此在Product Lock内先对`artifacts.session`执行幂等初始化，再打开Action Store；
正式Server可提前初始化同一Store，Eval/Container等直接组合路径则不再依赖“必须先打开AgentRuntime”的隐式顺序。Session Runtime
Owner仍由后续`AgentRuntime`取得，Action组合根不会因此形成第二个Session执行宿主。

```mermaid
flowchart TD
    ProductLock[Product Runtime Lock] --> SessionInit[Idempotent Session Initialization]
    SessionInit --> Stores[Open Plan and Action Audit Stores]
    Stores --> Fence[Audit Runtime Fence Generation]
    Fence --> Process[Optional Process Supervisor and Profile Probe]
    Process --> Scan[Cross Store Recovery Scan]
    Scan --> Recover[Previous Config Route Recovery]
    Recover --> Candidate[Candidate Catalog and Router]
    Candidate --> Persist[Persist Scan and Recovery Reports]
    Persist --> Agent[Open Agent Runtime and stdio]
```

跨Store扫描由[`scan_product_action_recovery`](../../src/harnessix/product_actions/action_recovery.py)完成：

| 引用关系 | 自动动作 | 启动策略 |
|---|---|---|
| Route存在但Execution Plan缺失 | 从Route内嵌不可变Plan修复 | 继续 |
| Route与Execution Plan不同 | 不覆盖 | `product_action_recovery_integrity`失败 |
| Session引用不存在Route | 不删Session | 失败 |
| 产品Route无Session引用 | 只计数 | 继续 |
| Action Review/Output Artifact无Call引用 | 不读/删正文，只计数 | 继续 |
| Active Process Lease无匹配非终态Route | 调用既有Process Reconcile并计数 | 失败，等待人工核对 |
| Active/Expired Action Operation | 只聚合计数，Route恢复另行处理 | 继续到只对账恢复 |

`ActionRecoveryScanReport`只含Owner Generation、计数、时间和摘要；不含Plan、Thread、Call、Artifact、Process身份、路径或正文。
`SQLiteProductRuntimeConfigStore.save_action_recovery_scan`在Agent Runtime开放前保存报告，随后保存既有
`ProductActionStartupRecoveryReport`。Scan发现不可自动修复的Plan冲突、Session悬空引用或Process孤儿时，不激活候选配置，也不开放
stdio。

Route Execute期限由固定Process Profile最大`timeout_seconds + 30`秒决定且不低于300秒，避免Router先于Process Owner完成终止和
输出排空。没有Process Profile时保持300秒默认值。具体Operation、超时和只对账语义属于Trusted Actions模块，见
[0.9.3c详细设计](../changes/m09-3c-action-runtime-fencing-and-recovery.md)及
[ADR 0091](../adr/0091-action-runtime-fencing-and-bounded-reconciliation.md)。

专项测试位于[`test_action_recovery.py`](../../tests/product_actions/test_action_recovery.py)、
[`test_server_and_cli.py`](../../tests/product_runtime/test_server_and_cli.py)和
[`test_router.py`](../../tests/trusted_actions/test_router.py)。实现Revision `0bc942bce8aeb22747a06515732936d1a312cd02`本地
`make check`为3595 passed、32 skipped。CI 35499848035首次发现未初始化Session的Container/Eval组合缺陷；
`test_product_action_runtime_initializes_session_before_recovery_scan`已把该启动顺序转为无Docker回归门禁，修复版本地
`make check`为3597 passed、32 skipped；[CI 35691402329](https://github.com/carrie1988/Harnessix/actions/runs/35691402329)六实例通过，0.9.3c据此关闭。

### 固定Process Profile资源能力准入

[`process_profile.py`](../../src/harnessix/product_actions/process_profile.py)的Doctor Attestation与正式装配
继续共用Engine探测。内存、CPU CFS或PIDs机制缺失、超时或响应无效时，
`sandbox_resources_unavailable`映射到原`profile_limits_unenforceable`省略原因；此时不继续证明镜像或
解析Secret，也不广告执行Tool、不提供Host回退。

Profile通过启动探测后，每次执行仍由Builder实时复核资源能力；旧Probe不能越过后续拒绝。原Profile、
Plan、Approval、Store与错误公开合同均不增加字段。
[完整详设](../changes/m09-r1-container-resource-admission.md)说明固定字段、接口、流程、失败和测试；
该增量不构成真实编码质量或R1整体发布验收。

### Process Profile可选tmpfs容量

`ProductProcessProfile.tmpfs_bytes`（64MiB～8GiB，须小于`memory_bytes`）显式设定容器`/tmp`的tmpfs容量；仍为
`noexec,nosuid,nodev`并计入内存上限。未配置时字段不序列化、沿用64MiB，旧Profile摘要不变。

### Process Profile可选容器工作区路径

`ProductProcessProfile.workspace_path`把工作区只读挂载到镜像约定的源码路径（如SWE-bench实例镜像以可编辑安装
指向的`/testbed`），并作为命令起始目录；工具描述向模型公开该路径。路径须为规范绝对路径，不能是`/`或位于
`/tmp`、`/harnessix`、`/proc`、`/sys`、`/dev`之下。未配置时不序列化、仍挂载到`/workspace`，旧Profile与容器
Sandbox Profile摘要不变；配置后路径进入两级摘要，变化需新计划与审批。

### Process Profile快照工作区与环境预设

`ProductProcessProfile.workspace_mode="snapshot"`让每次命令在工作区的一次性可写副本中运行：执行身份确定后、
启动前，宿主在`<state_root>/workspace-snapshots/<process_id>`以写时复制（XFS/Btrfs reflink、APFS clonefile，
否则普通复制）复制已校验的工作区，交给沙箱用户后可写挂载；容器清理时删除副本，同身份残留在下次启动前清除。
真实工作区只被读取，执行计划仍申请`read`权限，源码修改仍只经受管补丁。构建产物、测试二进制与工具缓存可以写在
副本里，命令结束即丢弃；副本本身可执行，因此快照模式的`/tmp`不再加`noexec`。宿主以root运行时副本`chown`给沙箱用户，否则只能放宽副本自身权限（父目录`0711`不可列举）。

`ProductProcessProfile.environment`是按名称排序的非Secret环境预设（最多32项、单行、不超过1KB），以`--env 名=值`
进入容器；不能覆盖受管网络代理、`HARNESSIX_*`、执行计划环境与Secret变量。两者默认值都不序列化，旧摘要不变；
工具描述向模型公开快照语义与预设变量名。

### 现行Secret快照与组合生命周期

[版本化公开详设](../changes/m09-4a-versioned-secret-publication.md)在[统一装配](../../src/harnessix/product_actions/action_composition.py)中只捕获已验证Process Profile显式引用；同一SecretPublicationScope传入Executor和Gateway，构造失败清零，Gateway拥有并关闭。
[产品Owner](../../src/harnessix/product_actions/action_runtime.py)用AsyncExitStack登记候选/恢复组合关闭，启动扫描或绑定验证失败也回收。旧配置JSON、能力指纹和恢复原Approval不变；Secret绑定的旧Hash正文不追认安全，只恢复效果元数据。真实产品测试使用Lease合同替身，不等于真实Container或Windows发行验收。

### 0.9.4a 类型化二进制公开与持久前保护

产品模型工厂前原快照经Action Runtime依赖生命周期传至实际POSIX/Windows Supervisor的保护端口。原Process Secret Provider和环境批准仍独立；启动失败及退出回收快照，配置不含新材料字段或新增服务。

[完整增量详设](../changes/m09-4a-typed-binary-output-publication.md)提供接口/字段、四种图、伪代码和逐步源码阅读路径；
[固定版本验收](../validation/typed-binary-publication-2026-09-28-v1/README.md)区分真实本机Owner、产品合同替身、独立旧版负例及完整回归。
普通自定义Base64、历史Session、跨重启正文证明、其他出口与整体发布仍开放，不能从当前切片推导全部Secret安全。

### 正式Patch回滚与同源能力目录

同一`workspace_patch_enabled`控制原Patch与`rollback_workspace_patch`，不新增配置版本、数据库或第二套权限。
[`_rollback_component`](../../src/harnessix/product_actions/action_composition.py)复用Patch能力及执行器证明，
捕获独立Rollback Binding；Report、Catalog和Router始终按同一verified集合构造。
[`diagnose_product_actions`](../../src/harnessix/product_actions/action_diagnostics.py)使用相同Descriptor/Binding及平台门，
不创建事务、Lease、Process或Session状态；专项在固定同一探测时间时比较Doctor和真实运行组合报告的全部字段，包含有效期与摘要。

回滚上下文在Router规划前调用[`authorize_workspace_rollback`](../../src/harnessix/product_actions/workspace_rollback.py)。
使用本认证Thread原成功调用和效果，不把共享Workspace、模型UUID或Fork继承历史当作授权。
同Thread来源通过后，专用Review Provider复用[`publish_workspace_review`](../../src/harnessix/product_actions/workspace_patch_review.py)
发布完整逆向Diff，使用原Artifact作用域、稳定ID及Session序列校验；CLI/TUI/SDK不新增审批协议。

默认`run_product_stdio`专项以真实产品Root、Session Key、SDK及文件执行器验证等待后重开、
新批准、三文件回滚、完整备份恢复与两个硬退出窗口，只有Provider由ScriptedProvider替代。
产品备份沿用六库与Key布局；不从离线结果推导真实模型质量、消费者Windows11或最终新Wheel原生验收。
部署、错误码、恢复边界和源码映射见[总体详细设计](../changes/m09-r4-product-patch-rollback.md)
及[统一验证材料](../validation/product-patch-rollback-2026-09-30-v1/README.md)。

### 完整父历史新代际消费者

默认产品Patch与Rollback使用Snapshot v2、Execution Plan v3、Action Route v2以及Workspace事务领域v2／物理壳v3。
完整父观察通过同一私有CAS验证，人工批准仍绑定完整新指纹；旧领域Schema和历史字节不扩张、不重签。
Execution数据库首次新记录提升至2，Audit首次新Route提升至3，Workspace首次新事务提升至3；
只读Reader与全状态备份必须共同完整解引用，不捕获、迁移、执行或补签。
旧Process及Git Bridge尚未联合切换，不能将新Patch链路或本机测试解释为其生产验收。
模型接口、16文件公开Patch上限、取消、Lease／Root／Owner和错误语义保持。
字段、部署升级、接口、源码调用链及验证范围见
[联合接入详细设计](../changes/m09-r4-workspace-parent-closure.md#13-联合接入的实现与源码阅读入口)。

### 产品Git交付来源与共用Patch归属Reader

[`完整总体与详细设计`](../changes/m09-r4-product-git-delivery-source.md)把实际产品Patch成功后的
修改归属、连续版本链和当前最终版本冻结为[`正式来源合同`](../../src/harnessix/product_actions/workspace_patch_source_contracts.py)。
[`workspace_patch_source.py`](../../src/harnessix/product_actions/workspace_patch_source.py)是唯一同Thread成功Patch归属Reader，
既有[`Rollback入口`](../../src/harnessix/product_actions/workspace_rollback.py)复用该Reader，原公开错误、新Diff、新批准与执行恢复保持。

`git_delivery_source.py`先完成整个显式选择集合的会话预检，
再沿原Route和Transaction验证published来源；按成功Result持久顺序合并同路径before/after，遗漏中间修改拒绝。
当前Workspace根在读成员前核验，成员完整存在性、SHA、长度与模式必须等于最终after，读取后再复核Snapshot。
净零路径也核验；无关用户文件正文不读取，Model给出的事务顺序不影响合并顺序。

该来源不含正文和绝对根路径，规范Digest只证明完整性，不是MAC或新Approval。
宿主必须从原认证Session Reader取得Thread，重新验证来源而非缓存后转交；取消与期限由必需checkpoint回调传播。
无新DB、目录、配置字段、依赖、Catalog广告或SDK执行方法。原Git宿主仍拒绝脏来源，
**Commit/Checkpoint产品接线与R4仍开放**，后续Git基准绑定、完整状态备份、Diff/批准、Lease与Ref CAS不得跳过。

[`统一验证材料`](../validation/git-delivery-source-2026-09-30-v1/README.md)包含真实产品Patch、默认认证SDK重开、
原Git HEAD/Index不变、负对照、安装包字节与回归结果；离线ScriptedProvider不计为真实模型质量。

### 完整用户观察的正式Core2与耐久恢复

[完整详细设计](../changes/m09-r4-git-observed-core.md)定义独立Core2/Plan2。新代际唯一保存完整UserObservation，
原CAS存读、Route恢复和原材料算法均保留所有字段，不把配置值塞入旧名称字段。
原Core1/Plan1字节兼容，错代际拒绝，不新建Store、SQL或认证用途。
本组件仅闭合数据与IO边界；默认Planner/Executor及Git业务写与恢复仍待实施；正式Review组件见下文。

[正式组件验收](../validation/git-core-observation-2026-10-07-v1/README.md)留存同候选安装、原Schema及门禁字节、完整测试和失败证据；
声明合同/原CAS验证与真实认证SDK回归分别记录，不据此关闭默认Git业务或商业发布门禁。

### 待审批 Git 业务关联的实际认证边界

[业务关联详设](../changes/m09-r4-git-prepared-link.md)新增内部
`ProductGitPreparedLinkLedger`。
它从原实际资源形成完整 Plan2/审批请求，在原已有 GitDB v2 事务内写一条 prepared 事件及原 MAC/尾锚，
不接受任意外部模型作为签发来源。调用方拥有原锁、连接及最终提交/回滚。

`业务证明`使用真实认证等待审批历史、
首个 pending Call、唯一 started 审批项目、原 build_approval、完整 Core/CAS 和 Review 全页；
`业务回读`先核验原全部物理认证，
再核对全部正文、所有冗余归属列及 claims。任意错误关联或未实现业务表均拒绝，不修复或补签。

全集末端复核使用[操作局部同步只读控制](../../src/harnessix/workspace/terminal_read_control.py)，
只绑定原事务 Store、Audit 与同次 Ledger 内部控制。Core、Source、Route 父闭包和完整 CAS
仍沿原算法重读；不覆盖共享构造回调、不重新打开替身 Store，也不在该作用域执行写入。
正常异步认证继续执行原 SDK 回调。实际认证 SDK 与最终安装候选仍须另行验收。

组件只覆盖当前 prepared 阶段，默认未注册。Ledger `_authenticate` 已在原 pending Proof 后消费完整 U，覆盖 prepare、重试、全部关联及发布后回读。原 TTL、512KiB、60秒及 Native18保持；
后续真实业务批准、Bridge/A/T2/D、独立 Commit、完整生命周期 Loader 和 Backup2仍未闭合。

### Git 原 Owner 与短只读新鲜观察

[详细设计](../changes/m09-r4-git-readonly-owner-fence.md)复用唯一原
[`_read_runtime_owner`](../../src/harnessix/trusted_actions/ownership_store.py#L48)算法；默认仍查询原 `_db`，
新增 keyword-only `database` 仅用于内部观察视图，不赋值或替换原连接。原 `_assert_runtime_owner`
仍先执行终端写保护，并在原 BEGIN IMMEDIATE 写事务内核验。
`Git Host`首末验证原 Audit/连接/Fence/字段、
原 Session/Scope 与显式事务门禁；先查原连接，再由
`短观察`打开同路径原 `readonly_database`，
在独立新快照中复用原算法，并在本次检查内关闭。已有文件的 dev/ino 门禁仅检测可观察路径替换，不证明原 DB FD 来源。

观察初始化执行连接级 `query_only`、`foreign_keys` 两项 PRAGMA，随后唯一原 Owner SELECT；
不创建业务 Store、Token、Schema、账本或业务行，不进入共享 checkpoint、不复用连接或缓存通过结论。
mode=ro 与 query_only 禁止业务写入，但保留 SQLite WAL/SHM 锁协调，不能称物理零触碰。
观察入口显式接收构造阶段冻结的原连接；工厂重绑当前 `_db` 后返回原连接也会拒绝，且不关闭原连接。
独立 Connection 子类拒绝前由原生基类关闭，不执行可覆盖的清理回调。
原隐式旧快照反例在固定安装件中拒绝；原失败仍作为历史证据保留。
[限定验证报告](../validation/git-owner-fresh-view-2026-10-07-v1/README.md)列出源码、实际SDK、安装与资源清理成绩。
这不证明查询后的永久 Owner、ABA、OS 锁/FD或完整 B7，也不启用 approved Writer 或关闭商业门禁。

### Git 原决定 Ledger 与同锁恢复

`ProductGitDecisionLinkLedger`
借原 prepared Ledger 的全部资源，在原受控事务内认证、追加或精确复用决定，返回仍未提交。
`recover_decision_link`
要求原 Task、原 Runtime 锁 acquire、原 factory/bind，且无调用方已有事务；先私有只读认证 prepared 目标，
再在 Git 写事务外同锁同步原 Session，最后开启本次原事务、消费唯一 Ledger、原提交门和 COMMIT。
失败不代管已有/替换事务，清理不遮盖首异常，确认丢失回读复用而非重新 decide；仅一个60秒绝对预算。
只读登记/事务观察允许受管子 Task 检查原父窗口，不能授予 SQL；完整认证仍在 I/O、发布及提交边界执行。
这两个正式内部组件没有默认注册、不执行 Git 效果、不关闭完整 B4/B7 或原生门禁。
三态正式追加、批准后取消拒绝及决定提交间隙已建立实际 SDK 回归；这不放行默认写入口。
详设、失败顺序红例及同包验收统一见[内部恢复集成](../changes/m09-r4-git-approved-link.md#138-正式内部代码集成与回归)。

来源／Review 原生控制按[分层读取设计](../changes/m09-r4-git-checkpoint-preparation.md#16-来源读取子-task-与-review-的原生控制)实现：原子 Task 创建自身控制，只读观察不转移父 SQL 权限；局部字段观察不调用动态宿主方法，首末仍完整认证。Source 的[Snapshot 计算端口](../changes/m09-r4-git-checkpoint-preparation.md#17-已验真父历史与-snapshot-重编码的纯计算端口)及[归属 Reader 传递](../changes/m09-r4-git-checkpoint-preparation.md#18-原-patch-归属-reader-的显式计算进度与异常归属)保留实际读取、原 Store 观察、两次完整复核和旧 foreign 轨迹；组合观察可能 I/O，不将整个 Reader 降级为纯段。U／原 prepared Source 边界只解本次自建异常标记，原嵌套对象不递归解包。User 实现摘要纳入共享控制；默认完整 Writer 仍未启用。

审批历史 `_read_evidence` 同样转发原 Ledger 的合格只读观察与同次 Source scope，详见[完整 U 消费链](../changes/m09-r4-git-prepared-approval-history.md#52-完整-u-的真实消费者接口与调用链)。不另建权限或预算；原 Proof、U、完整检查成功后才登记读集合，默认 Writer 仍不因此启用。

[Blob 来源与审批纯投影](../changes/m09-r4-git-checkpoint-preparation.md#19-blob-控制来源端口与审批内存投影)由产品组合根显式装配：端口保持原 Store／方法绑定并拒绝重绑；仅审批已读事实进入内存纯段，原 Session／Route／CAS 和追加后二次完整复核不减少。

原 User **采集**现显式接入准备器的冻结只读观察，实际托管子 Task 创建其控制，不继承父 SQL／Owner 权限；
默认及 unknown／foreign Full 路径、真实 CAS、全部末段来源复核与原 60／120 秒期限保持。
原取消对象的首失败归属、回调冻结及纯模型同字节设计见
[采集接线详设](../changes/m09-r4-git-checkpoint-preparation.md#112-原-user-采集子-task-的只读进度接线)。

来源文件仅在原创建 Task／线程的 exact 控制下进入同步只读段，首末完整认证，
原路径／FD／分块检查和关闭不减；未知及 foreign 旧轨迹保持，详见
[来源文件读取合同](../changes/m09-r4-git-checkpoint-preparation.md#113-来源文件的同步只读段)。
材料恢复另补齐[父历史读后纯计算接线](../changes/m09-r4-git-checkpoint-preparation.md#114-材料父历史的读后纯计算接线)，
物理CAS／规范验证仍Full，exact同Task展开及完整摘要段内Local、首末Full，unknown／foreign原轨迹保持。
当前同包834个唯一关联节点通过、7项平台跳过，564成员与源码／Wheel／安装字节一致；
不将早先来源文件候选901项重复累加。
当前原深目录v28仍只完成审批事实COMMIT和六项原断言；只读重开时原Turn过期，
重开成功及全部外部副作用断言仍未证明。它不是Git业务提交，也不关闭默认Writer、P1、B4/B7或商业门禁。

## 14. 增量记录

以下各小节原样移自Product Config模块设计开头的增量小节，按原文顺序排列。

### 当前增量：连上的MCP Server只跳过定义不合规的工具（ADR 0127第3版）

- [`mcp_composition.py`](../../src/harnessix/product_actions/mcp_composition.py)的`ProductMcp`新增`skipped`：连上的
  Server因定义不合规而跳过的工具（`mcp.runtime.McpSkippedTool`），按Server的启动顺序、同一Server内按原名。此前一个
  工具不合规整个Server都不启用（`mcp_tool_schema_invalid`进`failures`）；现在只有这个工具不注册，同一Server的其他
  工具照常注册与审批。`_connect`在有跳过的工具时记一条警告，只含Server标识与个数，不记工具名与原因（它们经握手
  结果到界面）。

### 当前增量：命令在Claim之前复核Owner与沙箱证明，升级前的批准以“计划已过期”结束（ADR 0142第2版）

- Process Owner的实现摘要（[`posix_process_implementation_digest`](../../src/harnessix/processes/supervisor_capabilities.py)、
  Windows同名函数）按Owner源码字节与解释器身份计算，任何发布都会改变它；它进入能力证据、沙箱Profile摘要与进程资源属性。
  因此升级前规划、升级后才批准的命令不再与当前证明一致。这是有意的，变化的是发现它的位置：现在在Router的Claim之前。
- [`native_process.py`](../../src/harnessix/product_actions/native_process.py)：从`_validate_route`拆出`_expected_resources`
  （按当前证明重新解析资源声明）与`_route_matches_attestation`（纯比较：资源声明、能力证据、沙箱绑定、按平台绑定的环境）。
  新的`_verify_route_current`用同两个函数，不一致时抛出`execution_plan_stale`，由`build_native_process_definition`注册为
  `verify_plan_current`，覆盖`host_command`（macOS、Linux、Windows）、Seatbelt、bubblewrap与外部边界。
- [`process_action.py`](../../src/harnessix/product_actions/process_action.py)（容器命令）：同样拆出
  `_expected_process_resources`与`_process_route_matches_attestation`（另比较镜像证明、容器引擎与凭据版本），
  `_verify_process_route_current`由`build_product_process_definition`注册。
- 执行器里的`_validate_route`与`_validate_process_route`行为不变，仍是Claim之后的最后一道核对（`native_process_plan_mismatch`、
  `process_profile_plan_mismatch`）。用户看到的是一条“未执行”的失败结果，本轮继续，模型按当前证明重新发起、再次审批。
- 回归：`tests/product_actions/test_upgraded_owner_stale_plan.py`（两段进程生命模拟升级：`host_command`、透传的bubblewrap、
  容器命令）；Router层见`tests/trusted_actions/test_plan_currency_check.py`。

### 当前增量：产品运行时的Supervisor保有待命Owner（ADR 0168第2版D6）

- [`_process_supervisor`](../../src/harnessix/product_actions/action_runtime.py)在POSIX上以`standby_owner=True`构造本次产品启动
  共享的`PosixProcessSupervisor`：每条命令交出Start帧后为下一条命令提前启动Owner，下一条命令不再等解释器启动与
  导入（Linux评测机上约215毫秒）。命令Profile、原生命令Profile和借用该Supervisor的Git进程宿主都经过它；每次启动
  的第一条命令仍现场启动。Windows仍每条命令现场启动Owner。
- 批准、Lease、审计与沙箱前缀的内容和顺序不变：待命Owner不带任何一条命令的配置，读到完整的Start帧之前不创建
  目标进程；产品配置与Action配置的Schema不变，没有新增开关。直接构造Supervisor的用途（独立Git、评测检查Profile）
  默认不开启。细节、安全论证与三平台验证清单见[Process Runtime模块设计](processes.md)开头的增量小节与ADR 0168
  “修订（第2版）”。
- 测试：[`tests/benchmarks/test_command_path_bench.py`](../../tests/benchmarks/test_command_path_bench.py)在真实产品运行时上
  核对三条命令只有第一条现场启动Owner。

### 当前增量：Seatbelt沙箱可写入macOS用户临时目录（ADR 0111第2版，Beta Issue #44）

- `native_sandbox.attest_native_sandbox`在Seatbelt下把`darwin_user_temp_dir()`加入`write_roots`（`_seatbelt_user_temp`）；HOME、工作区或受保护的状态目录位于其中、或取不到该目录时不加，策略与此前相同。负责人2026-11-18选方案A。

### 当前增量：命令文本的免询问判定（ADR 0128，0.10.0b14）

- [`command_rules.py`](../../src/harnessix/product_actions/command_rules.py)只看命令文本、不执行、不访问文件系统：`simple_command`把一条简单命令切成单词（复合命令、重定向、子表达式、变量、转义和非ASCII字符返回None）；`read_only_paths`识别内置只读命令并返回它引用的工作区相对路径；`rule_prefix`、`rule_matches`、`rule_label`处理“以后不再询问”的命令前缀；`allowed_relative_path`供调用方复核解析符号链接后的路径。路径检查沿用读工具的`WorkspaceReadPolicy`，免询问读到的内容不多于读工具。POSIX与PowerShell两套规则分别用对抗性用例覆盖（引号拼接、通配符、Windows尾点与短名称、`-参数:值`、弯引号等）。
- ADR 0128第2版（2026-11-29）：`read_only_paths`对内置只读命令里会写文件的选项返回None，交给用户：`tree`的`-o`（把列表写进指定文件，可覆盖工作区内任意非敏感文件）与`-R`（在每层子目录写`00Tree.html`），`file`的`-C`（写出`<魔数文件>.mgc`）。短选项逐个字母检查（`tree`接受`-ao`合写），长选项连同缩写检查（`file`的`--comp`即`--compile`）。其余内置只读命令逐个核对过，没有写文件的选项；PowerShell的只读集合不含这两个命令。

### 当前增量：启动前失败归为确定未执行（0.10.0b13）

- 宿主与原生进程执行器在Lease确认不存在时，把`execution_environment_denied`、`process_spec_invalid`归为确定未执行（`process_preflight_failed`）：二者都发生在建立Lease、创建进程之前。此前被报成效果未知并中止整轮，Windows上每条命令都如此。详见[进程模块设计](processes.md)。

### 当前增量：原生 Profile 扩展到本机沙箱（ADR 0111 第 1 步）

- **合同扩展**：`ProductNativeProcessProfile.backend` 增加 `seatbelt`、`bubblewrap`（本机沙箱）与 `host`（逐条批准的沙箱外命令，ADR 0113）；`workspace_mode` 增加 `read_only`；新增 `write_roots` 与 `allow_workspace_env_files`。
  - 新字段取默认值时不序列化，外部边界 Profile 与已有 Action 配置的摘要不变。
  - 沙箱专属字段只允许沙箱后端使用；非外部边界后端的环境预设不得覆盖 `HOME`、临时目录、`XDG_*` 与缓存变量。
- **bubblewrap 已接线**（第 2 步）：
  - [`native_sandbox.py`](../../src/harnessix/product_actions/native_sandbox.py) 用启动时的工作区与状态目录（`NativeSandboxSite`）探测后端、推导策略，并把执行计划绑定为 `host_sandboxed/bubblewrap/none`。
  - 每条命令启动前：复核后端身份，清空私有 TMPDIR，遮盖工作区 `.env`。
  - 资源声明：工作区读或写、`write_roots` 写；断网时不声明网络资源。
  - 启动准备失败按 `process_preflight_failed` 记为未执行：共享宿主执行器现在把派生 `ProcessSpec` 纳入与启动相同的失败判定。
- **Seatbelt 已接线**（第 3 步）：
  - 证明阶段读取 App Server 环境与 `scutil --proxy` 中指向本机的代理端口，计入策略；
  - 用将要执行的同一份策略试运行一次，系统拒绝时报 `seatbelt_preflight_failed` 并省略工具；
  - 放行宿主回环，执行计划如实记为 `host_sandboxed/seatbelt/full`，资源声明包含网络连接。
- **沙箱外命令**（第 4 步，ADR 0113）：
  - `backend: "host"` 的原生 Profile 提供 `host_command.<id>`（执行器 `product.host-command.<id>`），必填 `reason`；
  - 计划如实记为 `host_guarded/host/full`，环境继承白名单并额外继承代理变量；
  - 始终需要人工批准。
- **宿主自动批准**：
  - [`sandbox_approval.py`](../../src/harnessix/product_actions/sandbox_approval.py) 只批准按 Router 持久计划复核确为本机沙箱命令的审批，批准人为 `harnessix:sandbox-policy`；
  - 组合根在存在沙箱命令时提供应答器，`server.py` 把它传给 Agent 运行时。
- **零配置**：
  - [`zero_config.py`](../../src/harnessix/product_config/zero_config.py) 在用户入口显式请求时（预检请求的 `zero_config_actions`，App Server 的 `--zero-config-actions`），按本机探测生成命令工具：沙箱可用时为 `exec_command.shell` 加 `host_command.host-shell`，不可用时只有后者，并在说明中写明原因；
  - `load_product_action_config(None, zero_config=True)` 才使用它；不传时仍是原内建配置。
- **系统指令**：存在本机沙箱或沙箱外命令时，使用 `harnessix.native-execution-instructions/v5`（v4起要求工具调用之间的进度说明也使用用户的语言；提交时缺少Git作者身份就询问用户，不得沿用历史里其他人的身份；v5加入完成规则：只做被要求的事，用项目已有的检查验证一次，无法用现有工具验证的要求写进最终回答而不另造检查手段，做完立即给出最终回答，ADR 0149）；只有外部边界命令时使用 `harnessix.external-boundary-execution-instructions/v3`（ADR 0121第2版：命令直接在任务环境运行、改动保留，不断言网络，执行环境一段以外与通用指令逐字相同；v3按ADR 0134删除“临时文件只放/tmp”）；容器使用通用指令（`harnessix.generic-execution-instructions/v6`）。三者自2026-11-09起允许把同一文件最近一次成功`apply_patch_batch`结果中的`changes[].content_sha256`直接用作下一次修改的前置摘要，不必为取摘要重读（v1/v3只认完整read_file结果）。三者之后都附带同一份工作习惯片段（ADR 0134；自2026-11-28为`harnessix.working-habits/v3`，同日通用指令升为v7、外部边界指令升为v4并加入与本机指令相同的完成规则，ADR 0181）。
- **诊断**：Doctor 为沙箱原因码给出修复动作标识，例如 `install_bubblewrap`、`enable_unprivileged_user_namespaces`、`run_outside_sandboxed_parent`。
  - 零配置时 [`preflight_actions.py`](../../src/harnessix/product_runtime/preflight/actions.py) 用一次探测同时生成命令工具和建议性检查 `product_native_sandbox`（可用：`native_sandbox_<后端>`；不可用：原因码与修复标识），不影响能否启动；`run_product_preflight(sandbox_probe=...)` 可注入探测。可读说明在 `product_ui` 渲染时查表，报告合同不变。
- 进度见[原生进程沙箱变更设计](../changes/native-process-sandbox.md)。

### 当前增量：Skill产品装配（ADR 0125）

`skill_composition.py`在启动时发现`~/.harnessix/skills`和`<工作区>/.harnessix/skills`，把两个只读工具注册到Router，并由`CompositeAgentActionGateway`与内置Action合并（ADR 0210之后不再注册，见下一节）。没有可用Skill时不注册工具，也不写提示词。目录快照放在进程私有临时目录，因为状态备份只接受固定文件清单。`skill_diagnostics.py`为`harnessix skills list`生成清单，并反查未被采用的文件。

清单对每个问题写出位置、原因与改法，末尾附问题码（`skill_diagnostics._REASONS`）：没有被采用的文件写作“未采用：<来源>/<路径>：<原因>（<问题码>）”；Skill目录里的凭据类文件或目录只是不提供给Agent，写作“已跳过：…”（`_SKIPPED_ENTRY_REASONS`），同目录的Skill不受影响；符号链接与特殊文件仍写作“未采用”并说明只接受普通文件和目录，因为用符号链接放进来的整个Skill目录确实没有被采用。Skill目录本身是符号链接、Junction或不是目录时，`skill_composition.partition_product_skill_roots`把它连同错误码一起返回，清单最后列出这个目录与原因；Agent启动时仍只记一条警告日志并跳过。0.10.0b64及以前清单只有问题码，被拒绝的Skill目录只在终端留下一行英文日志。回归见`tests/skills/test_agent_tools.py`。

### 当前增量：Skill工具交给工具网关的直接层（ADR 0210）

- [`skill_composition.open_product_skills`](../../src/harnessix/product_actions/skill_composition.py)不再接收Router与规划环境，发现Skill后交出`ProductSkills(catalog, tools)`，其中`tools`是`skills.agent_tools.SkillAgentTools`（直接层来源）；退出时照旧删除临时目录里的快照库。
- [`extension_composition`](../../src/harnessix/product_actions/extension_composition.py)的受管网关只剩MCP，Skill定义不再注册到Router；产品Server把Skill工具与编码工具合成直接层（见[产品运行时模块设计](product-runtime.md)）。
- Skill调用因此不写执行计划库与审计库；审计库里升级前留下的Skill计划不被会话引用，启动扫描只对内置Route计算“没有会话引用”，不受影响。回归见`tests/product_runtime/test_product_skill_tools.py`。

### 当前增量：外部边界原生命令Profile（ADR 0121）

`ProductActionConfigV1.native_process_profiles`（为空时不序列化，旧配置摘要不变）声明不经容器执行的命令Profile，
本期后端只有`external_boundary`：隔离由启动Harnessix的一方提供（如Harbor任务容器），Harnessix不另加沙箱。
- 装配：配置显式声明且App Server环境`HARNESSIX_EXTERNAL_BOUNDARY=1`时才验证；否则能力报告省略并给出
  `external_boundary_unasserted`或`process_owner_unavailable`，不降级。Doctor与运行时共用同一份无状态证明。
- 执行：工具名`exec_command.<id>`、执行器`product.command-profile.<id>`，与容器命令Profile共用身份（ID互斥），
  公开输出合同、审批规则与启动恢复不变。执行计划记为`host_guarded/host/full`，能力提供方`external-boundary`。
- 语义：命令以工作区根为当前目录直接读写，改动保留；只得到Profile预设环境变量，不继承App Server环境；
  系统指令使用如实描述这些语义的外部边界版本（见上文“系统指令”）；
  非零退出码报`process_nonzero_exit`，超时、输出上限、账本对账与Eval测试Profile共用
  [`host_process_action.py`](../../src/harnessix/product_actions/host_process_action.py)宿主执行器。
- 回归：[合同与证明](../../tests/product_actions/test_native_process_profile.py)、
  [端到端执行](../../tests/product_actions/test_native_process_action.py)。
