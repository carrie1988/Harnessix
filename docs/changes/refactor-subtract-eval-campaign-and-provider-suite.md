---
doc_type: change-design
status: reviewing
version: 1
code_revision: d5f5fd1aa6ebe92201654d66b0d8aabf04fdb3a9
owners:
  - core
modules:
  - evals
  - product_config
  - processes
  - trusted_actions
  - product_ui
related_adrs:
  - docs/adr/0196-evaluation-code-keeps-only-the-engineering-task-pack-chain.md
  - docs/adr/0192-parked-features-leave-main-and-stay-under-an-archive-tag.md
  - docs/adr/0120-system-neutral-evaluation-platform.md
related_tests:
  - tests/evals/test_suite_evidence.py
  - tests/evals/test_campaign_execution.py
  - tests/evals/test_task_pack_publication.py
  - tests/governance/test_contract_import_boundary.py
  - tests/integration/test_task_pack_execution.py
supersedes: []
---

# 减法阶段：删除历史任务Campaign与真实Provider Suite

## 1. 文档摘要

`harnessix.evals`里三套评测子系统只保留仍由CI运行的一套（工程Task Pack与离线Suite，另含Compaction语义
评测）。历史任务Campaign、Eval专用交付、真实Provider完整Suite及其复核脚本删除，两个产品子命令随之
消失。保留部分的行为不变。决策见ADR 0196。

## 2. 需求背景

当前的质量评测由安装包之外的Harbor集成驱动产品，不使用`harnessix.evals`。包内前两套子系统已无人
运行，却仍随产品发布，并让内核保留只有它们在用的分支。它们与保留部分的依赖是单向的，可以整块移除。

## 3. 设计目标与非目标

目标：

- 删除两套不再使用的子系统及只为它们存在的脚本、合同、接口描述和测试；
- 保留部分（合同、Task Pack、Trial、Suite、报告、评分、证据检查）不改行为；
- 删除后的包里不留下只有被删代码使用过的符号。

非目标：

- 不在本次把保留部分移出安装包（ADR 0196第9条，单独提交）；
- 不改Harbor集成、`evalkit`与`model-smoke`；
- 不处理内核里的受管副本Patch链路（它失去了最后一个使用者，单独删除）。

## 4. 总体架构

删除前后`harnessix.evals`的组成：

```text
删除                                   保留
────────────────────────────────────   ─────────────────────────────────────────────
历史任务Campaign                        合同：contracts、campaign_contracts、suite_contracts、
  catalog、materializer、checks、         suite_execution_contracts、task_pack_contracts、
  _historical_check、runner、             campaign_execution_contracts（仅进度账本）
  campaign_execution、campaign_cli       Task Pack：task_pack、task_pack_materializer、
Eval专用交付                              task_pack_observations、task_pack_publication
  delivery、delivery_contracts           执行：task_pack_trial、task_pack_execution、
真实Provider完整Suite                     task_pack_suite、suite、suite_execution
  provider_suite_cli、                   证据与报告：report、run_state、git_evidence、grader、
  provider_suite_execution、              campaign、execution_fs、suite_evidence
  provider_suite_contracts、cli_config   Compaction语义评测：compaction、compaction_contracts
```

保留部分的入口不变：`scripts/generate_engineering_task_pack.py`（`make taskpacks`）、
`scripts/run_engineering_offline_suite.py`（CI的Container离线Suite）、`scripts/recorded_task_pack.py`，
以及`integrations/harnessix_eval`对Suite报告的读取。

## 5. 接口设计

| 接口 | 变化 |
|---|---|
| `harnessix coding-eval-campaign`、`harnessix coding-eval-suite` | 删除；按未知命令以退出码2拒绝 |
| `harnessix.evals`公共导出 | 119个降到84个；去掉的35个名字都属于被删模块或失去使用者的合同 |
| `harnessix.evals.provider_suite_evidence` | 更名为`harnessix.evals.suite_evidence`，只保留`distinct_evidence_roots`与`validate_publishable_suite_evidence` |
| `harnessix.evals`的延迟导出 | 只剩`run_coding_eval_suite` |
| `harnessix.evals.task_pack_publication` | 去掉`provider_publication_scope`与`require_provider_publication_scope`（只有真实Provider Suite使用） |
| `trusted_process_public_output` | 去掉`include_passed`参数；公开摘要只有终态事实，不再有带`passed`结论的Eval形状 |
| Trusted Action失败类别 | `FailureFamily`去掉`eval`；绑定`run_tests`与执行器`eval.run-tests`的计划不再有专用合同 |

## 6. 数据结构与领域契约

删除的合同及其接口描述（10份）：

| 合同 | 接口描述 |
|---|---|
| `CodingEvalCampaignRunConfig`、`CodingEvalCampaignRunReport` | `coding-eval-campaign-run-config-v1`、`coding-eval-campaign-run-report-v1` |
| `CodingEvalMaterialization` | `coding-eval-materialization-v1` |
| `CodingEvalProviderSuiteRunConfig`、`CodingEvalProviderSuiteRunReport`、`CodingEvalProviderSuiteEvidenceManifest` | `coding-eval-provider-suite-run-config-v1`与`-v2`、`coding-eval-provider-suite-run-report-v1`、`coding-eval-provider-suite-evidence-v1` |
| `CodingEvalChangePackage`、`CodingEvalDeliveryPlan`、`CodingEvalDeliveryRecord` | `coding-eval-change-package-v1`、`coding-eval-delivery-plan-v1`、`coding-eval-delivery-record-v1` |

公开输出合同`PublicEvalOutputSummary`及其接口描述`public-eval-output-summary-v1`、错误码
`eval_test_profile_arguments_invalid`与`eval_test_profile_context_mismatch`只由`eval.run-tests`执行器产生，
随执行器删除。`processes/test_contracts.py`的`TestProfile`、`TestProfiles`与`RUN_TESTS_POLICY`只被
`eval_process.py`使用，一并删除；`RunTestsInput`仍用于校验Session历史里已有的`run_tests`审批记录，保留。

其余合同（Task、Report、Run State、Campaign Plan/Report/进度账本、Suite各合同、Task Pack各合同）的字段与
接口描述不变。

## 7. 流程与数据流

保留的流程不变：

```text
内置Task Pack ─► 物化固定Git基线 ─► Trial（正式Agent、Session、Trusted Action、Container检查）
      ─► Git证据 + 评分 ─► Run报告 ─► 同一Case多次Trial汇总（Campaign报告）
      ─► Suite进度账本与Case报告 ─► Suite报告 ─► 发布前检查后写入公开证据目录
```

## 8. 失败、恢复、取消与超时

保留部分的失败分类、Suite恢复与取消语义不变。被删除的两条链各自的恢复逻辑（Campaign进度恢复、
Eval交付状态机、真实Suite的限额停止与复核续跑）随代码删除。

## 9. 持久化与事务

不涉及产品状态目录。两套被删子系统的运行目录是每次运行各自指定的私有目录，产品不读取它们；已有的
目录不再有读取工具，需要时从归档标签取回代码。

## 10. 安全与信任边界

- 产品少了两个可以读取私有配置并调用真实Provider的入口。
- 只为历史任务Campaign登记的Trusted Action执行器`eval.run-tests`及其组合根删除；默认产品目录从未登记
  过它，产品的审批与执行链不变。
- `suite_evidence.py`保留的两个检查行为不变：公开证据目录必须与私有运行目录分离；公开JSON不得出现
  正文型字段、宿主绝对路径或调用方指定的私有标识。

## 11. 可观测与错误分类

保留部分的错误码不变。只由被删代码抛出的错误码随之消失。

## 12. 测试与验证

| 检查 | 结果 |
|---|---|
| 全量功能测试 | 失败集合与删除前一致 |
| `scripts/generate_engineering_task_pack.py --check` | 通过 |
| `tests/evals`、`tests/integration/test_task_pack_profiles.py`、`tests/integration/test_task_pack_execution.py` | 通过 |
| `tests/evals/test_suite_evidence.py` | 目录隔离与内容脱敏两个检查 |
| `tests/trusted_actions`、`tests/processes/test_diagnostic_preview.py`、`tests/processes/test_trusted_output.py` | Process类别的失败与成功投影用例不变；Eval形状的参数化分支去掉 |
| `tests/governance/test_contract_import_boundary.py` | 合同导入与接口描述生成不加载执行模块；延迟导出仍返回原对象 |
| 已删除的两个子命令 | 以退出码2被拒绝 |
| `ruff`、`mypy`、可读性策略、接口描述冻结、文档门禁 | 通过 |

测试侧删除32个文件，另在4个文件内删除依赖被删代码的用例；保留用例不改断言。
`tests/evals/test_task_pack_publication.py`里用于构造带凭据Scope的夹具改为直接用`SecretPublicationScope`
构造，不再依赖被删的辅助函数。

## 13. 源码与测试映射

| 变更 | 位置 |
|---|---|
| 删除的源码 | `src/harnessix/evals`下13个模块；`src/harnessix/product_config/eval_action.py`、`eval_process.py` |
| 更名并缩减 | `src/harnessix/evals/suite_evidence.py`（原`provider_suite_evidence.py`） |
| 公共导出 | `src/harnessix/evals/__init__.py` |
| 子命令 | `src/harnessix/cli.py` |
| Eval结果类别 | `src/harnessix/trusted_actions/public_outcomes.py`、`public_errors.py`；`src/harnessix/processes/public_output.py`、`trusted_output.py`；`src/harnessix/artifacts/action_output_store.py` |
| 删除的脚本 | `scripts`下11个：`provider_verification_budget`、`provider_verification_guard`、`provider_reverification_plan`、`provider_reverification_binding`、`provider_reverification_chain`、`provider_task_continuation`、`provider_usage_reconciliation`、`authorize_provider_reverification`、`create_engineering_provider_suite_config`、`run_engineering_provider_suite_budgeted`、`publish_provider_suite_evidence` |
| 接口描述 | `scripts/generate_specs.py`去掉11个条目；`spec`下删除对应文件 |
| 治理 | `governance/readability-policy-v1.json`去掉被删文件与符号的例外登记，更新`harnessix.evals`的公共导出快照；`tests/shard_weights.json`去掉已不存在的慢测试 |

## 14. 部署、兼容与回退

- 安装包不再提供`coding-eval-campaign`与`coding-eval-suite`；`harnessix.evals`中被删的导出名不再可用。
- 已安装用户的状态目录不受影响。
- 被删代码保留在标签`archive/parked-features-b62`；回退即撤销本次提交。

## 15. 风险与取舍

- 失去了产品内置的真实模型评测入口。取舍：真实模型评测已经由Harbor集成承担，且它经公共协议驱动的
  是用户实际安装的产品，覆盖更接近真实使用。
- 0.9.2阶段冻结的真实基线无法用当前代码重跑。证据文件仍在`docs/validation`下，代码在归档标签。
- “Campaign”这个词在保留代码里继续存在，含义收窄为“同一Case的多次Trial及其汇总”，与已删除的
  “历史任务Campaign”容易混淆；命名整理留给保留部分移出安装包时处理。
