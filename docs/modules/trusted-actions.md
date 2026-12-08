---
doc_type: module-design
status: current
version: 69
code_revision: ade635f5815029878e75e614c2d6a457515de47e
owners:
  - core
modules:
  - trusted_actions
related_adrs:
  - docs/adr/0212-startup-recovery-ends-a-turn-with-an-unknown-result.md
  - docs/adr/0210-skill-tools-run-in-the-direct-tier.md
  - docs/adr/0172-key-and-certificate-files-are-writable-with-hidden-diffs.md
  - docs/adr/0170-windows-short-names-are-denied-for-model-paths.md
  - docs/adr/0097-typed-binary-publication-and-owner-protection.md
  - docs/adr/0065-platform-capability-ports-and-execution-plan.md
  - docs/adr/0066-sandbox-network-and-secret-boundaries.md
  - docs/adr/0068-transactional-workspace-and-git-delivery.md
  - docs/adr/0069-unified-coding-action-risk-route.md
  - docs/adr/0073-mcp-catalog-binding-and-sandbox.md
  - docs/adr/0074-skill-snapshot-and-hook-action-boundary.md
  - docs/adr/0080-capability-proven-product-action-composition.md
  - docs/adr/0081-single-coding-agent-product-boundary.md
  - docs/adr/0091-action-runtime-fencing-and-bounded-reconciliation.md
  - docs/adr/0113-sandboxed-command-approval-and-host-escalation.md
  - docs/adr/0136-readable-tool-aliases-and-model-facing-feedback.md
  - docs/adr/0142-stale-approved-plan-fails-without-effect.md
related_tests:
  - tests/trusted_actions/test_plan_currency_check.py
  - tests/product_actions/test_upgraded_owner_stale_plan.py
  - tests/product_actions/test_patch_key_certificate_files.py
  - tests/delivery/test_windows_short_names.py
  - tests/product_actions/test_patch_protected_paths.py
  - tests/product_actions/test_stale_approved_plan.py
  - tests/trusted_actions/test_process_preview_projection.py
  - tests/product_config/test_git_fresh_owner_reader.py
  - tests/trusted_actions/test_runtime_owner_observer.py
  - tests/trusted_actions/test_readonly_runtime_fence.py
  - tests/delivery/test_terminal_read_control.py
  - tests/trusted_actions/test_agent_preplanning.py
  - tests/trusted_actions/test_argument_feedback.py
  - tests/product_runtime/test_profile_argument_feedback_sdk.py
  - tests/product_actions/test_product_patch_rollback.py
  - tests/product_runtime/test_product_rollback_sdk.py
  - tests/product_state/test_product_state_restore.py
  - tests/trusted_actions/test_publication_recovery.py
  - tests/trusted_actions/test_router.py
  - tests/trusted_actions/test_agent_gateway.py
  - tests/product_actions/test_action_catalog.py
  - tests/product_actions/test_action_runtime.py
  - tests/product_actions/test_process_action.py
  - tests/integration/test_product_process_profile.py
  - tests/trusted_actions/test_schemas.py
  - tests/mcp/test_runtime_actions.py
  - tests/mcp/test_server.py
  - tests/skills/test_runtime.py
  - tests/governance/test_product_runtime_convergence.py
  - tests/product_actions/test_action_recovery.py
  - tests/trusted_actions/test_sandboxed_command_policy.py
supersedes: []
---

# Trusted Actions模块设计

## 当前增量：Skill调用移到直接层后共用的规则，与不需审批调用的中断恢复（ADR 0210）

- 产品的`skill.load`与`skill.read_resource`走工具网关的直接层（ADR 0210），本包不再为它们建计划、写审计。为了让模型看到的结果与受管层逐字节相同，直接层与受管层共用三处规则，不各写一份：
  - [`planning.decode_model_arguments`](../../src/harnessix/trusted_actions/planning.py)：先查疑似明文凭据字段（`raw_secret_rejected`），再按输入合同解码；合同错误的说明同规划拒绝（`tool_invalid_arguments`，`invalid_argument_message(..., trusted_action=True)`）。`_normalize_invocation`与`decode_action_arguments`改为调用它与`decode_model_input`，行为不变。
  - [`public_outcomes.public_execution_failure_code`](../../src/harnessix/trusted_actions/public_outcomes.py)：按执行阶段的公开码表归一错误码，未登记的为`action_failed`；`_registered_code`与它共用`_is_registered`。
  - [`agent_gateway_output`](../../src/harnessix/trusted_actions/agent_gateway_output.py)的通用说明：没有专门说明的失败给模型的那一句，`_FAILURE_MESSAGES`只留过期计划一条。ADR 0210第2版起Skill直接层用自己的通用说明，这里改回私有的`_GENERIC_FAILURE_MESSAGE`，只给受管层用，文字不变。
- [`builtin_success._skill_content_is_planned`](../../src/harnessix/trusted_actions/builtin_success.py)只比较计划参数里的目录摘要与清单摘要，`skill_name_resource_identifier`删除：模型调用不再建计划，显式宿主的计划参数本来就带完整摘要。
- 不需审批调用的中断恢复：策略放行的调用执行中进程退出，重开续跑时[`prepare_action`](../../src/harnessix/trusted_actions/agent_gateway_support.py)拿到同一份停在`running`的计划。此前它把这份计划交给只接受终态的`_project_status`，抛出`trusted_action_not_terminal`；启动恢复的异常使启动失败，而重开时什么都没写，于是每次启动都失败（b65上Skill读取中退出即如此，实测三次重开都失败）。现在与审批后执行、`recover_action`相同：`running`与`reconciling`先经`recover_interrupted_plan`收敛为`unknown`，之后只对账、不重新执行，结果来源为`recovery`。对账得不出结论时结果记为`unknown`；ADR 0212起启动恢复按运行中的同一规则以`interrupted`（`uncertain_effect`）结束那一轮，启动不再失败（此前这次启动失败、再次启动才能打开）。回归：`tests/agent/test_trusted_action_runtime.py::test_runtime_reopens_after_crash_inside_a_governed_read_that_needs_no_approval`。

## 当前增量：只读写当前格式的审计库与计划（ADR 0200）

beta阶段不再读取0.10.0b1之前写下的数据（[ADR 0200](../adr/0200-beta-drops-old-data-compatibility.md)）：

- [`store._decode_plan`](../../src/harnessix/trusted_actions/store.py)只按`spec_version`选择Route计划的版本，
  缺少该键的计划行以`action_audit_store_corrupt`报告，不再按第1版读取；任何版本都没有写过这样的行。
- 审计库只接受存储版本"2"与"3"；"1"（没有Owner代次与Operation表的库）不再升级，读写与只读打开都以
  `action_audit_store_version`拒绝，库保持原样。产品启动前的旧数据预检已把它报告为
  `product_state_version_unsupported`。
- 删除`legacy_projection.py`：[`agent_gateway_support.recover_action`](../../src/harnessix/trusted_actions/agent_gateway_support.py)
  在调用的Tool合同已变化时原样抛出`trusted_tool_contract_changed`，不再为旧custom来源的已终结Route补出无正文结论。
- [`builtin_success._validate_patch_summary`](../../src/harnessix/trusted_actions/builtin_success.py)只接受
  `spec_version`为v2或v3的Patch输出，没有标签的五字段v1输出（2026-11-08停写）按合同不符拒绝。
- [`public_outcomes._process_summary`](../../src/harnessix/trusted_actions/public_outcomes.py)只用
  `PublicProcessOutputSummaryV4`校验Process输出，不再按`version`选v1～v3；
  [`agent_gateway_output._nonzero_exit_feedback`](../../src/harnessix/trusted_actions/agent_gateway_output.py)只认v4的
  诊断预览（`_PREVIEW_VERSION`）。见[Process模块设计](processes.md)。

## 当前增量：Skill工具失败时给模型固定的英文说明

- ADR 0210之后这七条说明在[`skills.agent_tools._FAILURE_MESSAGES`](../../src/harnessix/skills/agent_tools.py)，本包的
  `agent_gateway_output._FAILURE_MESSAGES`只留过期计划一条，见“Skill调用移到直接层后共用的规则”一节。原先登记七个Skill
  错误码：`skill_not_found`、`skill_name_conflict`、`skill_content_changed`、`skill_resource_not_found`、
  `skill_resource_path_denied`、`skill_resource_limit`、`skill_resource_invalid_utf8`。每条按ADR 0129的约定用英文，
  先说发生了什么，再说最小的改法，例如`skill_name_conflict`说明有多份同名Skill、清单里带`user/`或`workspace/`
  前缀，用户没有说用哪一份时先问用户、等用户选择，再按选中的限定名（`user/<名字>`或`workspace/<名字>`）重新调用，`skill_content_changed`说明重启之前再调用结果相同、请用户重新启动Harnessix、重启后再读取
  就能得到新内容。
- 0.10.0b64及以前这七个码给模型的只有通用说明“Trusted Action未成功；详细事实请查询审计记录”，模型在回答里
  原样转述，也不知道该怎么改。2026-12-06的Skill端到端测试在三个平台上都看到了。
- 说明会留在对话历史里，重启后继续这段对话时模型仍会读到，而它看不出Harnessix已经重启过，所以说明不写“不要重试”
  这类无条件的禁止。第一版写了“Do not retry”，2026-12-06 Windows复测中用户重启后明确要求重新读取，DeepSeek仍按这句
  拒绝调用（macOS、Linux各1次没有出现）。
- 说明是固定文本，不含Skill名称、路径或文件内容。对话区仍由`product_ui/tool_summary._ERRORS`按错误码显示中文原因。
- 回归：`tests/skills/test_agent_tools.py`、`tests/product_ui/test_tool_summary.py`（每个有英文说明的Skill错误码在对话区都有
  中文原因）。

## 当前增量：旧版本记录的修改的公开错误码（ADR 0200）

- [`public_outcomes._PATCH_EXECUTE`](../../src/harnessix/trusted_actions/public_outcomes.py)（对账阶段沿用）登记`workspace_patch_recorded_by_old_version`，补丁执行与对账的结论保留这个码，不再被换成通用码；[`public_errors._GATEWAY_ERRORS`](../../src/harnessix/trusted_actions/public_errors.py)的`context`阶段登记同一码，固定消息“这次修改由 0.10.0b40 或更早的版本记录，当前版本无法复核，不能回滚”。回滚的规划上下文以此结束这一轮，此前是笼统的`trusted_action_context_failed`。

## 当前增量：升级或宿主变化后过期的计划在Claim之前结束（ADR 0142第2版）

- [`TrustedActionDefinition.verify_plan_current`](../../src/harnessix/trusted_actions/router.py)（默认None）：
  `_prepare_execution`在原有复核与参数解码之后经`_current_plan_arguments`调用它，核对计划冻结的执行事实（能力证据、
  沙箱绑定、进程资源属性、命令环境）仍是当前宿主证明的那一组。不一致时它抛出`execution_plan_stale`，
  `_reject_stale_plan`照旧以`ready→failed`结束计划：没有Operation，不调用Executor，结果是确定的`failed`。
  它抛出的其他错误原样传出，Route不变。没有新错误码、新状态迁移或合同字段。
- 起因（0.10.0b63→b64候选，247上真实bwrap与终端界面）：b63规划的`host_command`停在待审批时界面被关掉，升级后批准。
  Process Owner的实现摘要按Owner源码字节与解释器身份计算，进入能力证据、沙箱Profile摘要与进程资源属性；升级后它变了，
  而此前只有执行器的`_validate_route`在Claim之后才发现，`native_process_plan_mismatch`被归为`unexpected_write_error`，
  Route由`running`进入`unknown`，界面显示“操作结果无法确认”，命令其实没有运行。
- 产品的原生命令（`host_command`、Seatbelt、bubblewrap、外部边界）与容器命令都注册了这一复核，见
  [Product Actions模块设计](product-actions.md)；补丁、回滚、MCP与Skill不绑定Owner证明，不注册。
- [`_validated_definition`](../../src/harnessix/trusted_actions/router.py)改用`dataclasses.replace`复制定义，
  注册时不再逐字段重建，新增字段不会被悄悄丢掉。
- 给模型的说明仍是`execution_plan_stale`原有的固定文本（“批准后、执行前工作区发生了变化……”），对升级这一原因
  不够准确，没有在本次修改。
- 回归：`tests/trusted_actions/test_plan_currency_check.py`、`tests/product_actions/test_upgraded_owner_stale_plan.py`。

## 当前增量：沙箱拦截时提示模型改用沙箱外命令（ADR 0176，Beta Issue #44后续）

- [`sandbox_denial.sandbox_denial_hint`](../../src/harnessix/trusted_actions/sandbox_denial.py)：计划沙箱级别为`host_sandboxed`、
  诊断预览stdout或stderr含`DENIAL_SIGNATURES`之一（写入被拒、只读文件系统、域名解析失败、网络不可达等，不含`Permission denied`
  与`Connection refused`）时返回`SANDBOX_DENIAL_HINT`；`agent_gateway_output._process_failure_feedback`只对`process_nonzero_exit`
  把它追加到非零退出说明之后。不写具体工具名，不授予权限。
- 回归：`tests/trusted_actions/test_sandbox_denial.py`、`tests/product_actions/test_native_sandbox_action.py`（真实沙箱）、
  `tests/product_actions/test_native_host_command.py`。

## 当前增量：本轮结束时尚未开始的调用记为未执行（ADR 0175，Beta Issue #37遗留）

- 收尾核对（`agent_gateway_support.recover_action`）按Route证明调用没有开始：没有Route的写调用由
  [`unplanned_result`](../../src/harnessix/trusted_actions/preparation_rejection.py)记为`cancelled`/`action_not_started`（只读调用照旧按本轮错误收尾）；
  [`close_unstarted_route`](../../src/harnessix/trusted_actions/preparation_rejection.py)取代`cancel_pending_approval`：`pending_approval`由`system.cancel`拒绝，
  原因按本轮结束方式为`turn_cancelled`、`turn_time_budget_exceeded`或新增的`turn_ended`；`ready`由
  [`operation_router.end_unstarted_plan`](../../src/harnessix/trusted_actions/operation_router.py)以`ready→failed`、`action_not_started`结束（Claim在调用Executor前原子提交`running`，`ready`即证明没有效果）。
  结果均为`cancelled`，Turn不再因它们以`uncertain_effect`中断。`ALLOWED_ROUTE_TRANSITIONS`的`ready→failed`说明同步扩展。
- 回归：`tests/product_actions/test_unstarted_calls_not_executed.py`、`tests/trusted_actions/test_gateway_error_runtime.py`。

## 当前增量：补丁与回滚的快照选用写目标策略，说明不再列出密钥与证书（ADR 0172）

- [`TrustedActionDefinition.patch_targets`](../../src/harnessix/trusted_actions/router.py)（默认False）：内置补丁与回滚为True。[`planning._plan_normalized_action`](../../src/harnessix/trusted_actions/planning.py)按它捕获两代快照，Router执行前按它复核（`verify_host_workspace_snapshot`），`_validated_definition`原样带上。
- [`preparation_rejection.py`](../../src/harnessix/trusted_actions/preparation_rejection.py)里`delivery_path_denied`的说明改为“protected (for example .git, .env, .ssh or id_rsa)”，删去密钥与证书文件和“运行时生成示例密钥”的建议，保留Windows 8.3短名称一句。下文“规划时写受保护路径只拒绝这次调用”的转换不变，密钥与证书文件已不会走到这里。
- 回归：`tests/product_actions/test_patch_protected_paths.py`、`tests/product_actions/test_patch_key_certificate_files.py`。

## 当前增量：时限已过仍未获批的Action以系统拒绝结束（Beta Issue #39）

- `preparation_rejection.cancel_pending_approval`（ADR 0175起并入`close_unstarted_route`）：除取消中的Turn外，Turn时限已过（`remaining_seconds(turn) <= 0`）而Route仍为`pending_approval`时，同样以`system.cancel`拒绝（原因`turn_time_budget_exceeded`），调用结果为`cancelled`、`time_budget_exceeded`（“审批超过本轮时限，Action没有执行”）。计划从未获批，未执行可以证明；此前收尾时记为未知效果，整轮以`uncertain_effect`中断。适用于审批晚于截止时间后的续跑与重启恢复。

## 当前增量：Patch拒绝说明提到8.3短名称（ADR 0170）

- [`preparation_rejection.py`](../../src/harnessix/trusted_actions/preparation_rejection.py)里`delivery_path_denied`写给模型的说明加上“on Windows is an 8.3 short name such as GIT~1 (use the full name)”。Windows上Delivery把短名称当作保护路径拒绝。

## 当前增量：规划时写受保护路径只拒绝这次调用（NL2RepoBench冒烟，2026-11-17）

- POSIX规划观察Workspace时附带执行工作区读取策略（Windows规划只规范路径语法，Windows上补丁照旧写入这类文件，本次不改变），保护名称与后缀（`.ssh`、`.env`、`.key`、`.pem`、`.p12`、`.pfx`等）以`ReadToolError("path_denied")`失败。此前这个异常没有转换，`apply_patch_batch`新建`sample_bogo_server.key`时整轮以`runtime_error`→`uncertain_effect`中断（0.10.0b48同样复现）。现在[`agent_gateway_support.prepare_action`](../../src/harnessix/trusted_actions/agent_gateway_support.py)经[`workspace_patch_planning_rejection`](../../src/harnessix/trusted_actions/preparation_rejection.py)把它报告为`delivery_path_denied`的可修正失败结果：整批不写入，Turn继续。只用于内置Patch；规划代码不变，其他可信操作（命令、Git检查点、回滚只声明根目录或已观察过的路径）沿原错误处理，不会出现“Patch”措辞的拒绝。
- 写给模型的说明补上密钥与证书文件，并建议示例密钥在运行时生成（[`preparation_rejection.py`](../../src/harnessix/trusted_actions/preparation_rejection.py)）。其他读取错误的处理不变。
- 回归：`tests/product_actions/test_patch_protected_paths.py`（两代快照 × 密钥、同批混合、.p12、.ssh目录；只有内置Patch转换，其他读取错误不转换）。

## 当前增量：Patch父路径拒绝的可改正说明（ADR 0137）

- [`preparation_rejection.py`](../../src/harnessix/trusted_actions/preparation_rejection.py)的内置Patch规划期
  拒绝表（`_WORKSPACE_PATCH_PLANNING_FAILURES`，错误码到写给模型的英文说明）增加两个错误码，都发生在只读观察、
  尚无Route的阶段：`workspace_wrong_file_type`（父路径上已有的段不是目录；原来不在可回传清单里，Turn以未知效果中断）与
  `workspace_parent_missing`（create会补建缺失的父目录——POSIX自ADR 0137，Windows自其第2版——只剩没有补建能力的端口
  会出现；原来经Agent的`_PREPARE_FAILURES`以内部说明回传）。
- 说明直接取自这张表：前者指出路径经过了一个不是目录的已有条目、缺失的父目录会自动创建，后者给出“先用命令工具创建
  目录（例如mkdir），再原样重发本次调用”；两者之后都附整批未应用的事实（见下文ADR 0129第2版修订）。投影不再经
  `public_errors.sanitize_plan_exception`重建；[`_RESOLVER_ERRORS`](../../src/harnessix/trusted_actions/public_errors.py)
  仍登记这两个码，两张表的一致性测试照旧约束登记，界面按错误码显示各自的中文原因。
- `workspace_path_denied`的说明补上“或经过符号链接的路径”；其余工具、码表归一与Route关闭顺序不变。

## 当前增量：解析阶段保留“文件权限不支持”的原码（0.10.0b15）

- 内置Patch把一组规划期拒绝投影为可修正的失败结果（[`workspace_patch_planning_rejection`](../../src/harnessix/trusted_actions/preparation_rejection.py)），其中包括`delivery_metadata_unsupported`。但解析阶段的公开错误码表（[`public_errors._RESOLVER_ERRORS`](../../src/harnessix/trusted_actions/public_errors.py)）没有登记它，原码在到达投影前就被换成`action_plan_failed`，投影从不生效。
- 实际触发点只有Windows：Patch带可执行权限位（`mode`为493）时解析器拒绝，整轮按未知效果中断（2026-11-11在Windows实机发现）。现在登记该码并给出固定消息“本平台不支持请求的文件权限；Windows上请省略mode或用420”，模型改正后可以继续。
- 测试：[规划期可修正拒绝的码必须全部登记在解析阶段码表](../../tests/trusted_actions/test_plan_error_boundaries.py)（两张表的一致性，任何宿主都运行）；[真实产品路径](../../tests/product_actions/test_patch_precondition_rejection.py)在Windows实机通过。

## 当前增量：命令非零退出与超时的英文说明（ADR 0136）

- [`_process_failure_feedback`](../../src/harnessix/trusted_actions/agent_gateway_output.py)只处理Process族（`run_profile.*`、
  `exec_command.*`、`host_command.*`）经Owner验证投影后的失败结果，把`error.message`换成给模型的英文说明：
  - `process_nonzero_exit`：命令已运行并以非零状态退出、不是启动失败；预览完整时不必再读Artifact，否则按引用分页读取。
  - `process_timeout`：命令到达时限被终止、没有跑完；复合命令里尚未开始的部分没有执行；继续之前先检查命令留下的状态。
    只陈述这一通用事实，不识别具体命令。一次评测里测试命令挂到时限被终止，同一命令中排在后面的恢复步骤没有执行，
    原说明只有“Trusted Action未成功”，模型两步后才发现修改不在工作区。
- 错误码、输出、效果证据与审计不变。两个错误码在界面有固定文案，界面不读这段文字；其他失败仍用通用说明。
- 回归见[预览投影测试](../../tests/trusted_actions/test_process_preview_projection.py)。

## 当前增量：策略 v2 与沙箱外命令身份（ADR 0113）

- `DefaultCodingRiskPolicy` 升为 `trusted-coding-action/v2`，只新增一条标记规则：
  - 本机沙箱（`host_sandboxed`，后端为 `seatbelt` 或 `bubblewrap`）内、只声明沙箱边界内资源、不注入 Secret 的命令执行器，判为“需要审批”，`policy_id` 为 `default.approve-sandboxed-command`；
  - 由宿主以系统身份自动批准。其余判定与 v1 相同，已记录的 v1 计划不重算。
- 公开输出合同新增精确配对 `host_command.<id>` ↔ `product.host-command.<id>`，与 `exec_command.<id>` ↔ `product.command-profile.<id>` 并列，按命令类识别。

## Agent审批前可信准备

[完整设计](../changes/m09-r4-git-agent-preplanning.md)定义首次规划前的宿主异步准备：
`TrustedActionDefinition.agent_prepare`只返回原`ResolvedAction`资源和可选完整Snapshot2预期，
原Policy及原生捕获仍为唯一算法，相等后才持久Route；已存Route查询优先并复用原Store修复。
首次同步入口不能绕过有准备器的定义。等待使用原Router操作上限和原CancelToken，
检查点异常保留，托管任务结束后才传播取消；无准备器的默认工具保持原同步路径。
该能力不新增模型参数、默认Git工具或批准，不建立原Session归属，也不关闭Git交付发布门禁。

## 1. 模块摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/trusted_actions`](../../src/harnessix/trusted_actions/) |
| 当前职责 | 把内置、MCP、Skill、Hook和Custom Tool绑定为宿主可信合同；规范化资源；统一完成Policy、Execution Plan、Approval、Owner Fence、Operation Deadline、执行、摘要审计、`UNKNOWN`恢复和Reconcile |
| 非职责 | 不实现模型Agent Loop、Tool发现协议、Secret明文解析、Sandbox执行器、Workspace锁、外部效果本体、集中式多租户认证或分布式任务调度 |
| 上游调用者 | Agent统一Gateway、受信产品装配、MCP/Skill/Hook Gateway、直接Git Push Definition及直接使用该库的宿主 |
| 下游依赖 | `execution`、`workspace`、`domain`基础枚举、Pydantic合同、两个SQLite Store，以及宿主注册的Resolver/Executor |
| 持久化 | `SQLiteExecutionPlanStore`保存Execution Plan/Approval；`SQLiteActionAuditStore` v2保存Route Plan、当前投影、append-only Hash链、Owner Generation和Execute/Reconcile Operation |
| 平台 | 合同与Store平台中立；Workspace/Sandbox能力由Execution Plan绑定；SQLite文件权限仅在POSIX显式收紧 |
| 代码版本 | 安全字段反馈`9723b58688890672ec17ffd8d37d78507ed81ece`；原路由基线`e2d8c24b8a09518dc05a4ce113887800cbe4c9fa`，历史CI仅对应各原Revision |
| 当前完成度 | 核心路由、默认产品组合及扩展适配已实现；独立Action HTTP/Worker已删除；0.9.3c双层Owner、Operation期限、只对账恢复和跨Store扫描已由CI 35691402329六实例验收关闭 |

本文是`trusted_actions`包当前实现的事实源。旧Action Request、Journal与Worker属于0.9.1f3已删除的历史实现，以
[Action Plane子系统设计](../subsystems/action-plane.md)为历史迁移事实源；不可变执行计划以
[Execution Plan模块设计](execution.md)为事实源；Sandbox、Secret、Workspace和Delivery分别以
[Sandbox模块设计](sandbox.md)、[Secrets模块设计](secrets.md)及后续独立模块设计为事实源。

## 2. 需求背景

Coding Agent的执行入口不只来自内置Tool。MCP Server可动态提供Schema，Skill和Hook来自扩展目录，
Git Push会改变外部仓库事实，未来还可能存在自定义Tool。若每个来源各自决定风险、审批、Sandbox、
Secret和失败恢复，会产生以下生产风险：

1. 模型或扩展通过自报“只读/低风险”降低宿主Policy；
2. 广告给模型的Schema与最终执行器、版本或远端目录发生漂移；
3. 同一写操作绕过统一审批，直接调用兼容Action Service或宿主Executor；
4. 外部效果已经发生但响应丢失时，被通用重试再次执行；
5. 宿主崩溃后无法区分“尚未调用”和“调用结果未知”；
6. 扩展持有Session、Secret Provider、文件系统或通用spawn对象，形成宽权限旁路；
7. 资源、Policy、批准和结果分散在不同日志中，无法建立可恢复的因果链。

`trusted_actions`把上述来源压入一条宿主持有的风险路由。调用者只提交Tool身份与业务参数；效果等级、
风险、恢复模式、Schema摘要、资源解析器和Executor均来自注册时的可信Binding。路由在副作用前冻结
Workspace、环境摘要、Secret版本、Sandbox Profile和能力证据，并在执行前重新核对持久事实。

## 3. 设计目标、非目标与关键术语

### 3.1 当前设计目标

1. 所有来源使用同一`TrustedActionRouter`生命周期和默认风险决策；
2. 调用方不能提交或覆盖`effect_class`、`risk_level`、Policy、Sandbox和Executor身份；
3. Tool来源、来源实例、名称、版本、Fingerprint、输入Schema和Binding摘要不可分割；
4. 业务参数先按已注册Schema解码并规范化，再进入Resolver、Plan和Executor；
5. 资源标识及属性只以SHA-256进入Route和Audit，按稳定顺序去重；
6. Execution Plan同时绑定Workspace Snapshot、环境值摘要、Secret版本、Sandbox和能力证据；
7. Approval只授权一个Execution Plan Fingerprint，拒绝旧批准复用于新计划；
8. Plan在效果发生前持久化，状态在调用Executor前先进入`running`；
9. 只读失败可确定为`failed`，写效果不确定时保守进入`unknown`；
10. `running/reconciling`宿主中断后只恢复为`unknown`，禁止自动重放；
11. 外部非幂等写使用确定`external_action_id`并只通过Reconcile确认事实；
12. Action Audit只保存输出摘要和Artifact摘要，不保存执行输出正文；
13. 扩展端口固定`source/source_id`，阻止跨来源Plan读取与执行；
14. 公共持久合同使用固定`spec_version`并生成JSON Schema。

### 3.2 明确非目标

- 不提供通用HTTP Action服务、数据库Worker Queue、分布式Claim或多后端Journal；
- 不实现Tool本身的文件、进程、网络、Git或SaaS效果；
- 不自动推导MCP Annotation、Tool描述或模型参数中的风险级别；
- 不向Executor解析或注入Secret明文；
- 不为Executor提供通用Timeout、Retry、取消Token或进度流协议；
- 不保存Tool输出正文，不提供Artifact正文Store；
- 不验证摘要的签名、MAC、远端证明或可信时间戳；
- 不抵御能够修改进程内Registry、重算数据库Hash或注入同进程Python代码的主体；
- 不提供Router/Registry的跨进程发现、热更新、注销或版本协商；
- 不提供集中式主体认证、租户隔离、RBAC、审计导出和合规留存；
- 不保证所有显式能力都已进入默认`agent-server`目录；Git Push仍需宿主显式装配。

### 3.3 关键术语

| 术语 | 定义 |
|---|---|
| Trusted Tool Binding | 宿主冻结的Tool来源、版本、Schema、风险、恢复和Executor身份合同 |
| Invocation | 调用方提交的Tool身份、规范JSON参数和可选幂等键，不含风险与权限 |
| Canonical Resource | 由受信Resolver产生、仅保留类型/访问模式及标识/属性摘要的资源 |
| Route Plan | Invocation、Binding、资源、Execution Plan和外部Action身份的不可变组合 |
| Execution Plan | Workspace、环境、Secret、Sandbox、Policy和能力证据的不可变执行合同 |
| Approval Checkpoint | 对唯一Execution Plan Fingerprint的人工批准或拒绝事实 |
| Route Snapshot | Route当前状态、序号、末事件摘要与更新时间的投影 |
| Audit Event | Route状态迁移的自摘要、前向Hash链事件 |
| Recovery Mode | `none`、`durable_ledger`或`external_reconcile` |
| Unknown | 外部效果是否发生无法从当前调用结果确定，必须对账或人工处置 |
| Extension Port | 固定来源和来源实例的最小能力门面 |
| External Action ID | 对外部Reconcile Action由Invocation和Binding确定生成的UUIDv5身份 |

## 4. 当前能力边界

| 能力 | 包内状态 | 产品/调用状态 | 证据边界 |
|---|---|---|---|
| 五类来源统一Binding | 已实现 | 测试全部覆盖；生产装配按模块显式创建 | 参数化单元测试 |
| 默认三分支Policy | 已实现 | Router默认使用，可注入同类型Policy实例 | Policy与Router测试 |
| Execution Plan/Approval复核 | 已实现 | 使用独立SQLite Store | Execution与Router测试 |
| Route Hash链审计 | 已实现 | 本地SQLite | 损坏索引/事件链故障注入 |
| Workspace漂移阻断 | 已实现 | Resolver必须声明Workspace资源 | 修改文件后执行失败测试 |
| 宿主硬退出恢复 | 已实现 | 调用方必须在冷启动显式调用`recover_interrupted` | `os._exit`跨进程测试 |
| MCP动态Schema | 已实现适配 | `McpActionGateway`显式装配 | MCP目录漂移、调用与Reconcile测试 |
| Skill只读正文/资源 | 已实现适配 | 产品的模型调用自ADR 0210起走工具网关的直接层（`skills.agent_tools`），不经本包的Router；`SkillActionGateway`供显式宿主使用 | `tests/skills` |
| Git Push外部写 | 已实现/显式装配 | Definition直接注册Router，不经过旧Action Plane | 真实本地bare remote、响应丢失和硬崩溃测试 |
| 默认Agent Tool调度接线 | 已实现 | 产品Owner创建Router/Gateway；Patch与固定Process按能力广告 | e3～e5产品组合与启动恢复测试 |
| 多Worker/分布式Claim | 未实现/非1.0范围 | 单SQLite连接、无Route Lease | 已删除体系不形成兼容承诺；1.x需独立设计 |
| Router级Timeout/Retry | 未实现 | 上游可用`asyncio.timeout`包裹，但语义不统一 | Hook上游有独立Timeout |
| 全局输出Guard/Artifact | 未实现 | Executor或Adapter自行限制、脱敏和发布 | MCP/Skill/Hook各自接线 |
| 多租户认证和远端审计 | 未实现 | 本地受信宿主边界 | 无发布证据 |

## 5. 模块上下文与信任边界

```mermaid
flowchart LR
    Caller[模型适配器或扩展Gateway<br/>不可信参数] --> Port[ExtensionActionPort或宿主调用]
    Host[受信宿主装配] --> Registry[Trusted Tool Registry]
    Port --> Router[TrustedActionRouter]
    Registry --> Router
    Router --> Resolver[ResourceResolver]
    Router --> Policy[DefaultCodingRiskPolicy]
    Router --> PlanStore[(Execution Plan Store)]
    Router --> AuditStore[(Action Audit Store)]
    Router --> Executor[TrustedActionExecutor]
    Executor --> Effect[Workspace/Process/Network/Git/External]
    PlanStore --> Router
    AuditStore --> Router
```

**图示说明：** 调用参数不可信，Binding、Resolver、Policy、Context和Executor由宿主持有。Router先将
参数解释为规范资源，再冻结两个持久Store中的事实；Executor只有在Route已`ready`、Execution Plan仍
匹配、Workspace未漂移且批准有效时才被调用。效果本体和真实对账属于Executor、专用Owner或外部系统。

**源码映射：** 主链位于[`TrustedActionRouter`](../../src/harnessix/trusted_actions/router.py)；Binding和
Route合同位于[`contracts.py`](../../src/harnessix/trusted_actions/contracts.py)；决策位于
[`policy.py`](../../src/harnessix/trusted_actions/policy.py)；持久化位于
[`store.py`](../../src/harnessix/trusted_actions/store.py)。

### 5.1 受信输入

- `TrustedActionDefinition`及其Binding、Resolver、Executor、Pydantic模型/显式Decoder；
- `ActionPlanningContext`中的Workspace Root、Sandbox、Capabilities、环境、Secret绑定和External Roots；
- `workspace_root(workspace_id)`定位器；
- `DefaultCodingRiskPolicy`实现；
- 两个SQLite文件、宿主进程和启动恢复时序；
- Executor对“结果确定/不确定”的分类以及Reconcile真实性。

### 5.2 不可信输入

- `CodingActionInvocation.arguments`和幂等键；
- MCP Server的Schema、目录、描述、Annotation和结果；
- Skill正文、资源内容和Hook输出；
- 用户Workspace文件、符号链接、Git配置和远端状态；
- Executor返回的对象，直到严格合同重开和外部身份核对完成；
- 数据库中的持久JSON，直到Schema、自摘要、索引和Hash链核对完成。

### 5.3 禁止边界

1. 调用方不得直接选择Executor、Policy、Effect、Risk、Sandbox或Secret；
2. 扩展不得持有Router Registry、Session Store、Secret Provider、Workspace对象或通用进程句柄；
3. Hook的`allow`不得覆盖目标Action的宿主Policy；
4. 外部写失败后不得按普通异常自动重放；
5. Action Audit不得保存输出正文或Secret值；
6. 摘要不得被描述成签名或恶意本地主体隔离；
7. `ExtensionActionPort`不得被当作不可信同进程代码的强安全沙箱。

## 6. 包结构与源码阅读顺序

| 顺序 | 文件 | 关键符号 | 阅读目的 |
|---:|---|---|---|
| 1 | [`contracts.py`](../../src/harnessix/trusted_actions/contracts.py) | `TrustedToolBinding`、`CodingActionInvocation` | 先区分宿主Binding与调用方Invocation |
| 2 | 同上 | `CanonicalActionResource`、`ActionRoutePlan` | 理解资源摘要和Route跨字段一致性 |
| 3 | 同上 | `ActionExecutionOutcome`、`ActionAuditEvent`、`ActionRouteSnapshot` | 理解结果、状态和Hash链 |
| 4 | [`policy.py`](../../src/harnessix/trusted_actions/policy.py) | `DefaultCodingRiskPolicy.evaluate` | 推演deny/approval/allow矩阵 |
| 5 | [`router.py`](../../src/harnessix/trusted_actions/router.py) | `ActionPlanningContext`、`ResolvedAction`、`TrustedActionDefinition` | 理解宿主注册面 |
| 6 | 同上 | `TrustedActionRouter.register/plan/decide` | 理解Schema、资源、Plan和批准 |
| 7 | 同上 | `execute/reconcile/recover_interrupted` | 理解副作用、取消、UNKNOWN和恢复 |
| 8 | 同上 | `ExtensionActionPort`及私有Helper | 理解来源隔离及参数规范化限制 |
| 9 | [`agent_gateway.py`](../../src/harnessix/trusted_actions/agent_gateway.py)、[`agent_gateway_support.py`](../../src/harnessix/trusted_actions/agent_gateway_support.py) | `RouterBackedAgentActionGateway`、`prepare_action`、`recover_action` | 理解Agent调用、审批与Router事实投影 |
| 10 | [`agent_gateway_output.py`](../../src/harnessix/trusted_actions/agent_gateway_output.py) | `terminal_result`、`build_result` | 理解终态摘要核对、输出Provider和Tool Result投影 |
| 11 | [`store.py`](../../src/harnessix/trusted_actions/store.py) | `SQLiteActionAuditStore` | 理解事务、CAS投影和完整性验证 |
| 12 | [`mcp/actions.py`](../../src/harnessix/mcp/actions.py) | `build_mcp_action_definition`、`McpActionGateway` | 理解动态JSON Schema适配 |
| 13 | [`skills/actions.py`](../../src/harnessix/skills/actions.py) | `build_skill_action_definitions`、`SkillActionGateway` | 理解只读扩展和Canary边界 |
| 16 | [`test_router.py`](../../tests/trusted_actions/test_router.py) | 核心正常、攻击、崩溃测试 | 对照当前保证和未覆盖边界 |

`__init__.py`导出主要合同、Router、Policy和Store，但不导出`build_trusted_tool_binding`、
`canonical_action_resource`、`TrustedActionExecutor`等构造Helper/Protocol。当前公开面因此以包导出和各
适配模块的具体导入共同决定，尚未形成独立稳定SDK承诺。

## 7. 与Execution及已删除Action Plane的历史边界

```mermaid
flowchart TD
    Invoke[CodingActionInvocation] --> Trusted[Trusted Actions<br/>风险路由和因果索引]
    Trusted --> Exec[Execution Plan<br/>Workspace/Sandbox/Approval]
    Trusted --> Local[专用本地Executor或Owner]
    Legacy[已删除Action Plane<br/>Journal/Worker] -.仅离线归档和历史文档.-> LegacyEffect[旧效果]
```

当前产品链与已删除体系必须分开理解：

| 层 | 拥有事实 | 不拥有事实 |
|---|---|---|
| Trusted Actions | Tool Binding、规范资源、Route状态、External Action ID和跨组件审计摘要 | 外部系统详细事实、通用Worker Lease |
| Execution | Workspace/环境/Secret/Sandbox/能力/Policy Fingerprint和Approval | Tool Registry、Route状态、效果结果 |
| 专用Executor/Owner | 实际文件、进程、容器、Git或外部效果与对账 | 模型目录、审批权威和跨能力Policy |
| 已删除Action Plane | 旧版本曾拥有Action Request、Journal、Lease与Worker状态 | 当前源码、产品启动、恢复或新增能力；旧库只离线归档 |

直接组合方式以产品的Process Profile为例：公开意图只包含固定Profile，Router冻结Plan与Approval，Supervisor按同一
Plan ID保存Lease和输出，结果通过Action Output Artifact投影；Router已终态但Session结果丢失时只补原执行投影，
不重复启动Process。曾经用同一方式接入的Git Push与历史Eval的`run_tests`执行器已删除（ADR 0192、ADR 0196）。

## 8. 组件架构

```mermaid
flowchart TB
    subgraph Contract[合同层]
        B[TrustedToolBinding]
        I[CodingActionInvocation]
        R[CanonicalActionResource]
        P[ActionRoutePlan]
        O[ActionExecutionOutcome]
        E[ActionAuditEvent]
    end
    subgraph Control[控制层]
        Reg[Definition Registry]
        Router[TrustedActionRouter]
        Risk[DefaultCodingRiskPolicy]
        Port[ExtensionActionPort]
    end
    subgraph Persistence[持久层]
        EP[(Execution Plans/Approvals)]
        AP[(Route Plans/Snapshots/Events)]
    end
    subgraph Host[宿主能力]
        Resolver[ResourceResolver]
        Executor[TrustedActionExecutor]
    end
    I --> Router
    B --> Reg --> Router
    Port --> Router
    Router --> Resolver --> R --> P
    Router --> Risk --> P
    Router --> EP
    Router --> AP
    Router --> Executor --> O --> AP
    P --> E
```

**组件职责：**

- 合同层以Pydantic strict/frozen模型拒绝额外字段、隐式类型转换、NaN和可变对象替换；
- Registry仅驻留内存，键为`(source, source_id, tool)`；
- Router编排所有状态变化，但不执行实际资源效果；
- Policy只读取宿主Binding、规范资源、Sandbox和Secret绑定；
- 两个Store分别保存执行授权和Route审计，当前没有共享数据库事务；
- Resolver将业务参数映射为资源；Executor执行或对账；二者均为受信宿主代码；
- Extension Port只缩小可访问来源，不建立OS进程隔离。

## 9. 版本化合同总览

| 合同 | `spec_version` | 生产用途 | JSON Schema |
|---|---|---|---|
| `CanonicalActionResource` | `harnessix.action-resource/v1` | 资源类型/访问和摘要 | [`action-resource-v1`](../../spec/action-resource-v1.schema.json) |
| `TrustedToolBinding` | `harnessix.trusted-tool-binding/v1` | 宿主可信Tool绑定 | [`trusted-tool-binding-v1`](../../spec/trusted-tool-binding-v1.schema.json) |
| `CodingActionInvocation` | `harnessix.coding-action-invocation/v1` | 调用意图 | [`coding-action-invocation-v1`](../../spec/coding-action-invocation-v1.schema.json) |
| `ActionRoutePlan` | `harnessix.action-route-plan/v1` | 完整Route计划 | [`action-route-plan-v1`](../../spec/action-route-plan-v1.schema.json) |
| `ActionExecutionOutcome` | `harnessix.action-execution-outcome/v1` | 执行/对账结果 | [`action-execution-outcome-v1`](../../spec/action-execution-outcome-v1.schema.json) |
| `ActionAuditEvent` | `harnessix.action-audit-event/v1` | 状态迁移Hash链 | [`action-audit-event-v1`](../../spec/action-audit-event-v1.schema.json) |
| `ActionRouteSnapshot` | `harnessix.action-route-snapshot/v1` | 当前投影 | [`action-route-snapshot-v1`](../../spec/action-route-snapshot-v1.schema.json) |

所有模型继承`ExecutionContract`，即`extra="forbid"`、`frozen=True`、`strict=True`和
`allow_inf_nan=False`。Store和Router关键入口通过JSON序列化再解析，避免调用方用Pydantic
`model_construct`跳过验证后直接进入持久边界。

## 10. Trusted Tool Binding设计

`TrustedToolBinding`是风险路由的根信任对象。

| 字段 | 类型/限制 | 来源 | 语义 | 持久化/敏感性 |
|---|---|---|---|---|
| `source` | `builtin/mcp/skill/hook/custom` | 宿主 | Tool来源类型 | Route/Execution；公开元数据 |
| `source_id` | 1～256字符、非空白 | 宿主 | 来源实例，如MCP Server或Skill Catalog | Route；可能暴露部署拓扑 |
| `tool` | 稳定名称正则、最长256 | 宿主 | 模型与Registry使用的名称 | Route |
| `tool_version` | 1～128字符、非空白 | 宿主 | 逻辑兼容版本 | Route |
| `tool_fingerprint` | 64位Revision | 宿主快照 | 实际Tool/目录/实现指纹 | Route |
| `input_schema_sha256` | 64位Revision | Schema | 输入合同摘要 | Route |
| `effect_class` | `EffectClass` | 宿主 | 只读、幂等写、非幂等写或破坏性 | Route/Execution |
| `risk_level` | `RiskLevel` | 宿主 | 低、中、高、关键风险 | Route/Execution |
| `recovery_mode` | 三值枚举 | 宿主 | 失败后如何确认效果 | Route |
| `executor_id` | 稳定标识正则 | 宿主 | 审计使用的执行器身份 | Route/Event |
| `binding_digest` | 64位Revision | 全字段派生 | 防止任一Binding字段静默替换 | Route；非签名 |

跨字段不变量：

1. 只读Tool只能使用`recovery_mode="none"`；
2. 所有写Tool必须声明`durable_ledger`或`external_reconcile`；
3. `external_reconcile`不能用于只读；
4. `binding_digest`必须等于排除自身后的规范JSON摘要；
5. 注册时Schema实际摘要必须等于`input_schema_sha256`。

`build_trusted_tool_binding`先用`model_construct`放置占位摘要，再计算规范摘要，最后通过正式模型构造
执行完整校验。它是模块内部常用构造器，但当前未从包根导出。

## 11. Invocation与参数边界

`CodingActionInvocation`只包含：

- `invocation_id`：UUID，同时成为`ExecutionPlan.plan_id`；
- `source/source_id/tool/tool_version/tool_fingerprint`：必须匹配已注册Binding；
- `arguments`：JSON对象；
- `idempotency_key`：非幂等写和破坏性操作必填。

调用方无法通过额外字段提交`effect_class`或`risk_level`，strict/forbid合同会拒绝。Router在Schema解码
前递归检查参数Key；`api_key`、`authorization`、`password`、`secret`、`token`等精确名称及后缀，
包括camelCase和kebab-case规范化形式，会触发`raw_secret_rejected`。

严格解码的`ValidationError`、`ValueError`及`TypeError`返回原`tool_invalid_arguments`，
消息通过[`共享字段反馈`](../../src/harnessix/tools/argument_feedback.py)投影已注册Schema的
必填、缺少及允许字段；显式Decoder使用原冻结Schema，而非更宽的通用输入模型。
反馈不含参数值、额外键、回调正文或完整Schema；引用、组合、条件及超限元数据使用通用安全消息。
注册后的外部Schema对象变化不影响原复制合同，错型但存在的字段不误报缺失；
其他回调异常仍使用原`sanitize_plan_exception`。拒绝发生在Resolver、Policy及两个Store写入之前。
[固定Profile与安全反馈详设](../changes/m09-r3-trusted-input-feedback.md)说明共同辅助、
调用链、数据上限、持久化、原错误边界及正式SDK验证；没有自动补值或执行重试。

当前限制必须明确：

1. 检查只基于Key名称，不识别敏感值、未知别名、编码值或嵌入字符串；
2. 通用Invocation没有独立字节、节点或递归深度上限；MCP适配器另有256 KiB/10,000节点/64层限制；
3. 参数会以规范JSON正文进入Execution Plan和Route Plan，不应包含Secret、超大内容或无需持久的用户数据；
4. Pydantic Tool使用`input_model`重开，显式Decoder Tool在规划和Reconcile使用Decoder；当前首次
   `execute`重开直接调用`input_model.model_validate_json`，不会再次调用自定义Decoder。对MCP而言，
   规划时已按捕获Schema验证并由Route Fingerprint保护，但执行时不重复JSON Schema/复杂度校验，这是
   需要在安全加固切片收敛的实现不一致。

## 12. Canonical Resource设计

### 12.1 类型与访问矩阵

| `kind` | 允许`access` | 示例语义 |
|---|---|---|
| `workspace` | `read/write/execute` | 文件、目录或工作区命令范围 |
| `process` | `execute` | 进程能力 |
| `network` | `connect` | 网络目的地或网络能力 |
| `secret` | `use` | Secret用途 |
| `git_ref` | `read/update` | 本地/远端Git引用 |
| `external` | `read/write` | MCP、Skill Catalog或SaaS对象 |

`canonical_action_resource`不会持久化`identifier`和`attributes`原文，而是分别计算SHA-256。随后
`_canonical_resources`通过JSON重开每个资源，按`kind/access/identifier_sha256/attributes_sha256`
排序并拒绝重复。`ActionRoutePlan.resources`最终限制最多512项。

### 12.2 Resource与Workspace Snapshot不是同一对象

`ResolvedAction`同时返回：

- `resources`：Policy和Route Audit使用的规范资源；
- `workspace_resources`：`capture_workspace_snapshot`读取的具体Workspace路径和访问模式。

只有前者不足以执行Workspace新鲜度检查，只有后者又不足以表达网络、Secret或外部资源。Resolver必须
同时维护两者的一致性；当前Router不自动证明某个Workspace资源摘要与某个
`WorkspaceResourceRequest`一一对应，该映射由受信Resolver负责。

### 12.3 资源摘要限制

- Hash隐藏常规审计中的原始路径/URL，但不是匿名化保证；低熵标识可被字典猜测；
- `canonical_digest`不是密钥Hash，不能证明资源由可信主体签发；
- `canonical_action_resource`只归一`ValidationError`，不可JSON序列化的identifier/attributes可能泄漏
  `TypeError`或`ValueError`给受信宿主；
- 资源数量超过512时最终Route模型拒绝，但当前规划路径未把该`ValidationError`统一为`KernelError`。

## 13. 默认风险Policy

```mermaid
flowchart TD
    Start[Binding + Resources + Sandbox + Secrets] --> Critical{destructive或critical?}
    Critical -- 是 --> Deny1[DENY critical_or_destructive]
    Critical -- 否 --> EffectMismatch{只读却含效果资源?}
    EffectMismatch -- 是 --> Deny2[DENY readonly_resource_mismatch]
    EffectMismatch -- 否 --> Missing{写入却无效果资源?}
    Missing -- 是 --> Deny3[DENY write_resource_missing]
    Missing -- 否 --> Net{network资源与Sandbox一致?}
    Net -- 否 --> Deny4[DENY network_resource_mismatch]
    Net -- 是 --> Sec{secret资源与绑定一致?}
    Sec -- 否 --> Deny5[DENY secret_resource_mismatch]
    Sec -- 是 --> Approval{写/中高风险/网络/Secret/外部对账?}
    Approval -- 是 --> Ask[REQUIRE_APPROVAL]
    Approval -- 否 --> Allow[ALLOW bounded_read]
```

**图示说明：** Policy不读取调用方自报字段，也不读取Tool描述。先拒绝关键/破坏性和资源不一致，再对
所有写、medium/high、网络、Secret和外部Reconcile要求批准；仅低风险、无效果资源的只读Action自动
进入`ready`。

| 条件 | 决策 | `policy_id` | `reason_code` |
|---|---|---|---|
| destructive或critical | deny | `default.deny-critical` | `critical_or_destructive` |
| 只读但含process/network/secret或效果访问 | deny | `default.deny-effect-mismatch` | `readonly_resource_mismatch` |
| 写入但无效果资源 | deny | `default.deny-resource-missing` | `write_resource_missing` |
| network资源存在性与Sandbox网络模式不一致 | deny | `default.deny-network-mismatch` | `network_resource_mismatch` |
| secret资源存在性与Secret绑定不一致 | deny | `default.deny-secret-mismatch` | `secret_resource_mismatch` |
| 任一需批准条件 | require approval | `default.approve-canonical-effect` | `canonical_effect_requires_approval` |
| 其余有界只读 | allow | `default.allow-bounded-read` | `bounded_read` |

当前Policy只比较网络/Secret资源的**存在性**，不证明每个网络目标、Secret名称/Target与资源摘要一一
对应；Resolver和执行器仍是受信计算基。`DefaultCodingRiskPolicy`是具体类而非Protocol，Router构造注解
没有形成版本化可插拔Policy接口。

## 14. 注册与Registry生命周期

`TrustedActionDefinition`包含Binding、输入模型、Resolver、Executor，以及可选的显式JSON Schema和
Decoder。注册流程：

```text
register(definition):
    strict JSON round-trip binding
    require explicit schema and decoder appear together
    schema = Pydantic model schema or canonical explicit schema
    require digest(schema) equals binding.input_schema_sha256
    key = (source, source_id, tool)
    reject duplicate key
    copy trusted references into in-memory registry
```

Registry不持久化，不支持注销、替换、原子批量注册或热升级。进程重启后，宿主必须重新注册与持久Route
中**完全相同**的Definition Binding，才能执行或Reconcile旧Plan。`_matching_definition`比较整个
Binding；工具版本、Schema、风险、恢复或Executor身份任一变化都会触发
`trusted_tool_contract_changed`。

Registry保存Resolver和Executor对象引用，不复制其内部状态，也不验证其线程安全、确定性或代码摘要。
`tool_fingerprint/executor_id`的真实性由宿主装配保证。

## 15. 规划正常流程

```mermaid
sequenceDiagram
    participant C as Caller或Extension Port
    participant R as TrustedActionRouter
    participant D as Definition/Resolver
    participant P as Default Policy
    participant W as Workspace Snapshot
    participant E as Execution Plan Store
    participant A as Action Audit Store
    C->>R: plan(invocation, context)
    R->>R: strict重开身份/敏感Key/Schema/幂等键
    R->>D: resolve(normalized arguments, context)
    D-->>R: canonical resources + workspace requests
    R->>P: evaluate(binding, resources, sandbox, secrets)
    P-->>R: deny / require approval / allow
    R->>W: capture workspace snapshot
    W-->>R: immutable WorkspaceSnapshot
    R->>R: build ExecutionPlanV2 + Route fingerprint
    R->>E: save_plan(execution)
    R->>A: save_plan(route, initial_state)
    A-->>C: denied / pending_approval / ready snapshot
```

### 15.1 逐步语义

1. Invocation经JSON round-trip执行strict合同校验；
2. Registry按三元组精确查找Definition，并比较版本和Tool Fingerprint；
3. 参数Key执行疑似明文凭据扫描；
4. Pydantic或显式Decoder解析参数，再`model_dump(mode="json")`形成持久规范参数；
5. 非幂等写/破坏性Action必须携带幂等键；
6. Resolver产生资源和Workspace Request，资源重开、排序、去重；
7. Policy冻结决策；
8. Workspace Snapshot记录具体资源当前Revision；
9. `ExecutionIntent`使用宿主Binding中的Effect/Risk，不使用调用方输入；
10. `build_execution_plan_v2`只保存环境值摘要和Secret名称/版本/Target；
11. `external_reconcile`生成`UUIDv5(namespace, invocation_id:binding_digest)`；
12. Route Fingerprint绑定Invocation、Binding、资源、Execution和External ID；
13. 先在审计库保存Route（含完整Execution Plan）、当前投影和首个Audit Event，再在Execution Plan库保存Execution Plan；两次写入之间中断时，以同一调用ID再次规划会读出已有Route并补存Execution Plan；
14. Policy决定初态：deny→`denied`、require approval→`pending_approval`、allow→`ready`。

### 15.2 幂等与跨库窗口

两个Store不共享事务。Execution Plan先成功、Route保存失败会留下不可达Execution Plan；相同
Invocation和完全相同内容重跑可继续创建Route，内容变化则由Plan Store拒绝。该顺序避免出现“Route
可执行但Execution Plan不存在”，但不消除孤儿记录，也没有自动清理或跨库一致性扫描。

## 16. Approval流程

```mermaid
sequenceDiagram
    participant U as Approval UI/宿主
    participant R as TrustedActionRouter
    participant A as Action Audit Store
    participant E as Execution Plan Store
    U->>R: decide(plan_id, ApprovalDecision)
    R->>A: load Route
    R->>R: require policy=REQUIRE_APPROVAL
    R->>E: load existing Approval
    alt 无现有决定
        R->>E: record checkpoint(plan fingerprint, actor, outcome)
    else 不同决定
        R-->>U: approval_conflict
    end
    alt approved
        R->>A: pending_approval -> ready
    else rejected
        R->>A: pending_approval -> denied
    end
    A-->>U: updated snapshot
```

Approval记录先写Execution Plan Store，再写Route Audit。若两次写之间崩溃，会形成“批准已保存、Route仍
pending”的可恢复窗口；用完全相同决定重试时，现有Checkpoint相等并继续迁移Route。不同决定失败关闭。
批准Actor原文存在Execution Plan Store的Approval记录中；Action Audit Event只保存Actor摘要。

自动允许和Policy拒绝的Plan不接受`decide`。Approval不支持撤销、过期、双人复核、角色校验或在线授权
服务；其信任边界是本地受信调用者。

## 17. 执行正常流程

```mermaid
sequenceDiagram
    participant C as Caller
    participant R as TrustedActionRouter
    participant A as Action Audit Store
    participant E as Execution Plan Store
    participant W as Workspace
    participant X as Trusted Executor
    C->>R: execute(plan_id)
    R->>A: load Route
    R->>E: load Execution Plan与Approval
    R->>R: Route/Plan/Binding精确比较
    R->>W: verify Workspace Snapshot
    R->>R: verify approval
    R->>A: ready -> running
    R->>X: execute(plan, decoded arguments)
    X-->>R: ActionExecutionOutcome
    R->>R: strict重开并核对external_action_id
    R->>A: running -> succeeded/failed/unknown
    R-->>C: outcome正文
```

`running`在调用Executor前持久化，因此宿主在效果前后任一未知点退出，都不会把Route留在`ready`并被
自然重放。成功Event只持久化`canonical_digest(outcome.output)`和可选Artifact摘要，正文只返回当前
调用者。执行前检查包括：

- Route内Execution Plan等于独立Plan Store内容；
- 当前Definition Binding等于Plan Binding；
- `workspace_root(workspace_id)`下Snapshot仍新鲜；
- Approval与当前Execution Plan Fingerprint精确匹配；
- 持久参数可再次构造成输入模型。

首次执行返回`manual_intervention`被视为非法结果并在Router异常分类中降级；人工处置只应来自
`unknown`后的Reconcile或无恢复能力分支。

## 18. 取消、异常与效果不确定性

### 18.1 首次执行分类

| 场景 | 只读Tool | 写Tool | 调用者观察 |
|---|---|---|---|
| Executor返回`succeeded` | `succeeded` | `succeeded` | 返回Outcome |
| Executor返回`failed` | `failed` | `failed`，信任Executor确认无不确定效果 | 返回Outcome |
| Executor返回`unknown` | `unknown` | `unknown` | 返回Outcome，需Reconcile |
| `asyncio.CancelledError` | `failed/executor_cancelled` | `unknown/cancelled_write_effect_unknown` | Event落盘后重新抛取消 |
| `UncertainEffectError` | `unknown/uncertain_external_effect` | 同左 | 返回unknown，不重抛 |
| 其他`Exception` | `failed/executor_error` | `unknown/unexpected_write_error` | 固定错误码，不持久第三方正文 |
| Outcome外部ID不匹配 | 被内部异常分类捕获 | 被内部异常分类捕获 | 只读failed、写unknown |

`CancelledError`被单独保存后重新抛出，保持上游取消语义。Router自身没有Deadline或Cancel Token，无法
要求Executor协作清理；上游Timeout通常表现为Task取消。写Executor只有在能确定效果未发生时才应返回
`failed`；否则必须抛`UncertainEffectError`或返回`unknown`。

### 18.2 最终Audit写失败

Executor效果成功后，`running → terminal/unknown`的Audit事务仍可能失败。此时调用者收到Store异常，
Route保持`running`。冷启动`recover_interrupted`会将其转为`unknown`，随后只能对账；不能根据Executor
已经返回过成功就直接补写`succeeded`。当前没有Outbox把外部效果与Action Audit原子提交。

## 19. 状态机

```mermaid
stateDiagram-v2
    [*] --> denied: Policy DENY
    [*] --> pending_approval: REQUIRE_APPROVAL
    [*] --> ready: ALLOW
    pending_approval --> ready: approved
    pending_approval --> denied: rejected
    ready --> running: execute claim
    ready --> failed: plan stale before claim
    running --> succeeded: definite success
    running --> failed: definite failure
    running --> unknown: effect uncertain/interrupted
    unknown --> reconciling: reconcile claim
    unknown --> manual_intervention: recovery none
    reconciling --> succeeded: effect confirmed
    reconciling --> failed: no/failed effect confirmed
    reconciling --> unknown: still uncertain/error/interrupted
    reconciling --> manual_intervention: conflict/operator required
    denied --> [*]
    succeeded --> [*]
    failed --> [*]
    manual_intervention --> [*]
```

### 19.1 状态语义

| 状态 | 进入者 | 是否活动 | 允许后继 | 生产含义 |
|---|---|---:|---|---|
| `denied` | Policy或审批拒绝 | 否 | 无 | 不得执行 |
| `pending_approval` | Planner | 是 | ready/denied | 等待唯一Plan决定 |
| `ready` | Planner或批准 | 是 | running/failed | 可由一个执行调用Claim；执行前复核发现计划过期时直接failed |
| `running` | Router.execute | 是 | succeeded/failed/unknown | Executor可能正在或已经产生效果 |
| `succeeded` | Execute/Reconcile | 否 | 无 | 确认成功 |
| `failed` | Execute/Reconcile/执行前复核 | 否 | 无 | 确认失败（含未执行的过期计划） |
| `unknown` | Execute/恢复/Reconcile | 是 | reconciling/manual | 禁止重放，只可查证 |
| `reconciling` | Router.reconcile | 是 | 四类结论 | 正在查询持久账本或外部事实 |
| `manual_intervention` | 无恢复能力或Reconcile | 否 | 无 | 自动化不能安全判定 |

`ActionAuditEvent.sequence`最大256。每次迁移递增1，首事件为1；反复`unknown ↔ reconciling`最终会达到
合同上限。当前没有压缩、归档或达到上限前的显式运维策略。

## 20. 崩溃恢复与Reconcile

```mermaid
sequenceDiagram
    participant S as Cold-start Host
    participant R as TrustedActionRouter
    participant A as Action Audit Store
    participant X as Executor/Reconciler
    S->>R: re-register exact definitions
    S->>R: recover_interrupted()
    R->>A: active snapshots
    loop running或reconciling
        R->>A: -> unknown, error=host_interrupted
    end
    S->>R: reconcile(plan_id)
    alt recovery_mode=none
        R->>A: unknown -> manual_intervention
    else durable_ledger/external_reconcile
        R->>A: unknown -> reconciling
        R->>X: reconcile(plan, arguments)
        X-->>R: conclusion
        R->>A: reconciling -> conclusion
    end
```

`recover_interrupted`只迁移`running/reconciling`，不触碰`pending_approval`、`ready`或已处于`unknown`的
Plan。它没有Owner ID、进程租约或“仅冷启动”锁；若在仍有活跃Router执行时调用，会把有效执行标记为
`unknown`。因此当前调用约束是：确保同一Audit Store没有活跃执行者后再恢复。

Reconcile规则：

1. `recovery_mode="none"`直接进入`manual_intervention/reconciliation_not_supported`；
2. 其他模式先重开参数，再把`unknown`迁移为`reconciling`；
3. Executor返回值经strict合同与External ID核对；
4. 任意普通`Exception`转回`unknown/reconciliation_error`；
5. Reconcile可在结果仍`unknown`后再次调用，不会重放首次`execute`；
6. `asyncio.CancelledError`继承`BaseException`，当前Reconcile未显式捕获，会让Route停在`reconciling`；
   之后必须由安全冷启动恢复为`unknown`。

`durable_ledger`和`external_reconcile`共享同一Executor Protocol；区别由具体Executor实现。Router不会自行
读取Ledger或外部系统。

## 21. SQLite持久化模型

```mermaid
erDiagram
    ACTION_ROUTE_PLANS ||--|| ACTION_ROUTE_SNAPSHOTS : projects
    ACTION_ROUTE_PLANS ||--o{ ACTION_AUDIT_EVENTS : records
    ACTION_ROUTE_PLANS {
        text plan_id PK
        text invocation_id UK
        text fingerprint
        text payload
    }
    ACTION_ROUTE_SNAPSHOTS {
        text plan_id PK
        text state
        integer sequence
        text last_event_digest
        text updated_at
    }
    ACTION_AUDIT_EVENTS {
        text plan_id PK
        integer sequence PK
        text digest UK
        text payload
    }
```

另有`action_audit_metadata(key,value)`保存`schema_version`：新库为"2"，保存过第2版计划后为"3"；其余版本
（包括0.10.0b1之前的"1"）打开时以`action_audit_store_version`拒绝（ADR 0200）。初始化使用SQLite `STRICT`表、
`foreign_keys=ON`、WAL、`synchronous=FULL`和5秒busy timeout；POSIX父目录设为`0700`、数据库文件
设为`0600`。Windows依赖ACL/安装目录权限，没有在该Store内设置等价DACL。

### 21.1 `save_plan`事务

- 使用`BEGIN IMMEDIATE`；
- 验证完整Route Plan；
- 构造sequence=1的初始Event；
- 新计划在一个事务中插入Plan、Snapshot、Event；
- 同一plan_id和invocation_id、fingerprint、payload完全相同则幂等返回当前Snapshot；
- invocation ID碰撞或内容不同分别报`action_invocation_conflict`、`action_route_plan_conflict`；
- 任意`BaseException`回滚。

### 21.2 `transition`事务与CAS

`transition`在`BEGIN IMMEDIATE`中加载并验证当前Snapshot，检查调用方`expected`、全局状态转换表，构造
下一Hash链Event，然后用`plan_id/state/sequence/last_event_digest`四项条件更新Snapshot。`rowcount`
不是1即`action_route_conflict`。Event和Snapshot在同一数据库事务提交。

### 21.3 完整性读取

`load`重开Plan和末Event，并交叉核对冗余索引、Plan ID、Invocation ID、Fingerprint、状态、序号和摘要。
`events`加载全链，要求序号从1连续、每个`previous_digest`连接前一Event、`from_state`连接前一
`to_state`，且链尾与Snapshot一致。任一不一致统一为`action_audit_store_corrupt`。

Hash链能发现偶发损坏或未同步修改；有写权限的恶意主体可以重算所有摘要和索引，因此它不是防篡改签名
账本。Store没有备份、迁移、加密、归档、TTL、容量上限或多进程Lease。

## 22. Action Audit数据边界

```mermaid
flowchart LR
    Args[规范参数正文] --> EP[(Execution Plan payload)]
    Args --> RP[(Route Plan payload)]
    ResourceRaw[资源原始标识/属性] --> Hash[SHA-256]
    Hash --> RP
    Output[Executor output正文] --> Caller[当前调用者]
    Output --> OutputHash[SHA-256]
    OutputHash --> Event[(Audit Event)]
    Actor[Approval actor原文] --> Approval[(Approval Checkpoint)]
    Actor --> ActorHash[SHA-256] --> Event
    Secret[Secret明文] -. 禁止进入 .-> EP
    Secret -. 禁止进入 .-> RP
    Secret -. 禁止进入 .-> Event
```

**持久事实：**

- Route Plan保存完整规范参数；参数可能含路径、查询文本或业务内容，不等于无敏感数据；
- 环境只保存名称与值Hash；Secret只保存名称、版本和Target；
- Canonical Resource只保存标识/属性Hash；
- Event保存Policy、状态、Executor ID、错误码、External ID、Output/Artifact摘要；
- Approval Store保存Actor和Reason原文，Action Event保存Actor摘要；
- Outcome正文不进入Action Audit，但下游Executor、调用者或其他Store可能另行保存。

当前Router不统一调用`SecretLeakGuard`、输出大小限制或Artifact Store。MCP、Skill和Hook适配各自执行额外
边界；新Executor若直接返回大对象或Secret，Router会把正文返回调用者，并只在Event中留摘要。

## 23. ExtensionActionPort能力边界

`ExtensionActionPort`通过私有槽保存Router、固定`source/source_id`和Context Factory，仅暴露：

| 方法 | 能力 | 来源约束 |
|---|---|---|
| `bindings()` | 获取本来源Binding深拷贝 | Router按source/source_id过滤 |
| `plan(...)` | 构造固定来源Invocation并规划 | 调用者不能替换source/source_id |
| `execute(plan_id)` | 执行Plan | 先读取Route并核对Binding来源 |
| `reconcile(plan_id)` | 对账Plan | 同上 |
| `status(plan_id)` | 读取Snapshot | 同上 |

`extension_port`只允许`mcp/skill/hook/custom`，内置Tool由宿主直接调用Router。Port不提供`decide`或
`events`，扩展不能自行批准，也不能读取完整事件链。

这是**能力收窄接口**，不是敌对Python代码的安全隔离。Python名称改写字段可被反射访问，同进程代码也
可导入文件系统和网络库。第三方不可信扩展必须运行在独立进程/Sandbox中，只通过受控协议获得Port等价
能力；不能因使用双下划线字段就宣称进程内安全。

## 24. MCP接入

```mermaid
sequenceDiagram
    participant H as Host
    participant M as MCP Connection
    participant R as Trusted Action Router
    participant G as McpActionGateway
    participant S as MCP Server
    H->>M: capture catalog/tool/schema
    H->>R: register(build_mcp_action_definition)
    H->>G: bind connection + mcp Extension Port
    G->>R: plan(model_name, arguments)
    R->>R: captured JSON Schema validation + policy
    R->>M: execute via McpTrustedActionExecutor
    M->>S: refresh/verify catalog then call tool
    S-->>M: bounded/redacted result
    M-->>R: outcome or uncertain effect
```

MCP适配的重要约束：

1. `McpTrustedToolPolicy`完全由宿主持有，不从远端Annotation/描述推导；
2. 只读Tool必须`recovery=none`且无Reconciler；写Tool必须`external_reconcile`并提供Reconciler；
3. Binding绑定Server ID、协议/版本、Catalog摘要、Tool摘要和捕获输入Schema；
4. 显式Decoder使用JSON Schema 2020-12验证参数并限制大小/深度/节点；
5. Executor调用前核对Sandbox和当前Catalog/Tool摘要；目录漂移失败关闭；
6. 只读发送后失败可确定为failed；写入发送后失败抛`UncertainEffectError`并进入unknown；
7. MCP结果在Connection层做边界、Schema和可选Secret替换，再作为Outcome返回；
8. 可选Harnessix MCP Server反向导出时只允许白名单低风险只读Action，审批态不会由远端自行批准。

Target、目录、协议、SQLite、输出、取消和生产差距的现行事实见[MCP模块设计](mcp.md)。

## 25. Skill与Hook接入

### 25.1 Skill

`build_skill_action_definitions`只创建`skill.load`和`skill.read_resource`两个低风险只读Definition。Binding
绑定Catalog ID、generation和Catalog摘要；Resolver只产生`external/read`资源。Executor通过
`SkillRegistry`读取冻结Manifest/资源，并用`SecretLeakGuard`在输出跨Action边界前阻断已知Canary。
`SkillActionGateway`再次核对Catalog和Binding Fingerprint，只经Skill Port规划和执行。

Skill当前实现的完整来源、Frontmatter、Catalog/Manifest摘要、资源Reader、SQLite访问事件和生产差距见
[Skill模块设计](skills.md)。需特别区分Registry“文件读取成功”和Action“内容发布成功”：Registry当前在
Secret Guard前写入成功访问事件，Guard拒绝时Action失败；两套账本无统一关联或事务。目录变化还不能在同一
Router中原子替换Definition，默认产品也尚未装配Skill。

### 25.2 Hook

`HookRuntime`不创建任意脚本Executor，只消费宿主已注册的`source="hook"` Port。构造时要求Binding为
低风险只读、`recovery=none`且Schema等于`HookActionInput`；非Bundled Hook还必须具有精确、未过期的
Definition Grant。Hook收到的是目标Action来源、Tool、Plan ID及参数/结果摘要，不接收目标参数正文或
Secret。每次运行先持久Hook Run，再创建同UUID的Trusted Action Plan并执行。

Hook有独立Timeout和取消状态。Timeout取消底层Router执行；Router先持久只读Action为failed并重新抛
取消，Hook Store再记录`hook_timeout`。Hook输出还会经过Canary和`HookActionOutput`验证。Advisory Hook
的deny无效；Blocking Hook可阻止后续流程，但其allow不能改变目标Action自身Policy。

Hook完整现行事实见[Hook模块设计](hooks.md)。当前需特别注意四个集成缺口：Grant只在Registry捕获时按调用方
`captured_at`检查；Runtime未核对Definition来源与Port实际来源相同；Router先结算Action成功，后置Guard或
Schema拒绝会使Action为`succeeded`而Hook为`failed`；启动恢复没有Owner Lease，也不查询底层Action状态。
因此Port来源隔离、Hook授权和双账本恢复不能仅凭单个组件测试推断为默认产品安全闭环。

## 27. 并发、幂等与顺序

| 关注点 | 当前保证 | 边界/限制 |
|---|---|---|
| Definition注册 | 单进程字典拒绝重复键 | 无锁、无热替换、非跨进程Registry |
| Plan去重 | plan_id/invocation_id唯一，完全相同Plan幂等 | 两个Store跨库非原子 |
| Approval | 单Plan只接受完全相同Checkpoint | 无撤销、过期、角色/双人规则 |
| Route Claim | Snapshot CAS + `BEGIN IMMEDIATE` | 同一SQLite连接不是通用跨线程API；无Owner Lease |
| 写幂等键 | 非幂等/破坏性Invocation必填 | Router不解释键作用域，具体Executor负责执行级幂等 |
| 外部身份 | `external_reconcile`确定UUIDv5 | 具体外部系统未必接受该ID；需用冻结Intent对账 |
| 执行顺序 | ready先持久running，再调用Executor | 最终Audit与外部效果不原子 |
| 恢复顺序 | running/reconciling统一转unknown | 调用方必须保证无活跃执行者 |
| Reconcile | 只允许unknown进入，同次CAS阻止重复Claim | 无租约；多Router共享连接/文件不是完整分布式模型 |

`SQLiteActionAuditStore`建立的连接默认受Python SQLite线程约束；类本身没有Lock，也未声明线程安全。
产品装配应让一个Runtime Owner串行拥有连接，或在未来引入独立连接/事务边界和Lease，不能把当前CAS
直接外推为高并发多Worker支持。

## 28. Timeout、取消与重试合同

| 阶段 | Timeout | 取消 | 自动重试 |
|---|---|---|---|
| register/plan/decide/store | 无统一Deadline | 同步调用不可协作取消 | 无 |
| execute前复核 | 无统一Deadline | Task取消可能在任意await前后到达；同步Store段不可中断 | 无 |
| Executor.execute | Protocol无Deadline参数 | 捕获`CancelledError`并按Effect分类，落盘后重抛 | 禁止Router自动重试 |
| reconcile | Protocol无Deadline参数 | 未捕获取消，停留reconciling待冷启动恢复 | 无；业务方可在unknown后再次对账 |
| SQLite busy | 5秒busy timeout | 无取消接口 | SQLite内部等待，不做业务重试 |

上游若用`asyncio.timeout`取消写Executor，Route会进入unknown，而不是把Timeout解释成确定失败。任何未来
Retry策略必须区分“进入Executor前”“只读”“有可证明幂等Ledger”“外部效果未知”，不能在Router外层
盲重试`execute(plan_id)`。

## 29. 错误分类

### 29.1 稳定KernelError

| 阶段 | 代表错误码 | 含义/调用建议 |
|---|---|---|
| 注册 | `trusted_tool_decoder_invalid`、`trusted_tool_schema_invalid`、`trusted_tool_schema_mismatch`、`trusted_tool_duplicate` | 修正宿主Definition，不重试同输入 |
| 查找/身份 | `trusted_tool_not_registered`、`trusted_tool_contract_changed` | 重新装配或重新规划，不执行旧Plan |
| 参数 | `raw_secret_rejected`、`tool_invalid_arguments`、`idempotency_key_required` | 修正调用，不记录Secret值 |
| 资源 | `action_resource_invalid`、`action_resource_duplicate` | 修正Resolver/输入 |
| Approval | `action_approval_not_required`、`approval_conflict`、`action_not_approved` | 按当前Plan重新决策，不覆盖冲突 |
| Route | `action_route_not_found`、`action_route_conflict`、`action_route_transition` | 读取最新状态；不要盲重放 |
| 一致性 | `action_plan_mismatch`、`execution_plan_stale` | 旧Plan失效，重新规划 |
| Store | `action_audit_store_version`、`action_audit_store_corrupt`、`action_route_plan_conflict` | 停止执行并运维介入 |
| 扩展 | `extension_source_invalid`、`extension_plan_denied` | 来源越权或装配错误，失败关闭 |
| 外部身份 | `external_action_identity_mismatch` | 执行器合同错误；写操作进入unknown |

### 29.2 Outcome错误码

Outcome和Audit只接受`[a-z][a-z0-9_]{0,127}`错误码。Router自身使用
`executor_cancelled`、`cancelled_write_effect_unknown`、`uncertain_external_effect`、
`executor_error`、`unexpected_write_error`、`reconciliation_error`、`host_interrupted`和
`reconciliation_not_supported`。Executor可返回自己的稳定码。

当前错误归一由[`public_errors.py`](../../src/harnessix/trusted_actions/public_errors.py)统一持有公开错误合同。
计划回调的`KernelError`本身不证明内容可公开：Decoder/Resolver只可选择阶段有限码表中的固定消息，
未知码和所有Policy异常收敛为`action_plan_failed`，均重建新错误且不继承原重试提示。
[`planning.py`](../../src/harnessix/trusted_actions/planning.py)分别传入decode/resolve/policy阶段，
保留原生参数验证分支和CancelledError传播；执行期/对账期异常仍由`execute_exception_outcome`与
`reconcile_exception_code`映射，不改变写效果UNKNOWN语义。成功路径和Store Schema均不变。

详细码表、实际内置Resolver来源、流程/时序、伪代码与兼容边界见
[计划错误信任边界详设](../changes/m09-4a-plan-error-trust-boundary.md)。
Gateway的规划Context Factory、审批Review和终态Output回调异常由`sanitize_gateway_exception`
按context/review/output有限合同重建，未知码分别为`trusted_action_context_failed`、
`trusted_action_review_failed`、`trusted_action_output_failed`。不继承原消息与重试提示，
领域取消和Task取消仍传播；Output投影失败不改写Audit原终态、不重执行、不对确定终态盲对账。
审批纯投影移至`agent_gateway_output.build_approval`，核心编排保持小于600行，无Schema迁移。
完整字段、阶段码表、三图和读写恢复差异见
[Gateway回调详设](../changes/m09-4a-gateway-callback-error-boundary.md)。
[`test_public_error_leakage.py`](../../tests/trusted_actions/test_public_error_leakage.py)覆盖原执行/对账故障与
固定错误合同；[`test_plan_error_boundaries.py`](../../tests/trusted_actions/test_plan_error_boundaries.py)
使用真实Runtime、ModelRequest历史、SQLite Session、Protocol Server/SDK、Span及Metrics验证计划回调链路，
检查原式样及JSON转义表示，不以空导出作为通过条件。资源规模/Store故障、成功Outcome或全部扩展输出
不因本专项而获得完整无泄漏证明；0.9.4a整体状态仍以[总体详设](../changes/m09-4-security-and-supply-chain.md)为准。

### 29.1 正常返回失败的正式公开合同

[`public_outcomes.py`](../../src/harnessix/trusted_actions/public_outcomes.py)在Router完成Operation前收敛失败码，
来源与阶段有限表不接受动态注册或码前缀；失败JSON与Artifact默认不公开。只有两种失败保留正文：内置Process的
正式有界DTO、计划Profile/Process ID及失败状态匹配时保留原JSON与摘要；MCP来源的`mcp_tool_error`（`failed`、
不带存档摘要，正文是`McpToolCallOutput`且`is_error`为真）保留Server的错误结果（ADR 0127第3版，策略v3）。
UNKNOWN/MANUAL和外部ID不改。
Gateway恢复旧Audit时再次归一公开分类、不重写原链，正常返回失败投影再核对DTO、输出SHA与ArtifactRef SHA。
成功业务输出仍沿用原合同。

有限码表、来源身份、核心伪代码、三图、字段约束、旧数据边界与测试矩阵见
[结构化失败详设](../changes/m09-4a-returned-failure-boundary.md)及[ADR 0093](../adr/0093-kernel-owned-public-failure-contract.md)。
依赖仅增加Process和Artifact只读DTO，不导入Owner运行时或SQLite Store，不增加独立服务。

## 30. 安全与隐私分析

### 30.1 已实现控制

- 风险、效果、恢复、Schema和Executor身份由宿主Binding冻结；
- Invocation禁止额外权限字段；
- 资源由受信Resolver生成并摘要化；
- 参数Key执行基础明文凭据拒绝；
- 环境值只持久Hash，Secret只持久引用元数据；
- Approval绑定Plan Fingerprint；
- Workspace、Sandbox Profile和Capability Evidence绑定Plan；
- 执行前重开Plan、Binding、Workspace和批准；
- 状态先于效果持久，写异常保守unknown；
- Audit不保存输出正文，错误不拼接第三方异常；
- Port按来源隔离且不暴露批准和事件链；
- MCP/Skill/Hook/Git适配增加各自的Schema、Canary和旁路控制。

### 30.2 当前威胁缺口

| 风险 | 当前影响 | 现有缓解 | 剩余工作 |
|---|---|---|---|
| 同UID或数据库写权限主体重算Hash链 | 可伪造本地Route历史 | 文件权限、交叉校验 | 签名/远端锚定或明确本地信任模型 |
| 不可信同进程扩展反射Port/导入系统库 | 可绕过能力收窄 | 0.8不承诺敌对进程内插件 | 扩展进程隔离与OS Sandbox |
| 参数Key启发式漏检Secret | 明文进入两个Plan Store | 显式Key拒绝、调用规范 | 统一Secret引用和发布门 |
| Outcome无通用大小/深度/Secret Guard | 大对象或敏感正文返回调用者 | 各Adapter局部限制 | Router统一Bounded Result/Artifact/Guard |
| Resource只比较网络/Secret存在性 | Resolver可映射错误对象 | Resolver受信 | 正式资源授权合同与逐项绑定 |
| Approval无主体认证/过期 | 本地任意受信调用者可批准 | Fingerprint和冲突检查 | 产品身份、TTL、角色和审计 |
| Registry无代码来源证明 | 相同Binding可挂接错误实现 | 宿主装配受信 | Executor实现摘要、签名供应链 |
| 自定义宿主绕过产品组合根 | 可能与正式恢复竞争 | 正式产品具备Product Lock、Audit Fence和Operation Owner | 扩展接入必须复用正式组合根或独立进程隔离 |

## 31. 可观测性

本包的可观测事实主要是持久Audit，不是完整Telemetry：

| 信号 | 当前内容 | 缺失 |
|---|---|---|
| Route Snapshot | 状态、序号、更新时间、末Event摘要 | Operation进度与历史趋势 |
| Action Operation | Owner Generation/Token摘要、Attempt、Deadline、阶段和终态 | 细粒度进度与业务正文 |
| Audit Event | Plan/资源/Policy/审批Actor摘要/Executor/输出摘要/错误/Reconcile | 原因正文、耗时、队列时间 |
| Execution Plan | Tool、Workspace、环境Hash、Secret版本、Sandbox、能力和Policy | Secret值、环境值、动态执行事实 |
| Exception | 固定KernelError或Outcome错误码 | public_errors统一公开合同；不可JSON/超限资源原生异常仍依赖上游 |
| Trace/Metric/Log | 包内未直接接入OpenTelemetry | Route span、状态计数、Latency、UNKNOWN积压和Store故障指标 |

生产装配至少需要按低基数记录source、tool、effect、risk、policy decision、终态、错误码和reconcile结论；
不得把source_id、参数、资源原文、Actor、Secret、Workspace路径或输出正文作为Metric Label。Trace需要把
Plan ID作为关联字段而非未经授权的公开标识，并将Store失败与Executor失败区分。

## 32. 重点类与生命周期

| 符号 | 职责 | 生命周期/状态 | 直接依赖 | 禁止依赖/限制 |
|---|---|---|---|---|
| `TrustedActionRouter` | Registry、规划、审批、执行、恢复和查询编排 | 进程内长期对象，Definition内存态 | 两Store、Workspace定位、Policy | 不拥有Secret值、Session或通用Worker Lease |
| `SQLiteActionAuditStore` | Route Plan、Snapshot、Hash链 | 单连接，需显式`close` | SQLite/文件系统 | 不保存Executor/Secret；未声明线程安全 |
| `DefaultCodingRiskPolicy` | 默认风险决策 | 无状态 | Binding/资源/Sandbox/Secret元数据 | 不读取调用方描述或Executor内部 |
| `TrustedActionDefinition` | 绑定Schema、Resolver和Executor | Registry生命周期 | Pydantic模型和宿主对象 | 不持久化函数/对象 |
| `ActionPlanningContext` | 提供当前执行边界 | 单次Plan调用 | Workspace/Sandbox/Capabilities | 不应由不可信扩展构造 |
| `ResolvedAction` | 同时携带Policy资源与Workspace请求 | 单次Resolver结果 | 受信Resolver | Router不自动证明两组资源一一对应 |
| `ExtensionActionPort` | 按来源收窄Router能力 | 与Router同生命周期 | Context Factory | 不是进程隔离，不暴露decide/events |
| `TrustedActionExecutor` | 执行和对账协议 | 宿主定义 | Route Plan和已解码参数 | 必须正确报告效果不确定性 |

## 33. 公共方法合同

| 方法 | 前置条件 | 后置条件 | 幂等/顺序 | 取消/错误 | 权限 |
|---|---|---|---|---|---|
| `register` | Binding/Schema有效，Key未注册 | Definition进入内存Registry | 重复注册拒绝 | 同步，宿主错误 | 仅受信宿主 |
| `bindings` | 可选source过滤 | 返回深拷贝稳定排序 | 只读 | 无I/O | 宿主；Port进一步过滤 |
| `plan` | Definition存在，参数/资源/Context有效 | 两Store保存Plan，返回初态 | 相同完整Plan可收敛 | 同步，无Deadline | 宿主或Port |
| `decide` | Policy需审批，Checkpoint无冲突 | 保存决定并迁移Route | 相同决定重试收敛 | 同步 | 仅Router调用者，Port不暴露 |
| `execute` | Route ready、Plan/Approval当前 | 恰调用Executor一次并记录结论；Workspace已变化时不调用Executor，返回failed（`execution_plan_stale`） | 不是可重放API；状态CAS | 取消落盘后重抛 | 宿主或匹配Port |
| `reconcile` | Route unknown、Binding仍匹配 | 不执行原效果，只确认事实 | unknown后可再次对账 | 取消留reconciling | 宿主或匹配Port |
| `recover_interrupted` | 无其他活跃Owner | running/reconciling→unknown | 对已恢复状态再次调用无变化 | 同步 | 冷启动宿主 |
| `status/events` | Plan存在且Store完整 | 返回验证后的投影/全链 | 只读 | 损坏失败关闭 | Port只暴露同来源status |

## 34. 核心业务逻辑伪代码

### 34.1 规划

```text
plan(invocation, context):
    strict_reopen(invocation)
    definition = registry.exact_match(source, source_id, tool)
    require invocation version and fingerprint equal binding
    reject sensitive-looking argument keys
    arguments = trusted schema decode(invocation.arguments)
    normalize arguments to canonical JSON object
    require idempotency key for non-idempotent/destructive writes
    resolved = trusted resolver(arguments, context)
    resources = strict sort and deduplicate(resolved.resources)
    policy = host policy(binding, resources, sandbox, secret refs)
    workspace = capture snapshot(resolved.workspace_resources)
    execution = freeze intent + workspace + env hashes + secret refs
                + sandbox + policy + capabilities
    if recovery is external_reconcile:
        external_id = deterministic UUID(binding + invocation)
    route = fingerprint(invocation + binding + resources + execution + external_id)
    persist execution plan first
    transactionally persist route + initial event + current projection
    return current projection
```

### 34.2 执行

```text
execute(plan_id):
    route = load and validate audit projection
    require independent execution plan equals embedded execution plan
    require currently registered binding exactly equals frozen binding
    verify workspace snapshot against current workspace
    require current approval satisfies frozen policy/fingerprint
    reopen persisted arguments
    atomically transition ready -> running before side effect
    try:
        outcome = await trusted_executor.execute(route.plan, arguments)
        strict_reopen(outcome)
        require external identity matches
        reject direct manual-intervention result
    on cancellation:
        outcome = failed for read, unknown for write
        remember cancellation for rethrow
    on uncertain-effect signal:
        outcome = unknown
    on other exception:
        outcome = failed for read, unknown for write
    atomically append event and transition running -> outcome.kind
    if cancellation was received: rethrow it
    return outcome
```

### 34.3 对账与恢复

```text
recover_interrupted():
    require cold-start ownership outside this function
    for each active route:
        if state is running or reconciling:
            transition to unknown with host_interrupted

reconcile(plan_id):
    load route and exact current definition
    if recovery mode is none:
        transition unknown -> manual_intervention
        return unsupported outcome
    decode persisted arguments with registered decoder
    transition unknown -> reconciling
    try:
        outcome = await executor.reconcile(plan, arguments)
        strict_reopen and verify external identity
    on ordinary exception:
        outcome = unknown with reconciliation_error
    transition reconciling -> outcome.kind and append conclusion
    return outcome
```

### 34.4 Audit迁移

```text
transition(plan_id, expected, target, details):
    begin immediate SQLite transaction
    current = load and cross-check plan/snapshot/last-event
    require current.state in expected
    require target in global allowed transition table
    event = hash(previous digest + transition + safe details)
    compare-and-swap snapshot by state + sequence + last digest
    append event with next sequence
    commit
    return fully reloaded snapshot
```

## 35. 源码与测试映射

| 设计元素 | 源码 | 关键符号 | 测试 | 测试符号/证明 |
|---|---|---|---|---|
| strict合同与Binding摘要 | [`contracts.py`](../../src/harnessix/trusted_actions/contracts.py) | `TrustedToolBinding`、`trusted_tool_binding_digest` | [`test_schemas.py`](../../tests/trusted_actions/test_schemas.py) | `test_action_plane_public_schemas_match_generated_contracts` |
| Resource兼容与排序 | 同上、[`router.py`](../../src/harnessix/trusted_actions/router.py) | `CanonicalActionResource`、`_canonical_resources` | [`test_router.py`](../../tests/trusted_actions/test_router.py) | `test_readonly_non_workspace_resource_is_not_misclassified_as_write` |
| 有界只读主链 | [`router.py`](../../src/harnessix/trusted_actions/router.py) | `plan`、`execute` | 同上 | `test_bounded_read_is_planned_executed_and_audited` |
| Approval与Workspace复核 | 同上 | `decide`、`_prepare_execution` | 同上 | `test_write_requires_exact_approval_and_workspace_freshness` |
| UNKNOWN恢复/Reconcile | 同上 | `recover_interrupted`、`reconcile` | 同上 | `test_running_recovery_enters_unknown_then_reconciles_once` |
| 真实宿主硬退出 | 同上、[`store.py`](../../src/harnessix/trusted_actions/store.py) | running先持久、Hash链恢复 | 同上 | `test_real_host_exit_recovers_to_unknown_without_replaying_effect` |
| 五来源同Policy | [`policy.py`](../../src/harnessix/trusted_actions/policy.py) | `DefaultCodingRiskPolicy.evaluate` | 同上 | `test_every_source_uses_the_same_canonical_policy` |
| 未注册/伪造/Secret参数 | [`router.py`](../../src/harnessix/trusted_actions/router.py) | `_definition`、`_find_sensitive_path` | 同上 | `test_unregistered_forged_and_secret_bearing_calls_fail_closed` |
| Extension来源隔离 | 同上 | `ExtensionActionPort` | 同上 | `test_extension_port_has_no_privileged_objects_and_is_source_scoped` |
| Schema替换拒绝 | 同上 | `register` | 同上 | `test_registration_rejects_schema_substitution` |
| Store索引/链损坏 | [`store.py`](../../src/harnessix/trusted_actions/store.py) | `load`、`events` | 同上 | `test_audit_store_fails_closed_on_corrupt_index`、`test_audit_store_fails_closed_on_corrupt_event_chain` |
| Store版本拒绝 | 同上 | `_initialize` | 同上 | `test_audit_store_rejects_unknown_schema` |
| MCP目录/Schema绑定 | [`mcp/actions.py`](../../src/harnessix/mcp/actions.py) | `build_mcp_action_definition`、`McpTrustedActionExecutor` | [`test_runtime_actions.py`](../../tests/mcp/test_runtime_actions.py) | `test_schema_drift_is_persisted_and_rejected_before_call` |
| MCP写Timeout/对账 | 同上 | `execute`、`reconcile` | 同上 | `test_write_timeout_becomes_unknown_and_only_reconcile_continues` |
| MCP结果防泄漏 | [`mcp/runtime.py`](../../src/harnessix/mcp/runtime.py) | `_normalize_call_result` | 同上 | `test_tool_result_is_redacted_before_crossing_action_boundary` |
| MCP反向导出边界 | [`mcp/server.py`](../../src/harnessix/mcp/server.py) | `HarnessixMcpServer._validate_binding` | [`test_server.py`](../../tests/mcp/test_server.py) | `test_optional_server_rejects_write_action_export` |
| Skill只经Port加载 | [`skills/actions.py`](../../src/harnessix/skills/actions.py) | `SkillActionGateway` | [`test_runtime.py`](../../tests/skills/test_runtime.py) | `test_skill_body_and_resource_execute_only_through_action_port` |
| Skill Canary阻断 | 同上 | `_SkillExecutor.execute` | 同上 | `test_secret_canary_in_skill_output_is_blocked_by_action_boundary` |
| Hook不能提权 | 同上 | Dispatch与目标Policy分离 | 同上 | `test_allow_hook_cannot_override_target_action_policy` |
| 未批准Route拒绝 | 同上 | `TrustedActionRouter.execute` | 同上 | `test_git_push_cannot_execute_before_router_approval` |

## 36. 测试设计与当前证据

### 36.1 确定性测试分层

1. **合同层**：七个Trusted Action v1模型与生成Schema逐字相等；
2. **路由单元**：只读、审批、Workspace漂移、来源等价、伪造、Secret Key和Schema替换；
3. **持久故障注入**：索引、Event摘要、Schema版本损坏失败关闭；
4. **进程故障注入**：子进程在写入外部Marker并`fsync`后`os._exit`，重开后只Reconcile；
5. **扩展集成**：MCP动态Schema、Skill目录、Hook授权/Timeout/取消；
6. **真实仓库效果**：本地Git仓库和bare remote验证Approval、CAS、未批准拒绝、响应丢失及宿主硬崩溃重开对账。

### 36.2 当前定向命令

```bash
uv run pytest \
  tests/trusted_actions \
  tests/mcp/test_runtime_actions.py \
  tests/mcp/test_server.py \
  tests/skills/test_runtime.py \
  tests/hooks/test_runtime.py \
  tests/delivery/test_git_push.py
```

本文代码版本的定向回归全部通过。全量门禁还必须执行`make check`，Linux、macOS和Windows CI矩阵分别
证明解释器、SQLite、Workspace、Process和Git平台边界。测试未覆盖的能力不能由通过数量推断为已完成。

### 36.3 当前测试缺口

- 显式Decoder在首次`execute`未再次调用的回归测试；
- Invocation通用字节/节点/深度上限和敏感值检测；
- Resource超过512、不可JSON标识及Resolver原生异常的固定错误投影；
- Outcome通用大小、深度、Artifact切换和Secret输出阻断；
- Reconcile取消后停留`reconciling`及再次冷启动恢复的专项测试；
- 最终Audit提交失败后外部效果已成功的故障注入；
- `recover_interrupted`与活跃Executor并发冲突的防护；
- Event序号达到256后的运维语义；
- 两个SQLite Store单边写入、孤儿扫描和备份恢复；
- 多线程、多进程和高并发同Plan Claim；
- Windows数据库ACL、路径和进程重启集成；
- HTTPS/SSH Git凭据、远端托管服务和网络中断真实验证；
- OTel Trace/Metric、UNKNOWN积压告警和审计导出测试；
- 恶意同UID进程、重算Hash链和不可信扩展进程隔离攻击测试。

## 37. 已知限制、风险与后续工作

| 优先级 | 缺口 | 当前影响 | 建议归属 |
|---|---|---|---|
| P0 | 历史Reader与兼容实现自身仍依赖旧内核 | 单一Coding Agent产品边界尚未完成物理收敛 | 0.9.1f3 |
| P0 | Router未统一限制/脱敏Outcome正文 | 新Executor可能向调用者传播Secret或超大结果 | 0.9.4安全加固 |
| P0 | 首次execute不重复显式Decoder | MCP持久参数未按捕获Schema再次验证，和ADR文字不完全一致 | 0.9.4合同收敛 |
| P1 | 外部效果与最终Audit不能原子 | 0.9.3c用Operation、UNKNOWN与只对账恢复防止重复Execute，但不能提供Exactly Once | 外部事实与人工处置UX |
| P0 | Hook Definition与Port实际来源未交叉校验 | 错误Mapping可执行另一来源Action并形成审计身份混淆 | 0.9.4扩展安全 |
| P0 | Hook输出接受晚于Action成功结算 | Guard/Schema拒绝时Action与Hook终态分裂 | 0.9.3对账 |
| P1 | 两个Plan Store跨库非原子 | 0.9.3c可修复缺失Execution Plan并拒绝冲突，仍非全局事务 | 保持保守扫描；0.9.3d测量规模 |
| P1 | 通用Invocation无复杂度预算 | 深/大参数可消耗CPU、内存和磁盘 | 0.9.4输入防护 |
| P1 | Resource与Workspace/Secret/网络只做部分一致性 | 受信Resolver错误可能授权错误对象 | 0.9.4资源授权 |
| P1 | Registry不持久、无原子版本切换和实现证明 | 重启/升级依赖宿主重新装配完全一致对象 | 0.9.1/0.9.4 |
| P1 | Approval无认证、TTL、角色和撤销 | 不满足多用户正式授权 | 0.9.1/0.9.4 |
| P1 | Route Deadline只提供协作取消且无进度流 | 错误插件可吞取消；不可信代码仍须Process/Container强Owner | 0.9.4扩展隔离 |
| P1 | Hash链无签名且本地文件未加密 | 不抵抗有写权限的恶意主体 | 0.9.4威胁模型 |
| P1 | 无原生Telemetry | 无法建立SLO、UNKNOWN告警和容量分析 | DOC-1.4/0.9.3 |
| P1 | Hook Grant仅捕获时有效，且输出接受晚于Action终态 | Owner/Reconcile已统一，但授权过期与双账本接受仍可能分裂 | 0.9.4 |
| P2 | Sequence上限无归档策略 | 多次Reconcile后可能触发未归一ValidationError | 运维/存储治理 |
| P2 | 包根未导出部分构造API | 第三方调用稳定性和文档面不清晰 | API治理 |

## 38. 生产化演进约束

后续实现不得破坏以下不变量：

1. Effect、Risk、Recovery、Schema和Executor身份继续由宿主提供，不能信任模型或扩展自报；
2. 所有执行批准必须绑定完整不可变Plan Fingerprint；
3. Workspace、Sandbox、能力、环境摘要和Secret版本必须在效果前冻结并在执行前复核；
4. 非幂等外部效果返回不确定时只进入unknown/reconcile，不自动重放；
5. `running`事实必须在调用Executor前持久化；
6. Outcome发布门应新增大小、Artifact和Secret控制，但不能把真实效果状态误改为确定失败；
7. 新的跨Store事务/Outbox必须保留旧v1读取和迁移验证；
8. 多Worker必须引入Owner、Lease、Fencing和失效恢复，不以SQLite CAS冒充分布式Claim；
9. 扩展进程化后只传输版本化数据合同，不传宿主Python对象；
10. 审计完整性增强必须区分偶发损坏检测、主体认证和不可抵赖，不夸大Hash链能力；
11. 新Policy必须有稳定版本、原因码、决策输入和旧Plan兼容规则；
12. 新错误投影不得包含参数、路径、Secret、第三方异常正文或数据库内容；
13. macOS、Linux和Windows必须分别验证权限、锁、SQLite、路径和恢复语义；
14. 默认产品接线必须证明所有写入口不能绕过同一Route。

## 39. 验收标准

### 39.1 当前文档切片

- [x] 五个包文件、所有导出符号和关键私有Helper均有职责说明；
- [x] Binding、Invocation、Resource、Route、Outcome、Event和Snapshot字段/不变量完整；
- [x] 注册、规划、审批、执行、取消、UNKNOWN、Reconcile和硬退出恢复均有图文说明；
- [x] SQLite表、事务、CAS、Hash链、跨库窗口和损坏检测明确；
- [x] MCP、Skill、Hook和Git Push真实消费路径追踪到源码与测试；
- [x] Secret、参数、资源、输出和Actor的持久化边界明确；
- [x] 默认产品、显式装配和未实现能力严格区分；
- [x] 当前实现不一致、并发限制和安全缺口未被文档合理化；
- [x] 七个公共Schema和跨模块测试建立可点击映射。

### 39.2 1.0 Trusted Action生产门槛

- [ ] 默认Coding Agent的读、写、Process、Git和扩展Action全部经统一Route；
- [ ] Router具有统一的有界参数、结果、Artifact和Secret发布门；
- [ ] Pydantic与显式Decoder在Plan、Execute、Reconcile三阶段语义一致；
- [ ] Approval具备产品身份、TTL、角色、撤销和不可混淆的UI摘要；
- [ ] Runtime Owner、Lease/Fencing和启动恢复防止并发误恢复；
- [ ] 跨Store孤儿检测、备份、恢复、迁移和最终Audit失败路径闭环；
- [ ] 外部写在取消、Timeout、断网、进程死亡和返回丢失下证明零重复效果；
- [ ] OTel、低基数Metric、UNKNOWN告警和审计导出可运维；
- [ ] 不可信扩展进程隔离、供应链验证和最小权限协议完成；
- [ ] macOS、Linux、Windows和真实Git/MCP场景达到固定测试与Soak阈值。

## 40. 推荐源码阅读路线

1. 从`TrustedToolBinding`与`CodingActionInvocation`对比开始，确认权限事实由谁持有；
2. 手工计算Binding Digest，再阅读`ActionRoutePlan.complete_route_binding`全部交叉校验；
3. 推演`DefaultCodingRiskPolicy`决策树，特别区分`external/read`和效果资源；
4. 阅读`TrustedActionDefinition`和`register`，理解Pydantic与显式Schema两条路径；
5. 顺序阅读`plan`的14个步骤，并跳转到Execution和Workspace文档；
6. 阅读`SQLiteActionAuditStore.save_plan/transition/load/events`，对照ER图和Hash链；
7. 阅读`decide`的跨Store写入顺序，推演中间崩溃后的同决定重试；
8. 阅读`execute`，标出`running`持久点、外部效果点和最终Audit点；
9. 对照`recover_interrupted/reconcile`推演写效果已发生但宿主退出；
10. 阅读`ExtensionActionPort`并理解它为何只是能力收窄而非进程Sandbox；
11. 比较MCP显式Decoder在Plan/Execute/Reconcile的当前行为；
12. 阅读Skill和Hook的二次输出Guard，确认Router本身没有全局Guard；
13. 以Git Push跟踪Route → Direct Executor → remote ref → Reconcile完整链；
14. 最后按第35节逐项运行测试，并用第36.3节判断测试尚未证明什么。

## 41. 维护规则

以下变化必须在同一重大提交更新本文：

- 新增/删除Tool来源、资源类型、访问模式、Route状态或Recovery Mode；
- Binding、Invocation、Route、Outcome、Event、Snapshot字段或Schema版本变化；
- Default Policy条件、规则ID、版本或原因码变化；
- 参数敏感Key、大小/深度/节点、显式Decoder或规范JSON行为变化；
- Plan、Approval、执行前复核或Workspace Snapshot顺序变化；
- 取消、Timeout、Retry、UNKNOWN、Reconcile或人工处置语义变化；
- SQLite Schema、事务、CAS、Hash链、文件权限、迁移或备份策略变化；
- Registry生命周期、Executor身份、Extension Port能力或进程隔离变化；
- MCP、Skill、Hook、Git、Process、Patch或默认产品接线路径变化；
- Secret/环境/参数/资源/输出/Actor持久化或脱敏边界变化；
- OTel、Metric、Log、审计导出和告警变化；
- 新增平台、外部服务、并发、攻击、故障注入或真实场景证据。

长期状态、协议、授权、持久化和扩展信任取舍必须进入ADR。若实现与本文冲突，应先以源码、固定测试和
真实运行证据定位缺陷，再在同一提交修正文档或实现；不得把显式库装配写成默认产品能力，不得把Hash链
写成不可篡改账本，也不得把`ExtensionActionPort`写成敌对代码Sandbox。

## 42. 0.9.1e1原子注册与幂等规划

### 42.1 Router注册表发布

[`TrustedActionRouter.register_many`](../../src/harnessix/trusted_actions/router.py)接收完整Definition集合，先对每个Binding做严格
JSON往返、显式Schema/Decoder配对和Schema摘要校验，再一次检查批内重复及既有注册冲突。只有全集有效时才复制并替换
`_definitions`；任何错误都保持旧注册表不变。单项`register`委托该方法，因此既有调用语义不分叉。

```text
checked = validate_every_definition(definitions)
keys = identity(source, source_id, tool) for checked
if duplicate_in_batch(keys) or collision_with_registry(keys): fail
updated = copy(registry)
updated.update(keys, checked)
registry = updated                 # 唯一发布点
```

产品层[`ProductActionCatalog`](../../src/harnessix/product_actions/action_catalog.py)在调用前还要求整个
`builtin/harnessix.product`命名空间为空，并在发布后读取全部Binding核对精确集合。Router不导入Product Config，保持通用执行边界。

### 42.2 规划持久化与恢复顺序

规划内核已从过大的[`router.py`](../../src/harnessix/trusted_actions/router.py)提取到
[`planning.py`](../../src/harnessix/trusted_actions/planning.py)，`TrustedActionRouter.plan`仍是稳定公共门面。新顺序以包含完整
`ExecutionPlanV2`的Action Audit Route作为首个可恢复事实：

```mermaid
sequenceDiagram
    participant C as Caller
    participant P as planning.plan_action
    participant A as Action Audit Store
    participant E as Execution Plan Store
    participant W as Workspace
    C->>P: invocation + context
    P->>A: load(invocation_id)
    alt 不存在
        P->>W: capture snapshot once
        P->>P: normalize + resolve + policy + freeze route
        P->>A: save complete route
        P->>E: save embedded execution plan
    else 精确存在
        A-->>P: current route state
        P->>E: idempotent save/repair embedded plan
        P-->>C: current route without recapture
    else 身份冲突
        P-->>C: action_invocation_conflict
    end
```

进程若在Audit提交后、Execution Plan Store提交前退出，同一规范Invocation重试会从Audit内嵌Plan修复第二个Store，不重新解析
资源、捕获Workspace或决策Policy。若Route已经执行或结算，重试返回当前状态而非构造旧初态。相同Invocation ID绑定不同参数、
Tool合同或Binding时稳定失败，不能借幂等入口替换已持久操作。

### 42.3 证据与剩余边界

[`test_router.py`](../../tests/trusted_actions/test_router.py)覆盖不重抓Workspace、跨Store故障修复和Invocation冲突；
[`test_action_catalog.py`](../../tests/product_actions/test_action_catalog.py)覆盖批量安装原子性、命名空间、过期与漂移。0.9.1e2已经建立
唯一Agent Gateway和审批投影，但尚未把Router及高风险定义注入默认产品；e3已使Patch通过同源Catalog广告；e4的固定Process Profile也由同一Verified集合和批量安装约束生成。

## 43. Agent Gateway与审批权威（0.9.1e2）

### 43.1 薄门面和函数式核心

[`RouterBackedAgentActionGateway`](../../src/harnessix/trusted_actions/agent_gateway.py)只保留端口方法和关闭状态，规划、校验与状态转换位于[`agent_gateway_support.py`](../../src/harnessix/trusted_actions/agent_gateway_support.py)，终态输出摘要核对和Tool Result投影位于[`agent_gateway_output.py`](../../src/harnessix/trusted_actions/agent_gateway_output.py)。构造阶段读取Router同一`source/source_id`命名空间并逐项核对：Tool名称集合、版本、Fingerprint、输入Schema摘要、Effect、Risk、幂等、审批和Reconcile能力。任何字段漂移均在开放能力目录前失败。

```mermaid
flowchart TB
    Descriptor[ToolDescriptor] --> Verify{与TrustedToolBinding精确一致?}
    Binding[Router Binding] --> Verify
    Verify -- 否 --> Closed[trusted_action_gateway_mismatch]
    Verify -- 是 --> State[AgentActionGatewayState]
    State --> Prepare[prepare_action]
    State --> Decide[decide_action]
    State --> Execute[execute_action]
    State --> Recover[recover_action]
```

Gateway不拥有Router及其SQLite Store；`close`只关闭能力视图。产品组合Owner在e5负责底层资源的逆序关闭。

### 43.2 决定持久化顺序

`TrustedActionRouter.decide`的实际顺序是：

```text
load route
require policy == require_approval
load ExecutionApprovalCheckpoint
if checkpoint exists:
    require outcome/actor/reason and optional decided_at exact match
else:
    persist checkpoint with immutable Execution Plan fingerprint
compute ready or denied
if route already compatible terminal/active state: return current
require route == pending_approval
transition audit using checkpoint.decided_at
```

这使“Checkpoint提交成功、Audit转换前崩溃”成为可重放窗口：重启后读取相同Checkpoint并使用原时间戳推进Audit，而不是产生第二个决定。`approval(plan_id)`只返回深拷贝，Agent只能据此补齐相同Session投影。

### 43.3 执行与恢复状态映射

| Route状态 | `execute_action` | `recover_action` |
|---|---|---|
| `pending_approval` | 缺决定失败；有Session决定时先补Router | 返回`None`，不启动效果 |
| `ready` | Router Claim并执行 | 返回`None`，终结路径不启动效果 |
| `running/reconciling` | 先恢复为`unknown` | 先恢复为`unknown` |
| `unknown` | 只调用Reconcile | 只调用Reconcile |
| `denied/succeeded/failed/manual_intervention` | 投影已有终态 | 投影已有终态且`origin=recovery` |

`ActionExecutionOutcome`被压缩为Agent `ToolResultContent`和`TrustedActionEffect`。Audit继续只保存Artifact SHA、外部Action ID、错误码及输出摘要；Session只保存有界模型输出和效果摘要，完整正文由Artifact子系统管理。

### 43.4 当前证据和限制

[`test_agent_gateway.py`](../../tests/trusted_actions/test_agent_gateway.py)覆盖目录漂移、重复Prepare、Review、批准、拒绝、调用漂移、取消和Reconcile；[`test_router.py`](../../tests/trusted_actions/test_router.py)覆盖决定双Store崩溃窗口。该切片没有改变Router的公共包级导出，也没有引入新的一级包依赖边或超大符号。

默认产品现把单一Gateway传给`AgentRuntime`，同时安装可用的Patch/Delivery和固定Container Process Definition；e5在开放协议前由产品级Owner统一扫描并结算旧Route。

## 44. 默认Workspace Patch Route（0.9.1e3）

`apply_patch_batch`的Definition由[`action_composition.py`](../../src/harnessix/product_actions/action_composition.py)构造，固定`source=harnessix.product`、`executor_id=product.workspace-patch`。当前`harnessix.workspace-patch/v2`在原事务、审批和恢复链上增加`edit`：宿主从完整前镜像应用唯一且不重叠的`old_text/new_text`锚点并继承文件模式。`replace`仍表示完整文件重写；异常缩减会在写入前拒绝，避免把局部读取片段误作完整文件。v1 Schema继续冻结为历史协议，不被原地改写。

Prepare继续由Router先持久Action Audit，再保存Execution Plan；Review阶段物化同Plan ID的Delivery事务与完整Artifact。批准后Router Claim并调用[`WorkspacePatchActionExecutor`](../../src/harnessix/delivery/trusted_action.py)。Lease竞争、取消、宿主退出或效果不确定均进入UNKNOWN/对账路径，Reconciler不执行剩余写入。

```mermaid
stateDiagram-v2
    [*] --> pending_approval: plan + review
    pending_approval --> ready: router checkpoint approved
    pending_approval --> denied: rejected
    ready --> running: claim
    running --> succeeded: Delivery全after
    running --> failed: 可证明无/失败效果
    running --> unknown: 取消/失租/崩溃
    unknown --> reconciling: observe only
    reconciling --> succeeded: 全after
    reconciling --> manual_intervention: 部分效果/第三状态
    reconciling --> unknown: 仍不可证明
```

专项测试[`test_trusted_action_patch.py`](../../tests/delivery/test_trusted_action_patch.py)覆盖Route、审批、执行与恢复；默认模型目录和SDK链由[`test_server_and_cli.py`](../../tests/product_runtime/test_server_and_cli.py)覆盖。e3不改变MCP/Skill/Hook/Git Push的显式装配状态。

## 45. 固定Container Process Route（0.9.1e4）

每个Verified Profile生成唯一`run_profile.<profile-id>` Definition、Descriptor、Binding和Capability Evidence。多Tool Gateway的
Review与Output Provider改为按Tool映射：`apply_patch_batch`调用Patch Review，Process不产生Diff；Process终态才调用
`ProductProcessOutputProvider`。单Provider构造方式仍兼容既有单Tool宿主。

```mermaid
stateDiagram-v2
    [*] --> omitted: Profile能力不足
    [*] --> pending_approval: verified + plan
    pending_approval --> ready: exact approval
    pending_approval --> denied: rejected
    ready --> running: Router claim
    running --> succeeded: exit 0 + output proved
    running --> failed: nonzero/timeout/output limit
    running --> unknown: cancel/owner uncertainty
    unknown --> reconciling: inspect Process Lease
    reconciling --> succeeded: terminal exit 0 proved
    reconciling --> failed: terminal failure proved
    reconciling --> manual_intervention: state/output unprovable
```

Router的`execute`仍不接收模型命令；Executor根据宿主Profile和批准Selectors派生Container/Process合同。Task取消后Router保存
UNKNOWN并重抛取消，Process Owner负责停止和持久化Lease；`recover`只进入Router Reconcile。输出Provider同时核对Audit中的公共输出
摘要和Artifact SHA，再由Session作用域Store发布JSONL正文。

验证见[`test_process_action.py`](../../tests/product_actions/test_process_action.py)、
[`test_server_and_cli.py`](../../tests/product_runtime/test_server_and_cli.py)和
[`test_product_process_profile.py`](../../tests/integration/test_product_process_profile.py)。外部Action Config加载与启动时全局Route扫描不在e4。

## 46. 产品启动全局恢复（0.9.1e5）

通用`TrustedActionRouter`继续只负责单个注册表中的Plan、Decide、Execute、Recover和Reconcile，不吸收产品配置或Server生命周期。
产品层[`ProductActionRuntimeOwner`](../../src/harnessix/product_actions/action_runtime.py)在同一组Execution Plan和Action Audit Store上按
先后顺序使用恢复Router和候选Router，从而避免同名Tool的旧、新Binding同时存在。

```mermaid
flowchart TD
    Audit[(Action Audit)] --> Scan[筛选builtin/harnessix.product活动Route]
    Previous[上一活动Action Config] --> Recovery[恢复Router]
    Recovery --> Exact[逐Route精确Binding校验]
    Exact --> Interrupted[running或reconciling转unknown]
    Interrupted --> Reconcile[每个unknown只Reconcile一次]
    Reconcile --> Gate{仍有活动未知?}
    Gate -- 是 --> Fail[失败关闭，不开放stdio]
    Gate -- 否 --> Candidate[候选Router和Catalog]
    Candidate --> Pending[核对pending_approval和ready精确Binding]
    Pending --> Gateway[发布候选Gateway]
```

扫描仅包含`source=builtin`且`source_id=harnessix.product`的产品Route，不擅自接管MCP、Skill、Hook或自定义宿主Route。进入任何状态
转换前先核对恢复Router包含逐字段相等的Binding；缺失时保留Route原状态。中断Route调用`recover_interrupted_plan`追加
`host_interrupted`事实并进入`unknown`，随后只调用`reconcile`。Reconcile仍返回`unknown`时不循环，不调用`execute`，启动返回
`product_action_recovery_incomplete`。

恢复成功后才创建候选Router。旧`pending_approval/ready`计划没有发生效果但已经绑定审批证据，因此候选配置必须提供完全相同Binding；
否则返回`product_action_recovery_binding_unavailable`，不能把旧批准移植到新Tool版本。恢复汇总持久到Product Config数据库，逐Plan
事件继续由Action Audit Hash链保存。专项测试见[`test_action_runtime.py`](../../tests/product_actions/test_action_runtime.py)；Server顺序见
[`test_server_and_cli.py`](../../tests/product_runtime/test_server_and_cli.py)。

## 47. Owner Fence、Operation Deadline与跨Store恢复（0.9.3c）

0.9.3c保持`TrustedActionRouter`为Coding Agent内部唯一Action执行入口，不恢复独立HTTP/Worker。产品组合根先取得
全状态根外锁，默认Server中的Action组合根借用原Owner；独立Action组合根取得同一互斥地址。
旧`product-action-runtime.lock`不再取得，现行宿主边界见[全状态Owner详设](../changes/m09-r1-product-state-ownership.md)。
Action Audit再取得数据库旁路锁、递增持久`owner_generation`并替换Token摘要。产品Store以
`require_runtime_owner=True`打开；直接单元测试或嵌入式非产品Store可显式保留无Owner模式，但不能据此绕过产品接线。

```mermaid
sequenceDiagram
    participant R as TrustedActionRouter
    participant O as Action Operation Store
    participant E as Executor
    participant A as Action Audit
    R->>O: claim execute or reconcile
    O->>A: fence check and route transition and operation insert
    A-->>O: commit
    O-->>R: claim with in-memory token
    R->>E: invoke under persisted deadline
    E-->>R: outcome or timeout or cancellation
    R->>O: complete operation
    O->>A: token and generation check plus route and operation CAS
    A-->>O: commit
    R-->>R: return definite outcome or UNKNOWN
```

[`operation_router.py`](../../src/harnessix/trusted_actions/operation_router.py)负责Effect Class相关的Deadline、取消和异常映射；
[`operation_store.py`](../../src/harnessix/trusted_actions/operation_store.py)负责Claim/Complete/Interrupt事务；
[`ownership_store.py`](../../src/harnessix/trusted_actions/ownership_store.py)负责Fence；
[`transition_store.py`](../../src/harnessix/trusted_actions/transition_store.py)负责Route CAS和连续Hash链。Router自身只保留薄公共方法和
Plan/Binding/Approval复核。

Action Audit Schema v2新增`action_route_operations`，每行记录Operation、Plan、Phase、Attempt、Owner Generation、Token摘要、
开始时间、Deadline、状态和稳定完成Code。Claim与`ready -> running`或`unknown -> reconciling`同事务；Complete与Route终态同事务。
原始Runtime/Operation Token只驻留当前进程，不写数据库、日志或报告。

写效果超时、取消和无法分类异常进入UNKNOWN；Read-only执行可在证据充分时进入failed。Reconcile每轮有独立Deadline，默认最多3次，
耗尽后进入`manual_intervention`。Executor返回后Audit提交失败会留下Active Operation和执行中Route；新Owner只把Operation标为
Interrupted、Route改为UNKNOWN并调用Reconcile，绝不重新Execute。

产品启动的跨Store扫描位于[`product_actions/action_recovery.py`](../../src/harnessix/product_actions/action_recovery.py)：缺失Execution
Plan可由Route内嵌不可变Plan修复，Plan冲突和Session悬空引用失败关闭，无Session引用Route和Action Artifact孤儿只计数，Process
孤儿Lease调用既有Reconcile后失败关闭。扫描报告只含计数、时间、Generation和摘要，完整规则见
[0.9.3c详细设计](../changes/m09-3c-action-runtime-fencing-and-recovery.md)及
[ADR 0091](../adr/0091-action-runtime-fencing-and-bounded-reconciliation.md)。

专项测试覆盖v1→v2迁移（ADR 0200起改为拒绝"1"）、产品Owner门禁、两个进程竞争、旧Generation、写超时、有界Reconcile、效果返回后Audit故障、取消恢复、
Plan修复、Artifact孤儿和Server报告持久化。实现Revision `0bc942bce8aeb22747a06515732936d1a312cd02`本地`make check`为
首版3595 passed、32 skipped；修复版3597 passed、32 skipped，并由[CI 35691402329](https://github.com/carrie1988/Harnessix/actions/runs/35691402329)六实例验收关闭。

## 48. 变更记录

| 文档版本 | 代码版本 | 日期 | 变更摘要 |
|---|---|---|---|
| 69 | ADR 0210第2版、ADR 0212 | 2026-12-08 | 通用失败说明改回私有`_GENERIC_FAILURE_MESSAGE`（Skill直接层有自己的说明）；不需审批调用中断恢复的说明改为ADR 0212之后启动不再失败 |
| 68 | ADR 0127第3版增量 | 2026-12-07 | 公开失败策略v3：MCP的`mcp_tool_error`可带Server的错误结果（`validate_mcp_error_output`、`_mcp_failure_output`、`validate_failure_summary`）；没有存档但带正文的失败经内联检查（`_skips_provider`、`_inline_output`）后交给模型，见文末“当前增量：MCP Server报错的错误结果交给模型” |
| 67 | ADR 0210 | 2026-12-07 | 产品的Skill调用移出受管层；抽出`decode_model_arguments`、`public_execution_failure_code`、`GENERIC_FAILURE_MESSAGE`供直接层共用；`prepare_action`把停在`running`/`reconciling`的计划先收敛为`unknown`再对账，不再抛`trusted_action_not_terminal` |
| 66 | Beta删除兼容代码（第一批）增量 | 2026-11-30 | 删除从f7566bf归档旧程序建库、再重开验证旧custom终态的旧二进制测试`test_custom_success_legacy_binary.py`（随旧版本对照测试删除）；“自定义成功正文公开权限”一节不再链接它，产品代码不变 |
| 65 | ADR 0200增量 | 2026-11-30 | Process输出只按v4校验与生成说明，删除v1～v3的分派 |
| 64 | ADR 0200增量 | 2026-11-30 | Patch成功输出只接受v2、v3，删除没有`spec_version`时按v1解码的回退 |
| 63 | ADR 0200增量 | 2026-11-30 | 删除旧数据兼容：Route计划不再接受缺少`spec_version`的行，审计库不再接受与升级存储版本"1"；删除旧custom终态投影`legacy_projection` |
| 62 | ADR 0200增量 | 2026-11-30 | 公开码表登记`workspace_patch_recorded_by_old_version`：补丁执行与对账、回滚的规划上下文 |
| 61 | ADR 0179增量 | 2026-11-28 | `workspace_patch_planning_rejection`对`delivery_path_denied`与`workspace_path_denied`按模型所发参数点名出错的`files[i]`及固定保护名称，定位不到时沿用码表里的通用说明；`builtin_success._validate_patch_summary`接受v3并要求`notes`逐字等于由计划参数算出的说明，有说明的计划不接受v1/v2 |
| 60 | ADR 0177增量 | 2026-11-20 | 输出投影（`terminal_result`里的`_project_output`与`_inline_success`）本层10秒期限到了时按宿主卡顿稍等重做，最多三次；投影按审计终态重建同一份输出、存档发布返回已有收据，不重执行、不重对账 |
| 59 | `6af5a4b1` 增量 | 2026-11-18 | 本机沙箱里非零退出且输出有明确拦截措辞时，模型反馈追加改用沙箱外命令的提示（`sandbox_denial`，ADR 0176，Beta Issue #44后续） |
| 58 | `de63875c` 增量 | 2026-11-18 | 收尾时Route证明尚未开始的写调用记为未执行：没有Route记`action_not_started`，待审批由`system.cancel`以`turn_ended`（或取消、时限）拒绝，`ready`以`ready→failed`/`action_not_started`结束（`close_unstarted_route`、`unplanned_result`、`operation_router.end_unstarted_plan`，ADR 0175） |
| 57 | `d82e71cc` 增量 | 2026-11-18 | 命令完整输出的保护检查超限时按审计终态提交、带`artifact_omitted: "protection_limit"`；Review检查超限或超时时关闭原Route并以失败结果说明动作未执行，不再以`uncertain_effect`中断（ADR 0174，Beta Issue #37遗留） |
| 55 | `d69bdb2a` 增量 | 2026-11-18 | Turn时限已过而仍未获批的Route以系统拒绝结束，调用记为未执行（`cancelled`、`time_budget_exceeded`），不再记为未知效果（Beta Issue #39） |
| 52 | `2d72f2c0` 增量 | 2026-11-15 | 命令存档存不下时结果按审计终态照常提交并带`artifact_omitted`，不再记为未知效果中断本轮；Review存不下时关闭原Route并以失败结果说明改动未执行（ADR 0163） |
| 51 | 第二轮合入 | 2026-11-14 | 命令非零退出与超时给模型英文说明（ADR 0136）；内置Patch规划期拒绝的说明改为写给模型的英文表并附整批未应用的事实（ADR 0129），父路径两类拒绝不再经`sanitize_plan_exception`重建；预留的文档版本47未另行使用 |
| 50 | `33f91ad7` 增量 | 2026-11-13 | `workspace_parent_missing`的规划期说明只剩没有补建能力的端口会出现：Windows事务端口自ADR 0137第2版起同样补建父目录（Beta Issue #16），码表与说明文字不变 |
| 49 | `d387a5cd` 增量 | 2026-11-12 | 批准后、执行前工作区变化的计划以确定失败结束（`execution_plan_stale`，ready→failed），不再中断整轮（0.10.0b21，ADR 0142） |
| 48 | `d387a5cd` 增量 | 2026-11-12 | Patch父路径拒绝（父目录不存在、父级不是目录）登记进解析阶段码表，作为可修正的失败回传，不再中断整轮（0.10.0b21，ADR 0137） |
| 46 | `f8c3ceab4599779fd2a350c3e2ae395e3cbf6608` | 2026-11-10 | 同步主线：公开结果支持命令输出摘要v4；进程类调用的`profile`参数可以省略，传入时须与工具绑定的Profile一致，Eval仍要求显式给出 |
| 45 | `b35c46217aec51c154158e802bd35c8ccb122ff7` | 2026-11-09 | 仅格式化，行为不变 |
| 22 | `78ab30069ab4f63d58d9bafad903a7bfd660c257` | 2026-09-27 | 计划回调按阶段有限码表重建固定错误，显式Decoder异常收口；补真实五公开面、取消/超时和固定码全量回归，专项等待提交后验收 |
| 20 | `33fcf02a5dc7b9a4fc6ca6afaa0956b47180b2d6` | 2026-09-23 | 澄清独立Action Request/Journal/Worker是已删除的历史实现，当前只保留进程内Trusted Action执行治理 |
| 19 | `33fcf02a5dc7b9a4fc6ca6afaa0956b47180b2d6` | 2026-09-22 | 记录Action双层Owner、Operation Deadline与只对账恢复经修复版六实例CI关闭；Router合同不变 |
| 18 | `0bc942bce8aeb22747a06515732936d1a312cd02` | 2026-09-20 | 0.9.3c增加双层Owner、Action Audit v2 Operation Deadline、只对账恢复和跨Store扫描；独立Action HTTP/Worker保持删除 |
| 16 | `89485f321b1a0f73a2e552818298c24b30e3cb3e` | 2026-09-19 | 记录f2c历史Eval统一Router与响应丢失不重放由CI 35446341997完成全矩阵验收 |
| 15 | `c67f48dfffb683d61c3a91d813c0add25596202f` | 2026-09-19 | 同步f2c历史Eval新运行迁入统一Catalog、Gateway、Router，补充响应丢失不重放并收缩兼容内核白名单候选 |
| 14 | `e2d8c24b8a09518dc05a4ce113887800cbe4c9fa` | 2026-09-19 | 记录f2b Git Push直接Definition/Executor、硬崩溃只对账与旧Action桥删除由CI 35442924441验收关闭 |
| 13 | `b835fcef06803bf0e957a59a50bd5535e127502b` | 2026-09-19 | 同步f2b Git Push直接Definition/Executor、硬崩溃只对账与旧Action桥删除候选；等待全矩阵CI |
| 12 | `e5b7a8a4072dcb0ed4992ea94e2e0a8420f24a58` | 2026-09-19 | 记录上一配置恢复Router、产品Route全局扫描、只对账与候选Binding承接规则由CI 35439332019验收关闭 |
| 11 | `27e0b5918c6497dfe9df10e3f5a9d4c0ed08d8f7` | 2026-09-19 | 同步e5候选的上一配置恢复Router、产品Route全局扫描、只对账与候选Binding承接规则；等待关闭CI |
| 10 | `4b28fa4010bf1f9590f86a3c2e639916043894c2` | 2026-09-19 | 记录固定Container Process由CI 35434198163完成真实镜像及七任务验收，并修复本节Markdown与Mermaid结构 |
| 9 | `030deeb31bb9f2ff64b6ecbd8fd7c98c3419ed86` | 2026-09-19 | 同步固定Container Process同源目录、按Tool Review/Output、取消UNKNOWN和Lease只对账恢复；等待全矩阵CI |
| 8 | `809ed2b1a10f5cb462989a12dddf44f83a9d01ab` | 2026-09-19 | 将Agent Gateway终态输出核对与Tool Result投影拆为独立职责，保持Router、审批和UNKNOWN语义不变 |
| 7 | `71a479439edcdd29b863ec3a9bad7a52586dd1bf` | 2026-09-13 | 将POSIX Workspace Patch、Review、Delivery Executor和Lease接入默认Router，保持UNKNOWN只对账与Windows省略 |
| 6 | `328aa2d6c8ee85a75ab2baef51b80869dc4089a8` | 2026-09-13 | 交付0.9.1e2 Agent Gateway薄门面、目录精确核对、确定性Invocation、Router先行审批Checkpoint、Session补投影和UNKNOWN只对账恢复；默认高风险目录仍未开放 |
| 5 | `82e247a8d083f3f8a7d68ee091a43d59096f298d` | 2026-09-13 | 交付0.9.1e1全集验证后原子发布注册表、Audit优先规划与跨Store崩溃修复；[CI 34739842959](https://github.com/carrie1988/Harnessix/actions/runs/34739842959)全矩阵通过 |
| 4 | `097f23b24c03df0d9d5b540c5b65ddc12029e9f1` | 2026-09-12 | 将Hook现行事实下沉到独立模块设计，并登记捕获时授权、来源错配、输出接受与Action终态分歧及无租约恢复缺口 |
| 3 | `e1aa95764da726d2c1e8f286e4400579ce3efae7` | 2026-09-12 | 将Skill现行事实下沉到独立模块设计，并明确读取事件、Secret Guard、跨账本关联和Definition生命周期缺口 |
| 2 | `3a81225fe8014d28ba559001f7a1fdf3da5d36a0` | 2026-09-12 | 将MCP现行事实下沉到独立模块设计并更新交叉引用 |
| 1 | `a6c2082c40bd159ea00e16ada877bb2dc03088bc` | 2026-09-12 | 建立Trusted Actions现行模块设计，覆盖宿主Binding、资源/Policy、Execution/Approval、Route状态、SQLite Hash链、取消/恢复、扩展端口和MCP/Skill/Hook/Git消费路径 |


## 51. 成功Owner投影与序列化前预算（0.9.4a）

配置Output Provider的成功和失败返回值共用[`validate_public_projection`](../../src/harnessix/trusted_actions/public_outcomes.py)：
除顶层artifact外的原摘要必须匹配Audit output_sha256，完整[`ArtifactRef`](../../src/harnessix/artifacts/contracts.py)
必须匹配artifact_sha256。存储配额不足时以顶层`artifact_omitted: "storage_full"`代替artifact，二者恰有其一，
都不计入摘要；Review存不下时原Route以`artifact_quota_exceeded`拒绝并返回失败结果（ADR 0163）。完整输出的保护检查超出资源
上限时取值为`"protection_limit"`；Review的保护检查超限或超时时Review阶段保留`public_output_limit`/`public_output_timeout`，
原Route同样由`system.validation`拒绝、结果为失败并说明动作未执行（ADR 0174）。Process还必须满足正式DTO、计划profile/process_id和终态语义；
成功Process要求零退出。摘要相等不能替代业务语义。

[`_project_output`](../../src/harnessix/trusted_actions/agent_gateway_output.py)给Owner回调和后置校验独立10秒
协作式期限；[`ActionOutputBudget / bounded_projection`](../../src/harnessix/trusted_actions/output_budget.py)在
通用JSON编码器之前限制1MiB、64层、10256节点及128-bit整数，拒绝环、扩展类型、非法键、NaN和
代理项；通过后复制有界JSON，避免返回原对象别名。节点含字典键，根深度为1。

投影不匹配、资源越界和本层超时分别公开固定output_mismatch/output_limit/output_timeout码。
本层超时先按宿主卡顿处理（ADR 0177）：等1秒、2秒后各重做一次，三次都超时才公开output_timeout；
投影按Router审计终态重建同一份输出，完整输出存档以计划ID确定的Artifact ID发布、再次发布返回已有收据，
与恢复路径重新查询Owner相同，不重执行、不重对账。其他投影错误与取消不重做。
CancelToken与父Task取消原样传播并回收子Task。Owner自己抛出的TimeoutError但本层未过期仍按
既有output_failed归一。效果已经发生时，Audit保持SUCCEEDED；写反馈无法确认导致Session
INTERRUPTED，不允许因此重新Execute。Runtime故障终结查询优先补偿一次，保存结果后resume稳定。

完整架构、时序、数据流、字段、伪代码、测试和边界见[详细设计](../changes/m09-4a-success-output-projection-boundary.md)、
[ADR 0094](../adr/0094-audit-bound-bounded-owner-projection.md)及[冻结报告](../validation/owner-projections-2026-09-27-v1/README.md)。
未配置Provider的成功JSON、执行器原始Outcome序列化、Owner内部预算及不协作同步阻塞仍开放；
本层不是硬杀扩展进程的Sandbox，不宣称整体0.9.4a完成。


## 52. 执行器原始返回合同与后置期限（0.9.4a）

[`validate_executor_outcome`](../../src/harnessix/trusted_actions/outcome_validation.py)在通用编码器之前验证
精确DTO实例和6字段原生头部，不调用返回实例的serializer；整个封套复用1MiB/64层/10256节点/
128-bit整数预算，再作严格JSON DTO验证。输出、头部与UUID的完整字段约束见
[详细设计](../changes/m09-4a-executor-output-budget.md)。

[`operation_router._validated_output`](../../src/harnessix/trusted_actions/operation_router.py)把身份、阶段、
有限失败归一和Hash纳入返回处理期限：取操作剩余期限与10秒较短者，前后同步检查，再提供父Task
取消协作点。任何后置超时/取消都会清空已算正文SHA；Operation与固定终态同事务，取消在记账后传播。

原始kind在完整验证前不是Audit事实：只读拒绝FAILED，写拒绝UNKNOWN，对账拒绝UNKNOWN，只能
读取Owner事实恢复，不能再次Execute。已经确认的Audit SUCCEEDED后发生Owner投影失败则保留
原事实，两条边界不得混同。[78项专项及物理退出恢复](../validation/executor-output-2026-09-27-v1/README.md)
覆盖真实文件只追加一次、Store重开、实际子进程exit=73和Runtime/Protocol/非空遥测。

公开失败策略增至v2，新增invalid/limit/timeout九个内核有限码，不改Plan/Binding/Audit v1合同、
指纹和Hash链。有效小型成功JSON的公开权限、回调/Store内部预算和不协作扩展隔离仍独立开放。

## 正式来源成功反馈合同与纯合同层

[完整详细设计](../changes/m09-4a-builtin-success-contracts.md)给出架构、流程、时序、数据流、五字段Patch摘要、
Git批准意图、MCP封套、Skill目录/清单/路径绑定及Process语义。
[共享DTO](../../src/harnessix/execution/public_tool_contracts.py)只定义字段与值约束，
Git/MCP/Skill原路径显式重导出同一类，四个既有Schema不变；当时新增的五字段Patch摘要Schema
（`workspace-patch-output-v1`）已按ADR 0200删除，现行结果是v2与v3。Producer仍负责实际效果、Secret与工件所属域。

[来源校验](../../src/harnessix/trusted_actions/builtin_success.py)使用冻结Plan/Binding，而非正文自报version选择权限；
[Gateway](../../src/harnessix/trusted_actions/agent_gateway_output.py)为内联正文补齐预算、当前Audit Hash、正式摘要、
同步期限及取消协作。已有成功摘要在Owner发布前验证，恢复重建后再次验证；公开故障不改Audit SUCCEEDED，
不Execute/Reconcile确定成功。无Owner且正文缺失的恢复只投影成功效果元数据，Turn仍保留固定投影失败。

专项167项包含原48项Owner矩阵及119项新增；独立旧版35个未拒绝负例已复现。
六种入口分别在新Python进程导入，复用DTO不引入反向包依赖或新增依赖环，不放宽可读性门禁。
custom成功正文、Secret端到端公开权限、Owner/Store内部资源及完整发布门禁仍开放，不据此关闭0.9.4a。


## 自定义成功正文公开权限

[成功合同入口](../../src/harnessix/trusted_actions/public_outcomes.py)按冻结Binding选择来源；
正式来源保留内核DTO，custom必须有精确Tool描述指纹和闭合公开Schema，不能从输出自报权限。
[Gateway](../../src/harnessix/trusted_actions/agent_gateway_output.py)正常内联、Owner发布前和重建后
共用此合同，仍绑定Audit/Artifact及原预算；错误不改写已确认效果，不重复执行。
Tool描述变化（指纹不同）后，收尾核对对原调用一律以`trusted_tool_contract_changed`拒绝，不读取或改写Route；
此前为旧custom终态补出无正文结论的兼容投影（`legacy_projection.py`）与从f7566bf旧版本建库的测试已按
ADR 0200删除：产品没有custom来源的Tool，唯一用过custom来源的评测动作也已删除。
[完整详设](../changes/m09-4a-custom-success-contract.md)区分字段权限与Secret安全；旧Session
公开视图、Secret版本/值、Owner内部预算/所有权、其他公开错误和完整0.9.4a仍开放。

## 现行版本化Secret公开保护

[版本化Secret详设](../changes/m09-4a-versioned-secret-publication.md)增加纯SecretOutputProtection宿主端口（无新增Secrets实现依赖）；原生副本和字段/Hash检查后、Owner发布前及重建后检查值。缺能力/命中固定错误；Secret绑定的仅Hash恢复经当前Audit核验后只补无正文元数据，不调用Owner、不重执行。

Secret公开处理的父Task检查按本次进入时累计取消基线捕获，仅新增计数触发；异步入口先交付待取消。已捕获旧CancelledError的Task仍可合法执行后续Reconcile，不调用uncancel或读取私有Task字段，见[版本化Secret详设](../changes/m09-4a-versioned-secret-publication.md)第13节。

## 共享新增父Task取消检查

公开保护与原输出预算复用`agent.cancellation.parent_cancel_checkpointer`；只判断本次新增取消计数，入口仍异步交付待取消。不调用uncancel或Task私有状态，不把已消费取消计数误判为新的停止请求。已确认写入在产品全局结果拒绝后仍由原恢复路径保留效果元数据；不重Execute/Reconcile。

完整架构、接口、数据与失败语义见[产品公开边界详细设计](../changes/m09-4a-product-publication-boundary.md)，对应[ADR-0096](../adr/0096-product-credential-and-artifact-publication-boundary.md)。

## 0.9.4a 公开拒绝与已确认效果元数据恢复

`terminal_result`先核验Router终态及双Hash，终结恢复明确设置`metadata_only_on_rejection`；
六个有限公开保护拒绝码只在output阶段保留固定消息，恢复仅返回原效果，删除output和artifact_sha256。
原效果`origin=execution`与本次恢复策略彼此独立；不因拒绝正文把已验真动作误归UNKNOWN或再次执行。
普通执行仍抛公开拒绝并使Turn失败，未知错误/合同或Hash失败维持原保守边界。
[完整详设与源码映射](../changes/m09-4a-typed-binary-output-publication.md)说明接口、伪代码及状态不变性；
[集中验证](../validation/typed-binary-publication-2026-09-28-v1/README.md)记录版本绑定与开放范围。

## Action Audit的只读完整备份边界

[`SQLiteActionAuditStore`](../../src/harnessix/trusted_actions/store.py)的`read_only=True`模式不注册Runtime Owner、
不创建目录、不执行Schema初始化，也不推进Generation/Fence。原Route、Event及Operation Reader用于候选事实校验，
不构造Router或Executor，不触发Reconcile。

[`state_backup_records.py`](../../src/harnessix/product_state/state_backup/records.py)将原Session Action引用与Route双向核对，
产品Route不得成为未引用的孤儿记录；Route中的执行计划必须与原Plan匹配。
`UNKNOWN`等未知效果原样保留，可信备份不等于效果已确定成功，更不授权重放。
完整领域与持久化边界见[产品备份详设](../changes/m09-r1-product-state-backup.md)。

## 完整状态恢复的Action边界

整体Root恢复原样复制Audit、Plan和引用，不构造Router/Executor、不重放UNKNOWN，也不杀备份中的旧PID。
独立及借用[`Action Owner`](../../src/harnessix/product_actions/action_owner.py)在正式装配前拒绝未决恢复，
Root缺失不再被当作空Store初始化机会。后续正常启动仍沿既有保守对账合同，
状态快照可信不表示外部效果已确定，见[完整恢复设计](../changes/m09-r1-product-state-restore.md)。

## 正式回滚的已知拒绝与未批准取消

[`agent_gateway_invocation.py`](../../src/harnessix/trusted_actions/agent_gateway_invocation.py)
集中原Thread/Turn/Call确定性Invocation和幂等Key算法；原`_build_invocation`内部门面及算法输入保持。
[`preparation_rejection.py`](../../src/harnessix/trusted_actions/preparation_rejection.py)
仅对正式builtin/product/rollback上下文的已知归属/参数错误返回failed；Review明确版本冲突时
先以`system.validation`拒绝未批准Route，留下denied事实，再返回无虚构TrustedActionEffect的普通失败结果。
公开消息由[`public_errors.py`](../../src/harnessix/trusted_actions/public_errors.py)按阶段固定码表重建。
这不是任意自定义准备异常或执行异常的确定未执行捷径。

恢复时仅当Turn=CANCELLING且Route=pending_approval，才能以`system.cancel`拒绝未批准Route并
返回普通cancelled结果；Runtime沿原结束流程关闭未决Session审批项，不冒充已完成审批投影。
ready、running、reconciling或已知部分效果仍沿原保守UNKNOWN路径；不能把已批准取消判为零效果。
独立产品Patch和回滚测试均证明等待取消后没有文件变化，原计划不被重放。

公开成功仅将精确`rollback_workspace_patch/product.workspace-patch-rollback`正式来源归入Patch五字段合同
（2026-11-09起新结果为五字段加各文件发布后摘要与Diff预览的v2，按`spec_version`选择闭合DTO，见
[Delivery成功结果v2](delivery.md#462-review执行与恢复)）。
[`builtin_success.py`](../../src/harnessix/trusted_actions/builtin_success.py)检查新事务ID等于冻结新Plan ID，
文件数等于该Plan规范Workspace写资源数；模型输入原事务ID不能冒充新成功ID。
恢复仍只观察Transaction成员，部分效果为manual_intervention；Agent继续失败`uncertain_effect`，
不请求模型、不自动执行余下成员。已全部after但Cursor缺失只补对账事实。
完整数据流、时序、失败矩阵及正式SDK原件见[详细设计](../changes/m09-r4-product-patch-rollback.md)
和[验证报告](../validation/product-patch-rollback-2026-09-30-v1/README.md)。


## 完整父历史新代际消费者

默认产品Patch与Rollback使用Snapshot v2、Execution Plan v3、Action Route v2以及Workspace事务领域v2／物理壳v3。
完整父观察通过同一私有CAS验证，人工批准仍绑定完整新指纹；旧领域Schema和历史字节不扩张、不重签。
Execution数据库首次新记录提升至2，Audit首次新Route提升至3，Workspace首次新事务提升至3；
只读Reader与全状态备份必须共同完整解引用，不捕获、迁移、执行或补签。
旧Process及Git Bridge尚未联合切换，不能将新Patch链路或本机测试解释为其生产验收。
模型接口、16文件公开Patch上限、取消、Lease／Root／Owner和错误语义保持。
字段、部署升级、接口、源码调用链及验证范围见
[联合接入详细设计](../changes/m09-r4-workspace-parent-closure.md#13-联合接入的实现与源码阅读入口)。


## Git来源的单次完整历史读取控制

[Git父历史消费者详设](../changes/m09-r4-git-parent-consumers.md#10-历史reader的单次控制传递)
规定`Router.status`与原`Audit.load`可接收调用方checkpoint；它与Store原constructor控制共同执行，
沿Manifest及每个Chunk传递，不暂时修改共享实例属性或重新开始期限。
上游检查点的自建运输层与历史损坏分别分类，原异常对象保留；旧无参数调用及全部Route合同字节保持。
可选 `pure_progress` 沿原读后计算传递，计算频检仍执行 Audit 原观察；组合可能 I/O，不能整体视为纯段。
批准／状态／事件原正文集中到私有 `_ActionReadRouter`，公开 Router 实例类型与原 Store 不变。
CAS 端口原观察的 Blob 同码来源反例仍开放，详见[归属读器边界及负控](../changes/m09-r4-git-checkpoint-preparation.md#18-原-patch-归属-reader-的显式计算进度与异常归属)。
该参数不授予批准、会话访问权或业务写权限，不表示GitBridge完成。

## 可信准备的结算失败优先级

[Checkpoint详细设计](../changes/m09-r4-git-checkpoint-preparation.md)明确两层取消托管均保留结算失败。
`plan_agent_action`调用原 `CancelToken.run(..., preserve_failure=True)`，避免准备器已归一的未知效果
被外层Turn取消、父Task退出或Router总期限覆盖。原公开准备错误码表及固定消息不变，内部强失败
不向用户公开私有原因组。只在首次Route之前准备；已有Route、原Policy、实际Snapshot及幂等约束不变。

## 待审批 Git 全集的末端只读 Audit 控制

原[`Audit 父闭包 Reader`](../../src/harnessix/trusted_actions/store.py)在
[操作局部终端作用域](../../src/harnessix/workspace/terminal_read_control.py)中使用同次内部控制及
原 Workspace Store 严格 CAS Reader，不进入 Audit 的共享构造检查点或任意构造 Reader。
原 Route 解码、完整父闭包、索引、末事件及状态一致性仍执行；不接纳缓存或摘要作为当前材料。
普通 Router/Audit 读取仍按原构造回调和单次 checkpoint 组合执行，原对象身份及方法签名保持。

[`Owner 写准入`](../../src/harnessix/trusted_actions/ownership_store.py)在末端只读作用域中拒绝
同一 Audit 的业务写入和新的 Runtime Owner 获取，不修改代次、不创建替身或签发批准。
控制随整个 Evidence 集合生效，异常或正常退出后恢复普通 SDK 行为。
原控制异常实例与真实父历史损坏分别处理；细节、调用链和测试边界见
[完整设计](../changes/m09-r4-git-prepared-link.md#终端作用域接口字段与调用链)。

## Git 原 Owner 与短只读新鲜观察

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

Audit 的完整父历史沿[成对 Blob 读端口](../changes/m09-r4-git-checkpoint-preparation.md#19-blob-控制来源端口与审批内存投影)区分原观察控制与真实 CAS 损坏；异常按本次标记身份运输，不缓存通过结论或产生批准／写权限。

### 当前增量：原准备拒绝的窄结算

`workspace_patch_preparation_rejection`仅接受原内置Review绑定的SHA／no-op原生来源标记；核对当前相同Plan／Binding仍未批准，原Router CAS确认为denied后才给固定failed反馈。直接同code／自建类型、外部Review、过期Plan、已批准／执行状态和Executor异常保留原边界；不重放unknown。字段与顺序、拒绝后恢复及真实变化审批见[共享整改详设第14.2节](../changes/m09-r3-coding-workflow-instructions.md)。

**2026-11-12修订（[ADR 0129](../adr/0129-file-tool-leniency-and-correctable-rejections.md)第2版）。**
[`preparation_rejection.py`](../../src/harnessix/trusted_actions/preparation_rejection.py)给模型的失败说明补上整批未应用的事实
（[`unapplied_batch_notice`](../../src/harnessix/delivery/workspace_patch_errors.py)，按调用里的文件项数措辞）：
已定位的拒绝在`files[i]`前缀与原正文之后追加；规划期的边界拒绝（`workspace_path_denied`、`delivery_path_denied`等固定码表）
没有下标，同样追加。未定位的准备拒绝正文已写明未执行，不变。接受条件、Route关闭顺序与结果结构不变；
这些错误码在界面上仍显示原有的用户文案。

### 当前增量：批准后过期的计划以确定失败结束

[ADR 0142](../adr/0142-stale-approved-plan-fails-without-effect.md)。`execute`在Claim之前复核Workspace Snapshot；
批准时绑定的事实已经变化（`execution_plan_stale`）且Route仍是`ready`时，`_reject_stale_plan`用一次CAS把Route
迁到`failed`并写入审计事件，不创建Operation、不调用Executor，`execute`返回
`ActionExecutionOutcome(kind="failed", error_code="execution_plan_stale")`。Gateway据此生成普通的失败工具结果，
说明是按错误码选择的固定文本（未执行、无改动、需重新发起并再次审批）。旧计划成为终态，不刷新Snapshot、不复用旧批准；
模型重新发起后是新的调用、新的计划和新的审批。

Route不是`ready`时复核失败照旧抛出；进入Executor之后发现的变化仍按原规则保守处理。此前这种情况没有结果，
Turn终结时被当作未知效果而中断整轮（Beta B20-02，补丁审批与命令审批都会遇到）。

## 当前增量：MCP Server报错的错误结果交给模型（ADR 0127第3版）

2026-12-07，见[变更设计](../changes/mcp-e2e-findings-batch2.md)。

- **策略**：[`public_outcomes`](../../src/harnessix/trusted_actions/public_outcomes.py)的`PUBLIC_FAILURE_POLICY_VERSION`
  升为`harnessix.public-action-failure/v3`。`normalize_failure_outcome`对MCP来源交给`_mcp_failure_output`：错误码是
  `mcp_tool_error`、结论`failed`、带正文、不带存档摘要，且正文通过
  [`builtin_success.validate_mcp_error_output`](../../src/harnessix/trusted_actions/builtin_success.py)（`McpToolCallOutput`、
  `is_error`为真）时保留正文；带了内容却不满足这些条件时内容全部丢弃，错误码换成`action_failure_output_invalid`；
  什么都没带时原样返回。其他MCP失败码仍只带码。
- **公开检查**：[`agent_gateway_output.terminal_result`](../../src/harnessix/trusted_actions/agent_gateway_output.py)把“没有
  存档的失败”与“没有输出Provider”“计划已被拒绝”一起交给内联投影（`_skips_provider`）。`_inline_success`改名
  `_inline_output`：有界预检、审计摘要核对与Secret检查不变，公开合同按结论选择，成功用`validate_success_summary`，
  失败用新的`validate_failure_summary`（Process按失败分类核对，MCP按错误结果核对，其他来源拒绝）。没有正文的失败
  原样返回，与此前直接只带错误码的结果相同。
- **给模型的说明**：`_FAILURE_MESSAGES["mcp_tool_error"]`告诉模型错误结果在`output`里，并提醒改数据的调用可能已经
  做了一部分，重试前先核对。
- 验证：`tests/trusted_actions/test_failure_policy_sources.py`（MCP各行）、
  `tests/trusted_actions/test_mcp_error_result_runtime.py`（真实Runtime：错误结果到达模型，本轮继续；不合规的正文不公开）。

