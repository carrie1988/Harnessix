---
doc_type: adr
status: reviewing
version: 2
code_revision: 334d02c96fea68faaef1e5f727799e36e98b0853
owners: [core]
modules: [evals, models, product_config, processes, trusted_actions, product_ui, governance]
related_adrs:
  - docs/adr/0120-system-neutral-evaluation-platform.md
  - docs/adr/0192-parked-features-leave-main-and-stay-under-an-archive-tag.md
  - docs/adr/0048-controlled-real-eval-campaign-execution.md
  - docs/adr/0052-controlled-eval-change-delivery.md
  - docs/adr/0088-controlled-real-provider-suite-baseline.md
related_tests:
  - tests/evals/test_suite_evidence.py
  - tests/evals/test_campaign_execution.py
  - tests/governance/test_contract_import_boundary.py
  - tests/governance/test_evals_package_boundary.py
  - tests/integration/test_task_pack_execution.py
supersedes: []
---

# ADR 0196 评测代码只保留工程任务包这一条链

- 状态：评审中
- 日期：2026-11-29
- 修订：删除历史任务Campaign、Eval专用交付、真实Provider完整Suite及其复核脚本；保留工程Task Pack、
  离线Suite与Compaction语义评测；第2版记录保留部分移出产品安装包后的位置与导入名

## 背景

`harnessix.evals`随产品安装包发布，约11,000行，由先后建立的三套评测子系统组成：

| 子系统 | 入口 | 现状 |
|---|---|---|
| 历史任务Campaign：从本仓库Git历史物化固定缺陷任务，单任务多次真实模型运行；附带Eval专用的变更交付 | `harnessix coding-eval-campaign` | 0.5阶段建立；此后的评测都不再经过它 |
| 真实Provider完整Suite：对内置Task Pack用真实模型跑完整Suite，配套一组限额、复核授权与证据发布脚本 | `harnessix coding-eval-suite`、`scripts/provider_*`等11个脚本 | 0.9.2阶段冻结过一次基线；此后的评测都不再经过它 |
| 工程Task Pack与离线Suite：内置不可变任务包、用录制的模型输出在Container里跑完整Suite | `make taskpacks`、CI的离线Suite步骤 | 每次CI都在运行 |

当前的质量评测由安装包之外的Harbor集成与`evalkit`通过公共Agent Protocol驱动产品（ADR 0120），不使用
前两套子系统中的任何代码。前两套仍然占着两个产品子命令、一个只为评测服务的Trusted Action组合
（`product_config/eval_action.py`、`eval_process.py`）和若干公共合同；内核里只有它们在用的开关与分支
也因此无法删除。

逐模块统计依赖后，三套子系统的边界是清楚的：保留部分不导入前两套独有的任何模块；前两套与保留部分
共用的只有合同、报告读写和两个证据检查函数。

## 候选方案

1. **全部保留。** 不采纳：两套不再使用的子系统继续随产品发布，并牵制内核清理。
2. **全部删除。** 不采纳：工程Task Pack与离线Suite是CI里唯一用正式Agent、Session、Trusted Action和
   Container链跑完整任务的回归，删除会失去这层覆盖。
3. **删除前两套，保留第三套并移出安装包（本决策）。**

## 决策

1. 删除历史任务Campaign：`evals`下的`catalog`、`materializer`、`checks`、`_historical_check`、`runner`、
   `campaign_execution`、`campaign_cli`，以及只为它服务的`product_config/eval_action.py`与`eval_process.py`。
2. 删除Eval专用交付：`evals/delivery.py`、`delivery_contracts.py`。
3. 删除真实Provider完整Suite：`evals`下的`provider_suite_cli`、`provider_suite_execution`、
   `provider_suite_contracts`、`cli_config`，以及`scripts`下的限额账本、请求保护、复核授权、候选链、
   任务续跑、用量核对、配置生成、带预算执行和证据发布共11个脚本。
4. 产品子命令`coding-eval-campaign`与`coding-eval-suite`删除，按未知命令以退出码2拒绝。
5. 保留并继续由CI运行：合同（`contracts`、`campaign_contracts`、`suite_contracts`、
   `suite_execution_contracts`、`task_pack_contracts`）、Task Pack加载与物化、Trial、Case执行、Suite执行与
   恢复、报告读写、Git证据、评分、Compaction语义评测。“Campaign”作为“同一Case的多次Trial及其汇总”这一
   数据模型保留，被Suite使用。
6. `provider_suite_evidence.py`只留下离线Suite在用的两个发布前检查（目录隔离、内容脱敏），更名为
   `suite_evidence.py`。
7. 随上述删除失去最后一个使用者的合同一并删除：`CodingEvalCampaignRunConfig`、
   `CodingEvalCampaignRunReport`、`CodingEvalMaterialization`、`TestProfile`与`TestProfiles`，以及对应的
   10份接口描述。
8. 只由`eval_action.py`产生的Trusted Action结果类别（公开工具`run_tests`绑定执行器`eval.run-tests`）及其
   公开输出合同`PublicEvalOutputSummary`、带`passed`结论的输出形状和两个专用错误码一并删除；产品目录从未
   登记过该执行器，产品状态目录里不会有这种形状的记录。
9. 保留部分从`src/harnessix/evals`移到`packages/harnessix-evals/src/harnessix_evals`，成为独立包`harnessix-evals`
   （导入名`harnessix_evals`）：它依赖产品包，不进入产品安装包、锁文件和SBOM，产品包里不保留`harnessix.evals`
   的兼容入口。只被评测代码导入的`harnessix.models.pricing`、`costs`、`billing`一并移入，导入名为
   `harnessix_evals.pricing`、`harnessix_evals.costs`、`harnessix_evals.billing`。测试经根`pyproject.toml`的
   `pythonpath`找到它，直接运行的脚本先导入`scripts/_source_packages.py`，`integrations/harnessix_eval`的Suite回填
   由调用方设置`PYTHONPATH`；CI的任务包校验、离线Suite与接口描述生成从新位置运行。`model-smoke`是产品功能，
   留在安装包内。
10. 删除的代码与文档保留在标签`archive/parked-features-b62`。

## 后果

- 源码减少约4,900行，脚本约3,000行，测试约11,000行，接口描述11份；`harnessix.evals`从37个模块降到
  24个，公共导出从119个降到84个。
- 产品不再内置真实模型的评测入口。需要真实模型的质量评测使用Harbor集成；需要重跑0.9.2基线时从归档
  标签取回代码。
- `harnessix.evals`里被删除的导出名不再可用；直接导入这些名字的外部代码需要调整。
- 移出安装包之后，产品wheel不再包含评测代码、三个Task Pack的Archive和价格与成本核算模块（约7,400行Python、
  约240 KiB数据）；评测包有27个模块，公共导出仍是84个。`harnessix.evals`与`harnessix.models.pricing`、`costs`、
  `billing`这些导入名不再存在，使用方改用`harnessix_evals`。
- 可读性门禁只统计`src`，移出的代码不再受它约束；`ruff`与`mypy`仍覆盖`packages/harnessix-evals/src`。
- 历史文档继续引用已删除的路径（ADR 0191允许）；`docs/operations/provider-suite-baseline.md`改为历史文档。
- 内核中只被历史任务Campaign使用的受管副本Patch链路失去最后一个使用者，另行删除。

## 验证

- `ruff`、`mypy`、可读性策略、接口描述冻结、文档门禁通过；
- 全量功能测试的失败集合与删除前一致；
- `make taskpacks`对应的任务包校验、Task Pack集成测试与离线Suite相关测试通过；
- 两个已删除的子命令以退出码2被拒绝。

移出安装包（第9条）：

- `ruff`、`mypy`（目标含`packages/harnessix-evals/src`）、可读性策略、文档门禁、SBOM校验与许可证扫描通过；
- 接口描述重新生成后逐字节不变，任务包校验通过；
- 移动的模块逐文件比较语法树，除导入名、导入语句的排列和三个成本核算模块的模块说明外没有差异；
- `tests/evals`、Task Pack集成测试、`tests/integrations`、`tests/models`、`tests/governance`、`tests/unit`的失败集合
  与移动前一致；
- `tests/governance/test_evals_package_boundary.py`确认产品源码不导入`harnessix_evals`与`evalkit`，产品包目录下
  没有评测与成本模块。
