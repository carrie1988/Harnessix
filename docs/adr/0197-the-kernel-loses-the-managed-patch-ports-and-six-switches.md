---
doc_type: adr
status: reviewing
version: 2
code_revision: b2d0a4a9e9de21caf8a0fc8955236336ab5c28fe
owners: [core]
modules: [agent, patches, artifacts, models, context, governance]
related_adrs:
  - docs/adr/0196-evaluation-code-keeps-only-the-engineering-task-pack-chain.md
  - docs/adr/0192-parked-features-leave-main-and-stay-under-an-archive-tag.md
related_tests:
  - tests/agent/test_runtime.py
  - tests/agent/test_stable_tool_catalog.py
  - tests/context/test_shared_prefix_summary.py
  - tests/context/test_tool_result_view.py
  - tests/patches/test_planner.py
supersedes: []
---

# ADR 0197 内核去掉受管副本Patch端口与六个没人打开的开关

- 状态：评审中
- 日期：2026-11-29
- 修订：删除受管副本Patch运行时及内核的`patches`、`patch_batches`、`batch_diffs`三个端口；删除`AgentRuntime`的
  `budget_pressure_compaction`、`working_set_result_groups`、`report_affordable_requests`、`budget_capped_truncation`、
  `stable_tool_catalog`、`reject_forced_choice_violations`六个参数及只为它们存在的代码；默认行为不变
- 第2版（2026-11-30）：工作集视图及其v3模型历史检查记录也删除；含v3检查记录的Session不再能打开（Beta阶段，
  产品负责人2026-11-30决定），见文末“修订（第2版）”

## 背景

- 内核有两个专用写端口（单文件`apply_patch`与整组`apply_patch_batch`），背后是一套在私有副本里执行、带独立账本
  与恢复的受管Patch运行时，以及发布整组Diff的Artifact端口。产品从不装配它们：现行补丁工具走Trusted Action的
  Workspace事务（Delivery）。唯一的使用者是ADR 0196删除的历史任务Campaign。
- `AgentRuntime`有六个实验开关，默认全部关闭；产品、集成和脚本都不传它们（开关清单由调用点统计得出）。它们
  分别是预算压力下的提前压缩、只保留最近若干组工具结果的工作集视图、请求里的“还能负担几次”提示、预算压低
  输出上限时的截断重分类、整轮不变的线上工具目录、强制选择被违反时改为拒绝而不是失败。
- 这些分支散布在内核的审批、执行、恢复、压缩与采样路径里，读者要先排除它们才能看懂默认路径。

## 候选方案

1. **保留。** 不采纳：没有调用方，却让内核最复杂的几条路径更难读，也让后续拆分内核要连带搬运。
2. **删除端口和开关，同时删除只为非默认值存在的代码（本决策）。**
3. **只删参数、保留实现。** 不采纳：留下不可达代码。

## 决策

1. 删除`harnessix.patches`下的受管副本运行时（桥接、副本与账本、批次执行、Diff文档等16个模块）、
   `artifacts/batch_diff.py`、`agent/patching.py`，以及内核里对应的审批准备、审批复核、执行与恢复分支和两个端口协议。
2. 保留事件模型里的Patch内容类型及其合同模块：持久格式与Thread Schema不变。Session历史里已有的这类审批不能再
   作出决定（`patch_not_enabled`、`patch_batch_not_enabled`），未结算的调用在恢复时以未知结算——与从前未配置端口
   时的行为相同。
3. `inspection_scope`（只读核对作用域）移到执行作用域所在的模块，Artifact的输出存储继续使用它。
4. 六个开关折叠为默认值。随之删除：预算压力压缩的规划与预付、压缩运行器的“已规划”入口和“前后Context不变”检查、
   `agent/compaction_input_budget.py`；改写视图的输入上界及Provider能力`estimate_rewritten_input_tokens`；输出上限
   被压低时的截断重分类；请求里的可负担次数；稳定线上目录；强制选择违约的拒绝路径。
5. 工作集视图本身保留：归约器需要按记录重算早先运行写下的视图。（第2版撤销：一并删除，见文末。）
6. 删除仅覆盖非默认值的测试、示例与升级探针；默认路径的测试断言不变。删除五份Diff相关的接口描述。
7. 产品工具视图与Agent上下文里同类的未使用选项另行处理（同一减法阶段的后续提交）。

## 后果

- 源码减少约4,400行（受管副本运行时约3,800行，开关约600行），测试约11,500行；`AgentRuntime`构造参数少九个。
- 默认产品行为不变。直接构造`AgentRuntime`并传入这些参数的外部代码会因未知参数失败。
- 被删代码保留在标签`archive/parked-features-b62`。

## 验证

- `ruff`、`mypy`、可读性策略、接口描述冻结通过；
- `tests/agent`、`tests/context`、`tests/models`、`tests/patches`、`tests/artifacts`、`tests/delivery`通过；
- 全量功能测试的失败集合与删除前一致（在切换前的回归中确认）。

## 修订（第2版，2026-11-30）：工作集视图与v3检查记录一并删除

- 背景：决策5为了重放早先运行写下的工作集视图而保留了它。产品、集成与脚本从未开启过这个选项，开关删除后
  运行时只会传“不启用”；剩下的代码只为重放开启过该选项的Session。产品负责人决定（原话）：“删除，当前产品还在
  beta阶段，不需要考虑兼容性”。
- 修订：
  1. 删除`context/working_set_view.py`（遮蔽投影、旧结果占位`harnessix.stale-tool-result/v1`及其短标量规则），
     以及只供它使用的`tool_result_view.canonical_json_bytes`与`view_history_sha256`。Agent Runtime与Turn归约器
     直接调用`compaction_window.prepare_active_model_history`。
  2. 删除合同`ModelHistoryInspectionV3`与版本常量；模型历史检查记录只剩v1与v2。删除
     `spec/model-history-inspection-v3.schema.json`，重新生成的`spec/agent-event-v22.schema.json`与
     `spec/agent-thread-v22.schema.json`不再含v3。
  3. 删除事件版本规则“工作集模型视图需要Agent Event v22”与投影版本核对里对应的一条。Agent Event/Thread仍为
     v22，migration32保留（迁移链不变）。
- 后果：含v3检查记录的Session在结构校验处失败：打开时报`projection_corrupt`，从事件日志重建投影时报
  `event_corrupt`；不会在归约或其他位置以无关异常崩溃。没有其他兼容处理。
- 回归：`tests/context/test_tool_result_view.py`中
  `test_removed_v3_inspection_fails_event_and_projection_validation`（v3事件与投影结构校验失败，未改动的v1正控
  通过）；默认路径的测试断言不变。
