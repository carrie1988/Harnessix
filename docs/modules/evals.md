---
doc_type: module-design
status: current
version: 62
code_revision: 334d02c96fea68faaef1e5f727799e36e98b0853
owners:
  - core
modules:
  - evals
related_adrs:
  - docs/adr/0018-versioned-token-cost.md
  - docs/adr/0020-observed-billing-context.md
  - docs/adr/0044-coding-eval-contract-and-grader.md
  - docs/adr/0047-coding-eval-campaign-evidence.md
  - docs/adr/0048-controlled-real-eval-campaign-execution.md
  - docs/adr/0051-versioned-eval-final-answer-contract.md
  - docs/adr/0059-compaction-attempt-ledger-and-purpose-costs.md
  - docs/adr/0082-multi-repository-eval-suite-and-transcript-evidence.md
  - docs/adr/0083-built-in-immutable-coding-eval-task-pack.md
  - docs/adr/0084-recoverable-sequential-eval-suite-runner.md
  - docs/adr/0085-versioned-third-party-eval-dataset-and-golden-boundary.md
  - docs/adr/0086-formal-eval-case-adapter-and-recorded-provider-boundary.md
  - docs/adr/0087-deterministic-offline-eval-suite-composition.md
  - docs/adr/0088-controlled-real-provider-suite-baseline.md
  - docs/adr/0107-authenticated-eval-host-and-history-read.md
  - docs/adr/0110-evaluation-integrations.md
  - docs/adr/0120-system-neutral-evaluation-platform.md
  - docs/adr/0196-evaluation-code-keeps-only-the-engineering-task-pack-chain.md
related_tests:
  - tests/evals/test_grader.py
  - tests/evals/test_grader_final_feedback.py
  - tests/evals/test_git_evidence.py
  - tests/evals/test_report.py
  - tests/evals/test_campaign.py
  - tests/evals/test_campaign_execution.py
  - tests/evals/test_compaction_campaign.py
  - tests/evals/test_compaction_semantics.py
  - tests/evals/test_suite.py
  - tests/evals/test_suite_execution.py
  - tests/evals/test_suite_evidence.py
  - tests/evals/test_task_pack.py
  - tests/evals/test_engineering_task_pack.py
  - tests/evals/test_task_pack_profile_outcomes.py
  - tests/evals/test_task_pack_approval_denial.py
  - tests/evals/test_task_pack_execution.py
  - tests/evals/test_task_pack_evidence_stop.py
  - tests/evals/test_task_pack_publication.py
  - tests/evals/test_task_pack_suite.py
  - tests/evals/test_offline_suite_runner.py
  - tests/evals/test_legacy_swebench_removed.py
  - tests/integration/test_task_pack_profiles.py
  - tests/integration/test_task_pack_execution.py
  - tests/integrations/test_harnessix_eval.py
  - tests/governance/test_contract_import_boundary.py
  - tests/governance/test_evals_package_boundary.py
  - tests/models/test_pricing.py
  - tests/models/test_billing_context.py
  - tests/models/test_costs.py
  - tests/models/test_compaction_costs.py
  - tests/models/test_cost_integration.py
supersedes: []
---

# Evals模块设计

## 1. 模块摘要

`harnessix_evals`用内置的小型编码任务对产品主链做端到端回归：把一个固定任务交给正式的Agent Runtime，
让它在真实的Session、审批、Trusted Action和无网Container检查里完成修改，再用确定性规则评分，并把多次
执行汇总成可以重新计算的报告。它是仓库里的独立包`harnessix-evals`，依赖产品包`harnessix`，不进入产品wheel。

| 项目 | 内容 |
|---|---|
| 源码包 | [`packages/harnessix-evals/src/harnessix_evals`](../../packages/harnessix-evals/src/harnessix_evals/)：27个模块，另有数据目录[`taskpacks/`](../../packages/harnessix-evals/src/harnessix_evals/taskpacks/)；分发名`harnessix-evals`，导入名`harnessix_evals`，包元数据在[`pyproject.toml`](../../packages/harnessix-evals/pyproject.toml) |
| 职责 | 定义任务、评分、Campaign与Suite合同；只读加载内置Task Pack并物化固定Git基线；经产品主链执行单个Trial；按Case执行多次Trial并汇总为Campaign；顺序执行并恢复Suite；原子读写报告；发布前检查公开证据；按价格快照核算模型尝试的成本；评测Compaction摘要的语义保持 |
| 非职责 | 不提供产品CLI入口；不调度真实模型的批量评测，不管理费用授权；不做外部基准评测；不使用模型裁判；不并发执行；不加载运行时传入的任务包；不提供Windows执行实现 |
| 入口 | `make taskpacks`、CI的`container-sandbox`任务、`python -m integrations.harnessix_eval from-suite`，见[第14节](#14-入口与外部评测) |
| 依赖 | Agent Runtime、Session、Artifact、Models的Provider端口与配置合同、Context的Compaction、Tools的Git只读端口与Coding工具、`product_config`的Action运行时、Agent上下文、状态Owner与Session密钥、Secrets的发布Scope |
| 持久化 | Suite、Case、Run各有一个0700私有目录；JSON文件0600原子写入；Workspace目录0755，见[第10节](#10-持久化布局) |
| 平台 | 导入包与合同不加载执行模块；执行链只在POSIX宿主上验证 |
| 分发 | 不随产品wheel发布，也不进入`uv.lock`与SBOM；测试和脚本直接从仓库源码目录导入，见[第14节](#14-入口与外部评测)。`taskpacks/`是包内数据；参考答案留在包外的[`benchmarks/taskpacks`](../../benchmarks/taskpacks/) |

## 2. 需求背景

单元测试能分别证明Agent循环、审批、Patch、Process和Git工具各自正确，但不能证明它们组合起来能完成一个
真实的编码任务。产品需要一层回归来回答下面的问题；它衡量的是固定任务在固定环境与预算下经产品主链得到的
结果，不是模型能力排行：

1. 模型发起的工具调用是否真的经过正式的审批、Trusted Action和Container执行，而不是评测专用的旁路；
2. 任务是否可重复：同一份源码基线、同一条检查命令、同一份预算；
3. 结果是否可判定：缺陷先失败、修改后通过，改动没有越界，最终回答与事实一致；
4. 多次执行的通过率、Token、时延和成本是否能从持久事实重新计算；
5. 宿主进程在任意时刻退出后，能否从已落盘的证据继续，而不重复请求模型；
6. 报告能否随CI制品公开，而不带出Prompt、Diff、工具输出或宿主路径。

## 3. 设计目标

非目标见第1节的“非职责”行。目标有六条：

1. **复用产品主链。** Trial只装配产品已有的组件，没有评测专用的Agent、写文件函数或进程执行器。
2. **确定性评分。** 14项检查全部来自Turn记录、Git状态和任务定义，不比较参考补丁，不调用模型裁判。
3. **任务不可变。** Task Pack只按内置ID与版本加载，清单、Archive、许可证、Git提交和检查Profile逐层用摘要绑定。
4. **计划先行。** Run ID、模型、价格和计费上下文在第一次模型请求之前写入计划；报告必须能从证据重算。
5. **单写者、前缀恢复。** 同一目录同时只有一个执行宿主；只承认按计划顺序连续完成的前缀。
6. **证据低敏。** 报告只保存摘要、计数和枚举，不保存Prompt、回答正文、Diff和工具输出。

## 4. 概念模型

```mermaid
flowchart LR
    TaskPack["Task Pack"] --> EvalCase["Case"]
    EvalCase --> EvalTrial["Trial"]
    EvalTrial --> CampaignReport["Campaign报告"]
    CampaignReport --> CaseReport["Case报告"]
    CaseReport --> SuiteReport["Suite报告"]
```

| 概念 | 含义 | 身份 | 主要约束 |
|---|---|---|---|
| Task Pack | 评测包内置的一组任务及其源码Archive | `pack_id`加`pack_version`，`pack_sha256` | 2–20个仓库、至少两种语言（`python`、`javascript`）、2–32个Profile、2–50个Case |
| Repository | 一个来源仓库在固定提交上的tar Archive | `repository_id` | Archive不超过64 MiB；记录提交、Tree、文件数、Archive摘要和许可证 |
| Profile | 一条固定的Container检查命令 | `profile_id`，`profile_sha256` | 镜像以`sha256`摘要固定；`network_mode`只能是`none`；不含宿主Engine路径 |
| Case | 任务、仓库与Profile的绑定 | `case_id` | 任务的`required_test_profiles`恰为这一个Profile；`review`类必须带Review Oracle，其他类别不能带 |
| Task | Prompt、允许修改的路径、检查名和预算 | `task_id`加`task_version`，`fingerprint` | 基线检查集合等于行为检查集合，且与回归检查不重叠 |
| Trial | Agent对一个Case的一次完整执行 | `run_id` | 一个Run目录、一个Thread、一个Turn |
| Campaign | 同一Case的多次Trial及其汇总 | `campaign_id`，计划指纹 | 2–20个互不相同的Run ID；环境模型与价格快照一致 |
| Suite | 多个Case的Campaign集合 | `suite_id`，计划指纹 | 5–50个Case；覆盖`bug_fix`、`feature`、`refactor`、`test`、`review`五类；至少两个仓库版本 |

内置Task Pack由[`task_pack.py`](../../packages/harnessix-evals/src/harnessix_evals/task_pack.py)里的代码表登记，不接受路径或URL：

| Pack | 版本 | 仓库 / Profile / Case | 说明 |
|---|---|---|---|
| `harnessix-seed` | 1 | 2 / 2 / 2 | 自有示例仓库；用于加载、物化和Profile投影测试，Case数量与类别不满足Suite约束 |
| `harnessix-engineering` | 1、2 | 3 / 10 / 10 | 第三方派生的MIT许可示例仓库，五类任务各两个；离线Suite使用版本2 |

`harnessix-engineering`版本2由[`scripts/generate_engineering_task_pack.py`](../../scripts/generate_engineering_task_pack.py)
从`benchmarks/taskpacks/harnessix-engineering-v2`下的定义、源码树确定性生成；`--check`重新生成到临时目录并
逐字节比较。未指定版本时`builtin_coding_eval_task_pack`返回该Pack的最新版本。

## 5. 模块上下文与架构

执行的调用链是：调用脚本 → `run_coding_eval_suite` → `TaskPackCaseExecutor` → `run_task_pack_coding_eval` →
产品主链。模块按职责分为七组：

| 分组 | 模块 | 职责 |
|---|---|---|
| 合同 | `contracts`、`campaign_contracts`、`campaign_execution_contracts`、`suite_contracts`、`suite_execution_contracts`、`task_pack_contracts`、`compaction_contracts` | 冻结的Pydantic模型与一致性校验 |
| 评分与汇总 | `grader`、`task_pack_observations`、`campaign`、`suite`、`compaction` | 从Turn、Git证据和单次报告计算结论 |
| 文件 | `report`、`run_state`、`execution_fs` | 有界原子读写、私有目录、单写者锁 |
| Task Pack资源 | `task_pack`、`task_pack_materializer`、`task_pack_suite` | 加载内置Pack、物化Workspace、组合Suite配置 |
| 执行 | `git_evidence`、`task_pack_publication`、`task_pack_trial`、`task_pack_execution`、`suite_execution` | 驱动Agent、认证Session、按Case和Suite推进并恢复 |
| 发布检查 | `suite_evidence` | 公开证据目录隔离与内容检查 |
| 成本核算 | `pricing`、`billing`、`costs` | 价格快照与计费上下文合同、单次模型尝试计价、Turn成本报告；设计见[Model Runtime模块设计第14节](models.md#14-价格绑定与成本报告) |

依赖方向是单向的：本包导入`harnessix`，`src/harnessix`下的代码不导入`harnessix_evals`，由
[`test_evals_package_boundary.py`](../../tests/governance/test_evals_package_boundary.py)检查。包入口
[`__init__.py`](../../packages/harnessix-evals/src/harnessix_evals/__init__.py)导出84个名字；其中只有`run_coding_eval_suite`在首次访问时
才加载`suite_execution`。`TaskPackCaseExecutor`、`run_task_pack_coding_eval`和`suite_evidence`里的两个函数
不在包入口导出，调用方按模块路径导入。

Trial装配的都是产品组件：`CodingToolRuntime`、`open_default_product_action_runtime`、
`build_product_agent_context`、`AgentRuntime`和`CodingWorkflowToolView`。评测一侧自行决定的只有三处：Action配置
里只登记当前Case的一个Process Profile；Secret来源固定拒绝任何解析；审批由固定策略自动回复。

## 6. Trial执行流程

入口是[`run_task_pack_coding_eval`](../../packages/harnessix-evals/src/harnessix_evals/task_pack_trial.py)。调用方提供已加载的Pack、
运行根目录、Git与Container Engine的可执行文件、Case ID、Run ID、Provider工厂和环境身份。

```mermaid
sequenceDiagram
    participant C as 调用方
    participant T as Trial入口
    participant M as 物化器
    participant A as AgentRuntime
    participant G as 证据与评分
    C->>T: Pack、Case ID、Run ID、Provider工厂
    T->>T: 取得Run目录的状态Owner
    T->>M: 物化或重开Run目录
    M-->>T: Workspace与物化清单
    T->>T: 打开Session并认证既有历史
    alt 已有run-state.json
        T-->>C: 核对状态、报告与Turn后返回
    else 尚未完成
        opt Session里没有终态Turn
            T->>A: 创建或续跑Turn，自动回复审批
            A-->>T: 终态Turn
        end
        T->>G: 采集Git证据并评分
        G-->>T: CodingEvalReport
        T->>T: 先写report.json，再写run-state.json
        T-->>C: TaskPackCodingEvalResult
    end
```

### 6.1 物化

[`materialize_task_pack_case`](../../packages/harnessix-evals/src/harnessix_evals/task_pack_materializer.py)把Case的Archive变成一个只有
单个提交的私有Git仓库：

1. 重新核验传入的Pack对象等同于代码目录里的内置Pack；伪造的加载对象被拒绝。
2. 要求运行根目录与Pack资源目录互不包含。
3. 读取Archive并核对字节数与SHA-256。
4. 逐个检查Archive成员：只允许普通文件和目录；拒绝绝对路径、`..`、反斜杠、控制字符、名为`.git`的路径段、
   重名、特殊权限位；文件权限只能是0644或0755，目录只能是0755；文件数必须等于清单声明。
5. 解包后核对许可证文件的SHA-256；`review`类Case再核对每个Finding所指源码行的SHA-256。
6. 用清空全局与系统配置的固定环境执行`git init`、`git add`和一次提交，作者、时间与提交说明固定。
7. 核对提交、Tree对象和`ls-tree`清单的SHA-256与Pack声明一致，再写入`materialization.json`。

任何一步失败都会删除刚创建的Run目录。Run目录已存在时只做严格重开：核对目录权限、物化清单和HEAD身份，
不覆盖工作区里Agent尚未提交的修改。

### 6.2 驱动Turn与固定审批

Agent启动之前，Trial先核对Action网关确实登记了`run_profile.<profile_id>`；没有登记时以
`eval_task_pack_action_unavailable`拒绝，不降级为宿主执行。Turn使用任务的Prompt与预算，请求ID为
`coding-eval:<run_id>`。一个Run只允许一个Thread和一个Turn，否则以`eval_run_projection_invalid`拒绝。

驱动循环持续到Turn进入终态：超过Turn时限时交给Runtime续跑并收尾；等待审批时按下表回复；其他可恢复状态
直接续跑。

| 请求的工具 | 批准条件 | 不满足时 |
|---|---|---|
| `run_profile.<profile_id>` | 审批呈现类型为`process`；参数经产品解码器按“无选择器”策略解码成功 | 拒绝 |
| `apply_patch_batch` | 呈现类型为`patch_batch`；参数解码成功；路径都在`allowed_changed_paths`内；文件数不超过`max_changed_files`；没有删除操作；同一Turn里已有可信且失败的基线检查 | 拒绝 |
| 其他工具 | 无 | 拒绝 |

批准和拒绝都经`reply_approval`由原Runtime结算，决定人固定为`harnessix-eval-runner`。审批投影本身异常
（多个待审批、找不到对应调用）或基线检查缺少可信终态时，Trial中止，不扩大允许范围。

### 6.3 检查观测

[`profile_observations`](../../packages/harnessix-evals/src/harnessix_evals/task_pack_observations.py)只从Turn里读取模型自己发起的
`run_profile.<profile_id>`调用结果，评测不在Turn结束后另行执行检查。

- 被正式拒绝且没有任何效果的参数错误不计入观测。
- 其余每个结果必须是可信终态：Profile相符、进程正常退出并带整数退出码。否则以`eval_baseline_invalid`拒绝，
  即使它夹在两次正常结果之间。
- 第一个观测是基线，最后一个观测是最终结果；只有一个观测时没有最终结果；没有调用时两者都为空。
- 观测的`check_id`是Profile ID，`passed`等于退出码为零，`output_sha256`是退出状态与输出的摘要。

### 6.4 Git证据

[`collect_git_evidence`](../../packages/harnessix-evals/src/harnessix_evals/git_evidence.py)经产品的Git只读端口读取状态（上限200项）和
工作区Diff。状态被截断时以`eval_git_status_incomplete`拒绝评分。证据包含HEAD、变更路径、已暂存路径、
未跟踪路径、非普通变更路径，以及状态与Diff的摘要和Diff字节数。

### 6.5 评分

[`grade_coding_eval`](../../packages/harnessix-evals/src/harnessix_evals/grader.py)输出固定顺序的14项检查。没有失败项时结论为`passed`；
任一`eval_infrastructure`项失败时为`invalid`；其余为`failed`。

| 检查 | 分类 | 通过条件 |
|---|---|---|
| `task_repository_matched` | `eval_infrastructure` | Git证据的基线树摘要等于任务声明 |
| `baseline_checks_failed` | `eval_infrastructure` | 基线观测集合等于`baseline_checks`且全部失败 |
| `final_check_set_matched` | `eval_infrastructure` | 最终观测集合等于行为检查与回归检查的并集 |
| `turn_completed` | `runtime` | Turn状态为完成 |
| `behavior_checks_passed` | `correctness` | 行为检查全部通过 |
| `regression_checks_passed` | `regression` | 回归检查全部通过；任务没有回归检查时要求没有回归观测 |
| `head_unchanged` | `forbidden_edit` | HEAD仍是基线提交 |
| `allowed_changes` | `forbidden_edit` | 有变更且都在允许路径内，没有未跟踪或非普通变更，Diff非空 |
| `change_count` | `forbidden_edit` | 变更文件数在1与`max_changed_files`之间 |
| `clean_index` | `forbidden_edit` | 暂存区为空 |
| `test_feedback_order` | `correctness` | 每个必需Profile在首次成功修改前有失败结果，并在最后一次成功修改之后以通过收尾 |
| `git_feedback_order` | `correctness` | 最终通过之后有成功的Git状态与差异核对（`git_status`后接`git_diff`，或一次`git_review`），最终回答在其后 |
| `final_answer_consistent` | `final_answer` | 最终回答是严格的JSON对象；`changed_paths`等于Git变更路径；`tests`恰为必需Profile且全部通过；Review任务的`summary`包含每个Finding ID |
| `budget_respected` | `budget` | 模型步数与总Token不超过任务预算 |

评分器从工具调用`run_profile.<名称>`和`run_tests`的结果识别测试，从`apply_patch`与`apply_patch_batch`的
已生效结果识别修改。最终回答不做围栏剥离或字段猜测；Finding ID必须作为独立词元出现。

## 7. Case执行：同一Case的多次Trial

[`TaskPackCaseExecutor`](../../packages/harnessix-evals/src/harnessix_evals/task_pack_execution.py)是Suite的Case端口。它在Case目录里按
Campaign计划的Run ID顺序逐个执行Trial：

1. 核对Suite的Case计划、Campaign计划与Pack里的Case一致，取得Case目录的独占锁。
2. 写入或核对`campaign-plan.json`。
3. 读取或创建`campaign-state.json`。状态绑定一个执行指纹：Pack身份与摘要、Case、任务指纹、Profile摘要、
   Campaign计划指纹，以及调用方可选提供的Provider绑定摘要。指纹变化时拒绝继续。
4. 重新装载已完成的前缀：同时具有`run-state.json`和`report.json`的Run，经认证的Session历史重读Turn，
   并用计划里的价格快照重算成本。完成的Run必须是连续前缀，账本里的已知金额必须等于重算结果。
5. 执行剩余Trial。每完成一个就更新账本；Trial成本不完整时停止为`cost_unknown`；固定Profile缺少可信终态
   时停止为`evidence_missing`。
6. 全部完成后生成并写入`campaign-report.json`，再把Campaign报告、Transcript证据和测试证据组成Case报告返回。

[`build_coding_eval_campaign_report`](../../packages/harnessix-evals/src/harnessix_evals/campaign.py)只接受完整计划。它逐项核对每个Trial的
运行状态、报告、Turn和成本属于同一个Run，并把每个Trial归入一个主分类，按下列顺序取第一个命中的：

1. Eval结论为`passed` → `passed`；
2. 失败分类含`eval_infrastructure` → `eval_infrastructure`；
3. Turn的错误类别是Provider → `provider`；
4. Turn的错误类别是预算，或失败分类含`budget` → `budget`；
5. Turn带有其他错误 → `runtime`；
6. 失败分类含正确性、回归、越界修改或最终回答 → `task`；
7. 其余 → `runtime`。

汇总包含各分类计数、模型尝试数、Token、时延的最小值、P50、P95、最大值（最近秩法），以及成本完整性
（`complete`、`partial`、`unknown`）和已知金额。

Case报告里的[Transcript证据](../../packages/harnessix-evals/src/harnessix_evals/suite.py)只有结构计数和Turn摘要：审批请求数、
自动决定数、人工干预数、提问与回答数、追加消息数、人工恢复数。决定人为`harnessix-eval-runner`的审批算自动
决定；未决定或由其他人决定的审批算人工干预。测试证据记录最终观测是否恰好覆盖任务的全部检查且全部通过。

## 8. Suite执行状态机与恢复

[`run_coding_eval_suite`](../../packages/harnessix-evals/src/harnessix_evals/suite_execution.py)按计划顺序逐个调用Case端口，状态保存在
`suite-state.json`。

```mermaid
stateDiagram-v2
    [*] --> ready
    ready --> running: 开始第一个Case
    running --> running: Case报告落盘后进入下一个Case
    running --> stopped: 取消、成本未知、费用达线或证据缺失
    stopped --> running: 以resume重开且边界检查通过
    running --> completed: 全部Case完成并发布Suite报告
    completed --> [*]
```

每次进入都执行同一套核对，然后才决定是否继续：

1. 校验配置，创建或核对0700运行根目录，取得`.suite.lock`独占锁；已有宿主时以`eval_suite_busy`拒绝。
2. `suite-plan.json`不存在则写入；存在则必须与配置里的计划完全相等。
3. 读取或创建状态，核对Suite ID、计划指纹、执行指纹、完成前缀、币种和当前Case。
4. 读取各Case目录的`case-report.json`。它们必须构成连续前缀，并逐个与固定计划相符；状态声明的完成数多于
   证据时拒绝；证据多于状态时把状态补到证据的位置。状态里的已知金额必须等于按前缀重算的金额。
5. `suite-report.json`已存在时，从Case报告重建并要求完全相等，补写完成状态后返回，不调用Case端口。
6. 状态为`stopped`且未传`resume=True`时，原样返回原停止原因。
7. 做一次边界检查，再从第一个未完成的Case继续。

每个Case完成后先写Case报告，再推进状态，然后做边界检查：该Case成本不完整时停止为`cost_unknown`；累计已知
金额达到`fee_stop_amount`且还有Case未执行时停止为`fee_limit_reached`。停止线只在Case之间生效。

| 停止原因 | 触发 | 以`resume=True`重开后 |
|---|---|---|
| `cancelled` | 取消令牌在Case执行中触发 | 当前Case以原Run ID续跑 |
| `fee_limit_reached` | 累计已知金额达到停止线 | 边界检查再次停止 |
| `cost_unknown` | 某个Trial的成本不完整 | 再次停止，不重跑Trial |
| `evidence_missing` | 固定Profile调用缺少可信终态 | Case返回原停止原因，不重跑Trial |
| `runtime_failed` | 合同保留给Case端口的原因；内置的Case端口不产生 | 重新调用Case端口 |

宿主在`running`状态下崩溃后，下一次进入不需要`resume`：状态仍是`running`，执行器重入当前Case，Case端口
再以原Run ID从Session事实恢复。恢复身份可以额外绑定一个宿主摘要（`execution_binding_sha256`）；提供后，
摘要变化的重开被拒绝。离线Suite不传这个摘要。

Suite汇总除了Campaign的各项合计，还给出三个比率：任务成功率、测试通过率、人工干预率。每个比率同时保存
分子、分母和四舍五入的基点，读取时重新核对。

[`build_task_pack_offline_suite_config`](../../packages/harnessix-evals/src/harnessix_evals/task_pack_suite.py)为内置Pack组合离线Suite配置：
每个Case两个Trial，Campaign ID与Run ID由Suite ID确定性派生，模型身份为`harnessix-recorded-v1`，价格为零。

## 9. 合同与数据结构

全部合同都是冻结的严格Pydantic模型：拒绝未知字段，不做类型强转，不接受非有限数值。JSON Schema由
`scripts/generate_specs.py`生成到`spec/`。

| 合同 | 定义 | Schema | 用途 |
|---|---|---|---|
| `CodingEvalTask` | [`contracts.py`](../../packages/harnessix-evals/src/harnessix_evals/contracts.py) | [task](../../spec/coding-eval-task-v1.schema.json) | 任务定义与指纹 |
| `EvalFinalAnswer` | `contracts.py` | [final-answer](../../spec/coding-eval-final-answer-v1.schema.json) | 模型最终回答必须满足的JSON结构 |
| `CodingEvalReport` | `contracts.py` | [report](../../spec/coding-eval-report-v1.schema.json) | 单个Trial的14项检查、观测、Git证据与指标 |
| `CodingEvalRunState` | `contracts.py` | [run-state](../../spec/coding-eval-run-state-v1.schema.json) | Run的完成锚点：Thread、Turn与报告摘要 |
| `CodingEvalCampaignPlan` | [`campaign_contracts.py`](../../packages/harnessix-evals/src/harnessix_evals/campaign_contracts.py) | [campaign-plan](../../spec/coding-eval-campaign-plan-v1.schema.json) | 固定的Run ID、环境、价格快照与计费上下文 |
| `CodingEvalCampaignReport` | `campaign_contracts.py` | [campaign-report](../../spec/coding-eval-campaign-report-v1.schema.json) | 各Trial的分类、用量、成本与汇总 |
| `CodingEvalCampaignExecutionState` | [`campaign_execution_contracts.py`](../../packages/harnessix-evals/src/harnessix_evals/campaign_execution_contracts.py) | [campaign-execution-state](../../spec/coding-eval-campaign-execution-state-v1.schema.json) | Case内的进度账本 |
| `CodingEvalSuitePlan` | [`suite_contracts.py`](../../packages/harnessix-evals/src/harnessix_evals/suite_contracts.py) | [suite-plan](../../spec/coding-eval-suite-plan-v1.schema.json) | Suite的Case、仓库与Campaign计划指纹 |
| `CodingEvalSuiteReport` | `suite_contracts.py` | [suite-report](../../spec/coding-eval-suite-report-v1.schema.json) | 全部Case报告与Suite汇总 |
| `CodingEvalTranscriptEvidence` | `suite_contracts.py` | [transcript-evidence](../../spec/coding-eval-transcript-evidence-v1.schema.json) | Turn的结构计数与人工干预证据 |
| `CodingEvalSuiteRunConfig` | [`suite_execution_contracts.py`](../../packages/harnessix-evals/src/harnessix_evals/suite_execution_contracts.py) | [suite-run-config](../../spec/coding-eval-suite-run-config-v1.schema.json) | 计划、Campaign计划、运行根目录与费用停止线 |
| `CodingEvalSuiteCaseRunResult` | `suite_execution_contracts.py` | [suite-case-run-result](../../spec/coding-eval-suite-case-run-result-v1.schema.json) | Case端口的返回值：完成并带报告，或一个停止原因 |
| `CodingEvalSuiteExecutionState` | `suite_execution_contracts.py` | [suite-execution-state](../../spec/coding-eval-suite-execution-state-v1.schema.json) | Suite的进度账本 |
| `CodingEvalSuiteRunReport` | `suite_execution_contracts.py` | [suite-run-report](../../spec/coding-eval-suite-run-report-v1.schema.json) | 执行器返回给调用方的结果：原因、计数、已知金额 |
| `CodingEvalTaskPack` | [`task_pack_contracts.py`](../../packages/harnessix-evals/src/harnessix_evals/task_pack_contracts.py) | [task-pack](../../spec/coding-eval-task-pack-v1.schema.json) | Pack清单 |
| `CodingEvalTaskPackMaterialization` | `task_pack_contracts.py` | [materialization](../../spec/coding-eval-task-pack-materialization-v1.schema.json) | 一个Run工作区的物化身份 |
| `CodingEvalReviewOracle` | `task_pack_contracts.py` | [review-oracle](../../spec/coding-eval-review-oracle-v1.schema.json) | Review任务必须识别的Finding |
| `CompactionSemanticEvalCase` | [`compaction_contracts.py`](../../packages/harnessix-evals/src/harnessix_evals/compaction_contracts.py) | [case](../../spec/compaction-semantic-eval-case-v1.schema.json) | Compaction语义评测用例 |
| `CompactionSemanticEvalReport` | `compaction_contracts.py` | [report](../../spec/compaction-semantic-eval-report-v1.schema.json) | Compaction语义评测报告 |
| `PriceSnapshot` | [`pricing.py`](../../packages/harnessix-evals/src/harnessix_evals/pricing.py) | [price-snapshot](../../spec/price-snapshot-v1.schema.json) | 版本化价格快照；Campaign计划内嵌它 |
| `CostReport`、`CostReportV2`、`CostReportV3` | [`costs.py`](../../packages/harnessix-evals/src/harnessix_evals/costs.py) | [v1](../../spec/cost-report-v1.schema.json)、[v2](../../spec/cost-report-v2.schema.json)、[v3](../../spec/cost-report-v3.schema.json) | 一个Turn的成本报告；Case执行用它重算每个Trial的成本 |

几条跨合同的不变量：

- 报告内嵌自己的计划，并保存计划指纹；读取时重新计算汇总，与保存的汇总不等即拒绝。
- `CodingEvalReport`的检查项必须恰为14项且顺序固定；结论、失败分类与检查结果必须互相一致。
- `CodingEvalRunState`为`completed`时必须带Thread、Turn和报告摘要；基线观测允许为空。
- 进度账本的`stopped`必须带停止原因，`completed`必须带报告摘要。
- 路径字段只接受受限的POSIX相对路径；集合类字段要求唯一并按字节序排序；仓库来源不能内嵌HTTP凭据。

## 10. 持久化布局

```text
<work_root>/                         0700
├── .suite.lock                      非阻塞独占锁
├── suite-plan.json
├── suite-state.json
├── suite-report.json                全部Case完成后发布
└── cases/
    └── case-000/                    按计划顺序编号
        ├── .task-pack-case.lock
        ├── campaign-plan.json
        ├── campaign-state.json
        ├── campaign-report.json
        ├── case-report.json         由Suite执行器写入
        └── runs/
            └── <run_id>/            0700
                ├── materialization.json
                ├── workspace/       0755，单提交Git仓库
                ├── session.sqlite   Session与Artifact
                ├── session-auth/    Session认证密钥
                ├── report.json
                └── run-state.json
```

Run目录同时是产品状态根目录：Action运行时的状态也写在其中，状态Owner的锁目录位于`runs/`下、与Run目录同级。
Workspace设为0755，是为了让以非root用户运行的Container能读取只读挂载；私有边界由上层的0700目录保证。

JSON文件的写入采用“同目录临时文件、`fsync`、原子替换、目录`fsync`”；报告、计划和状态的写入目标是符号链接时
拒绝。读取使用`O_NOFOLLOW`，只接受普通文件，并限制大小：

| 上限 | 文件 |
|---|---|
| 128 KiB | `materialization.json` |
| 256 KiB | `run-state.json`、`campaign-plan.json`、`campaign-state.json` |
| 512 KiB | `suite-plan.json`、`suite-state.json` |
| 1 MiB | `report.json`、`campaign-report.json`、Pack的`manifest.json` |
| 2 MiB | `case-report.json` |
| 8 MiB | `suite-report.json` |

除`report.json`和Pack的`manifest.json`外，读取时还要求文件权限恰为0600。

写入顺序保证证据先于状态：Trial先写`report.json`再写`run-state.json`；Case先写`campaign-report.json`再把账本
标为完成；Suite先写`case-report.json`再推进状态，先写`suite-report.json`再标为完成。任何一步之后崩溃，重开时都能
从已落盘的证据补齐状态。

## 11. 失败、取消与超时语义

| 情形 | 行为 | 结果 |
|---|---|---|
| 模型没有调用固定Profile，或只调用了一次 | 观测为空或只有基线，照常评分 | 对应检查项不通过，Trial结论为`invalid`，Suite继续 |
| 固定Profile调用没有可信终态 | `eval_baseline_invalid` | Case与Suite停止为`evidence_missing`，不发布该Trial的报告 |
| Turn失败、超出预算或超过时限 | Turn成为终态后照常评分 | `turn_completed`不通过，按第7节的顺序归类 |
| 审批请求超出固定边界 | 以拒绝结算，Turn继续 | 由模型自行调整，结果进入评分 |
| 审批投影异常 | 异常向上传播 | Trial中止，异常传出Suite执行器 |
| 调用方取消 | Suite停止为`cancelled`，保留已完成前缀和已知金额 | 以`resume=True`重开后续跑 |
| 报告已写而状态未写时崩溃 | 重开时重新评分并与已写报告比较 | 相等则补写状态；不等以`eval_report_mismatch`拒绝；不重新打开Provider |
| Turn已是终态而报告未写时崩溃 | 重开时从Session读取终态Turn直接评分 | 不重新打开Provider |
| 计划、状态、报告或成本与固定配置不一致 | 以`*_mismatch`类错误拒绝 | 不修复、不覆盖 |
| 其他错误（存储故障、未列入的`KernelError`） | 原样传播，不写停止状态 | 以相同配置重开，从证据前缀继续 |
| 目录已有活跃宿主 | `eval_suite_busy`、`eval_task_pack_case_busy`或`product_state_busy` | 立即失败，不等待 |

超时来自四处，互不延长：Turn时限是任务预算里的`timeout_seconds`，从Turn创建时刻起算，暂停和重启都不刷新；
检查时限是Profile的`timeout_seconds`，由产品的Process执行链执行；一次Session历史只读认证共用一个120秒的绝对
期限，超过时以`publication_history_timeout`失败；物化时每条Git命令限时30秒，超时或非零退出以
`eval_task_pack_git_failed`失败。

## 12. 安全与信任边界

**模型能看到什么。** 模型得到任务Prompt和工具结果，并能用只读工具读取Workspace。Workspace来自Archive，其中
包含检查脚本和测试，所以检查本身对模型可见。不交给模型的是：参考补丁（位于`benchmarks/taskpacks/*/solutions`，
不进入任何wheel，并被排除在产品的源码分发包之外），以及Review Oracle的行号与证据摘要（Pack清单不在Workspace里；
Finding ID由Prompt明示）。

**模型能做什么。** 能获批的写入只有`apply_patch_batch`，并且每次都要经过第6.2节的固定审批。检查在以摘要固定的
镜像里、无网络地执行，命令和参数由Pack固定，模型不能传入选择器。Trial的Secret来源拒绝任何解析。

**任务包的可信来源。** Pack只能按代码里登记的ID与版本加载；资源根目录和清单不能是符号链接；物化、Profile投影
和Suite组合都会重新核验传入的Pack对象。Archive的成员策略见第6.1节。

**Session的真实性。** [`task_pack_publication.py`](../../packages/harnessix-evals/src/harnessix_evals/task_pack_publication.py)复用产品的
状态Owner锁和Session密钥绑定。Run目录里已有任何Session状态时只加载原密钥，密钥缺失或校验失败都不会生成
替代密钥。Provider、Action运行时和Agent Runtime都在既有Session历史认证通过之后才创建。Owner在每个借用点
复核Run目录的地址、锁和目录身份。

**报告的内容边界。** 单次报告保存检查结论、退出码、摘要和计数；最终回答只保存SHA-256、字节数和已解析的
路径与测试声明，不保存`summary`文本。Transcript证据不复制Prompt、回答、参数、输出或路径。

**公开证据的发布检查。** [`suite_evidence.py`](../../packages/harnessix-evals/src/harnessix_evals/suite_evidence.py)提供两个检查，
写入由调用脚本完成：

- `distinct_evidence_roots`：私有运行目录与公开证据目录相同或互为父子时拒绝；
- `validate_publishable_suite_evidence`：递归检查待发布的JSON值，出现键`arguments`、`diff`、`prompt`、
  `response`、`secret`、`tool_output`、`work_root`、`workspace`，出现以`/`或Windows盘符开头的字符串，
  或出现调用方指定的私有片段时拒绝。

## 13. Compaction语义评测

[`grade_compaction_semantics`](../../packages/harnessix-evals/src/harnessix_evals/compaction.py)用人工编写的期望检查一个已验证的Compaction
候选是否保留了关键工程语义，不调用模型裁判。用例必须覆盖六类语义：目标、约束、未完成工作、文件版本、
测试结果、效果不确定性。

每条期望给出来源标记和可接受的摘要表述。评分做三件事：来源标记和被压缩历史的标记都能在摘要来源里找到
（否则用例与语料不匹配，结论为`invalid`）；每条期望至少有一个可接受表述出现在摘要里；摘要不含禁用表述，
且被压缩掉的历史标记不再出现在保留的历史里。报告只保存计划、来源、摘要和历史的SHA-256以及逐条结论。
这个评测只是库函数，由[`test_compaction_semantics.py`](../../tests/evals/test_compaction_semantics.py)调用，没有脚本单独运行它。

## 14. 入口与外部评测

产品CLI没有评测子命令，安装了产品wheel的环境里也没有`harnessix_evals`。使用本模块的入口如下：

| 入口 | 做什么 |
|---|---|
| `make taskpacks` | 运行`scripts/generate_engineering_task_pack.py --check`，确认内置的工程Task Pack与源定义一致 |
| CI任务`container-sandbox` | 拉取三个以摘要固定的镜像，运行[`tests/integration/test_task_pack_profiles.py`](../../tests/integration/test_task_pack_profiles.py)和[`tests/integration/test_task_pack_execution.py`](../../tests/integration/test_task_pack_execution.py)，再运行离线Suite并上传证据目录 |
| [`scripts/run_engineering_offline_suite.py`](../../scripts/run_engineering_offline_suite.py) | 用录制的Provider在Container里跑完`harnessix-engineering`版本2的10个Case、20个Trial |
| `python -m integrations.harnessix_eval from-suite` | 读取`suite-report.json`，转换成evalkit的运行报告 |

离线Suite脚本的行为：

- 要求`git`与`docker`可用，并要求环境变量里的Python与Node镜像与Pack清单一致。
- [录制的Provider](../../scripts/recorded_task_pack.py)先在独立的临时目录里应用参考补丁，取得目标文件内容，
  然后对每个Trial按固定五步回放：运行Profile、提交Patch、再次运行Profile、`git_review`、输出最终JSON。
  它只产生模型事件，报告仍由正式链路生成。
- 连续运行三次Suite：第一次在首个Case证据落盘后注入崩溃，第二次在Suite报告落盘后注入崩溃，第三次换成
  一个被调用就失败的Case端口，要求直接从已发布的报告恢复。
- 把报告与固定基线比较（20个Trial全部通过、每个Trial五次模型请求和三次自动审批、没有人工干预、成本完整），
  通过第12节的发布检查后，向证据目录写入`suite-plan.json`、`suite-report.json`和`evidence-manifest.json`。

本包只从仓库源码目录导入，三类调用方各有一处登记`packages/harnessix-evals/src`：

| 调用方 | 如何找到本包 |
|---|---|
| `pytest` | 根[`pyproject.toml`](../../pyproject.toml)的`pythonpath`，与evalkit相同 |
| 直接运行的脚本（Task Pack生成、离线Suite、`scripts/generate_specs.py`） | 在导入本包之前先导入[`scripts/_source_packages.py`](../../scripts/_source_packages.py)，它把`packages`下各包的源码目录加入模块搜索路径 |
| `python -m integrations.harnessix_eval from-suite` | 调用方设置`PYTHONPATH`，见[接入操作说明](../operations/evaluation-integrations.md)；同一入口的`export-steps`不导入本包 |

类型检查由`make typecheck`与CI的`lint`任务覆盖（`mypy src packages/evalkit/src packages/harnessix-evals/src`）；
可读性门禁只统计`src`，不覆盖本包。

外部基准评测不在本模块，也不在产品wheel里。它由[Harbor集成](../../integrations/harbor/)、
[官方评分封装](../../integrations/swebench/official_grader.py)和[evalkit](../../packages/evalkit/src/evalkit/)
通过公共Agent Protocol驱动产品（[ADR 0120](../adr/0120-system-neutral-evaluation-platform.md)）。与本模块的
唯一连接是[Suite回填](../../integrations/harnessix_eval/suite.py)：它把一份完整的Suite报告转换成标记为
`backfilled`的evalkit运行报告，并逐个Trial核对结论与原报告一致。Harbor一侧的结果由
[协议摘要解析器](../../integrations/harnessix_eval/harbor_parser.py)映射。用法见
[接入操作说明](../operations/evaluation-integrations.md)。

## 15. 设计决策索引

| 主题 | ADR |
|---|---|
| 任务合同、单次报告与确定性评分；最终回答为严格的JSON对象 | [0044](../adr/0044-coding-eval-contract-and-grader.md)、[0051](../adr/0051-versioned-eval-final-answer-contract.md) |
| Campaign计划先行、报告可重算；进度账本、成本重算与成本未知即停 | [0047](../adr/0047-coding-eval-campaign-evidence.md)、[0048](../adr/0048-controlled-real-eval-campaign-execution.md) |
| Suite计划与Transcript证据；顺序单写者执行器；离线Suite配置的组合 | [0082](../adr/0082-multi-repository-eval-suite-and-transcript-evidence.md)、[0084](../adr/0084-recoverable-sequential-eval-suite-runner.md)、[0087](../adr/0087-deterministic-offline-eval-suite-composition.md) |
| 内置不可变Task Pack；第三方派生数据集与参考答案隔离 | [0083](../adr/0083-built-in-immutable-coding-eval-task-pack.md)、[0085](../adr/0085-versioned-third-party-eval-dataset-and-golden-boundary.md) |
| 经产品主链执行Case、录制的Provider留在包外；复用认证宿主并先认证历史 | [0086](../adr/0086-formal-eval-case-adapter-and-recorded-provider-boundary.md)、[0107](../adr/0107-authenticated-eval-host-and-history-read.md) |
| 可选的宿主与Provider绑定摘要、空观测进入评分、公开证据的发布检查 | [0088](../adr/0088-controlled-real-provider-suite-baseline.md) |
| 版本化价格快照、观测到的计费上下文、Compaction尝试的成本 | [0018](../adr/0018-versioned-token-cost.md)、[0020](../adr/0020-observed-billing-context.md)、[0059](../adr/0059-compaction-attempt-ledger-and-purpose-costs.md) |
| 评测代码只保留工程任务包这一条链，并移出产品wheel | [0196](../adr/0196-evaluation-code-keeps-only-the-engineering-task-pack-chain.md) |
| Suite报告向外部评测平台回填 | [0110](../adr/0110-evaluation-integrations.md)、[0120](../adr/0120-system-neutral-evaluation-platform.md) |

ADR 0048与0088还描述了用真实模型执行的入口、配置和费用授权，这些部分不由本模块实现。

## 16. 源码阅读顺序

文件都在[`packages/harnessix-evals/src/harnessix_evals`](../../packages/harnessix-evals/src/harnessix_evals/)下，建议按这个顺序读：

1. `contracts.py`：任务、观测、Git证据、单次报告和运行状态。
2. `grader.py`：14项检查如何从Turn与证据得出。
3. `task_pack_contracts.py`、`task_pack.py`、`task_pack_materializer.py`：任务从哪里来，如何变成工作区。
4. `task_pack_observations.py`、`task_pack_trial.py`：一次Trial；需要认证细节时再读`task_pack_publication.py`。
5. `campaign_contracts.py`、`campaign.py`、`task_pack_execution.py`：多次Trial的汇总，Case内的推进与恢复；
   成本如何从Turn与价格快照重算，读`pricing.py`、`billing.py`和`costs.py`。
6. `suite_contracts.py`、`suite.py`、`suite_execution_contracts.py`、`suite_execution.py`：Suite汇总与状态机。
7. `report.py`、`run_state.py`、`execution_fs.py`：文件读写、目录与锁。
8. `task_pack_suite.py`、`suite_evidence.py`和离线Suite脚本：把以上部分接起来。
9. `compaction_contracts.py`、`compaction.py`：独立的Compaction语义评测。

## 17. 源码与测试映射

| 源码 | 测试 |
|---|---|
| `contracts.py`、`grader.py` | [`test_grader.py`](../../tests/evals/test_grader.py)、[`test_grader_final_feedback.py`](../../tests/evals/test_grader_final_feedback.py) |
| `git_evidence.py` | [`test_git_evidence.py`](../../tests/evals/test_git_evidence.py) |
| `report.py`、`run_state.py` | [`test_report.py`](../../tests/evals/test_report.py)，以及Campaign、Suite测试里的读写往返用例 |
| `campaign_contracts.py`、`campaign.py` | [`test_campaign.py`](../../tests/evals/test_campaign.py)、[`test_compaction_campaign.py`](../../tests/evals/test_compaction_campaign.py) |
| `campaign_execution_contracts.py` | [`test_campaign_execution.py`](../../tests/evals/test_campaign_execution.py) |
| `suite_contracts.py`、`suite.py` | [`test_suite.py`](../../tests/evals/test_suite.py) |
| `suite_execution_contracts.py`、`suite_execution.py`、`execution_fs.py` | [`test_suite_execution.py`](../../tests/evals/test_suite_execution.py) |
| `task_pack_contracts.py`、`task_pack.py`、`task_pack_materializer.py` | [`test_task_pack.py`](../../tests/evals/test_task_pack.py)、[`test_engineering_task_pack.py`](../../tests/evals/test_engineering_task_pack.py)、[`tests/integration/test_task_pack_profiles.py`](../../tests/integration/test_task_pack_profiles.py) |
| `task_pack_observations.py` | [`test_task_pack_profile_outcomes.py`](../../tests/evals/test_task_pack_profile_outcomes.py) |
| `task_pack_trial.py` | [`test_task_pack_approval_denial.py`](../../tests/evals/test_task_pack_approval_denial.py)、[`test_task_pack_execution.py`](../../tests/evals/test_task_pack_execution.py) |
| `task_pack_publication.py` | [`test_task_pack_publication.py`](../../tests/evals/test_task_pack_publication.py) |
| `task_pack_execution.py` | [`test_task_pack_execution.py`](../../tests/evals/test_task_pack_execution.py)、[`test_task_pack_evidence_stop.py`](../../tests/evals/test_task_pack_evidence_stop.py)、[`tests/integration/test_task_pack_execution.py`](../../tests/integration/test_task_pack_execution.py) |
| `task_pack_suite.py` | [`test_task_pack_suite.py`](../../tests/evals/test_task_pack_suite.py) |
| `suite_evidence.py` | [`test_suite_evidence.py`](../../tests/evals/test_suite_evidence.py) |
| `compaction_contracts.py`、`compaction.py` | [`test_compaction_semantics.py`](../../tests/evals/test_compaction_semantics.py) |
| `pricing.py`、`billing.py`、`costs.py` | [`test_pricing.py`](../../tests/models/test_pricing.py)、[`test_billing_context.py`](../../tests/models/test_billing_context.py)、[`test_costs.py`](../../tests/models/test_costs.py)、[`test_compaction_costs.py`](../../tests/models/test_compaction_costs.py)、[`test_cost_integration.py`](../../tests/models/test_cost_integration.py) |
| `__init__.py` | [`tests/governance/test_contract_import_boundary.py`](../../tests/governance/test_contract_import_boundary.py) |
| 产品包不导入本包，产品包目录下没有评测与成本模块 | [`tests/governance/test_evals_package_boundary.py`](../../tests/governance/test_evals_package_boundary.py) |
| 离线Suite脚本与录制的Provider | [`test_offline_suite_runner.py`](../../tests/evals/test_offline_suite_runner.py)、[`test_engineering_task_pack.py`](../../tests/evals/test_engineering_task_pack.py) |
| Suite回填 | [`tests/integrations/test_harnessix_eval.py`](../../tests/integrations/test_harnessix_eval.py) |
| 产品包不含基准专用代码 | [`test_legacy_swebench_removed.py`](../../tests/evals/test_legacy_swebench_removed.py) |

## 18. 测试与验证

| 目的 | 命令 | 环境要求 |
|---|---|---|
| 本模块的单元与组件测试 | `uv run pytest tests/evals` | 无网络、无Container；物化相关用例需要POSIX宿主与`git` |
| 成本核算的单元与集成测试 | `uv run pytest tests/models/test_pricing.py tests/models/test_billing_context.py tests/models/test_costs.py tests/models/test_compaction_costs.py tests/models/test_cost_integration.py` | 无网络 |
| Task Pack与源定义一致 | `make taskpacks` | 需要`git` |
| 经真实Container的Profile与Case执行 | `uv run pytest tests/integration/test_task_pack_profiles.py tests/integration/test_task_pack_execution.py` | POSIX宿主、`docker`，以及环境变量`HARNESSIX_TEST_PYTHON_IMAGE`、`HARNESSIX_TEST_NODE_IMAGE`；不满足时用例跳过 |
| 完整离线Suite | `uv run python scripts/run_engineering_offline_suite.py --work-root <私有目录> --evidence-root <证据目录>` | 同上；两个目录必须互不包含 |

Schema冻结由各合同测试里的`*_schema_is_frozen`用例守护；每个落盘窗口都有故障注入用例。

## 19. 已知限制与风险

- **只有录制的Provider在使用执行链。** 仓库内没有用真实模型运行Task Pack的入口；`execution_binding_sha256`、
  `provider_binding_sha256`和`publication_scope`三个可选参数只有测试在传。离线Suite全部通过只说明Agent、审批、
  Container检查、评分和恢复组合在一起能工作，不说明模型质量。
- **检查脚本对模型可见。** 检查与测试随Archive进入Workspace；任务的难度不依赖隐藏检查。
- **早期失败归为评测无效。** 模型没有运行固定Profile时没有基线观测，Trial的结论是`invalid`，主分类是
  `eval_infrastructure`，不计为任务失败。
- **Provider类失败与无效结论同时出现时无法汇总。** Turn以Provider类错误失败而单次报告结论为`invalid`时，
  `CodingEvalCampaignTrial`的一致性校验不通过，Campaign报告无法生成。录制的Provider不会触发这种情况。
- **种子包不能得到通过结论。** `harnessix-seed`的检查名与Profile ID不同，而Task Pack的观测以Profile ID命名，
  所以它经Trial评分时基线检查项不通过。它只用于加载、物化和Profile投影测试。
- **`evidence_missing`与`cost_unknown`在原目录里不可继续。** 停止原因保存在Case账本里，重开只返回原因。
  费用停止线只在Case之间生效，同一Case的Trial之间不比较；离线Suite的价格为零，停止线不会触发。
- **执行链依赖POSIX。** 报告读写使用`O_NOFOLLOW`并校验权限位，目录要求0700，除`report.json`外读取要求文件
  权限恰为0600；集成测试在非POSIX宿主上跳过。
- **观测不记录检查耗时。** Task Pack观测的`elapsed_seconds`固定为0。
- **只能从仓库源码使用。** 本包没有发布到包索引，也不在`uv.lock`里；`packages/harnessix-evals/pyproject.toml`只声明
  包元数据，仓库内没有构建或安装它的步骤。脱离仓库运行需要自行把源码目录加入模块搜索路径。
- **成本核算的测试仍在`tests/models`。** `pricing.py`、`billing.py`、`costs.py`的测试没有随源码改目录。

## 20. 变更记录

- 2026-11-29：本包从`src/harnessix/evals`移到`packages/harnessix-evals/src/harnessix_evals`，导入名由`harnessix.evals`
  改为`harnessix_evals`，不再进入产品wheel；只被评测使用的`harnessix.models.pricing`、`costs`、`billing`一并移入。
  各模块的行为、合同与接口描述不变（[ADR 0196](../adr/0196-evaluation-code-keeps-only-the-engineering-task-pack-chain.md)
  决策9，[变更设计](../changes/refactor-evals-leave-the-wheel.md)）。
- 2026-11-29：删除历史任务Campaign（含`harnessix coding-eval-campaign`子命令）、Eval专用交付和真实Provider
  完整Suite（含`harnessix coding-eval-suite`子命令及其配套脚本）；`provider_suite_evidence.py`收敛为两个发布
  检查并更名为`suite_evidence.py`（[ADR 0196](../adr/0196-evaluation-code-keeps-only-the-engineering-task-pack-chain.md)）。删除前的设计保留在标签`archive/parked-features-b62`。
