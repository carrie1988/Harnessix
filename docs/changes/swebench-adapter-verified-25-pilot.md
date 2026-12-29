---
doc_type: change-design
status: historical
version: 30
code_revision: 898eab8711af74be417466164b998746b80f40d5
owners:
  - core
modules:
  - evals
  - agent
  - context
  - product_config
  - tools
  - artifacts
related_adrs:
  - docs/adr/0082-multi-repository-eval-suite-and-transcript-evidence.md
  - docs/adr/0085-versioned-third-party-eval-dataset-and-golden-boundary.md
related_tests: []
supersedes: []
---

# SWE-bench Adapter 与 Verified 25 Case 预注册 Pilot

> 历史记录：本文描述的旧本地SWE-bench适配（`harnessix.evals.swebench`包、`harnessix coding-eval-swebench`命令及只由它开启的复现提示与复现门禁）已于2026-11-10删除，当前评测走Harbor与Langfuse（[ADR 0120](../adr/0120-system-neutral-evaluation-platform.md)）。文中指向已删除源码和测试的链接改为删除前最后版本`4992c2e7`的永久链接，正文保持原样；删除范围见[删除记录](remove-legacy-swebench-path.md)。

## 1. 需求背景、设计目标与当前结论

本切片建立 Harnessix Code 与官方 SWE-bench v5 之间的最小正式边界：

1. 从固定 `SWE-bench_Verified/test` 总体只投影 Agent 可见公开字段；
2. 在模型请求前确定性冻结 25 个 Case、模型、预算、网络与重试规则；
3. 从隔离 Git 工作区导出官方三字段 prediction JSONL；
4. 用固定源码 Revision 的官方 CLI 评分，并校验结果范围和原生日志摘要。

已生成的预注册计划位于
[`benchmarks/swebench/verified-25-v1/plan.json`](../../benchmarks/swebench/verified-25-v1/plan.json)。
它是 **25 Case 分层开发集**，不是500 Case完整榜单或独立泛化集。最新完整官方结果为
[v27：Resolved 3/25、空补丁19](../../benchmarks/swebench/verified-25-v27/official-summary.json)，
6项补丁应用成功，但3项模糊失败使基础设施门禁仍OPEN。历史v1的1/25不代表当前成绩；
后续三项预算／思考对照不是正式评分，22/25及全新泛化集目标仍未完成。

## 2. 固定输入

| 输入 | 固定值 |
|---|---|
| 数据集 | `SWE-bench/SWE-bench_Verified`，`test`，500 Case |
| 数据集 Revision | `78f471bf655a3137b2e8a75af1501690ec009ec3` |
| Parquet SHA-256 | `030cfd7f2a704c4c0226e7f104c725a3b41230b1d3517f9c915ad7ea5be3fa25` |
| 官方 SWE-bench | `5.0.2`，Revision `02e7a74ffd0b707aab73d203fe87bdc7c76afc8e` |
| Task Repo | Revision `3d07b464b7b311a0cbfb5ed5b2d8a3b96f84a33d` |
| Harnessix Agent执行实现 | Revision `ff3d25c83f445430ff3c87f258b8cd5122ea7855` |
| 模型身份 | `harnessix-qwen3.8-max`，`openai_chat`，thinking disabled |
| 单 Case 预算 | 16 step、50K token、900 秒、每 step 最多 8 次工具调用 |
| 试验语义 | pass@1、Agent 禁网、无模型自动重试 |

## 3. 总体架构、数据流程与持久化

```mermaid
flowchart LR
    D[官方数据集固定Revision] --> P[公开字段投影]
    P --> C[500 Case公开总体摘要]
    C --> S[仓库分层+带盐SHA-256排序]
    S --> R[25 Case预注册计划]
    R --> A[Harnessix隔离工作区]
    A --> G[临时Git Index导出完整Diff]
    G --> J[官方prediction.jsonl]
    J --> E[固定Revision官方Evaluator]
    E --> O[results.json与原生日志摘要]

    H[patch/test_patch/hints/eval_script] -.禁止进入.-> P
    O -.禁止反馈重试.-> A
```

预注册与评分之间只传递冻结的 prediction。官方隐藏测试、Golden、Hint、`eval.sh`和评分日志不进入
Agent Workspace，不允许依据评分结果换题或启动第二次模型修补。

## 4. 数据结构、领域契约、接口设计与源码映射

| 合同 | 源码 | 责任 |
|---|---|---|
| `SweBenchPublicCase` | [`contracts.py`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/contracts.py) | 公开字段白名单，拒绝额外字段 |
| `SweBenchPreRegistrationPlan` | [`contracts.py`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/contracts.py) | 固定总体、版本、模型、预算、25 Case和计划摘要 |
| `select_swebench_cases` | [`selection.py`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/selection.py) | 仅按公开身份字段分层选样 |
| `SweBenchPrediction` | [`predictions.py`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/predictions.py) | 官方三字段格式；空补丁仍合法并计入分母 |
| `run_swebench_agent_suite` | [`execution.py`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/execution.py) | 按预注册顺序恢复同一 pass@1 Turn、冻结 Patch 与 Prediction |
| `materialize_swebench_workspace` | [`workspace.py`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/workspace.py) | 物化公开仓库精确 base commit，隔离缓存、Agent 工作区与官方 Task Repo |
| `collect_workspace_patch` | [`predictions.py`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/predictions.py) | 临时 Index 捕获修改、新增、删除和二进制 Diff，不改真实 Index |
| `build_official_evaluation_command` | [`official.py`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/official.py) | 无 Shell 拼接；核对 Evaluator 与 Task Repo Revision |
| `import_official_result` | [`official.py`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/official.py) | 核对 25 Case 范围、计数、patch 和原生日志摘要 |

## 5. 选样语义、风险与取舍

`repo_round_robin_sha256_v1`先按公开盐值排序仓库，再在每个仓库内按
`repo + instance_id + base_commit`的 SHA-256 排序，按轮次取满 25 个。输入行顺序、Golden、测试补丁和
测试 ID 不参与选择。

该策略优先覆盖不同仓库，适合小样本工程 Pilot；它不是从 500 Case 做等概率抽样，因此不得把 25 Case
通过率外推为完整 Verified 总体通过率。

## 6. 失败语义、错误分类与可观测性

| 失败 | 处理 |
|---|---|
| 候选少于25、重复ID、计划摘要或顺序漂移 | 预注册失败，不创建模型请求 |
| Prediction 缺失、重复、越界、模型身份漂移 | 拒绝评分 |
| 工作区 HEAD 不等于 `base_commit` | 拒绝导出 |
| Git Diff 超过8 MiB或不是UTF-8 | 拒绝导出，不截断 |
| 未显式传入`--allow-network` | 不读取计划或凭据，不启动官方进程 |
| Evaluator/Task Repo Revision漂移 | 在容器评分前失败关闭 |
| 结果不是精确25 Case或存在 incomplete | 拒绝导入 |
| 完成Case缺少官方五项日志或patch不一致 | 拒绝发布摘要 |
| 空补丁 | 合法 prediction，由官方计入`empty_patch`，不得删除该Case |

CLI只输出有界状态、数量和摘要。问题正文、Diff、测试输出与绝对路径不进入公开摘要；诊断仍保留在受控的
官方原生日志目录，由文件数量与SHA-256形成可复核证据。

## 7. 安全、权限与信任边界

- Agent侧只接收`SweBenchPublicCase`和上游源码工作区；未知字段由严格合同拒绝；
- Evaluator侧可读取Task Repo、隐藏测试与日志，但这些目录不能位于Agent Workspace；
- 网络只在官方评分命令显式启用，预注册、验证、导出和结果复核均不需要Provider网络；
- Evaluation结果只用于计分，不允许反馈给Agent重试；
- 计划、Prediction、Evaluator源码、Task Repo和结果日志分别以Revision或SHA-256绑定。

## 8. CLI 流程

```text
harnessix coding-eval-swebench preregister ...
harnessix coding-eval-swebench validate --plan plan.json
harnessix coding-eval-swebench run-agent --allow-repository-network --allow-provider-network ...
harnessix coding-eval-swebench export-predictions --plan plan.json --workspaces ...
harnessix coding-eval-swebench evaluate --allow-network --plan ... --predictions ...
harnessix coding-eval-swebench verify-results --plan ... --predictions ...
```

官方评测必须使用位于固定 SWE-bench 源码目录内的可执行文件，并提供固定 Task Repo；`run_id`由
`plan_sha256 + predictions_sha256`确定，避免官方按 `run_id + instance_id`复用旧补丁缓存。

## 9. 验证、部署兼容、回退与未完成项

首轮v1完成（历史结果，不代表后续轮次成绩）：

- 500 Case公开总体投影、摘要和25 Case预注册真实生成；
- 无泄漏、重排稳定、篡改、预算、空补丁、Git完整Diff、官方命令与结果证据单元测试；
- 适配层88项测试及受影响Task Pack/Provider CLI回归共181项通过；
- Ruff与全源码Mypy通过。
- 已实现并验证25 Case真实 Agent 执行、恢复、费用边界与Prediction冻结宿主；
- 25/25真实模型Turn已完成：1个正常完成、23个达到任务预算、1个Provider输出无效；最终3个非空补丁、
  22个空补丁；
- 官方固定Task Repo Dockerfile在Docker Desktop上本地构建3个`x86_64`镜像，没有回退拉取；
- 官方评分完成且独立复核通过：`resolved 1/25`、`unresolved 2/25`、`empty_patch 22/25`、
  基础设施失败0；结构化证据见
  [`runs/harnessix-64c385da3fcf-290a0c97ab1a.json`](../../benchmarks/swebench/verified-25-v1/runs/harnessix-64c385da3fcf-290a0c97ab1a.json)。

当前边界：

- 25 Case完成后仍只能发布 Pilot 结果，完整排行榜需要独立的完整数据集评测。

首轮只支持macOS上的计划、导出和CLI合同验证；正式官方评分使用Docker，执行环境必须另行保存环境证据。
回退时可删除`coding-eval-swebench`顶层分派和独立`swebench`包，不修改既有Task Pack、Provider Suite、
Session或Agent Runtime合同；已冻结计划仍作为历史证据保留，不改写Case。

## 10. 官方依据

- [SWE-bench Evaluation Guide](https://github.com/SWE-bench/SWE-bench/blob/02e7a74ffd0b707aab73d203fe87bdc7c76afc8e/docs/guides/evaluation.md)
- [SWE-bench Dataset Guide](https://github.com/SWE-bench/SWE-bench/blob/02e7a74ffd0b707aab73d203fe87bdc7c76afc8e/docs/guides/datasets.md)
- [SWE-bench results.json 实现](https://github.com/SWE-bench/SWE-bench/blob/02e7a74ffd0b707aab73d203fe87bdc7c76afc8e/swebench/harness/reporting.py)

## 11. 25 Case 开发集优化与后续泛化评测

首轮25个Case经过多轮失败分析后，现作为开发集。目标为Resolved至少22/25、空补丁至多2/25、
补丁应用失败及基础设施失败均为0。目标仍需官方评分确认，局部回归通过不能计为Resolved。
每轮保留独立计划、固定实现提交、同样的Case顺序及50K token / 16 step / 900秒预算。

本轮修改的通用机制及边界：

- [公开测试Profile](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/public_test_profile.py)：
  优先从只读Workspace导入被修改的Python源码；缺少的构建生成模块及编译扩展从该Case绑定的
  官方基础镜像读取，运行目录为临时目录。pytest使用实际存在的公开测试文件，忽略猜测的node后缀；
  目标文件缺失时，只按修改源码与基础镜像的字节差异匹配公开`test_<module>.py`。
  无测试匹配仍报错，不把未运行测试当作成功。
- [工具目录](../../src/harnessix/product_config/coding_tool_view.py)：
  按持久化事实暴露调查、修改、测试、诊断和复核工具。`git_review`仅在最新修改经测试成功后开放；
  测试失败需诊断和重测。预注册显式声明`parallel_tool_calls=true`的轮次允许一次响应带多个
  独立读取调用，写入和测试继续遵循Runtime的权限及顺序边界。
- [Git复核](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/tools/git.py)：`git_review`复用既有`git_status`和工作区`git_diff`，
  返回[严格聚合契约](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/tools/git_contracts.py)。两次观察顺序执行、并非原子快照；
  任一步失败、取消、输出无效或合并输出越界，都不返回部分成功。评测还独立核验类型与截断标志。
- [Suite状态v2](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/execution_contracts.py)：
  已尝试Case与证据成功Case分别统计。预算耗尽、空补丁、代码测试失败、缺少复核等质量失败
  保存原终态与Patch并继续后面的Case，官方分母始终为25。取消、未知状态、环境或身份错误
  停止；恢复重用原Turn，不创建同Case第二次尝试。v1历史状态及结果保留原语义。

调用链：公开计划 → 隔离Workspace → Agent调查/修改 → 公开测试 → Git复核 → Case终态 →
完整25条prediction → 官方Docker评分。Case证据失败与官方Resolved是不同指标，均须如实报告。

下一步在实现及参数冻结后，使用排除全部开发集Case、未向Agent或开发者展示答案的新数据集，
先冻结选择规则、seed、数据版本、完整manifest与评分门槛，再做一次正式执行。
正式集结果不反馈给Agent追加修补，不选择性删除失败，不与开发集结果合并发布。

本轮v13计划见[plan.json](../../benchmarks/swebench/verified-25-v13/plan.json)，实现提交`cd628938aa463bacd46e050fdf247fd43de80bce`。
v13真实执行在第3个Case停止：前2个达到Token预算，第3个模型未返回要求的工具调用；
3个Case均留下非空Patch，22个尚未尝试，未做官方评分。已计量用量按非缓存原价计算的
上界为1.606608元，没有未决请求；详见[执行摘要](../../benchmarks/swebench/verified-25-v13/execution-summary.json)。
首个Case公开测试和Git复核成功，不代表整个Turn或官方Resolved成功。

后续修正仅针对通用失败边界和调查流程：完全结算的模型契约错误只终止该Case；
未知工具状态和未决费用仍停止整批。移除有公开测试场景中“四次读取后强制修改”的限制，
避免尚未定位准确方法就仓促修改；改为精确符号定位、窄窗口读取，并保持原任务硬预算。
Token阻断的根因还包含重复发送完整历史：v13首个Case实际累计用量为45300，
下一请求输入保守估算11520，而剩余预算仅4700；默认压缩尚未触发。
预算感知压缩本轮不引入，避免把新的摘要费用和调查策略同时混入一次实验。

下一轮v14已按相同Case、模型参数与硬预算冻结：[计划](../../benchmarks/swebench/verified-25-v14/plan.json)、[预检](../../benchmarks/swebench/verified-25-v14/preflight.json)。
本轮范围是失败隔离和调查流程，不将离线回归或预算结算当作Resolved。
v14完整执行结果见[执行摘要](../../benchmarks/swebench/verified-25-v14/execution-summary.json)：
25个Case全部尝试，3个Turn完整闭环，10个非空Patch、15个空Patch；17个预算失败、5个已结算模型契约失败。
这些失败未触发同Case重试，也没有被计入成功。
[官方首轮摘要](../../benchmarks/swebench/verified-25-v14/official-summary-initial.json)经独立导入校验：
Resolved 3/25、空Patch 15/25、8个完成评分、2个错误，未达标。
两项错误来自Docker并行构建期间Conda内存不足；虽然官方“likely infrastructure”字段为0，
这不能解释为环境无故障。保留原失败，以同一份冻结prediction在新目录串行重建及评分，
不增加模型请求、不替换Patch、不挑选最优Case结果。
[串行复验摘要](../../benchmarks/swebench/verified-25-v14/official-summary-serial.json)已独立校验：
所需10个镜像全部由固定Task Repo本地构建，无拉取回退；Resolved **5/25（20%）**，
空Patch 15/25、评测错误0、官方基础设施失败0。10个非空Patch均完成评分，仍未达到质量目标。
官方基础设施分类字段为0不代表环境达标：[原始镜像探测](../../benchmarks/swebench/verified-25-v14/infrastructure-probes.json)
确认requests/pylint测试依赖trustme/appdirs缺失；另一个零测试收集问题尚未闭环。
保留原评分，不通过修改隐藏测试或临时安装依赖抬高成绩。环境门槛仍未验收。

v15在相同开发集、模型及任务硬预算下引入两项共性修复：

- [预算感知压缩](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/turn_budget_compaction.py)在冻结下一模型历史前，
  按剩余Token与重复输入压力派生候选窗口，复用原压缩计划、摘要账本与活动窗口。
  保留原用户消息和至少两个近期闭合工具组；窗口目标必须能够容纳这些固定项，不能直接
  用未来三次请求的均摊额度强制缩小。先核算完整摘要请求、摘要输出、下一历史的完整摘要Item、
  工具目录、Context和收尾余量。无可压前缀、无缩减、固定项溢出或不可支付时不调用摘要模型。
  主请求、摘要与重试尝试共用原16次请求上限，摘要用量计入原50K预算，不额外增加额度。
- [历史准备](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/model_history_runtime.py)及Runtime在摘要后正常重新观测Context，
  对比指令指纹、来源、权限片段与一致性事实；来源漂移失败关闭，不复用未经复核的指令缓存。
  取消、未知费用、历史损坏及恢复继续沿用原账本语义。
- [目录拒绝反馈](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/runtime.py)不再把全部结构完整的目录外工具提案误判为
  “没有工具调用”。拒绝仍只形成闭合反馈、零执行，模型只能在原预算内纠正；纯文本、空响应、
  畸形、重复及强制工具已接受违规调用仍失败。既有冻结失败不改判成功。

新增专项测试覆盖预付成本、完整摘要封装、请求计数、来源漂移与拒绝纠正；同一Turn的真实Runtime
测试验证提前激活、用量结算及事件重放。相关回归1592项通过、1项跳过、4项因本机Git能力未选择；
Ruff及552个源码文件Mypy通过。这是机制验证，不是Resolved成绩。
[v15计划](../../benchmarks/swebench/verified-25-v15/plan.json)与[预检](../../benchmarks/swebench/verified-25-v15/preflight.json)
已经冻结并完成25 Case：[执行摘要](../../benchmarks/swebench/verified-25-v15/execution-summary.json)、
[官方摘要](../../benchmarks/swebench/verified-25-v15/official-summary.json)及独立导入校验。
结果为Resolved **4/25（16%）**、空Patch **18/25**，0个Turn完整闭环；20个预算失败、
5个摘要契约失败。相比v14未获得质量收益，结论为 **NO_GO**，不把提前压缩默认发布；
既有窗口阈值压缩和溢出恢复机制保留。评分错误0，环境缺依赖的风险仍未验收。
v15结束时，该100元周期累计保守计价上界 **22.290948元**，无未决预留，剩余额度 **77.709052元**；
这是按完整用量计算的计价上界，不是实扣账单。

### v16：出站输入预算与磁盘余量门禁

- [可选预算端口](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/models/contracts.py)不改变`ModelProvider.stream`。
  [Chat实现](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/models/openai_chat.py)复用正式请求mapper，计入UTF-8字节和512边界余量；
  不读取Key、不发送HTTP，不把未发送的输出Schema或执行元数据计入模型输入。
- [Runtime预算](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/model_input_budget.py)仅在Provider、请求模型、实际模型
  与持久历史前缀全部匹配时复用上一完整实际输入，重新计入新增出站内容、全部当前工具与指令。
  历史改写、模型别名、来源不匹配回到完整输入上界；未声明能力的Provider保持旧算法。
  能力返回非法值或抛异常在请求前失败关闭。实际用量硬门、未知费用及原任务预算不变。
- v15提前压缩没有质量收益，现改为显式实验选项、默认关闭；原窗口阈值压缩和溢出恢复不变。
- [磁盘门禁](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/disk_space.py)在初始化、克隆、下一新Case及
  官方评测启动前保留10 GiB余量；不足或无法读取余量则停止新写入/付费调用。
  已完成Case及原费用记录保留，不把未尝试Case计作成功。此门禁是阶段准入，不是运行中Docker
  守护进程或其他本机程序的磁盘配额，也不自动删除镜像、容器、Volume或原始评测证据。

最终改动范围368项测试通过，553个源码文件Mypy及改动文件Ruff通过。
扩大输入候选回归曾出现4项重试测试失败，已在未改动v15基线上复现，原测例保留，
没有删除或跳过来制造全绿；最终扩大回归因磁盘余量跌破768 MiB而自动终止，不能宣称全量通过。
日志摘要及当前阻断见[v16预检](../../benchmarks/swebench/verified-25-v16/preflight.json)。
[v16计划](../../benchmarks/swebench/verified-25-v16/plan.json)只更新源码身份，25 Case、顺序、模型及
50K/16次/900秒预算不变；首次预检因磁盘不足10 GiB，没有创建新Workspace或增加付费请求。
当前正式可报告结果仍是v14串行5/25、v15为4/25，目标22/25和环境零失败均未验收。

用户释放磁盘空间后，源码绑定、25个冻结镜像及只读挂载均重新验证通过，磁盘余量恢复到60 GiB以上。
[v16部分执行记录](../../benchmarks/swebench/verified-25-v16/execution-partial-summary.json)
保留13项已尝试、12项未尝试、1项自主闭环、3个非空Patch；第13项已结算协议失败的
`provider_invalid_provider_output`未被旧分类器隔离，整轮停止，未生成正式25 Case分数。

### v17～v18：重复封装证明、协议失败隔离与预算告知

- v17增加[进程内封装证明](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/models/_chat_input_anchor.py)，避免在实际输入锚点
  已包含同一工具/指令时再次全额预留；仅保存摘要，重启和漂移保守回退。没有扩大50K/16步预算。
- [执行器](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/execution.py)对两种已结算协议错误码统一映射为单项
  质量失败；必须有完整价格覆盖、响应身份和终态尝试。未知费用、传输失败及工具状态未知仍停止，
  原失败Case不重试、不改判成功；负控和重放摘要检查继续保留。
- v18的[任务提示](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/agent_execution.py)从冻结Budget生成明确的累计
  Token、步骤和期限说明，指出历史与目录每次重发都会计数。只提供资源事实和通用调查建议，
  不引入仓库/Case专用规则、隐藏断言或答案，原Problem Statement不变。

v17最终专项345项通过，稳定HEAD的扩大回归3721项通过、4项原重试失败；554个源码文件Mypy通过。
一次回归中途提交导致历史Eval的环境身份变化，`eval_run_mismatch`正确拒绝恢复；固定HEAD后
单项及扩大回归均不再出现此额外失败，原日志保留，没有删除测例。v18最终专项347项通过。

[v17部分记录](../../benchmarks/swebench/verified-25-v17/execution-partial-summary.json)为9项尝试、
16项未尝试、0项自主闭环、2个非空Patch；第9项传输失败且缺响应身份和Usage，保留3.147456元预留。
[v18部分记录](../../benchmarks/swebench/verified-25-v18/execution-partial-summary.json)为11项尝试、
14项未尝试、1项自主闭环、3个非空Patch，同样没有正式全量分数；
其已持久化诊断为`httpx_connect_failure`，不能据此推断供应商已扣款或本机具体网络根因。
两条路线的`/models`只读查询当前可用，不证明原失败请求成功，也不替代真实推理验证。
原预注册计划、Case失败、未尝试状态及费用预留全部保留；这些部分执行不与历史Case挑选组合成25/25。
该100元周期已知保守费用上界为37.349580元，另保留两笔未决请求共6.294912元，
可用余额56.355508元；预留不是实扣费用，预算和磁盘目前都不是阻塞点。

目前没有建立新的完整25 Case编码质量收益，仍不得宣布达到22/25或发布质量达标。
下一步应先完成推理连接稳定性排查，再验证调查、修改、测试、修复和复核的完整收尾能力；
原镜像缺依赖和零测试收集问题仍属于开放验收项。只清理已结束的合成测试目录，
源码、业务数据、真实Session/Workspace及官方证据均保留；10 GiB准入门禁和运行监控继续有效。

### v19：累计资源反馈与可继续调查的失败闭环

**背景与共同根因证据。** v14原生轨迹中875157输入/11401输出Token，148次模型请求主要用于
75次grep和59次read；7次公开测试非零退出。v18的11项部分执行中，2项测试失败后产生6次拒绝调用。
现行工具视图把修改后的诊断限制为read_file，无法继续搜索调用者或重选已观察的测试目标；
余额只在初始任务说明中出现，模型没有每步累计资源事实。以上仅分析自主轨迹、公开工具和资源，
没有读取隐藏断言、参考Patch或新增Case专用指令。

**方案与取舍。** 修复共享工具视图，而不是为某个仓库开特例：非零测试退出后开放原grep/glob、read
和同一受控Profile；Patch需新重读、Patch后强制验证、验证成功后Git复核的次序不变。
普通Runtime还从Turn累计Usage生成可选预算事实，只对已有wire输入估算端口的Provider启用。
Chat每轮实际发送累计剩余额度和步骤，提示成本由原mapper/估算端口计入；旧Provider不隐式改变输入。
预算反馈是规划辅助，不授予提前完成权、强制盲写或扩大50K/16步；原Profile审批与参数验证也不变。

**关键流程。**

```text
已验证Turn投影 → 选择当前合法工具 → 构造可选累计余额 → mapper计入真实wire
→ 原预算准入/实际Usage硬门 → Agent提案 → 原审批执行 → 持久结果
非零测试退出 → 搜索/读诊断或重选测试 → 重读目标后修复 → 强制重测 → 成功后Git复核
```

选择器只读原持久Item；不存在第二份状态或新增Session迁移。未知效果、取消、超时、启动/输出失败
仍关闭视图。动态提示从已认证历史重新构造；改变余额不能进入旧请求封装扣减。未知费用仍按原规则
停止整轮，不自动重试或删除失败Case。

字段、源码、重放和字节负控见[Models预算反馈](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/docs/modules/models.md#累计预算反馈)；
工具边界、完整Runtime闭环与负控见[共享产品工作流](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/docs/modules/product-runtime.md#当前编码工作流非零测试退出后的诊断)。
离线完整闭环是接线证据，不是实际模型修复能力或官方Resolved。
直连及显式本机代理各20次认证模型目录GET成功；没有推理请求，不能据此认定之前连接故障已修复、
费用为零或代理优于直连，因此不临时改路由、放宽停止规则或增加重试。

[v19部分执行记录](../../benchmarks/swebench/verified-25-v19/execution-partial-summary.json)
保留20项已尝试、5项未尝试：1项自主闭环、8个非空Patch，18项预算失败、1项传输失败。
目录拒绝调用降为0，但大部分任务仍在完整收尾前耗尽原预算，不能认定编码质量已提高。
停止请求已观察到响应身份，随后出现`httpx_read_timeout`，最终Usage未知；没有自动重试，
没有完整prediction或官方分数，也没有将未尝试项补为成功。已知计价上界10.119216元、
该请求预留3.147456元。此周期累计已知上界47.468796元、未决预留9.442368元，
可用43.088836元；预留不是实扣费用。现行完整新轮最坏情况准入为48.147456元，
可用额度低于该准入值，不等于100元已消费完。下一轮前须明确资金准入与独立Case失败边界，
不能暗中删除预留、放宽预算或改写旧轮结果。磁盘余量约55 GiB，未触发10 GiB停止门槛。

### 后续共性优化：有界搜索前后文与失败隔离

共享grep新增可选0～3行前后文，减少符号搜索后额外宽窗口读取的往返；默认0，扫描和24 KiB输出
硬门不变，不能替代Patch摘要或失败后重读。实现、字段及失败边界见[Tools](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/docs/modules/tools.md#当前搜索前后文减少调查往返不放宽写入前置条件)。
新v2合同与旧v1分开冻结，Agent公共协议不变，没有Case专用逻辑、参考答案或评分输入。
相关专项529项通过；扩大回归曾出现24项失败，其中23项在未改动v19源码上复现，
新增一项是旧测例要求所有非read_file工具为1.x，现按grep正式2.x更新版本断言，仍验证旧授权拒绝。
扩大集包含旧迁移版本断言和本机Git不支持`--object-format`的问题，原日志保留，不能宣称全仓库全绿。
这些是离线接线及边界证据，不是新25 Case质量分数。

用户已对齐后续规则：冻结传输故障Case、足额保留未决费用，允许继续后续隔离Case；不自动重试、
不改失败评分，全部已知费用与预留仍受原100元总额约束。工具效果未知或状态损坏仍停止。
此规则已实现独立版本的执行契约、原生费用重算和负控，不追改v17～v19的冻结停止状态。


#### v3独立Case故障隔离：保留失败，不把网络恢复等同于质量恢复

**需求与边界。** 传输故障导致未决Usage时，v2停止整轮，连续三轮无法形成完整25项评分。
用户明确允许新轮隔离这种失败，但禁止重试、删失败、释放预留或超过原100元周期。
因此新增显式`run-config/v3`和`suite-state/v3`；v1/v2继续按原规则读取与停止，
CLI只有`--continue-isolated-provider-failures`可创建v3，既有配置与该开关不一致立即拒绝。
Agent、模型、工具权限、评分、50K/16-step/900s限制均不改变。

**执行流程与数据事实。**

```text
固定配置/源码/目录身份 → 以累计已知费用+全部未决预留+下一Case最坏预留准入
→ 原产品Runtime运行一个Turn → 认证原生终态与工具闭合 → 采集原Git Patch
→ 原生Attempt逐笔计价 → 持久Case失败/成功与Suite连续尝试前缀
→ 满足隔离条件才允许下一Case → 全25项尝试完毕才导出predictions并官方评测
```

[费用与主循环](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/execution.py)以原生模型尝试为唯一用量来源。
只允许终态`provider_transport`，普通步骤完整覆盖且每步一次尝试；全部尝试已关闭，
普通末次是传输失败，所有其他请求必须可按冻结模型、计费上下文与有效价格快照计价。
最多普通末次Usage可未知/不完整，按`max_request_bytes × 输入上界 + max_output_tokens × 输出价`
足额预留3.147456元。每个未知Case分别累加，不共用一笔预留。价格、请求来源、响应身份
不符，未知摘要请求、未配对工具、未知效果、取消或测试执行基础设施失败仍停止。
失败Case始终`failed`，错误码`swebench_provider_transport_isolated`，不计入质量成功；
`attempted_case_ids`可包含失败，`completed_case_ids`只包含成功，不能把尝试完成当Resolved。

[版本化配置](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_config.py)声明v3整轮理论上界123.6864元，
但不要求一次预付整轮；每个下一Case必须先覆盖1.8元已知最坏额加3.147456元未知预留，
合计4.947456元。新轮最多占用本周期尚可用43.088836元，历史9.442368元预留不变；
资金不足在打开下一Case前停止，不生成缺项或补零的完整评分。

**恢复与失败顺序。**
[Case终态重放](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/agent_execution.py)必须找到原Session、
原Thread和原终态Turn，才返回历史；缺失或漂移不得创建Thread、发新请求、审批或恢复执行。
主循环再核对Patch摘要、Turn身份、用量和错误分类。原状态前缀不可改写，v2不能静默升级v3。
最终完整predictions包含每项原Patch（包括失败项），不删除故障Case，也不拼接旧轮答案。

**验证范围。** 搜索、工具视图、原生契约与SWE-bench联合562项通过，554个源码文件Mypy通过，合同与改动范围Ruff通过；不覆盖已保留的扩大集历史失败。

[隔离回归](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/tests/evals/swebench/test_failure_isolation.py)覆盖多次传输失败
分别预留、完整失败prediction、逐Case额度不足的请求前停止、重放状态字节不变、错误模型/Provider/
响应身份/价格周期/开放尝试/步骤缺失/额外尝试/旧契约拒绝，以及工具未知优先停止。
[终态负控](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/tests/evals/swebench/test_agent_execution.py)验证缺失或漂移的Session、Thread、
Turn与非终态不能触发新请求。离线通过只证明运行边界；真实长流稳定性、Resolved和基础设施目标
必须由新冻结轮次的完整原生证据和官方Docker评分另行验收。


### v20完整执行与官方结果：传输恢复不代表质量达标

[执行摘要](../../benchmarks/swebench/verified-25-v20/execution-summary.json)记录25项全部尝试、
无传输故障、23项预算失败、1项已计费模型输出契约失败、1项自主工具闭环。
[官方摘要](../../benchmarks/swebench/verified-25-v20/official-summary.json)独立核验40件原生日志：
Resolved **5/25**、空补丁**17/25**、8个非空补丁均成功应用；未达到22/25与空补丁≤2目标。
分类器基础设施失败为0，但2项missing_module被标为ambiguous，旧零测试收集问题也未独立复验，
故基础设施门槛仍OPEN，不能把分类器0等同于全部环境已验收。
新增已知费用上界12.720252元、未决预留0；原周期累计已知60.189048元、历史预留9.442368元，
剩余30.368584元。上述为计价上界/预留，不是实际账单；没有重试或删除故障/空补丁Case。

下一增量针对共性的错误输入反馈：不改变正式范围、Case或预算，只补充注册数值上下限，
避免模型重复提交已拒绝参数；实现与负控集中见[安全反馈详设第8节](m09-r3-safe-tool-argument-feedback.md#8-直接数值范围反馈防止同类拒绝消耗调查预算)。
源代码与验证仍不等于新质量分数；后续模型预算按原v3逐Case准入，不追加100元周期。


### v21完整复验：失败隔离已实际运行，质量仍NO_GO

[执行摘要](../../benchmarks/swebench/verified-25-v21/execution-summary.json)保留25项完整尝试：
2项原生传输失败分别保留3.147456元预留并继续后续独立Case，不重试，不把失败改为成功；
另有20项预算失败、1项已计费输出契约失败，2项自主工具闭环。
[官方摘要](../../benchmarks/swebench/verified-25-v21/official-summary.json)核验35件原件：
Resolved **4/25**、空补丁**18/25**，7个非空补丁均成功应用；基础设施分类0但2项缺依赖歧义
仍保留，基础设施门槛仍OPEN。不能因安全反馈或失败隔离生效，就宣称编码质量提高。
固定目标22/25仍未达成，不拼接v20/v21的成功Case，不进行旧轮重试或提前泛化评测。

本轮已知费用上界11.737572元、未决预留6.294912元；周期累计已知上界71.92662元、
全部未决预留15.73728元、可用12.3361元。初始30.368584元整轮分配已按原生证据结算，
并非全额实扣；历史费用和预留均未删除。源码研究与离线负控继续，后续付费调用仍使用原周期
逐Case最坏准入，不为用完额度而盲目重复评测，也不先以费用问题解释当前质量差距。
后续重点应从重复历史、调查预算与收尾预算的整体分配查明根因；默认仍不启用已记录NO_GO的
压力压缩，必须先建立明确失败诊断、输出与历史预算契约及回归证据。

### v22候选：预算窗口与摘要容量整改，尚无新真实评分

**背景与源码求证。** 对v15、v21各25个原Session只读认证，读取前后核对Case状态、SQLite原件及
WAL摘要，未改写证据、未调用云模型。v15有12次摘要，其中5次契约失败均报告178个输出Token；
旧Plan预留固定1024，窗口常仅覆盖很小一段前缀。没有持久化精确finish reason，故不能反推
这5次全部必然截断。v21仍有20项预算失败，138次grep/read调用反复进入后续输入，说明需要
治理整条重复输入链，而非为单个Case更改提示、路径或答案。

**设计目标与调用流程。** 仍使用既有Planner、尝试账本、窗口CAS和来源复核；不新增摘要执行通道。
[压力策略](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/turn_budget_compaction.py)派生均摊目标与有界摘要容量，
[模型历史准备](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/model_history_runtime.py)调用
[同一Planner](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/context/compaction.py)后先判断摊销与完整预付，满足才发摘要请求；
[Runtime](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/runtime.py)完成用量核验、候选验证、发布和Context复核后才继续主循环。

```text
allocation = remaining / min(3, remaining_request_slots) - fixed_input - closing_reserve
floor = bytes(user_pins + explicit_pinned_groups + recent_complete_groups)
target = max(clamp(allocation, 512, original_ceiling), floor + summary_reserve)
拒绝 target > original_ceiling
savings = original_history - retained_history - summary_reserve
拒绝 summary_request_upper > savings * (horizon - 1)
拒绝 summary + next_history + catalog + context + closing > remaining
满足后才调用摘要；正常终态且完整投影合法才发布窗口
```

这里历史/来源大小延续`utf8-bytes/v1`保守估算，Provider输出上限仍为Token。
摊销比较只是避免明显不划算的小幅压缩，不保证真实Tokenizer上的节约，也不预测模型解题成功。
50K累计输入/输出、16次含摘要的总请求上限及900秒期限均不变。

**接口、持久化与失败语义。**

| 位置 | 变化与约束 |
|---|---|
| `plan_compaction.preferred_history_tokens` | 内部可选参数，必须是512至原上限的严格整数；省略保持原规划。近期完整组和全部Pin的保留下限优先 |
| `CompactionPlan.policy` | 保存最终有效目标；不新增持久字段、不升级旧v1，重放仍由原历史重算同一计划 |
| `pressure_policy` | 不再固定1024，预留至多原配置及候选历史上限的四分之一；完整摘要Item封装仍计入预算 |
| `pressure_summary_instructions` | 只拼接可信基础指令及真实输出上限；明确简短事实段落、正常结束，不把低信任来源复制成指令 |
| 摘要终态 | 先核验文本、原尝试、响应身份与Usage。账本一致但`max_output_tokens`时仍用`invalid_provider_output`失败，消息明确说明截断；不激活、不重试 |
| 取消/未知用量/来源漂移 | 沿原失败、结算及恢复边界处理；不得借本增量继续未知效果或未知计费请求 |

**兼容、回退及验收。** 默认`budget_pressure_compaction=False`不变；窗口阈值及溢出恢复仍用原策略。
本增量没有默认开启SWE-bench或产品提前压缩，没有改动Case、模型、隐藏测试或历史评分。
[纯规划负控](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/tests/context/test_turn_budget_compaction.py)覆盖原Plan字节兼容、完整组/Pin下限、
非法目标拒绝、完整预付边界及容量指令；[Runtime/SDK链路](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/tests/agent/test_pressure_compaction_loop.py)
覆盖无摊销价值时零摘要请求，以及原50K/16次内两次窗口发布、实际SDK出站容量和事件重放。
[截断与恢复负控](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/tests/context/test_compaction_runtime.py)验证Usage不一致优先、已结算截断拒绝、
零窗口、关闭流、重新附着不补发摘要。SDK使用MockTransport，不是云模型质量验证。

扩大回归1852项：**1847通过、1跳过、4失败**；4项重试失败在未改动的`54888848`源码上逐项复现，
原失败与原日志保留，不宣称全套通过。554个源码文件Mypy、改动范围Ruff及契约生成检查通过。
本轮真实模型请求0、新增费用0。实际Resolved仍为v21 **4/25**，最佳完整轮次5/25，22/25目标和
基础设施门槛未完成；不把离线机制测试记入质量评分或泛化验证。


### 阶段目录预付对齐与显式v4候选

**根因与目标。** 摘要预付原先计入全部注册目录，主请求却经过执行端口和阶段过滤；
这会把不可见工具计入固定输入，导致原本可预付的压缩被拒绝。此次修复共用正式选择入口，
不删除注册项、不放宽工具权限，不为单个Case选择特殊目录或提示。

```text
原生Turn → 执行端口过滤 → 阶段目录严格验证 → 深拷贝单步快照
        → 同一目录准备Context/估算预付 → 摊销与完整预算准入 → 已结算摘要/合法窗口
        → 取消检查 → 重选当前目录并比对快照 → 来源复核 → 下一主请求
```

| 源码接口 | 约束与失败语义 |
|---|---|
| [`AgentRuntime._model_tools_for_turn`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/runtime.py) | 预付与主请求共用端口及阶段过滤；`choice`只接受严格字符串`auto`或`required`，非法视图在付费前拒绝 |
| [`_budget_plan`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/model_history_runtime.py) | 按选择后的Schema和同一规范JSON准备Context与计量；不计不可见工具。工具描述的嵌套Schema深拷贝，避免后续原地改动污染快照 |
| `PreparedHistoryStep.budget_tool_selection` | 仅保存已准入压力摘要对应的单步临时快照，不新增Session/Event字段。恢复沿原生事实重新规划，不是新的持久权限票据 |
| 摘要后复核 | 先检查取消；工具集合、Schema、`choice`或`forced_tool`漂移以`context_compaction_source_changed`停止下一主请求。合法窗口及已知费用仍保留，不回滚或重试 |
| [`SweBenchBudgetWindowAgentRunConfig`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_config.py) | 显式v4及`context_budget_policy=amortized_pressure_window`进入完整执行指纹；保留v3故障隔离、逐Case预付和未知费用规则 |
| [`CLI与Case装配`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/cli.py) | 新轮须同时显式选择故障隔离和`--budget-pressure-compaction`；恢复拒绝策略漂移，v2/v3不会自动升级。Case入口传入同一Runtime选项，非布尔值在打开Provider前拒绝 |

**验收及回退。** 纯规划负控证明隐藏大目录不误占本步骤额度，全部注册项仍存在；
Runtime负控覆盖工具/选择/强制工具/嵌套Schema漂移、取消优先、零下一主请求、结算与重放；
版本测试覆盖v2/v3/v4私有读写、非法激活、指纹及CLI恢复拒绝漂移。
对应测试见[预算规划](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/tests/context/test_turn_budget_compaction.py)、
[实际Runtime与SDK](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/tests/agent/test_pressure_compaction_loop.py)、
[执行配置](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/tests/evals/swebench/test_run_config.py)、
[Case传递](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/tests/evals/swebench/test_failure_isolation.py)和
[CLI恢复](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/tests/evals/swebench/test_cli.py)。默认产品不启用，回退使用新v3轮次；不得改写已冻结v4配置。
固定25项顺序、50K累计Token、16次含摘要请求、900秒、原模型与隐藏答案边界不变。
新候选的离线通过不等于质量提升；没有新完整官方评分前，实际最新结果仍为v21的4/25。

本增量最终专项400项通过；扩大2768项为2763通过、1跳过、4项原有重试失败，
不宣称全套通过。554个源码文件Mypy、改动范围Ruff、原契约生成检查和文档门禁通过。
初始取消负控误将正式`cancelled`错误期望为空，已按既有取消契约修正并复验；原失败日志保留。
宿主3次直连认证目录查询均200（推理请求0），25个Profile与原冻结映射相同；
这不证明长流稳定、容器业务健康或编码质量提高。

新[开发集v22计划](../../benchmarks/swebench/verified-25-v22/plan.json)及
[前置检查](../../benchmarks/swebench/verified-25-v22/preflight.json)冻结上述v4候选，
最多分配原100元周期剩余额度12.3361元，每个下一Case仍先覆盖4.947456元最坏情况。
资金不足在下一请求前停止，未尝试项不补零、不拼接历史补丁；部分运行不能产生完整25项官方成绩。

### v22部分实跑：零摘要是负面证据，不以追加预算重复同一候选

[原生执行摘要](../../benchmarks/swebench/verified-25-v22/execution-summary.json)记录16项尝试、
9项未尝试：14项预算失败、1项已计费输出契约失败、1项自主工具闭环；16项中有6个非空补丁。
96次原生已结算请求中**摘要请求为0**，不能声称v4已改善窗口或质量。本轮新增已知费用上界
7.846068元、未决预留0；原100元周期下一Case最坏准入不足，在第17项请求前停止。
没有完整predictions或官方评分，不能将部分结果填零为完整25项，也不能重试终态Case、拼接旧补丁。
最近完整官方结果仍是v21 **4/25**，最佳完整轮次5/25，目标22/25未达成。

[诊断摘要](../../benchmarks/swebench/verified-25-v22/diagnostic-summary.json)复用正式认证历史carrier，
对16项的110个原生准备前缀进行当前源码/Schema的反事实规划，云请求0：61个保留下限拒绝、
33个未达到摊销、15个无法完整预付、1个无压力候选，准入0。该实验使用当前项目Source及同长度
工具版本摘要，**不是历史原请求的精确重建或新质量评分**；它证明拒绝链需要继续研究，而不证明
缩减保留组、解除预算或更改估算比例即可改善质量。原生SQLite主文件及CaseState字节核验不变。
初始诊断误用了普通events读取，因可选WAL消失而失败，原日志保留；复验正式Reader观察到一项
WAL从缺失变成空文件，其余空WAL不变，不将主文件不变夸大为所有文件不变。

用户随后明确重置为200元新周期，旧费用与全部未决预留仍保留，不计入新周期。新增付费请求
从新周期逐笔预留、结算，不修改本轮冻结费用上限或宣称原v22已经恢复/完成。
产品默认仍关闭压力提前摘要；先整改共性预算与工具交互根因，再冻结新候选验证。

### 原生测试入口v6：仓库家族适配，而非Case专用修补

**背景。** v22的7次公开测试调用中，3次是实际源码断言失败、1次通过，另3次不能作为代码失败
使用：Requests出现递归httpbin fixture依赖，2次Django在禁用IPC的容器中初始化共享内存信号量
失败。[诊断摘要](../../benchmarks/swebench/verified-25-v22/diagnostic-summary.json)保留原件摘要；
独立只读镜像导入确认pytest_httpbin、httpbin、werkzeug均不存在，未下载、安装或修改原镜像。
因此原基础设施门槛仍OPEN，不能因process_nonzero_exit就将所有失败归给模型补丁。

**目标与实现。** [`public_test_profile.py`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/public_test_profile.py)
新增`swebench-public-tests-v6`：Django家族通过固定Python入口把通用测试路径/节点转换为原生模块
标签，插入原tests导入根，始终`--parallel=1`调用原runtests.py，并保留原退出码。首次仅增加串行
参数的诊断仍因路径标签未安装测试App而失败；该失败保留，整改覆盖入口语义而不是隐藏错误。

```text
固定Profile与完整摘要 → 原有有界选择器校验 → Django路径/节点转换为模块标签
→ 标签逐段标识符校验 → 固定原生串行入口 → 原退出码/双流归档 → Agent按原预算观察结果
```

例：`tests/feature/tests.py::Tests::test_case`转换为`feature.tests.Tests.test_case`；已有原生点分标签
保持不变。非法或空标签在加载runner前拒绝，不猜测测试、不替换为成功、不排除失败测试。
没有Case ID分支、隐藏测试或答案；pytest和SymPy参数未修改。断网、只读工作区、非root、禁用IPC、
CPU/内存/进程/期限限制保持不变，不为并行测试开放权限。

**兼容及证据。** 版本化校验按原Profile.version选择精确参数；既有v5配置、摘要和执行指纹不变，
不静默升级或重跑旧Case，新生成Profile为v6并进入新执行配置指纹。
[测试入口回归](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/tests/evals/swebench/test_public_test_profile.py)覆盖路径/节点/原生标签、非法标签、
原退出码、原导入路径、旧v5不升级、跨版本参数与未知版本拒绝。SWE-bench专项352项通过，
554个源码文件Mypy及公共Schema检查通过；这不覆盖已保留的全仓库历史重试失败。

宿主只读诊断在原镜像和原公开选择器上完成56个实际测试，2项跳过、11项源码运行错误，
原共享内存和测试App导入失败消失。**该诊断不是Agent自主复验或官方评分，也不是测试通过**；
保留原退出码1和全部失败，原Session、CaseState和目标源码摘要核验不变。
Requests的缺失测试依赖尚未整改，摘要零准入和编码质量差距也未解决，不能据此启动无差别付费重跑
或标记22/25、基础设施0或生产质量达标。

额外扩大集因选入大量不相关Git/平台测试而受控中止：已观察2835项，其中2692通过、143失败，
并非完整结果或全绿。最先两项失败在原8f09f83b源码上独立复现，均是本机Git不接受`--object-format`；其余141项失败未据此批量归因，
原日志保留。针对本增量的Process Profile/目录/Codec消费者34项另行通过，不以缩小范围掩盖扩大集
失败。后续验证先界定关联范围与规模，避免用无关大集反复阻塞编码质量整改。

### v25候选：有界摘要容量与原生pytest上下文

**需求与根因。** 原v22零摘要准入保留。110个认证历史前缀的只读反事实规划显示，
按整段历史分配摘要容量会把必须保留的用户/近期组也计入容量基数，阻塞较小可压缩前缀。
最多三个容量候选使8个前缀可准入，涉及6项Case；这是纯规划诊断，不是原请求复原、费用节约或质量评分。

**领域与执行契约。** [`pressure_policies`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/turn_budget_compaction.py)
先试原容量，再试不超过原上限的512/256输出Token容量；摘要Item完整封装仍计入reserve。
[`_budget_plan`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/model_history_runtime.py)只准备一次Context与可见目录快照，
对每个容量执行原Planner及完整预付，首个有效Plan才进入摘要账本：

```text
原剩余额度/可见目录/Context → 原容量Plan → 保留完整组 → 摊销与完整预付
  ├─有效：唯一摘要请求 → 原身份/Usage/长度校验 → 原窗口发布 → 漂移核验 → 下一主请求
  └─不可准入：较小纯候选（最多两个）；取消/非法历史直接失败，不退化授权
```

原Pin、近期至少两个完整组、50K累计Token、16次请求（含摘要）、900秒和无重试不变。
所有候选失败时零摘要请求；截断摘要不得发布或自动改用另一容量重试。实验开关仍默认关闭。
小容量可能遗漏调查事实或触发正常长度拒绝，这一质量风险只能由新真实评测判断。

**公开测试执行。** 依照冻结公开requirements-dev.txt补齐Requests测试依赖后，原v6入口运行88项通过，
但因cwd错误在相对文件读取处失败。Profile v7在只读仓库根运行，缓存和临时目录仍为/tmp，
原样保留`::`节点（原实现会扩大为整文件）；Django/SymPy入口、只读挂载、网络/IPC/权限不变。
v5/v6精确字节兼容，旧配置不重签，派生依赖镜像不覆盖官方原镜像；不修改测试或排除失败项目。
原全模块复验239通过、1 xfail、1失败：出站tarpit超时用例与断网边界不兼容，原失败保留，
不能宣称完整公开测试通过、Agent自主验证通过或基础设施清零。依赖准备成功标记曾因宿主引号错误
退出1，原日志保留，之后另用只读非root容器独立核验安装导入与实际测试，不改写首次失败。

**验证与新轮边界。** 838项相关回归、554个源码文件类型检查、Schema及变更文件Ruff通过，
覆盖纯候选去重、首选原容量、完整预付边界、取消/非法历史早停、SDK实际容量及事件重放；
既有全仓库扩大集失败仍未因此关闭。新[预注册计划](../../benchmarks/swebench/verified-25-v25/plan.json)
及[前置检查](../../benchmarks/swebench/verified-25-v25/preflight.json)冻结全新根和pass@1；
200元新周期内先分配124元最坏额度，旧费用/预留保留但不计入新周期，不恢复旧v22或拼接旧成功。
新轮真实Agent与官方评分完成前，Resolved仍以既有完整轮次为准，22/25目标未达标。

**完整实跑结论：NO_GO。** [原生执行摘要](../../benchmarks/swebench/verified-25-v25/execution-summary.json)
记录25项尝试、157次已结算模型请求（含9次成功摘要）、9项非空补丁、3项自主测试/交付闭环，
22项在保守输入准入处停止。[官方结果](../../benchmarks/swebench/verified-25-v25/official-summary.json)
为 **4/25（16%）**，空补丁16，9项补丁均成功应用，评测器错误0；3项模糊失败分别为
2项`missing_module`和1项`no_tests_collected`，不能用分类基础设施失败0宣告验收清零。
45件官方原件已核验，与完整prediction和新计划绑定，不拼接历史成功。

[认证终态诊断](../../benchmarks/swebench/verified-25-v25/diagnostic-summary.json)显示，22项失败均有
6302～17073个已知剩余Token，而且持久历史前缀全部保持一致；不能把主因笼统归为丢失前缀
或预算实耗已满。下一步求证实际出站封装锚点、通用增量读取/检索结果尺寸和阶段预算预告，
先负控和同源离线重建再冻结新轮，不降低50K、不以强迫过早修改制造非空补丁。
摘要容量准入确已进入真实链路，但Resolved没有提升，因此仍默认关闭，不重跑本轮终态。

本200元周期费用估算上界 **12.014808元**、未决预留0，结算后可用 **187.985192元**；
这是定价上界而非账单实扣。原124元运行预留已按原生用量结算，旧周期仍排除。

### v26候选：输入成本反馈与聚焦源码分页

**需求与求证。** 同源认证重建22项v25终态，逐项核对历史投影和持久Context指纹。
即使假设进程内封装证明可用，其下一请求输入上界仍全部超过已知余额；不据此宣称实际
封装缓存丢失。共性风险是新增源码/搜索结果及重复输入的增长，模型只看余额不能可靠预留收尾。
重建不发模型/工具请求、不保存出站正文、不读取黄金测试；原Session和CaseState摘要不变。

**契约与流程。** [Models](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/docs/modules/models.md#累计预算反馈)新增可选输入上界及已配置压缩时的
剩余请求事实；提示全文进入原准入。调用链为：

```text
原已知Usage/步骤账本 → 预付最长数字的请求说明 → 原wire/prefix估算
→ 原剩余输入+输出准入 → 填实际输入上界 → SDK → 原Usage/事件结算
```

[Tools](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/docs/modules/tools.md#当前源码读取显式utf-8分页不截断证据)新增独立ReadFileInputV2；
4096字节页保留完整行、续页和全文SHA-256，不省略原结果、修改旧事件或除以经验Token系数。
共享Coding指令v21与SWE-bench提示v6建议40～60行/4096字节、字面量检索、窄路径和10项命中；
缺证据可扩读，不按Case硬编码、不强迫补丁、不改变原测试/修复/审阅顺序。

**失败与兼容。** v1输入Schema/24 KiB默认页、原输出和无输入估算Provider保持旧行为。
无效容量在读取前拒绝；分页漂移、长行、扫描超限、取消/超时仍原错退出。新增提示不是
Token实际用量或费用授权，主请求/摘要合计16次、累计50K、900秒、无重试及权限边界不变。

**验证与放行范围。** 真实SDK分页/续页、持久重放、数字预付和摘要请求计数专项通过。
扩大相关集1721通过、4失败；这4项重试失败在未修改f817e1c0源码独立全部复现，记录保留，
不宣称全仓库全绿。Tools扩大集666通过、35跳过、4失败，均在本机Apple Git 2.24.3初始化
`--object-format`处退出129，未进入被改读取路径。554个源码文件类型检查及公共Schema一致性通过。
这些仅允许冻结新25项开发集；Resolved≥22/25、空补丁≤2及基础设施清零仍须新原生/官方证据。
实验性提前压缩仍默认关闭，不恢复旧v22或拼接历史成功。

**v26完整实跑：NO_GO。** [原生结果](../../benchmarks/swebench/verified-25-v26/execution-summary.json)
完成25项尝试，但0项自主闭环、3项非空补丁：14项预算拒绝、10项连接失败、1项已结算Provider契约失败。
39/41次源码页显式使用4096字节上限，27/65次搜索显式使用10项上限，能力已进入真实链路，
但不能据此认定质量提升。[官方评分](../../benchmarks/swebench/verified-25-v26/official-summary.json)
为2/25，空补丁22；3件原生报告均核验补丁成功应用，15件官方原件已验真，错误0。
仍有1项模糊失败，基础设施验收未关闭；不能将网络干扰剔除后拼接旧成功。

10笔连接失败的认证尝试均为`httpx_connect_failure`，未获得完整用量，已足额保留31.47456元，
不是限流证据或实扣账单。后续3次生产直连的只读models查询均成功，只证明查询连通，
不证明推理稳定、历史费用为零或允许重跑原终态。[终态行为诊断](../../benchmarks/swebench/verified-25-v26/diagnostic-summary.json)
显示健康请求仍在调查和重复输入上耗尽额度；下一步研究源码定位效率与输入增长，不再单凭提示词盲重跑。
本200元周期累计计价上界19.905864元、未决预留31.47456元，可用148.619576元；旧周期继续排除。
磁盘剩余约25.8 GiB，10 GiB硬门保留，没有删除业务数据、旧评测原件或重启Docker。

## v27候选：已知文件的唯一锚点源码页

v26同源终态诊断：65次grep中58成功、3参数错误、4扫描超限、11零命中，4次重复查询，
没有正则误用证据。4次超限只读复现均在内容扫描超过16 MiB，目录枚举正常；
因此不实施无证据的目录剪枝、不放宽扫描上限。

已知文件的定位与完整摘要原来需要grep→read_file两步。新增read_file输入v3的唯一字面
锚点，完整有界扫描→定位整行页→保持原始全文件摘要与稳定观察；不存在／重名／
不可见时显式失败。它不是AST解释器或Case专用定位器，原v1/v2合同逐字保留。
详细字段、错误、源码与测试统一见[Tools合同](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/docs/modules/tools.md#唯一锚点源码页输入v3)。

只读宿主诊断将旧30次已知文件查询输入新合同：15成功、12歧义、3未找到，覆盖9个Case；
这不是自主运行或质量分数。46项聚焦回归通过（含两个真实SDK适配器、审批、恢复、
SQLite重放），扩大回归638通过／35跳过／4旧Git环境失败；mypy 554源文件、Schema及Ruff通过。
原retry及官方基础设施门禁仍开放。原失败日志和费用预留保留，没有静默清零。

[新25项开发集计划](../../benchmarks/swebench/verified-25-v27/plan.json)与
[预检](../../benchmarks/swebench/verified-25-v27/preflight.json)冻结新源码；
保持50K/16次（含摘要）、900秒、原顺序／模型／Profile、无重试、10 GiB磁盘余量。
预算沿用200元周期，启动前另预付124元最坏情况；旧未决仍足额保留，新增未决冻结对应
Case后继续独立Case，不伪造实扣、不合并旧成功。当前仍须完整真实执行及官方评测验证收益。

### v27完整实跑结果：NO_GO

25/25完成尝试，官方独立重导入验证30项原生文件：
[Resolved 3/25、空补丁19](../../benchmarks/swebench/verified-25-v27/official-summary.json)，
6项原生Patch报告均应用成功；错误0，但3项模糊失败使基础设施验收仍OPEN。
[同源终态诊断](../../benchmarks/swebench/verified-25-v27/diagnostic-summary.json)：
24项budget_exceeded、1项自主闭环完成；传输与Provider输出契约失败0，6次摘要。
实际69次read_file（35次指定anchor、29次成功）、88次grep、12次Patch调用、4次测试、1次Review；
17次参数失败中9次grep context_lines超3、6次Patch files为字符串，不能自动转换成写入意图。
新能力已实际使用，但尚未证明质量收益；不得以v26受传输故障影响的2/25宣称因果提升，v25仍为4/25。

本轮费用估算上界12.994656元，新增未决预留0；200元周期累计估算上界32.900520元、
旧未决预留31.474560元、可用135.624920元，均非实扣账单。磁盘仍约22 GiB、未停止或删除业务容器。
接下来先整改重复输入开销／闭环余量与通用参数约束问题；不盲目重复本候选、不扩大50K/16次、
不重试终态Case，不合并旧成功。22/25目标及全新泛化集验收未完成。

### 后续只读求证与任务包装收敛

[只读输入诊断](../../benchmarks/swebench/verified-25-v27/post-run-input-diagnostic.json)
重建180个请求位置，历史及Context指纹均匹配，原数据库和Case状态摘要不变，模型／工具请求0。
规划改用出站字节上界的假设被否定：固定保守估算反而增加257～1916，摘要候选无一更便宜，
24个预算失败末次位置仍无解锁候选。这不是实际Token测量；不更改原预算、保留组、摘要预付或摊销准入。

已实施提示v8：[`build_swebench_agent_prompt`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/agent_execution.py)
只持有公开任务、完整问题原文、测试目标选择及评测隔离约束；通用读取、Patch、验证、
修复和Review规则继续由原[共享Runtime Context](../../src/harnessix/product_config/agent_context.py)
持有，动态预算事实仍来自Provider的`budget_instruction`。固定前言1954→633字节；上述180个
出站映射每次减少1321字节。这是UTF-8字节，不是实际Token、闭环收益或成绩。

原公开字段投影、审批、取消／超时、未知效果、模型／工具、50K/16次均不变；v8进入Turn请求
身份，旧提示终态不得被新版本恢复或重跑。聚焦46项及扩大588项离线回归均通过，含问题原文
不截断／不规范化、隐藏字段隔离、真实Context装配、旧提示恢复负控及原预算／压缩／工具视图。
上述字节诊断没有付费请求；原3/25仍是最新正式成绩。

### 独立三项配对预算诊断（非正式成绩）

[冻结范围](../../benchmarks/swebench/verified-25-budget-sensitivity-v28/preregistration.json)
固定取原顺序前三项，各以全新目录和会话执行50K/16次与100K/24次，共六次；只改变
任务Token／步骤上限。两组共享源码`e82c69f`、提示v8、qwen3.8-max、完整问题原文、
base commit、工具和镜像；900秒、摘要计费、隔离／审批和无重试规则不变。
不拿旧提示v7的成绩充当同源对照。当前200元周期先预付42元上界，旧未决预留不撤销。
本实验只观察预算耗尽位置、Patch、公开测试和Review闭环；三组pass@1不能证明统计显著性，
也不替代25项官方评分或全新泛化集。正式22/25门槛和50K/16次口径不变。

[完整诊断结果](../../benchmarks/swebench/verified-25-budget-sensitivity-v28/result-summary.json)
已对六个新原生Turn独立认证复核：两组均0/3自主闭环、非空Patch 0/3，全部为
`budget_exceeded`，没有测试或Review调用。50K组主请求6/6/8次，100K组13/12/14次；
源码读取／搜索20→39次，累计输入121,659→279,601 Token，仍未转入修改。
100K组不是解决质量问题的有效候选；这三组pass@1不能证明所有任务均与预算无关。
正式成绩仍是v27的3/25，未把诊断失败／成功填入原25项，也未执行剩余22项。

本实验成本估算上界5.073024元、新增未决预留0；启动时42元预付已按原生请求结算。
当前200元周期已知上界37.973544、旧未决预留31.474560、可用130.551896元，均非实际账单。
运行后磁盘约13 GiB，未触发10 GiB保护线，不清理其他项目或业务容器。

只读调用核查还观察到：一项50K任务将多行文本作为`read_file.anchor`，被正式契约拒绝
后又重复两次；错误反馈只给字段清单，未指出单行约束。100K组另有一次超范围grep及
一次错误字面锚点。下一步优先核对Schema与实际约束一致性、可安全修正的反馈及有效
调查进展，而不是继续加预算／整轮盲跑；任何改动仍须新源码和新目录验证，不改写本实验。

### v29三项原预算源码候选：NO_GO

共享源码`e92c038e`补齐[注册约束反馈](m09-r3-safe-tool-argument-feedback.md#9-注册跨字段约束反馈唯一锚点输入)
并允许有Profile的post-patch-only调查阶段诚实结束，修改后强制测试与Review不变；没有补丁的
正常Turn结束仍判未解决。它不自动修正参数，不以调查次数逼迫Patch，不增加任务预算。

[预注册](../../benchmarks/swebench/verified-25-prefix3-v29/preregistration.json)只执行原顺序前三项：
50K/16次、900秒、提示v8、原模型/工具/Profile、无重试及10 GiB磁盘硬门不变。
[独立原生复核结果](../../benchmarks/swebench/verified-25-prefix3-v29/result-summary.json)
认证三份原Turn，并核对六份Session/Case状态前后摘要、请求身份、预算、费用和补丁。
3/3仍`budget_exceeded`、空补丁3、自主闭环0；未调用公开测试或Review。
22项未执行、原Suite仍running，没有生成完整25项predictions或官方评分，不拼接旧成功。
两项源码修复同时启用，不能作单因素归因或宣称统计显著性；最新正式成绩仍v27的3/25。

本候选费用估算上界1.608180元、新增未决0。200元周期累计已知上界39.581724元、旧未决
31.474560元、可用128.943716元，均非实扣账单。最终关联扩大回归1092通过／35跳过，
554源文件Mypy、冻结Schema与Ruff通过；全局可读性旧基线FAIL保留，未改基线为通过。
下一步聚焦模型规划与有效调查进展，不重复全25项盲跑；任何模型模式诊断都独立预注册，
不得静默修改主评测的非思考条件、累计Token或费用边界。

### 独立有界思考配置配对诊断（非正式成绩）

v29真实调用仍反复调查及提交已知非法参数；不能据此直接归因模型缺少思考能力。新增**独立v5**
以检验有界思考配置整体，不修改原主评测的非思考模型条件。
[`SweBenchThinkingAgentRunConfig`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_config.py)保留原隔离、
逐Case预付与压力压缩，显式思考上限1024、整体输出4096，使用`max_completion_tokens`。
配置、模式参数、价格模式及执行指纹必须一致；旧三版序列化字节回归不变，CLI默认仍非思考。

[`_next_case_reserve`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/execution.py)和完整轮次费用上界同时覆盖
官方10 Token输出容差：v5下一Case4.948176元（已知1.800360＋未决3.147816），
25项全轮123.704400元。只覆盖最后请求的计价尾差，不扩大任务50K硬预算；原版本容差0、费用公式不变。
公开字段、原Problem全文、审批、工具、Profile、模型地域和无重试仍沿原流程。

[预注册](../../benchmarks/swebench/verified-25-thinking-sensitivity-v30/preregistration.json)
在同一源码`a3a4ed00`固定前三项、原顺序、相同任务与50K/16次，交错执行非思考与有界思考两组，
共6次pass@1；各Case全新目录，不恢复终态。900秒、推理与摘要全计费、10 GiB保护线不变。
只改变预注册声明的模式配置及必要价格/容差身份；不是纯单参数消融，不证明统计显著性。
200元周期先预付36元、旧31.474560元未决保留；新未决立即停止该诊断，不自动重试。
预检必须核对脚本、源码、计划和配置哈希及费用负控，未执行的22项保持ready，不能写完整predictions。

配置及SDK聚焦回归通过；扩大回归1738通过／4项既有重试预期失败，在修改前独立快照同样失败，
未豁免为全绿。Mypy 554源文件、Schema与Ruff通过。首次真实诊断已经完成原生认证（结果如下）；
最新正式成绩保留3/25，不将离线接线、模式切换或诊断结果换算成25项成绩。


[配对诊断结果](../../benchmarks/swebench/verified-25-thinking-sensitivity-v30/result-summary.json)
已独立认证6个Turn及12份原生Session/Case状态，前后SHA、请求身份、原预算、费用及补丁匹配：

| 配置 | 自主闭环 | 非空Patch | 输入Token | 输出Token（含推理） | 报告的推理子项 | 估算费用上界 |
|---|---:|---:|---:|---:|---:|---:|
| 非思考 | 0/3 | 0/3 | 124601 | 1839 | 0 | 1.561416元 |
| 有界思考 | 0/3 | 1/3 | 111613 | 2530 | 1167 | 1.430436元 |

六项均`budget_exceeded`，没有传输／Provider格式故障或摘要调用；两组均未执行公开测试及Review。
思考组第三项成功事务写入Patch，但在后继模型请求准入前停止，不能据非空Patch称自主交付。
该Turn已知累计40492 Token，仍剩9508；末次已准备历史视图仍为全内联、工具结果合计18362 UTF-8字节。
这些字节不等同于实际Token，也不能据剩余额度推断未发送请求一定应被准入。
三项对照尚不支持推广思考模式或完整质量重跑；两组各22项未触碰，未生成全25项predictions。

本实验估算费用上界2.991852元、新增未决0；36元预付按原生用量结算，旧预留不撤销。
200元周期累计已知上界42.573576元、旧未决31.474560元、可用125.951864元，均非实扣账单。
结束后磁盘约11.5 GiB，10 GiB运行前及运行中保护始终启用，未删除其他项目或业务数据。
下一步优先核对搜索结果密度／历史占用、有效调查进展及修改后闭环余量；复用现有Artifact和模型历史视图，
不绕过原来源、批准、完整测试与Review，不靠强制Patch、提高预算或拼接旧成功制造成绩。

### 后续只读密度核查：否定两项未经证明的优化

[搜索密度统计](../../benchmarks/swebench/verified-25-v27/post-run-search-density.json)
认证完整25项终态并核对50份Session／Case状态文件前后摘要，模型与工具请求0。
工具结果共356374 UTF-8字节：源码页178052、grep 164662，其余为修改／测试／Review结果。
78个成功grep无一超过默认64 KiB单结果视图上限；不能据此降低全局上限，特别是源码页
没有同等的完整Artifact替换契约。

按文件与revision无损分组的离线反事实仅净省9084字节（5.657%），60/78项反而更大；
重复context文本仅781字节。相同行号的合法截断预览还可能不同，不能直接合并。
因此**不实施搜索分组契约升级**。这些是结构字节，不是实际Token、累计重发收益或新成绩。

[六项同源请求封装核查](../../benchmarks/swebench/verified-25-thinking-sensitivity-v30/wrapper-input-diagnostic.json)
认证12份原生文件未变化，重建38个请求位置，历史与Context指纹全部匹配。
其中31个位置工具目录不变、32个位置指令不变；既有
[`CompletedChatInput`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/models/_chat_input_anchor.py)已对成功连续请求证明并扣除
不变封装的**新增准入估算**，实际Provider仍会计费重复输入。不能把这两者混淆，继续未经证明地
减费用或降低准入上界。改写、失败、重启与目录变化仍须保守核验。

思考组已写入Patch的第三项，后继验证请求保守输入上界15061，任务剩余9508；
没有可预付输出而停止。这里没有实测后继用量，不能声称“尚有余额就应放行”。下一步需改善
有效调查进展及整个修改／验证／Review闭环开销，而不是继续加预算或盲跑同候选。

101项原有预算／模型历史视图关联回归全部通过，没有据此宣布新的质量成绩；产品源码未修改。

2026-10-13本轮只读核查时，磁盘从约5.9降至3.5 GiB，付费与大容量评测暂停；明确可再生旧缓存
仅约64 MiB，不足以补齐10 GiB保护线。业务容器、源码和评测证据均未删除。200元周期可用
125.951864元、旧未决31.474560元保留，本轮新增付费0；当前资源问题是磁盘，不是资金。

### 原生规划控制候选：默认关闭，真实质量未验收

**背景与取舍。** 三项配对诊断中，预算增加仅延长了调查，没有产生Patch；已有
`PlanContent`/`PlanStep`和UI投影却没有模型可调用的Runtime生产者。本增量复用这些契约，
增加短计划控制，不新增调度框架，不按调查次数强迫盲写，也不把模型自报当作任务完成。
本机Codex源码`a0dcfe2a`的`codex-rs/core/src/tools/handlers/plan.rs`展示了内置清单工具、
独立计划事件和短确认的分工；这里借鉴该边界，自行补齐Harnessix的原子持久化及恢复。

**当前范围。** `AgentRuntime(enable_planning=False)`与共享产品Context默认关闭；仅显式
启用的Runtime及SWE私有v6配置可以使用。没有改默认CLI/SDK产品入口，没有生产质量通过
声明；正式50K/16次/900秒、原模型、公开测试、审批、取消、无重试和22/25目标不变。

| 源码／数据 | 职责及关键边界 |
| --- | --- |
| [`UpdatePlanInput`、`planning_tool_descriptor`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/planning.py) | `update_plan` v1：1～8个唯一`step_id`，最多一个`in_progress`；沿用`PlanStep`三种状态。整个参数JSON最多4096 UTF-8字节，禁止额外身份字段、NUL、非有限数及错误编码 |
| [`execute_plan_update`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/planning.py) | 最后一个待结算调用才可发布Plan；无效参数／非末尾调用只产生安全配对失败。Plan与结果的UUID由原`call_id`确定，`supersedes`由宿主取最新已完成计划，不由模型指定 |
| [`AgentRuntime._execute_calls`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/runtime.py) | 原工具契约核验后执行控制工具。它不进入Workspace执行器、不授予文件权限、不并行；仍占原模型步骤和每步工具数量额度 |
| [`CodingWorkflowToolView`](../../src/harnessix/product_config/coding_tool_view.py) | 只在调查／确定测试失败后的修复窗口开放。pre-edit baseline首次调用仍最后；强制Patch／Profile／Review及失败空目录不开放计划。已有单Profile分支按阶段拆分，保持原默认选择结果 |
| [`build_product_agent_context`](../../src/harnessix/product_config/agent_context.py) | 可选独立`harnessix.coding-planning/v1`片段；原指令v22正文不变。要求记录事实、简短、同响应末尾更新，不能仅为重述计划花请求 |
| [`planning_history_anchors`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/planning.py) | 最新Plan必须与原调用的版本、fingerprint、确定身份、步骤和完整确认输出一致。只固定原调用所属完整工具组，不向模型重复注入Plan正文；人工旧Plan不追补规则 |
| [`SweBenchPlanningAgentRunConfig`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_config.py) | 独立v6配置含`planning_policy=native-model-plan`，固定非思考、故障隔离和压力压缩；旧v2～v5序列化及默认行为不变。10 Token容差只进入费用上界，不增加任务额度 |

```mermaid
sequenceDiagram
    participant M as 模型
    participant R as Agent Runtime
    participant P as 公开保护
    participant S as Session
    M->>R: 其他工具 + 末尾update_plan
    R->>R: 先结算其他工具；解析计划并取Thread锁
    R->>R: 核对原pending、取消、期限、Token及规范化输出尺寸
    R->>P: 扫描实际Result/State/Plan完整批次
    P-->>R: 允许或固定安全失败
    R->>R: 提交前再次检查取消、期限及Token
    R->>S: 一次CAS追加Result、PREPARING_CONTEXT及Plan
    S-->>R: 原子提交后的状态
    R-->>M: 原调用参数和短确认，继续原工作流
```

**核心流程与失败语义。**

```text
解析有限且有界的steps
在原Thread锁内验证当前待结算调用
若无效或非末尾：构造固定tool_invalid_arguments结果，不产生Plan
否则：构造短确认和宿主拥有身份／版本链的Plan；核对两种正文输出上限
扫描将实际发布的全部事件；再次核对取消／期限／Token
一次CAS追加结果、状态和计划；提交后故障不得重复发布计划
```

规范化Plan可能比省略默认字段的输入更长，因此输入4096字节不替代原
`max_output_chars`。公开保护拒绝、超时、Token耗尽或提交前崩溃均不产生新Plan；
Runtime沿原失败结算配对调用。SQLite提交后崩溃保留同一批事实，重开不重执行。
确认只含`plan_item_id`、`step_count`、`self_reported=true`，不复述步骤正文。
`completed`只表达模型意见，不能代替Patch、Profile成功、Review或官方Resolved。

正常、Provider已记账的context overflow及压力压缩均传入原生计划Anchor；
压缩必须保留配对完整组，无法在原预算内保留时拒绝候选，不删Pin或扩预算。
连续窗口及重放使用已持久化的Anchor与原事实；旧窗口不被新规则静默改写。
固定整个调用组可能增加保留成本，原生规划是否有效须真实对照，不能从回放绿灯推断。

**测试及当前结论。** 新增聚焦107项通过，包含输入／输出／公开保护负控、末尾规则、
SQLite真实进程崩溃、取消／期限、SDK线协议、正式SWE装配、旧配置字节兼容、正常／反应式／
压力压缩与连续窗口重放。SWE装配测试只替代模型网络与容器环境探测，不执行真实Profile，
不能当作Docker或编码质量验收。相关扩大回归仍保留四项既有未知用量重试失败，未放开重试
或隐藏失败；完整结果见本地`v32-planning-expanded-final.xml`。

Ruff、555源文件Mypy、冻结Schema和Secret扫描通过。全局可读性旧门禁仍FAIL，
Runtime既有热点有本增量接线增长，未重设基线为通过；新规划模块及拆分后的视图／工厂没有
新增超大或高复杂度符号。没有新增ADR，设计与证据统一维护本节。

本轮无付费请求、无容器变更；磁盘不足10 GiB时禁止新的付费Case。空间恢复后才冻结同源、
新目录、小范围配对验证：仅改变规划策略及其工具／Context，保持原模型和50K/16次边界，
不选成功项、不拼接历史、不注入隐藏测试。候选无收益或多占预算则回退，不继续盲跑25项。
最新完整官方成绩仍v27的3/25；本增量没有新正式分数或泛化结论。

### v32原生规划同源配对实跑：NO_GO，不推广

[预注册](../../benchmarks/swebench/verified-25-planning-v32/preregistration.json)固定原顺序前三项，
在源码`ed6c0e4d`上交错执行baseline／planning两组，共6个新Turn。两组问题、模型、
非思考配置、50K/16次/900秒、公开Profile与无重试规则相同；只改变原生规划策略及其工具／
Context。任务Plan摘要相同，Session请求和费用记录按独立`execution_fingerprint`区分，
不修改选择Salt制造身份。v6的10 Token费用容差不增加任务额度。

Docker原VM停止后残留Backend不能响应，官方CLI启动／重启未能恢复；在核验VM进程不存在
后回收残留Backend并冷启动。三个正式Profile的[能力预检](../../benchmarks/swebench/verified-25-planning-v32/host-preflight.json)
通过，6个新工作区的[只读容器直接读取](../../benchmarks/swebench/verified-25-planning-v32/workspace-visibility-preflight.json)
与宿主SHA匹配。这不是公开测试或编码质量通过。另有4个既有业务容器进入重启循环，
不得把Engine恢复写成业务恢复；本轮未修改其配置或删除镜像、卷、数据库。

[独立原生复核](../../benchmarks/swebench/verified-25-planning-v32/result-summary.json)
认证6个原Turn及12份Session／Case状态，验证原请求身份、预算、补丁、费用及文件前后SHA：

| 组 | 自主闭环 | 非空Patch | 输入Token | 输出Token | 原生Plan／update_plan调用 | 估算费用上界 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| baseline | 0/3 | 0/3 | 133348 | 2403 | 0／0 | 1.686684元 |
| planning | 0/3 | 0/3 | 127477 | 1130 | 0／0 | 1.570404元 |

baseline两项预算耗尽、一项已计费响应契约失败；planning三项预算耗尽。两组均未调用测试
或Review。[只读请求重建](../../benchmarks/swebench/verified-25-planning-v32/input-summary.json)
核对44个历史／指令指纹匹配位置、39次已计费请求；planning的22个位置（19次实际请求）
均有规划工具，但模型没有采用，不能据此称规划算法已被真实检验或有泛化收益。
baseline末次输出124 Token与保守准入上限相同，存在输出裁断风险；未持久原finish_reason，
不据此认定响应失败唯一根因。UTF-8结构字节与未发送请求上界不冒充实测Token。

后续无损Schema核查：正式调查目录已由既有Provider投影从7001降到6318 UTF-8字节；
可额外删除的纯注解为0，不新增收益仅42字节的名称前缀微优化。官方DashScope SDK源码
[`get_tokenizer`](https://github.com/dashscope/dashscope-sdk-python/blob/main/dashscope/tokenizers/tokenizer.py)
将所有`qwen*`映射到同一词表，编码还有NFC归一化；尚无固定模型快照及Chat工具封装的
精确性证明，不用该近似结果降低硬输入上界，也未安装或据其发起新请求。

本轮估算费用上界3.257088元、新未决0；36元预付按原生证据结算。同Plan／不同执行指纹的
重复费用预付负控已拒绝，账本SHA不变。200元周期已知上界45.830664元、旧未决预留
31.474560元、可用122.694776元，均非实扣账单。每组其余22项未执行，没有完整25项
predictions或官方评分，不拼接旧成功。保持规划默认关闭，不继续同候选全25项盲跑；
下一步聚焦调查到修改／测试闭环的有效进展与整条请求预算，不用更多功能代替质量证据。

空间治理已按用户授权回收约3.22 GiB对象，其中78个旧计划未执行工作区永久退役，并验证
旧入口拒绝静默重建；费用、状态、报告及已执行证据保留。本次只准备实际诊断的6个工作区，
没有预建两组其余44项。当时正式Suite仍整批预建且无自动回收机制；下文生命周期整改已补齐实现，并按授权退役七轮已闭合工作区。
10 GiB运行前／运行中保护保留，已执行工作区归档解耦前不自动删除。最新官方成绩仍3/25。

## 搜索快照候选：同次观察摘要，默认关闭

### 问题与决策

v27原生只读复核认证50份Session／Case文件，SHA前后不变：69次读取中47次前置搜索命中
同文件，47次revision一致、39次读取包含命中行、31次紧接搜索。它证明存在可组合的观察链，
不证明全部读取冗余，更不证明补齐SHA就能解决任务。原搜索已经完整读取合法UTF-8文件，
但只返回片段和revision，模型即使源码证据足够仍不能直接满足Patch完整SHA前置条件。
因此复用同次观察，显式增加摘要；不鼓励跳过必要阅读、不猜SHA、不强迫模型提前修改。

### 契约与调用链

`SweBenchSearchSnapshotAgentRunConfig(v7) → _open_case_turn → run_swebench_agent_case →
CodingToolRuntime(enable_grep_snapshots=True) → GrepSnapshotInput → grep_line_matches →
GrepSnapshotOutput → Scoped Artifact/Session → SDK → 原Patch Gateway`。

| 字段/对象 | 语义与边界 |
|---|---|
| `GrepSnapshotInput` | 默认10项、双侧2行；显式值仍遵守1～200项、0～3行 |
| `content_sha256` | 同次完整原始文件字节的SHA-256，不是片段、页、revision或归档正文SHA |
| `file_bytes` | 该文件原始字节数，原2 MiB单文件上限不变 |
| `revision` | 原观察身份；不得作为Patch内容前置摘要 |
| `spec_version` | 独立`harnessix.grep-snapshot/v1`，同文件多命中必须具有一致身份/SHA/字节数 |
| `scan_complete/truncated/stats` | 搜索结果完整性；片段截断不使合法文件的完整SHA失效，缺口仍显式报告 |
| `ArtifactRef.complete/sha256` | 完整命中记录流及其JSONL SHA，不能冒充完整源码或文件SHA |

源码：[合同](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/tools/search_contracts.py)、
[POSIX搜索](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/tools/search.py)、[原生端复用](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/tools/windows_search.py)、
[宿主绑定](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/tools/runtime.py)、[纯合同目录](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/tools/read_catalog.py)、[历史省略](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/context/tool_result_view.py)、
[独立Context片段](../../src/harnessix/product_config/agent_context.py)、
[封闭SWE配置](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_config.py)及
[正式装配](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/agent_execution.py)。

核心流程伪代码：打开已授权文件 → 同FD读取前后身份核验 → 严格解码 → 从同份原始内容计算SHA
→ 生成有界片段和摘要记录 → 原上限控制预览／完整归档 → 原事务发布 → 下一模型请求。
POSIX严格UTF-8重新编码不改变BOM、CRLF或Unicode；原生端直接使用原Observation.content，
均不为摘要再次读取。模型证据充分时可把SHA用于既有replace/delete前置条件；证据不足仍扩读。

### 失败、恢复、兼容与验收

取消与期限在读取、摘要和行生成边界核验；文件漂移明确失败，不输出混合快照。权限、链接、
二进制、非法UTF-8、长行缺口、16 MiB累计扫描、24 KiB预览和归档上限保持原边界。
观察后文件改变仍由Patch前置条件拒绝，快照不是锁或授权。Scoped Artifact归属及原Session
事务重放不变；省略matches只保留元数据和可认证Artifact，不改原事实，旧冻结决定不重新裁剪。

默认`grep`2.x和三个旧Schema原样保留；显式3.x拥有独立合同指纹，旧待执行调用不能静默升级。
新增快照Schema单独导出。v7只启用隔离／压力压缩与快照，拒绝叠加规划／思考；模型、50K/16次、
900秒、费用算法、Profile和无重试均不变，默认产品入口不启用。

[真实字节/负控](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/tests/tools/test_grep_snapshots.py)、
[原生适配一致性](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/tests/tools/test_windows_grep_snapshots.py)、
[归档归属/省略/重放](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/tests/tools/test_grep_snapshot_runtime.py)、
[原Gateway审批与漂移拒绝](../../tests/product_config/test_grep_snapshot_patch.py)、
[配置兼容](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/tests/evals/swebench/test_search_snapshot_run_config.py)及
[真实SDK/认证Owner装配](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/tests/evals/swebench/test_search_snapshot_agent_execution.py)
构成离线门禁，不是自主编码能力证据。扩展归档回归同时纠正已落后于原生规划v21的旧版本断言，
未改变事件生成或重放格式。

真实验证预注册采用同源码、同模型、原顺序前三项、独立新目录的baseline／snapshot配对，
只改变搜索策略及独立提示片段；不读隐藏测试或Gold、不按Case定制代码，不拼接历史成功。
先检查正式Profile、容器直接读取、至少10 GiB余量和200元周期足额预付。任一新未决或非质量
失败停止本诊断且保留费用证据；只有原生闭环/补丁/公开测试/Review改善才考虑完整25项复验。
当前仍为候选，官方成绩保持3/25；全新泛化集尚未执行。

离线最终目录接线回归461项通过；扩展回归2002项通过、36项平台跳过、24项失败。
24项已在提交前6090f8c3源码独立复现：4项Apple Git不支持object-format、14项旧事件版本断言、
4项旧Artifact迁移夹具、2项全文替换被安全规则拒绝。失败记录保留，不冒充全仓绿灯。
目录/合同组装从640行Runtime移入295行纯目录模块，Runtime降为377行；旧默认四工具描述符
逐字一致，无重复实现。全仓可读性策略仍有历史债务及Runtime类增加3行、执行入口增加1行，
未放宽策略。源码类型检查、变更Ruff、Schema及文档门禁和仓库Secret扫描分别记录。
本机余量降至约6 GiB，低于10 GiB保护线，真实配对尚未准备或计费，不能报质量收益。

### 后续闭环整改：可选预测试，不恢复强制首轮baseline

源码研究确认，首补丁前隐藏Profile来自`CodingWorkflowToolView`，不是执行器要求已有修改。
现有固定公开Profile支持显式存在的公开测试路径或原生label；空selectors依赖变化推断，
未修改时不保证有目标。下一候选应允许模型先复现，但不强制首轮测试、修改或安装。
预测试成功不能抵扣补丁后强制测试，预测试非零也不能直接认定业务缺陷已复现。

仅加回工具目录不够：`supports_parallel_calls=False`只控制串并行，不拒绝同响应Test/Patch。
必须先建立通用调用组互斥合同，在发布可执行调用前拒绝两种顺序的混合组，且所有执行器
调用数为零；Read+Test仍合法，默认无约束时旧行为不变。再开放可选预测试，仍使用原镜像、
只读Workspace、无网络、资源限制、审批和取消/超时/未知状态闭锁。不新增任意Shell，
不按Case分支，不修改最终质量判定。上述候选已按下文完成实现；尚未进行真实模型质量复验。

## 工具闭环与工作区生命周期整改

### 范围、架构决策与源码位置

本轮只修复已经观察到的通用边界，不添加Case专用提示、修改答案、增加任务额度或用规划工具
数量证明质量。搜索快照和可选预测试是独立候选，默认均关闭；工作区生命周期是宿主存储策略，
配对时两组必须采用相同策略，避免把存储变化混入编码策略效果。

| 职责 | 入口/合同与关键字段 | 源码 |
| --- | --- | --- |
| 工具组约束 | `ModelToolSelection.exclusive_tool_groups`：本次请求中不能共存的工具名组，默认空 | [ports](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/ports.py)、[校验](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/tool_call_groups.py)、[Kernel](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/runtime.py) |
| 可选预测试 | `CodingWorkflowToolView.allow_optional_pre_edit_profile`；单Profile/Patch/Review，不允许隐式回退完整写目录 | [Tool View](../../src/harnessix/product_config/coding_tool_view.py)、[Context](../../src/harnessix/product_config/agent_context.py) |
| 策略冻结 | v8仅可选预测试；v9的`agent_strategy`为standard/search_snapshot/optional_pre_edit，`workspace_policy`固定sealed_terminal_retirement | [run_config](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_config.py)、[IO](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_config_io.py) |
| 顺序编排 | 逐项物化、认证原Turn、按原结算事实复核、封存回收 | [execution](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/execution.py)、[费用解释](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/execution_costs.py)、[质量解释](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/execution_evidence.py) |
| 原终态认证 | `_read_terminal_case_turn`核对Thread、Workspace、请求ID、Turn和原预算；在Provider/Action装配之前返回 | [agent_execution](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/agent_execution.py) |
| 封存与回收 | `seal_and_retire_workspace`、`read_retired_patch`；仅可信宿主可调用，不是模型工具 | [退役入口](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/workspace_retirement.py)、[合同](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/workspace_retirement_contracts.py)、[FS](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/workspace_retirement_fs.py) |

### 模型工具状态与失败顺序

| 已持久事实 | 可见/强制工具 | 不得推导的结论 |
| --- | --- | --- |
| 首次调查 | 读取、Patch、受控Profile，AUTO | 不因读取次数强制修改，不强制首轮测试 |
| 预测试成功或确定非零 | 继续调查、复现或Patch；诊断截断时可读Artifact | 成功不能抵扣修改后测试；非零可能是目标、收集或导入故障 |
| Profile超时、启动失败、取消、UNKNOWN、无效参数 | 空工具目录，原失败保持 | 不执行下一次修改或掩盖环境失败 |
| Patch前置失败 | 原读取/修补门禁 | 不绕过摘要检查，也不和Profile混发 |
| Patch成功 | 强制同一公开Profile | 必须检查当前修改，不接受旧预测试 |
| 修改后测试成功 | 强制完整Git Review | 不接受截断或缺失Review |

互斥规则不进入模型请求或公共事件Schema。选择目录时校验宿主规则只能引用已公开工具；
Provider完整流关闭、用量落账和预算核验后，Kernel再检查整个提案组。Test+Patch不论顺序
均产生稳定`invalid_provider_output`，任何调用、审批、效果均未发布。流/用量/预算失败
优先于互斥失败，已知费用不能因为拒绝调用而丢失。模型多调用能力仍由原Provider配置控制，
该规则不隐式开启并发或重试。

### 工作区数据流与恢复时序

```mermaid
flowchart TD
    C[冻结Plan和v9配置] --> N[只准备下一Case]
    N --> A[正式Agent执行或认证原终态]
    A --> E[原Patch 费用及质量边界复核]
    E --> S[封存完整Patch及原证据摘要]
    S --> M[持久化退役Marker]
    M --> R[全树预检后只回收工作区内容]
    R --> N
    S --> F[原Native Session 状态 Artifact和账本保留]
```

```mermaid
sequenceDiagram
    participant H as Suite宿主
    participant O as 原生认证Owner
    participant F as 封存与FS
    H->>F: 读取并认证已有封存（合法空Patch仍返回空串）
    H->>O: 仅认证原Thread/Turn/请求/预算
    O-->>H: 原终态，不开启Provider或执行器
    H->>H: 复核原质量失败、Patch和费用，不创建新Turn
    H->>F: 原封存恢复半清理或完成幂等回收
    F-->>H: 同一目录身份、完整Patch、原证据不变
    H->>H: 按原顺序生成全部25项Prediction
```

宿主核心伪代码：

```text
for case in frozen_order:
    核验取消、磁盘、原状态以及新请求的足额费用准入
    if 显式回收策略且有认证封存:
        patch = 原封存全文
        turn = 只读认证原终态
    else:
        仅物化此Case → 执行或认证同一Turn → 导出完整Patch
    核验费用及原质量/未知状态边界，不重试失败Case
    持久化原Case结果
    if 允许继续且显式回收:
        认证Native和状态 → fsync封存 → fsync Marker → 全树预检 → 回收内容
    保留原分母、原失败和空Patch，继续下一Case
```

`sealed-workspace.json`放在Case根，包含完整Patch而非只存摘要。关键字段：

| 字段 | 解释 |
| --- | --- |
| plan_sha256/config_fingerprint/case_index/instance_id/base_commit | 绑定冻结方案和唯一Case，禁止跨轮/跨题复制 |
| work_root/case_root/workspace_path/directory_identities | 绑定宿主所有权、设备、inode与权限，保留工作区根inode |
| case_state_file_sha256/session_sha256及对应identity | 绑定原Case状态和原始SQLite文件；不压缩/删除/重写原Native |
| state_sha256/run_id/thread_id/turn_id | 绑定原运行及终态身份，仍必须由调用方认证原生Turn |
| patch/patch_sha256/patch_bytes | 完整UTF-8补丁及有界字节数；合法空串不能当作“封存缺失” |
| hmac_sha256 | 内存凭据域隔离派生HMAC；密钥不写入封存、Marker或日志 |

FS逐级以不跟随链接的目录FD固定私有身份，回收只遍历owned工作区。外部目标的子符号链接
仅unlink自身；祖先/根链接、跨设备、其他owner、危险权限或硬链接失败闭锁。Marker保留根
目录身份；物化入口看见Marker立即拒绝，不静默重建。Native、Artifact、费用、原Case状态、
官方日志及源码/缓存/其他Case均不在删除范围。封存不是活跃工具效果恢复的替代品。

父Task取消时，宿主传递CancelToken并等待不可强杀的回收线程结算后才释放Suite锁；重复
取消也不得遗留后台删除。封存/Marker/清理阶段故障可凭同一原证据恢复，文件身份或正文
漂移拒绝。发布窗口只允许认证同inode的固定暂存别名；未知残留、其他硬链接或不完整暂存
不能自动删除。凭据轮换、原证据改写或目录迁移都需显式处理，不尝试猜测或重新执行模型。

### 测试证据与未完成门禁

真实SDK离线响应经过正式产品装配、SQLite和认证Owner，验证可选目录/Context接线、已计费
互斥失败及原终态封存恢复；恢复后请求数、原Native/状态字节不变，禁止开启Provider、Git或
Action执行器。Suite回归验证逐项创建和原25项Prediction一致。故障负控覆盖取消、重复取消、
中途发布故障、签名/身份/Native漂移、空Patch及链接边界。

以上证明实现和失败边界，不证明真实自主修复成功。当前候选默认关闭；未调用新付费模型，
未变更已冻结的任务、预算、镜像或旧费用，历史已执行工作区仅按用户对七轮175项的明确授权回收，原证据不变。
最新完整官方结果仍为3/25，22/25和全新泛化集门禁仍OPEN。必须恢复至少10 GiB磁盘余量，
完成同源同预算小范围配对并观察Patch→测试→Review实际改善后，才推进完整25项评分。

本轮最终[离线回归汇总](../../benchmarks/swebench/verified-25-workflow-lifecycle-v34/offline-summary.json)：
1378项通过、零失败；562份源码类型检查通过。变更Ruff、Schema、文档和仓库Secret扫描分别通过。
可读性全仓门禁仍FAIL，包含历史债务及已有Kernel/执行热点增长，未放宽策略；本轮新增退役、费用及质量解释热点已按职责拆分。
[宿主余量记录](../../benchmarks/swebench/verified-25-workflow-lifecycle-v34/host-readiness.json)不代表编码质量或商业发布通过。

175个旧工作区已按授权完成原终态认证、补丁封存、回收及[独立复核](../../benchmarks/swebench/verified-25-workflow-lifecycle-v34/retirement-summary.json)，
回收约4.29 GiB源码副本占用。原Native/Case状态/根文件/费用账本SHA均不变，无新模型请求或Docker操作。
宿主余量仍低于10 GiB；其他进程的同时用量变化不能算入或归咎于本次回收，真实质量复验仍未启动。


### v35：同预算工作流配对复验与增量回收

[预注册](../../benchmarks/swebench/verified-25-workflow-comparison-v35/preregistration.json)冻结同一源码
`b0f03b63893b9c038512a17e143477313c0f7ae7`、原开发集顺序前三项；每项依次比较原工作流、
同观察搜索快照、可选修改前测试三组，共9次独立pass@1。模型、非思考模式、50K累计Token、
16次模型请求、900秒、原固定测试Profile和无重试规则不变；三组均逐项创建/封存回收。
仅工具目录及对应Context是实验变量，不扩大预算，不采用案例专用提示或隐藏测试信息。
最多预付54元，计入既有200元周期；预付不是实际消费。前三项是诊断样本，不是25项官方成绩或泛化证据。

[宿主预检](../../benchmarks/swebench/verified-25-workflow-comparison-v35/host-readiness.json)证明三个固定镜像能力及
原子替换后直接读通过，不证明模型稳定性。真实执行前还须通过宿主预算/冻结/失败停止负控；
执行时逐Case及每5秒检查10 GiB保护线，未知效果或费用不完整停止，不自动重试。

另按授权认证回收67个旧候选中的61个；6个新增`.DS_Store`导致补丁与冻结SHA不一致，
保持原目录，不过滤补丁或篡改原评分。
[独立复核](../../benchmarks/swebench/verified-25-workflow-comparison-v35/retirement-summary.json)记录回收约1.34 GiB，
原Session、Case状态、根文件和费用账本均未变。9个旧测试夹具另回收约287 MiB，其日志/XML/JSON保留。
磁盘余量恢复约10.7 GiB；后续仍只物化下一Case，不能预创建全25份。
最新完整官方结果仍3/25，22/25目标及新泛化集评测未完成，不因宿主或离线测试通过而上调。

[宿主负控](../../benchmarks/swebench/verified-25-workflow-comparison-v35/host-tests-summary.json)51项通过、零失败，
确认物化后低磁盘不开启Turn；取消、未决费用、半交付及结算失败不释放完整预付。
认证收尾只读取原终态并幂等回收，不新建尝试；仅完整9项费用闭合后结算。
所有临时测试夹具均回收，最大约0.81 MiB。诊断宿主已在零请求、零预付条件下完成重新冻结，
任务和配置身份未变；候选默认关闭，等待真实工作流对照结果。


v35的[真实结果及独立复核](../../benchmarks/swebench/verified-25-workflow-comparison-v35/result-summary.json)为**NO_GO**：
三组各0/3自主闭环、0/3非空Patch，九次均在预算准入停止；未执行修改后测试或Review。
18份Native/Case状态前后SHA不变，原预算、请求身份、封存Patch及费用均认证匹配，九份工作区已回收。
新增费用估算上界4.911564元、未决0；54元预付按原用量闭合，当前200元周期可用117.783212元，非实扣账单。
本轮诊断不是25项官方评分；既有完整成绩仍3/25，两项候选默认关闭，未证明质量改善，不推广。
下一步求证实际出站固定开销、历史增长、工具语义及调查到修改/验证的阶段控制，
不重复已否决的模式/预算/提示词单项重跑，不增加原任务预算，不使用Case专用规则。
私有宿主的未使用reconcile路径另须补原生失败码与状态一致负控，修复前不调用；本轮证据不依赖它。


## v36：有界正则搜索候选（默认关闭）

### 需求与设计决策

v35九次真实执行均在调查阶段预算准入失败，出现正则转义用于字面grep、已定位原因后继续调查等轨迹。
这不是磁盘或充值不足，也不能仅归因缺少思考/摘要。当前闭环没有改善；本切片先纠正通用搜索能力与
模型工具使用习惯之间的语义落差，其他阶段控制与输入增长问题仍未闭合。
本地源码求证：OpenCode `packages/opencode/src/tool/grep.ts`使用正则；Codex
`codex-rs/core/src/tools/handlers/shell_spec.rs`通过自由命令聚合调查；二者所核验的Patch入口
不要求调用方完整文件SHA。本项目保留已有事务前置条件，不直接照搬自由Shell或取消安全检查。

采用[官方RE2](https://github.com/google/re2)与Python公开API，固定`google-re2==1.1.20251105`，
已验证macOS预编译wheel，不编译第三方源码。拒绝回溯/不支持表达式及缺库漂移，不用标准库`re`回退，
不把模型错误查询自动改为另一种查询。主模型、预算、工具审批/隔离及修改后测试/Review仍沿原契约。

### 合同、类与数据流

| 合同/字段 | 含义与边界 |
|---|---|
| [`RegexGrepInput`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/tools/search_contracts.py) / [冻结Schema](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/spec/grep-regex-input-v1.schema.json) | 继承同观察快照输入；`match_mode=regex`默认，显式`literal`维持字面搜索 |
| `query` | 原样RE2表达式或字面量，256 UTF-8字节上限；逐行首个命中，不跨行/归一化 |
| `path/include/max_results/context_lines` | 路径隔离和通配不变；默认10项及前后2行，最多3行上下文 |
| [`grep_matcher`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/tools/grep_matcher.py) | 每次调用编译一次；1 MiB RE2预算、不记录模式错误正文；官方128项缓存上界另计 |
| [`CodingToolRuntime`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/tools/runtime.py) / [`read_catalog`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/tools/read_catalog.py) | 宿主显式开关；只替换grep为major4，引擎/version/options加入新执行指纹；旧默认及snapshot字节不变 |
| [`SweBenchRegexAgentRunConfig`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_config.py) | 独立v10，固定模型/费用/认证回收；拒绝与其他搜索、预测试、思考或规划候选混合 |
| [`run_settings`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_settings.py) | 各版本共享设置独立成214行文件，配置工厂不扩成新热点；旧v9指纹与序列化不变 |
| [`agent_context`](../../src/harnessix/product_config/agent_context.py) | 正则模式用v24指令，不与旧literal-only指导冲突；三种旧工作流指令SHA逐字不变 |

```mermaid
flowchart LR
  C[冻结v10配置] --> A[正式SWE Agent入口]
  A --> R[Scoped CodingToolRuntime与v24 Context]
  R --> V[输入/版本/Owner核验]
  V --> M[一次RE2编译及逐行checkpoint]
  M --> S[同次原始内容SHA与有界片段]
  S --> P[持久结果及必要Artifact分页]
  P --> N[下一模型请求或原失败闭锁]
```

[`search.grep`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/tools/search.py)和[`windows_search`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/tools/windows_search.py)
复用同一matcher和滚动上下文；取消和5秒协作式期限、2 MiB单文件、16 MiB累计读取、4 KiB单行、
路径/链接/Owner与归档上限不变。CRLF处理只作用于显示/匹配；完整SHA仍覆盖原始BOM/CRLF字节，
不是返回页或匹配行摘要。Windows内存Observation回归不是Windows发行验收。

核心伪代码：`校验模式 → 编译一次（literal不编译）→ 受控读取 → 每行检查取消/期限 →
查询首个匹配 → 原有完整性/归档发布 → 持久结果`。失败不部分改写查询或公开第三方异常。

| 失败 | 正式语义 |
|---|---|
| `tool_regex_invalid` | 非法/不支持表达式或编译预算不成立；固定修正建议，不回显模式 |
| `tool_regex_unavailable` | 缺库或版本漂移；失败关闭，不隐式选其他引擎 |
| 取消/期限/路径/内容漂移 | 沿原读取与Scoped Artifact取消/回收机制，不放宽原边界 |
| 模型费用未决/工具未知效果 | 仍保留原预付并停止付费诊断，禁止自动重试或清理不明状态 |

### 验证与质量门禁

新增合成用例覆盖类名/可选空白/交替/转义元字符/Unicode、非法表达式、BOM/CRLF、
同次SHA、取消、版本漂移、Artifact分页和旧descriptor一致性；包含容易令回溯引擎耗时的反例。
正式SDK Mock流证明v10开关、major4参数、v24 Context和SQLite/认证Owner接线；这些不是真实编码质量证据。
源码与配置冻结后，仅先执行原顺序前三项50K/16次/900秒新pass@1，最多18元原周期内预付；
不创建剩余22份工作区，不复用旧终态，不输出25项官方成绩。需要真实Patch→测试→Review改善后才能推广。

本轮[关联回归](../../benchmarks/swebench/verified-25-regex-prefix-v36/offline-summary.json)1587通过、35跳过、
4项已有环境失败；Apple Git 2.24.3不支持`init --object-format`，修改前`f7efe328`独立源码快照
相同4项复现，未改测试或将其标记为通过。564份源码Mypy、冻结Schema及变更Ruff通过。
本轮正式SDK的6项接线与99项新增搜索用例在关联回归中覆盖，不重复累计为更多测试数量。
真实候选评分仍待新源码冻结与付费执行，最新完整官方结果仍3/25。


v36[真实执行与独立认证结果](../../benchmarks/swebench/verified-25-regex-prefix-v36/result-summary.json)仍为
**NO_GO_AS_QUALITY_REMEDY**：3/3修改前预算准入失败，非空Patch0、自主闭环0，未执行公开测试及Review。
三项均使用新正则合同且无正则语法/库版本失败，但成功搜索没有转化为修改；不能据工具可用声明质量提升。
6份原Session/状态前后SHA、原预算/请求身份、完整封存Patch及费用匹配，3份源码工作区已认证回收。
本轮费用估算上界1.532412元、新未决0；18元预付按原用量闭合，当前200元周期可用116.2508元，非实扣账单。
候选默认关闭，原25项正式成绩仍3/25，不推进该候选的全25项盲跑。
下一步求证实际请求锚点、压力压缩及收尾预留的估算路径；UTF-8保守Context估算不等于实际Token分解，
不把旧“最老锚点”假设复活为唯一根因，也不将剩余额度简单等同于下一请求可安全准入。


## v37：完整 wire 预付与调查收尾对照（默认关闭）

### 背景、目标与边界

v35、v36真实执行仍在首次修改前耗尽累计额度；正则可用、回归通过均未证明编码质量。
本轮只处理两个共性机制：摘要预付和真实出站使用不同估算口径，以及调查没有为修改、测试、Review留下调度空间。
模型、原任务顺序、50K累计Token、16次总请求、900秒、审批、测试Profile和pass@1不变。
不读取参考补丁/隐藏测试，不新增Case专用规则，不把旧开发集当全新泛化集。

### 核心设计与源码

| 合同/模块 | 设计与失败边界 |
|---|---|
| [`CompactionSummaryProjection`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/models/contracts.py) | 内置Chat/Anthropic显式承诺Native摘要JSON string投影；未声明的第三方保持旧路径，不猜测mapper |
| [`CompactionInputBudget`](../../src/harnessix/agent/compaction_input_budget.py) | 完整摘要请求输入+原输出上限、占满Native摘要预留的完整后继wire输入+原收尾量；不折扣已付前缀，不调用模型 |
| [`model_history_runtime`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/model_history_runtime.py) | 原窗口/保留完整组仍用Native尺度；wire用于预付与摊销偏好，拒绝负值、能力漂移或无可用摘要容量 |
| [`coding_closure_budget`](../../src/harnessix/product_config/coding_closure_budget.py) | 最近完整、同模型主请求的输入用量×4加原收尾量形成调度偏好，或剩余槽≤4；不是未来费用上界或Token准入证明 |
| [`CodingWorkflowToolView`](../../src/harnessix/product_config/coding_tool_view.py) | 仅首次修改前自由调查、最新User之后已有完整文件SHA时允许仅Patch AUTO；允许诚实结束，不强迫写入 |
| [`agent_context`](../../src/harnessix/product_config/agent_context.py) | 独立固定指令明确偏好非授权、不保证足够预算；旧指令字节不变 |
| [`SweBenchClosingAgentRunConfig`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_config.py) | 独立v11及指纹，拒绝与regex/snapshot/可选预测试/思考/规划混合；产品默认关闭 |

```mermaid
flowchart LR
  A[持久主请求结算事实] --> B[当前阶段与完整SHA]
  B --> C[调查目录或Patch AUTO]
  C --> D[完整wire压缩预付]
  D --> E[摘要结算及来源复核]
  E --> F[原逐请求Token与费用准入]
  F --> G[原Patch审批及事务]
  G --> H[原新鲜测试Profile与Review]
```

核心伪代码：`账目已知且模型身份一致 → 取最近主请求及完整观察 → 派生调查偏好 →
冻结工具目录 → 完整摘要/后继预付 → 原Context与目录漂移检查 → 原逐请求准入`。
摘要计划目标step晚于最近主请求的费用/请求槽只在**调度偏好**中延后更新，直至下一主请求结算；
真实账本、总Token、总请求槽及费用立即计入，避免一次压缩跨阈值改变已冻结目录。
旧`context_compaction_source_changed`守卫保留，不用删除漂移校验掩盖错误。

没有完整SHA时仍允许读取；失败Patch仍要求原重读，修改后仍强制新鲜Profile→Review；
基础设施/未知效果/未决费用仍停止，不跳过验证或自动重试。摘要投影ASCII支配的是当前mapper的wire长度，
不是实际tokenizer计数；完整wire路径可能增加或减少预付，合成探针没有证明性能收益。

### 验证与真实试验门禁

新增用例涵盖完整转义/Unicode摘要投影、两种内置mapper、第三方回退、无容量、估算漂移、
有/无完整SHA、User steering、失败Patch、新鲜测试与Review、摘要跨请求槽/Token阈值目录不漂移。
SDK Mock证明开关和SQLite接线、不强迫写入；它不是自主编码质量证明。
两组使用同一新源码、同一价格时刻：baseline与closing，各取原顺序前三项，新鲜独立执行，共6次；
唯一组间变化为收尾偏好和对应固定Context片段。总预付36元纳入现有200元周期，逐项创建/认证回收工作区。
有新未决费用即停止、不自动重试；不拼接旧成绩，不报告6次诊断为25项官方得分。

本轮关联回归957通过、0失败、0跳过，566份源码Mypy、冻结Schema、Ruff与Secret自检通过；
上述仅证明实现/失败边界，真实六次对照仍待执行，不改变3/25官方成绩。
价格沿[官方模型页](https://help.aliyun.com/zh/model-studio/qwen3-8-max)公开原价冻结，未采用缓存优惠。

原v37宿主55项负控通过并绑定冻结SHA。真实第一项在第三请求发生provider_transport，
已知费用估算上界0.110904元、请求未决预留3.147456元，原36元两组预付全额保留，
原Native/Case失败不重写、不重开、不自动重试，不回收该未决工作区。
采用此前已对齐的独立Case承接：原顺序剩余五个从未执行槽另行冻结；模型/预算/源码不变，
只认证原失败隔离资格，未知工具效果仍停止；承接不是完整官方评分，基础设施失败不隐去。

承接首次102项检查发现缺少official_score字段可被默认None掩盖，修复为显式字段存在性核验；
原失败记录保留，v2冻结与102/102负控通过。原Native再次只读认证，源码、预算与原组预付不变。

v37两组共六次[真实诊断及独立认证](../../benchmarks/swebench/verified-25-closing-pair-v37/result-summary.json)为NO_GO：
closing 0/3闭环、0/3非空Patch；baseline 0/3，含两次传输故障，另外四次预算准入失败。
12份Native/Case文件SHA认证未变，四份完整费用工作区回收，两份未决原工作区保留。
费用估算上界2.67024元、未决预留6.294912元均覆盖于原36元组预付；组预付仍全额持有，未释放为可用费用。
同源对照未证明收尾候选改善，保持默认关闭；旧完整官方成绩仍3/25，不推广全25项重跑。

## v38：保留定点读取及当前目录边界

### 需求、根因与目标

只读认证v37三个closing原Session确认11份`tool_call_rejection`：完整SHA被调度当作收尾就绪信号后，
read_file被下架，模型尚需相关实现却反复请求目录外工具。原文件SHA及费用未变；这不是越权执行，
也不只是充值或磁盘问题。**完整字节身份≠充分编辑上下文**；不能靠强迫Patch修饰解决率。
本轮保持原50K累计Token、16次总请求、900秒、同模型/非思考、审批及新鲜测试→Review，不读隐藏答案。

### 实现与数据流

- [`CodingWorkflowToolView`](../../src/harnessix/product_config/coding_tool_view.py)：首次修改前收尾保留原
  `read_file + Patch AUTO`，只收敛广泛grep/glob；没有注册的reader不会凭空加入。
  read仍走原Owner/path/取消/期限控制，Patch仍要求准确旧SHA及唯一锚点；无证据可诚实结束。
- [`agent_context`](../../src/harnessix/product_config/agent_context.py)：独立收尾fragment升级v2，明确完整SHA
  只证身份，定点anchor读补齐实现；旧常规/搜索指令不重写，候选仍默认关闭。
- [`current_tool_catalog_instruction`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/models/_history.py)：已有工具历史时，根据本次
  正式`request.tools`生成精确wire alias及auto/required/forced边界，不从历史恢复权限。
  历史原调用/参数/配对不改写，固定拒绝哨兵不可调用，未知名称及参数不进入新反馈。
  [Chat](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/models/_chat_mapping.py)/[Anthropic](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/models/_anthropic_mapping.py)
  共用反馈；无工具历史的旧首请求wire不变。提示只降低误导，不保证模型遵守或质量改善。
- [Chat输入估算](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/models/openai_chat.py)与
  [`CompletedChatInput`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/models/_chat_input_anchor.py)：真实出站及完整摘要预付计入新反馈；
  纯历史前缀投影显式不生成catalog说明，避免从完整请求多扣一个虚构的“空目录”提示。
  新反馈不享受已付封装折扣。Anthropic尚无同等输入估算端口，未在本轮虚构保证。

```mermaid
flowchart LR
  A[同模型完整主请求事实与已有观察] --> B[原收尾偏好]
  B --> C[定点read_file及Patch AUTO]
  C --> D[当前alias及choice反馈]
  D --> E[真实wire预算准入]
  E --> F[原I/O及Patch审批]
  F --> G[新鲜测试与Review]
```

核心顺序：`完整SHA只作身份观察 → 如上下文不足则定点读 → 当前目录作为唯一选择 →
原逐请求准入 → 原读取/修改/审批/测试/Review`。失败Patch重读、UNKNOWN闭锁、steering新观察、
压缩期间目录稳定及固定无效果拒绝合同不变；不用动态文字污染持久拒绝结果。
v11配置形状不变，新行为绑定新source revision→planSHA→execution fingerprint，并且宿主核对实际
关键模块import路径与冻结源码根，旧计划不能静默用新代码续跑。

### 验证与真实对照

离线覆盖两mapper精确目录/空目录/哨兵/alias、auto与required区别、首请求字节不变、完整wire及
工具历史前缀收费、完整SHA但片段不足、未注册reader、摘要跨阈值、失败重读、测试及Review。
正式SDK Mock覆盖定点跟进读取+SQLite持久化，不能充当模型自主质量证据。
新两组仍取原顺序前三项，各3次独立pass@1；共有改动仅Provider目录反馈，组间只启用/关闭
定点读取收尾候选，总预付36元在现有200元周期内，不追加预算。沿已对齐政策：认证可隔离传输失败
保留全部未决预留、原失败及工作区，继续下一独立Case；未知工具效果/不明来源仍整轮停止、不重试。
完整费用的终态才认证回收源码副本。此6次是开发集诊断，不是25项官方成绩或全新泛化证明。

本轮关联回归2442通过、1跳过、4项既有FAIL；四项在修改前3efdbbe9独立源码副本相同复现，
未改重试/成本测试或把失败当全绿，13.4MB旧源码临时副本已回收。566份源码Mypy、Schema及Ruff通过；
新宿主159项离线控制通过，最终执行SHA还须再次认证；这些均不证明Resolved改善。

v38[真实执行与独立认证](../../benchmarks/swebench/verified-25-focused-closing-v38/result-summary.json)仍为NO_GO：
两组各0/3闭环、0/3非空Patch，六次均预算准入失败，没有测试/Review；baseline目录拒绝0、closing9。
新定点读取可成功，但硬收敛grep/glob仍造成拒绝，当前候选不能视作质量整改完成，保持默认关闭。
12份Native/Case SHA认证未变、六份完整费用工作区已回收；费用估算上界3.112032元、新未决0，
36元预付按原用量闭合，当前周期可用77.138768元（包括旧全部预留；非实扣账单）。
旧完整官方成绩仍3/25，不开展同一候选全25项盲跑；下一步求证源码定位/有效读取与调查到修改的转换。

## v39：压缩候选漏选回归与实际适用性审计

需求：v38六次仍预算失败、未产出Patch；不增加任务预算，不把离线通过当解决率提升。
合成反例确认：缩小摘要容量时，Native贪心窗口可能回填一整组旧历史，令wire摊销不成立；
相同容量的紧窗口仍保留用户锚点和近期两完整组，且可完整预付、满足原min3摊销。

[`model_history_runtime`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/model_history_runtime.py)先按原顺序试最多三容量，
仅全部拒绝后才试各容量的最紧合法窗口偏好；有效目标仍由原planner提高到固定组及摘要容量下界，
不是删除锚点、拆组或强制512 Token。均摊偏好已≤512时不重复尝试。最多六次纯规划，不增加模型请求；
原wire摘要输入/输出/后继/收尾预付、摊销、未知费用、取消、来源重放及目录漂移规则不变。

核心顺序：`原容量候选 → 原门禁 → 全部拒绝才紧窗口候选 → 同一门禁 → 首个可行Plan`。
原已有可行Plan直接返回，失败不换模型、不自动重试、不修改源Session。测试
[`test_pressure_window_candidates`](../../tests/context/test_pressure_window_candidates.py)覆盖顺序、去重、
最大纯候选数、锚点/近期两整组/分区/replay和取消/费用/估算漂移/预付边界。

[实际只读审计](../../benchmarks/swebench/verified-25-pressure-window-v39/read-and-pressure-audit.json)
认证六份Native/Case SHA未变、只读取模型已观察路径的公共base commit，无答案/隐藏测试/工作区复建。
当前各次首主请求之后的均摊偏好均≤512，因此本修复不会新增该轨迹的紧窗口选择；**不付费盲跑**。
另见一次60行窗口中92.1%字节为文档字符串；这不等于文档无用，但说明定义/实现级导航存在改进空间。
下一质量主线应提供可选择的签名与实现读取，并保留原文/文档查看、原始SHA和显式省略边界。
本轮无新增付费请求，原完整官方成绩仍3/25，22/25与全新泛化集目标未完成。

本轮关联回归593通过、1 Windows原生环境跳过、0失败，包含45项新增候选用例；
566源文件Mypy、Schema、Ruff与文档链接门禁通过。无新增云请求，不因此宣称质量达标。

## v40：显式定义读取的纵向验证

本轮针对v39公共基线源码审计发现的实现读取效率问题，不扩展预算、不给Case专用提示或参考Patch。
需求及工具详设收敛在[定义视图](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/docs/modules/tools.md#已删除显式定义视图)。
[`definition_config`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/definition_config.py)显式v12保留故障隔离、原压力压缩及认证回收，
独立开启定义视图，禁止混入正则、收尾限制、可选预测试、规划或思考；旧v2～v11读取与序列化保持。

数据流：`冻结配置 → Case执行端口 → Runtime v4工具目录 + v25定义指令 → 正式Session工具结果 → 终态证据`。
原50K累计Token（含摘要）、16次模型请求、900秒、固定Profile、Patch审批、修改后测试与Git核对不变。
工具边界、Mock SDK和负控只证明接入及安全语义；质量需同源、同Case顺序、同预算的真实执行比较。
不得拼接旧轮成功，也不得把前三项诊断计为完整25项或全新泛化分数。

[离线验证](../../benchmarks/swebench/verified-25-definition-view-v40/offline-summary.json)：扩大回归1725通过、
35平台环境跳过；4项未改动Git夹具在Harnessix调用前因Apple Git 2.24.3不支持`--object-format`失败，
不写为全绿。194项新增用例通过，568文件Mypy、改动文件Ruff/格式、Schema和文档链接通过。
可读性旧总体快照仍漂移，未豁免或改阈值；新增解析器无超限热点，Runtime类269→264行。
[公共读取审计](../../benchmarks/swebench/verified-25-definition-view-v40/public-read-audit.json)验证12处投影，
原观察窗口34931字节，对应头及实现页10033字节；只读取既有冻结公共base，未读取答案或重建旧工作区。
读取效率不是解决率，仍须真实比较，正式完整官方成绩保持v27的3/25。

[同源真实配对验证](../../benchmarks/swebench/verified-25-definition-view-v40/result-summary.json)为**NO_GO**：
36次真实请求，两组均0/3有效闭环、0补丁，六项仍在调查阶段因预算准入失败。
候选实际成功使用定义视图4次；读取投影正确不代表工作流改善，因此不扩大25项盲跑、不默认启用。
六份原终态与Case文件经独立认证，SHA及账本均未变；费用估算上界3.106668元，无新未决费用，
6个工作区已认证封存回收。未调用官方Docker评分器，因为没有合格补丁；完整官方成绩仍为3/25。
额外身份审计确认每项请求/实际模型均为`qwen3.8-max`，运行指令指纹稳定，不能把当前失败直接解释成模型别名漂移。
下一步从认证轨迹核查重复请求准入和“调查→修改→验证”的闭环调度，不靠追加同类提示或放宽预算宣称质量进步。

## v41：累计预算重放与工作集视图（默认关闭）

### 根因证据（P0，只读、零模型请求）

[累计预算重放](../../benchmarks/swebench/verified-25-budget-replay-p0/README.md)认证读取v27全部25条及v40六条终态轨迹，
逐步重建出站消息并以Qwen3分词器计数，与Provider实际usage对账：131点中位高估285 Token，但有1点低估6 Token，
故分词器只能作可选加速，不能作可证明上界。每请求固定开销（指令、工具Schema、上下文片段）中位3495 Token，
6次请求约占累计预算42%；历史整体重复发送使单步成本随步数近似二次增长，基线每Case只能容纳中位6次请求，
而“定位→读取→修改→测试→修复→Review→终态”至少需7～9次。离线反事实（同一轨迹，不代表模型行为不变）：
只遮蔽2步前工具结果为7次，只把固定开销降到1500为8次，两者结合为10次。v39审计中压缩容量从第2步起全部为负，
原因是固定开销按UTF-8字节计，与上述结论一致。单纯扩预算、提示、读工具改进均已在v28～v40被证伪。

### 设计（P1～P2）

- **改写视图锚定上界**（P1，[models](https://github.com/carrie1988/Harnessix/blob/b54f2975e21157f95702d9f97c5b9e9d4ed5a158/docs/modules/models.md#改写视图的锚定输入上界)）：同位置未变消息由上一请求实际usage覆盖，
  缩短内容不抵扣，变化/新增消息及未证明封装按字节全额计入；上一视图须由持久记录逐字节证明，同模型完整用量才可锚定，
  不依赖私有分词器，换模型同样适用。
- **工作集视图**（P2，[context](https://github.com/carrie1988/Harnessix/blob/b54f2975e21157f95702d9f97c5b9e9d4ed5a158/docs/modules/context.md#当前增量工作集模型视图默认关闭)）：只保留最近N个工具调用组结果正文，
  更早结果换成含短标量的固定占位；Native事实、决定、Artifact、压缩规划不变；记录为`ModelHistoryInspectionV3`，
  需Agent Event/Thread v22（migration32，认证发布Seal与备份迁移集合同步）；回放按记录重算核对。
- Runtime仅在工作集启用且锚定上界更紧时采用，实际输入超出即`model_input_bound_violated`失败关闭。
- [`working_set_config`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/working_set_config.py)显式v13（保留组数入指纹），
  保留故障隔离、原压力压缩及认证回收，禁止混入定义视图、正则、收尾、可选预测试、规划或思考。

- **紧凑模型表面**（P3，[product-runtime](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/docs/modules/product-runtime.md#紧凑模型表面候选默认关闭)）：紧凑编码指令v26与
  独立版本紧凑Patch合同（同一严格解码），首请求固定输入离线测得3466→2524 Token；
  [`compact_surface_config`](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)显式v14只与工作集组合冻结。
- P4（收尾调度）暂不叠加：v37/v38收尾目录在约第3次请求即触发并导致已下架工具被调用，先以v14真实配对测量请求数与行为再决定。

原50K累计Token（含摘要）、16次请求、900秒、固定Profile、Patch审批、修改后测试与Git核对不变；不含Case专用逻辑。
离线测试只证明契约与安全语义，质量须同源、同Case、同预算真实配对；完整官方成绩仍为v27的3/25。

### 真实配对（v41）与收敛候选（P4）

[同源真实配对](../../benchmarks/swebench/verified-25-working-set-v41/result-summary.json)（前三项，v9对照v14，42次请求，
费用上界3.088908元，独立认证PASS，6个工作区已回收）：容量按模拟改善——v14每Case稳定8次请求、单步输入维持4～6K
不再随步增长（v9为5～7次、输入涨到7.6～9.5K）；质量为**NO_GO**：两组均0/3闭环、0补丁。认证轨迹显示6/6在预算
耗尽前已在答复中说出正确原因却继续检索确认，且每步只调用一个工具；末次约7～9K余量未用，因锚定上界对新增消息按
字节计费且不抵扣遮蔽内容（换模型通用的保守代价）。结论：下一杠杆是收敛决策而非容量。

P4据此新增两项通用、默认关闭的能力（不含Case信息）：预算说明按上一请求实际用量提示“约N次请求可负担”
（[`turn_budget_hint`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/turn_budget_hint.py)，只是提示，准入按最长文本预付）；
`harnessix.coding-convergence/v1`指引“观察到原因即在下一响应提交补丁，由补丁后run_profile验证，独立读取同批发出”。
二者由显式v15（v14之上）冻结，需同源配对验证。

### 收敛指引配对（v42）与首次Patch截止（P4b）

[同源真实配对](../../benchmarks/swebench/verified-25-convergence-v42/result-summary.json)（前三项，v14对照v15，44次请求，
费用上界3.129708元，独立认证PASS）：两组均0/3闭环、0补丁，**NO_GO**。v15使部分响应同批发出两个读取，但模型
仍在说出原因后继续确认；两组各有4～5次参数越界（如context_lines>3）浪费请求。提示层收敛不足以改变决策。

P4b在[`coding_tool_view`](../../src/harnessix/product_config/coding_tool_view.py)新增默认关闭的首次Patch截止：
账本推算可负担请求数≤阈值（只够修改、测试、Review与少量余量）、本轮已有完整内容SHA观察、尚无任何Patch且不在
测试/强制阶段时，下一请求强制`apply_patch_batch`；Patch失败沿原修补流程重新开放读取，修改后测试、Review、
审批与执行层新鲜度校验不变；无完整源码观察时绝不强迫盲写。显式v16（v15之上，阈值入指纹）冻结，需同源配对验证。

### 首次Patch截止配对（v43）与完整25项预注册（v44）

[同源真实配对](../../benchmarks/swebench/verified-25-patch-deadline-v43/result-summary.json)（前三项，v15对照v16，
费用上界3.109116元，独立认证PASS）：v16产出2/3非空补丁（对照1/3，属pass@1波动），截止触发后均进入修改后
测试并在诊断中耗尽预算，仍0闭环；其中一项强制补丁缺乏已观察原因支撑，另一项与两组模型自述原因一致。
据此冻结[v44完整25项开发集预注册](../../benchmarks/swebench/verified-25-v44/preregistration.json)：v27同计划只换源码
修订，v16候选，费用停止线60元，完成后统一官方评测；不与历史成功拼接，不作泛化声明。

### v44完整25项开发集官方结果

[官方汇总](../../benchmarks/swebench/verified-25-v44/official-summary.json)与[对照](../../benchmarks/swebench/verified-25-v44/comparison.json)：
v16候选（工作集保留2组＋紧凑表面＋收敛指引＋首次Patch截止）在v27同计划、同50K/16/900秒、同模型下，
**Resolved 6/25**（v27为3/25，历史最高v20为5/25），空补丁10（v27为19），非空补丁15，自主闭环2，
费用上界13.022976元，无未决费用，基础设施失败0，ambiguous 2。v27的3项全部保留，新增解决astropy-14995、
astropy-8872、requests-1142。1项error：scikit-learn-25973评测镜像构建时conda repodata SSL中断（评测侧网络），
补丁未被评测，未重评、未补记。阶段目标（空补丁≤5、Resolved≥10）尚未达到；开发集已多轮暴露，不代表泛化成绩。

### 新鲜泛化集v45（停止于16/25）与预算截断归类（v17）

[v45预注册](../../benchmarks/swebench/generalization-25-v45/preregistration.json)：与v44同源码修订、同v16策略、
同预算/模型/价格费率，只换与开发集不相交的25项（新盐`repo_round_robin_sha256_v1`）。评测镜像须以官方构建器
`-n swebench`命名（`swebench/sweb.eval.x86_64.<owner>_1776_<case>`），Profile与评测器均按此名查找。
执行在第16项（requests-1921）因`provider_max_output_tokens`整轮停止：该码既非质量失败也非可隔离传输失败。
已尝试16项：非空补丁10、自主闭环3、1项传输失败；已知费用7.538472元并保留3.147456元未决预留，账本记
`settled_execution_stopped`。不续跑、不补跑、不与其他结果拼接；另对已尝试16项做一次只读官方评测，标注为部分结果、
非预注册指标。

根因：截断发生在最后一步，单次输出上限已被剩余预算压到几百Token（该Case全程仅824输出Token），模型正常作答即被
截断，本质是预算耗尽；截断响应在调用组发布前失败，无工具效果。据此新增默认关闭的
[预算截断归类](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/docs/modules/agent.md)，由显式v17（v16之上，`truncation_policy`入指纹）冻结；v44/v45配置与结果不变。

### 部分官方评测（v45前16项）与低价模型目录

[v45前16项官方评测](../../benchmarks/swebench/generalization-25-v45/partial16-official-summary.json)（只读、非预注册指标）：
Resolved 7/16，空补丁6，error 0，ambiguous 1；补丁取自HMAC封存的回收记录并逐项核对Case状态SHA。

因预算约束，[运行设置](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_settings.py)新增已求证北京PAYG非思考单价的模型目录：
qwen3.8-max（12/36元每百万Token，默认不变）、qwen3.7-plus（输入≤256K时2/8元，单价只覆盖首阶梯，超出无法估价即失败关闭）、
qwen3.8-flash（0.8/2.7元）。模型、价格、阶梯上界与计划公开名（`harnessix-<model>`）一一校验，思考诊断仅限qwen3.8-max；
旧配置字段与指纹不变。qwen3.7-plus单请求连通探针（0.000852元，已入账）确认非思考、并行工具调用与流式用量可用。
为v46按qwen3.8-max冻结的计划在执行前作废，未发出任何模型请求；后续以qwen3.7-plus分别重跑开发集与v46同一批新题，
换模型后的成绩不与qwen3.8-max结果直接比较。

### qwen3.7-plus开发集（v47）与回到qwen3.8-max的v46

[v47预注册](../../benchmarks/swebench/verified-25-plus-v47/preregistration.json)：v27同25项、同50K/16/900秒、v17候选，只换为
qwen3.7-plus。[官方结果](../../benchmarks/swebench/verified-25-plus-v47/official-summary.json)：**Resolved 0/25**，空补丁24，1项error；
已知费用1.45389元，另保留4.794912元未决预留。9项在首个请求即`httpx_connect_failure`（本机网络/代理同期不稳，同时段apt源亦不可达，
未到达Provider），其余16项中15项预算耗尽仍无补丁，仅1项非空。结论：同预算档下qwen3.7-plus远不能提交修改，换低价模型不可行；
据此不执行同批新题的[v48](../../benchmarks/swebench/generalization-25-plus-v48/plan.json)。

按用户选择回到qwen3.8-max执行v46。模型目录提交改变了`run_settings.py`，执行修订门要求源码逐字一致，故v46在任何模型请求前
只把源码修订移至当前提交（[修订记录](../../benchmarks/swebench/generalization-25-v46/plan-amendment.json)），Case、预算、模型名与参数不变。

### v46新鲜泛化集官方结果（qwen3.8-max，v17）

[官方汇总](../../benchmarks/swebench/generalization-25-v46/official-summary.json)与[逐Case结果](../../benchmarks/swebench/generalization-25-v46/official-case-ids.json)：
与开发集及v45均不相交的25项，完整执行无停止，**Resolved 5/25**，非空补丁16，空补丁9，unresolved 11，ambiguous 1，error 0，
基础设施失败0；已知费用12.582468元，无未决预留。解决：matplotlib-20859、matplotlib-25287、requests-1724、scikit-learn-13124、
sphinx-9711。对照开发集v44的6/25（空补丁10），新题上解决率与空补丁率基本一致，未见开发集过拟合；v45前16项部分结果7/16
为非预注册指标，不与本结果合并。仍缺同批新题上的优化前基线（v27配置），故“提升幅度在新题上同样成立”尚未被直接证明。
1项`tool_arguments_invalid`（模型输出非法JSON参数）直接结束Turn而非回传纠正，是下一阶段的通用稳健性项。

### 失败根因（v44/v46轨迹）与v18标准档候选

在v44开发集与v46新题的空补丁中，分别有6/10与6/9的根因相同：qwen3.8-max把`apply_patch_batch.files`以JSON字符串发送，
被严格合同拒绝后原样重发直至预算耗尽（补丁内容本身正确）；另有大包根目录grep因扫描上限失败，且旧消息误称“输出超限”，
模型同样原样重发。补丁后公开测试的失败中，一部分是模型未给测试选择器、或只读工作区/缺插件造成的环境误报。
据此加入三项通用机制（默认关闭/不改错误码）：Schema驱动的字符串化容器参数还原、可操作的上限失败反馈、显式前缀缓存与分区计价，
冻结为v18；同时引入标准档预算（500K/40/1800秒）以容纳“修改—测试—修复”的迭代。

[v48配对诊断](../../benchmarks/swebench/verified-5-standard-tier-v48/preregistration.json)在v18首项即暴露缓存缺陷：
标记移动后上一条消息由块数组退回字符串，前缀不再匹配，每步按创建价重建约15K Token（40步5.65元）。人工停止并按只读重放
[结算](../../benchmarks/swebench/verified-5-standard-tier-v48/settlement.json)（v17两项0.96648元；v18首项5.6479965元、被中断的第二项
保留3.897456元未决预留）。修复后前缀内文本恒为块形态，真实探针确认每请求读取上一前缀全部缓存、仅创建新增部分；
以同设计在修复修订上重跑[v49](../../benchmarks/swebench/verified-5-standard-tier-v49/preregistration.json)。

### v49配对诊断、可写测试副本（Profile v8）与完整缓存历史（v19）

[v49](../../benchmarks/swebench/verified-5-standard-tier-v49/preregistration.json)在执行7/10后因运行期间源码出现未提交变更被
修订门停止（操作失误，守卫按设计生效），按只读重放结算：v17四项2.10162元、v18三项11.343219元，无未决预留。
v18在matplotlib-25960第17步已提交补丁，随后公开测试三次报`Errno 30 只读文件系统`（matplotlib测试在仓库内写`result_images`，
而工作区与容器根均只读），模型误判补丁错误，余下23步反复重读同一两处源码直至预算耗尽；pytest-10051同样出现对同一行段的约10次
重读——工作集只保留最近2组结果，已读内容被遮蔽，且每步改写一组旧结果使其后前缀按创建价重建（命中约61%，单项约5元）。

据此（用户确认）：
- [公开测试Profile v8](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/public_test_profile.py)：只读`/workspace`仍是唯一真源；pytest入口先把
  工作区（不含`.git`/缓存）复制到容器内临时目录并赋予属主写权限，`sys.path`与cwd指向副本，以仓库根为cwd运行；写入随容器销毁，
  不回流补丁。为容纳副本，v8 Profile设`tmpfs_bytes=1GiB`（仍noexec）；Django/sympy原生入口不变。真实matplotlib镜像中验证。
- [v19](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)：v18之上关闭工作集遮蔽，历史只追加、整段命中前缀缓存，
  已读源码保持可见。

另查明官方评测器在评测前对每个实例`force_rebuild`：先删除既有镜像再构建，构建遇网络瞬断即镜像缺失并记为error
（v44的scikit-learn-25973、v47的matplotlib-24026即此因），同时使冻结Profile绑定的镜像ID失效。经用户确认，[评测入口](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/official.py)新增`rebuild_images=False`（默认仍为True）：不传`--task-repo`，直接使用执行前已从同一固定Task Repo修订构建的本地镜像；Task Repo修订仍逐字核验，评分规则与评测器不变。

### v50（v19＋Profile v8）与v20缓存收尾工作流

[v50](../../benchmarks/swebench/verified-5-full-history-v50/preregistration.json)执行4/5项后因django-11734预算压力摘要溢出
（`context_compaction_summary_overflow`，非质量失败）被宿主停止，只读重放[结算](../../benchmarks/swebench/verified-5-full-history-v50/settlement.json)
6.9124125元；[官方部分评测](../../benchmarks/swebench/verified-5-full-history-v50/official-partial.json)（使用预构建镜像）1/4解决、0 error。
matplotlib-25960在可写副本上公开测试137项通过（不再报只读），19步自主完成（v18为40步、4.99元）；xarray-4695 13步0.96元。
仍暴露三个通用缺陷：
- 补丁后工作流按阶段收窄工具目录，而工具定义位于缓存前缀之首，目录每变一次整段前缀失效（该项后4步重建约76K Token，占费用约60%）；
- pytest-10051第二个补丁撤销了第一个，Review显示工作区无改动仍关闭全部工具，模型13次调用被拒后放弃；
- 无工作集时历史增长触发预算压力摘要，摘要溢出直接终止Case。

据此冻结[v20](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)：Runtime`stable_tool_catalog`令线上目录整轮不变（只有阶段视图所选
工具可执行，越权调用照原路径拒绝且不执行，末尾说明只列可执行别名）；工作流`reopen_after_clean_review`在最近Review显示无改动时
重新开放调查与修改（新Patch后测试与Review门禁照旧）；关闭预算压力摘要（仍保留上下文溢出时的被动摘要）。

### v21：先复现再修复（复现草稿目录）

v50中matplotlib-25960的补丁通过了137项既有公开测试，却未通过官方针对问题本身的测试——模型只验证了“没改坏”，没验证
“修好了”。高分Agent的通用做法是先写出能复现所报问题的失败用例，再修复至其通过。据此冻结[v21](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)：
- [复现指引](../../src/harnessix/product_config/agent_context.py)`harnessix.coding-reproduction/v1`：修改源码前在与最相关测试相邻的既有测试目录
  中新建`test_harnessix_scratch.py`（Django置于既有`tests/<app>/`包内），用公开测试Profile只选该文件确认按所报原因失败，修复后与最相关既有测试
  一起重跑；不得修改既有测试文件。
- [草稿约定](../../src/harnessix/product_config/coding_scratch.py)（`test_harnessix_scratch*.py`文件或任意深度`harnessix_scratch/`目录）由
  [补丁收集](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/predictions.py)排除，永不进入交付补丁，因而不会与官方测试补丁冲突；Review“净改动为空”的判断同样忽略草稿。

[v51](../../benchmarks/swebench/verified-5-reproduction-v51/preregistration.json)首项即停止：模型按初版指引在不存在的`harnessix_scratch/`目录下创建文件，
工作区快照在规划期抛出`workspace_parent_missing`，该码不在准备期可回传白名单，被保守记为`uncertain_effect`中断Turn并停止诊断
（[结算](../../benchmarks/swebench/verified-5-reproduction-v51/settlement.json)0.5479725元，另保留3.897456元）。规划期对模型所请求路径的只读观察
尚无路由计划与效果，故[准备期白名单](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/trusted_action_session.py)纳入`workspace_parent_missing`、`workspace_path_denied`、
`workspace_snapshot_limit`，作为失败结果回传模型改正；宿主绑定、平台与观察故障仍失败关闭。草稿约定同时改为无需新建目录的文件形态。

### v52（v21修复后重跑）与草稿感知的工作流状态

[v52](../../benchmarks/swebench/verified-5-reproduction-v52/preregistration.json)完整执行5项，费用5.547864元（单项约1.1元，稳定目录下缓存命中87%～93%），
[官方评测](../../benchmarks/swebench/verified-5-reproduction-v52/official-partial.json)1/5（xarray-4695），空补丁3。三个空补丁同根：模型先写复现草稿并运行，
测试失败后工作流进入诊断阶段，而重新开放Patch要求先重读“上次Patch触及的全部文件”——此时即草稿测试；模型只重读源码，Patch始终不可见，
反复读取直至预算耗尽。重读门禁本为防止基于过期内容修改已改文件，对只运行不再修改的草稿无意义。
据此在[工作流视图](../../src/harnessix/product_config/coding_tool_view.py)的草稿模式下以视图专用投影剔除Patch调用中的草稿文件：仅含草稿的Patch仍触发
强制测试（运行复现），但重读集合为空、失败后可立即修改源码；首次Patch截止只计入触及可交付文件的Patch。默认模式下行为不变。

### v53新鲜泛化集（停止于8/25）与v22协议稳健性

[v53](../../benchmarks/swebench/generalization-25-v53/preregistration.json)（v21＋Profile v8，600K/40/1800秒）执行8项后停止
（[执行摘要](../../benchmarks/swebench/generalization-25-v53/execution-summary.json)）：已尝试8项中7项非空补丁、4项自主闭环，已知费用7.026663元、
保留3.897456元。第8项模型单次响应发出超过`max_tool_calls_per_step=8`的并行调用，流解析以`tool_index_limit_exceeded`中止于用量帧之前，
费用未知且非传输失败，按冻结策略整轮停止；不续跑、不拼接。收敛指引鼓励“同批发出独立读取”，却从未告知单响应上限。
据此冻结[v22](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)：
- [指令片段](../../src/harnessix/product_config/agent_context.py)`harnessix.coding-tool-call-cap/v1`按计划预算明确单响应工具调用上限；
- [失败隔离](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/execution_costs.py)在显式开启时将调用组发布前失败的`provider_invalid_provider_output`
  （无任何工具效果）与传输失败同样按足额预留隔离，Case记失败但不停整轮；其余条件（尝试闭合、无未知摘要、已结算尝试可估价）不变。

### v53前8项部分官方评测与两项改进

[v53前8项官方评测](../../benchmarks/swebench/generalization-25-v53/partial8-official-summary.json)（只读、非预注册指标，预构建镜像）：
**Resolved 4/8**（requests-1766、xarray-3677、scikit-learn-13135、sphinx-9230），空补丁1（即触发调用上限的sympy-13878），error 0。
3项未解决中两项为近失：pylint-8898仅2/20隐藏用例（正则边界）失败、pytest-6197仅1/148失败；评测器`missing_module`标记为误导，
实为真实断言失败。二者均只运行了复现草稿或单个测试id，从未运行覆盖改动代码的完整既有测试文件。pylint-8898另有4次Patch因
`files`被字符串化且缺少末尾`}]`而被拒（内容完整、调用正常结束）。据此：
- [参数还原](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/agent/argument_normalization.py)在严格解析失败、且文本以已闭合的内层容器结尾时，仅补齐末尾缺失的外层闭合符再严格解析；
  值中途截断、未闭合字符串、多余闭合仍原样交给严格校验拒绝。
- [复现指引](../../src/harnessix/product_config/agent_context.py)升级为`harnessix.coding-reproduction/v2`：覆盖问题隐含的边界，修复通过草稿后运行覆盖改动代码的
  完整既有测试文件（而非单个测试id）并修复失败。


### v54新鲜泛化集（停止于17/25）与两处确定性拒绝误判

[v54](../../benchmarks/swebench/generalization-25-v54/preregistration.json)（v22＋Profile v8，400K/40/1800秒，费用停止线46元）执行17项后停止
（[执行摘要](../../benchmarks/swebench/generalization-25-v54/execution-summary.json)），已知费用13.54842元、无保留。
[前17项官方评测](../../benchmarks/swebench/generalization-25-v54/partial17-official-summary.json)（只读、非预注册指标）：**Resolved 9/17**，空补丁1，error 0。
正常完成的10项解决8项；`budget_exceeded`的6项仅解决1项。

停止根因：pytest-10081对已存在的复现草稿发出`create`，[Patch校验](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/delivery/trusted_action.py)以通用`KernelError`拒绝
“目标存在性与操作不符”，不在可回传的准备期拒绝集合内，被记为`uncertain_effect`中断Turn并停止整轮。同类还有`delete`/`edit`缺失目标
（规划器分别抛出`delivery_no_change`、`delivery_source_changed`）。修复：规划前先确认目标存在性与操作相符，不符时给出确定的
`workspace_patch_target_exists`/`workspace_patch_target_missing`准备期拒绝；后像不符仍属规划完整性故障、保持失败关闭。准备期拒绝
只有在Review绑定原计划且Route仍待批准时才报告为`failed`，批准后的执行期错误仍为未知。

轨迹统计（308次请求）：51次请求的工具调用因不在当前阶段可调用集合内被拒（`unknown_tool`），9次为草稿SHA不符的重复Patch。
后者为v21草稿投影缺陷：失败的仅草稿Patch被投影为空路径集，重读门禁退化为强制重试Patch，模型无法读取草稿取得正确SHA
（xarray-4629连续7次）。修复：[工作流视图](../../src/harnessix/product_config/coding_tool_view.py)把失败且只改草稿的调用（无任何效果）
连同结果移出视图；成功的仅草稿Patch仍触发强制运行复现。预算耗尽的6项峰值上下文仅20K～28K、缓存命中91%～93%，累计原始Token
却已达400K上限。

### v23：工具门禁说明

[v23](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)（v22之上）只开启工作流视图的门禁说明：v54在308次请求中有51次调用了
当前阶段不可调用的工具，模型只收到“工具未注册”，不知道应先重读上次Patch改动的文件（xarray-4629连续10次）。说明经
`ModelRequest.tool_notice`追加到本次目录说明（尾部系统消息，不改变缓存前缀）；可执行集合、门禁与拒绝事实不变。
v23同时启用有界输出预留：单Case最坏已知费用原把全部Token按较高的输出费率计价；有界版本以“每请求输出不超过provider
上限、请求数（含摘要与重试，见`require_request_slots`）不超过`max_steps`”约束输出部分，其余Token只能是输入，按最高输入费率计价。
40步×4096输出、400K预算下单Case预留由18.30元降至约13.30元（仍覆盖未知请求预留），使剩余预算能完整承接25项；旧版本公式不变。

### DeepSeek-V4.1-Flash接入（2026-10-16）

[模型目录](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_settings.py)由百炼专用推广为`CatalogModel`：每项绑定端点、计费方、区域、缓存模式
（`explicit_tail`打标记／`automatic`服务端自动前缀缓存）与思考开关格式；原qwen条目取值不变。新增`deepseek-flash`：
[官方价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing)按高峰时段计价（未命中2、命中0.04、输出8元/百万Token；
空闲时段减半，账本因此偏保守），自动缓存无创建附加费、创建按未命中价；上下文1M；思考固定关闭。

d1开发运行（[预注册](../../benchmarks/swebench/deepseek-dev-25-d1/preregistration.json)）前6项全部以`usage_shape_or_order_invalid`失败：
DeepSeek把用量放在`finish_reason`分片内，旧解析只接受独立用量分片；v22协议失败隔离按设计跳过而不停整轮，操作者因此手动停止。
6次尝试的用量未知，按每次完整未知请求预留0.532768元结算（共3.196608元，实际账单约每项0.01～0.02元）。修复[流解析](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/models/_chat_stream.py)
后d1作废、开发集以新计划d2整体重跑（不与d1拼接；开发集不作泛化结论）。
d2开发运行前2项因本机代理瞬时连接失败（`httpx_connect_failure`，与v47丢失9项同因）被隔离，操作者停止。由此冻结
[v24](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)：v23之上仅把连接建立重试固定为3次（请求未发出，不违反无重试/无重采样）。
d3（v24）前2项补丁均已完成并通过公开测试（pytest-7982补丁与v54已解决的补丁逐字相同），却在强制`git_review`时被DeepSeek调用其他
工具而整Turn失败（`swebench_model_response_invalid`）；独立探测中DeepSeek均遵守强制选择，长上下文实跑中偶发违约。由此冻结
[v25](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)：违约调用沿原拒绝路径无效果记录并在原预算内纠正。d3已知费用按全未命中上界
0.375634元、在途1次按完整预留结算。

d4（v25）停止于3项：pytest-7982中DeepSeek的`create`缺`mode`，反馈只列顶层字段（“缺少必填字段：无”），模型连续50次盲目重试至预算耗尽；
django-13343的参数JSON畸形使整Turn失败；三项缓存命中仅10%～38%（目录/预算说明插在指令与历史之间，前缀只覆盖指令3712个Token）。
已知费用按完整用量分区价2.644920元、1次未知按完整预留结算。修复：参数校验位置反馈（全局）、[v26](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)
工具参数有界修复与自动缓存`stable_tail`布局。

d5（v26）首项0.06元：参数位置反馈生效（`files[1]：create需要…mode`后下一次即修正），但修复后测试挂起超时，被判为公开测试
不可用而停止整轮。由此冻结[v27](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)：Profile超时按代码级测试失败进入诊断修复。

### d7开发集完整结果（DeepSeek-V4.1-Flash，v27）

[d7](../../benchmarks/swebench/deepseek-dev-25-d7/preregistration.json)完整执行25项（Docker重启后），自主闭环20项、非空补丁22项，
已知费用4.68元；[官方评测](../../benchmarks/swebench/deepseek-dev-25-d7/official-summary.json)**Resolved 16/25（64%）**，基础设施失败0。
开发集，非泛化结论（同题v54 qwen3.8-max为9/17部分结果）。空补丁3项中2项为修复后仍畸形的参数JSON使整Turn失败，据此把该情形改为
单次调用的固定拒绝（`invalid_arguments_json`），模型重发；拒绝结果按原因逐字配对校验。

### v55新鲜泛化集（DeepSeek-V4.1-Flash，v27＋逐次JSON拒绝）

[v55](../../benchmarks/swebench/generalization-25-v55/preregistration.json)完整执行25项（与此前125项全部不相交，执行前冻结），
非空补丁23项，已知费用5.72元；[官方评测](../../benchmarks/swebench/generalization-25-v55/official-summary.json)**Resolved 12/25（48%）**，
基础设施失败0、空补丁2、模糊失败1。这是当前系统在未见题上的真实pass@1；开发集d7为16/25（64%）。分析v55坏例后v55转为开发用途，
下一次泛化测量须使用另一组新题。

v55坏例归因（13项）：6项在57～59次请求处触及60次上限（其中sphinx-11445在参数错误后只剩强制Patch、无法重读取得SHA而连续被拒）；
其余多为公开测试通过但隐藏测试未过的错误修复。由此：[v28](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)失败Patch后保留读取；
下一轮计划预算提高到100次请求／3M Token／2700秒（[v56](../../benchmarks/swebench/generalization-25-v56/plan.json)执行前冻结）。

v55r（v28，100次请求／3M）前6项全部自主闭环（含v55中预算耗尽的sphinx-11445与xarray-6992），第7项matplotlib-24177一次响应
退化为4096个输出Token被截断，`provider_max_output_tokens`不在质量失败集合而停整轮（已知费用1.43元）。由此冻结
[v29](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)：所有尝试响应身份与用量已知时，输出上限截断计为该Case的
`swebench_model_output_truncated`质量失败，独立Case继续；响应未知时仍失败关闭。

v55r3（v29）前15项中14项闭环，第16项astropy-14096以与现有内容相同、但SHA过期的`replace`改写复现草稿：规划器先报“无变化”，
Review只在SHA也一致时绑定无变化拒绝，未绑定即为`uncertain_effect`并停整轮。修复：[`_desired_files`](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/delivery/trusted_action.py)
对`replace`与`edit`一样在规划前核对SHA，SHA不符先于无变化判定成为可纠正拒绝。

v55r3前15项官方评测7/15，与v55同组15项（7/15）持平：稳健性修复使预算耗尽题闭环，但补丁仍错，瓶颈转为修复质量。由此冻结
[v30](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)：对已求证`thinking_type`格式的模型开启原生思考，不回传推理内容
（实测deepseek-flash在带工具多轮中不强制回传），输出上限放宽到8192以免推理挤占回答；计划参数须声明`thinking: enabled`。

v55t首项第二次请求被DeepSeek以400拒绝：思考模式下带工具调用的历史助手消息必须携带`reasoning_content`（此前探测为假阴性）。
实测该字段为空串即被接受，故[映射](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/src/harnessix/models/_chat_mapping.py)在`thinking_type`且开启思考时为每条历史助手消息补
`reasoning_content`（不存储也不回传推理内容；每次请求补法一致，缓存前缀稳定）。v55t作废，以v55t2重跑。
v55t2首项第9次请求再遇400：DeepSeek思考模式只支持`tool_choice: auto`（`required`与指定函数均拒绝）。修复：思考模式下不发送
`tool_choice`，强制与required改由视图收窄的可执行集与目录说明约束，调用其他工具沿v25拒绝路径。v55t2作废，以v55t3重跑。

v55t3（v30高强度思考）首项单步推理增至5K～8K Token、第12次请求整段被8192上限截断，单项约2元，超出预算承受范围，操作者停止；
思考模式暂不采用。

### v56新鲜泛化集：13/25（52%）

[v56](../../benchmarks/swebench/generalization-25-v56/preregistration.json)与此前150项全部不相交，执行前冻结计划、配置与宿主；配置仅依据
开发集证据选定（v29，v55r4同题13/25对v55的12/25），不重试、不拼接。完整执行25项，非空补丁25项，已知费用8.78元；
[官方评测](../../benchmarks/swebench/generalization-25-v56/official-summary.json)**Resolved 13/25（52%）**，空补丁0、基础设施失败0、错误0。
这是当前系统（deepseek-flash，非思考）在未见题上的真实pass@1；上一组新鲜集v55（v27）为12/25（48%）。

### 目标提高到pass@1≥65%：A（deepseek-v4-pro）＋C（自我校验），100元新周期

用户同意改用[deepseek-v4-pro](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_settings.py)（同一价格页高峰单价：未命中9、命中0.3、输出27元/百万Token；
协议与Flash相同，实测用量随结束分片、自动缓存命中96%）并加入[v31](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)收尾前自我校验。
v57（Flash复现）在执行任何Case前停止，其25项保持未见，留作Pro配置的新鲜终测集。

p1（Pro＋v31，v56同题）前3项闭环、费用1.17／0.50／0.35元，但缓存命中仅13%～22%且固定约1400 Token；首项在强制`git_review`阶段
连续8次`unregistered_tool`。探测定位两个系统性原因：DeepSeek把末尾system说明并入开头（前缀在指令后分叉），指定函数`tool_choice`
改写提示渲染。修复后同构多步探测命中升至70%并随历史增长。p1在第4项中停止并按账本结算（3.96元＋预留2.36元）。

p2（Pro＋v31＋缓存布局修复，v56同题）缓存命中升至约78%，单项约0.73元；费用停止线于第11项后触发（8.02元）。
[前11项官方评测](../../benchmarks/swebench/deepseek-pro-dev-p2/partial11-official-summary.json)**9/11**（Flash v56同11项为6/11）；
2项触及1.2M Token上限。开发集信号，非泛化结论。据此v57p终测在执行前把单Case Token预算提高到2M。

**v57p终测（新鲜25项，deepseek-v4-pro＋v31，2M Token/题）**：[官方结果](../../benchmarks/swebench/generalization-25-v57p/official-summary.json)
**14/25 = 56%**（目标65%未达成）；已知费用29.90元＋预留2.36元，25项全部执行、24项非空补丁。官方评测器写出results.json后
因超时实例（sphinx-8269，linkcheck挂起1800 s）的线程在解释器退出时阻塞约6小时，终止后以[导入脚本](../../benchmarks/swebench/generalization-25-v57p/import-host.py)
只读核验原官方产物。11项未解决中7项以budget_exceeded结束，均为“修改→测试失败”或“锚点缺失Patch”循环耗尽2M Token：
原流程测试失败后永远无法进入Review，锚点缺失时模型不知改动已应用。据此v32开放有界修复循环后的Review并给出锚点定位事实。

**v58（新鲜25项，pro＋v32修复循环上限）**：费用停止线45元低于“已知费用＋单Case最坏预留约27.7元”所需，第21项后触发停止
（已知20.86元），预测不完整，**无完整官方成绩**。前21项[诊断性官方评测](../../benchmarks/swebench/generalization-25-v58/partial21-official-summary.json)
13/21（约62%，非预注册指标）；v32生效：测试失败循环在约1M Token内经Review收尾，2M耗尽仅1项（真实复杂调查）。
新根因：2项空补丁均为最后一次Patch恢复原代码、Review显示无改动而重新开放的目录无说明（模型调用已关闭工具后宣称完成）；
1项16次提交old_text与new_text相同的编辑而只得到“取值不符合合同”。据此v33说明空改动重新开放，并以固定措辞报告无变化编辑。
后续新鲜测量的费用停止线按“预计总费用＋单Case最坏预留”设定（65元）。

**v59（新鲜25项，pro＋v33）**：前3项无一完成（1项真实难题耗尽2M，2项流式回复被对端中途断开`httpx_protocol_failure`），
宿主系统性故障保护取消整轮（已知8.19元＋预留7.08元），无成绩。用户要求经本机代理连接DeepSeek：v34以显式
`proxy_url=http://127.0.0.1:7890`连接（经代理的流式探测正常），工作流与预算不变。

**v60（新鲜25项，pro＋v34经本机代理）**：17项后停止（已知24.09元）：模型把pytest选项当作选择器被参数校验拒绝，
旧证据规则判为“公开测试不可用”并停止整轮。经代理后未再出现流式断开。根因与v35修复（均为通用规则）：
参数被拒的Profile调用移出工作流/证据投影；连续8次验证失败后强制Review；Django/SymPy原生入口无选择器时不跑全量套件
（v57p/v58/v60共5次300 s超时），Profile v9以明确原因快速失败。

**未解决项根因汇总（v57p＋v58前21＋v60前16，共27项有官方结果的未解决项）**：16项正常收尾且最终公开测试通过，
但隐藏测试未过——修复逻辑错误或不完整（主导类别）；8项budget_exceeded（多在v32之前）；2项空补丁（v33已修）；1项截断。
23项非空未解决补丁中13项与参考修复改动同一文件、8项部分重叠、2项不同文件：定位基本正确，主要差距在修复正确性
与覆盖范围（参考修复常同时修改同类实现，如其他打印器/后端）。改动既有测试文件与是否解决无明显关联（未解决2/23，已解决2/35）。

**v61（v36）在第2项后人工中止（1.40元，无成绩）**：Profile v9的SymPy入口以`runpy`运行`bin/test`但未把脚本目录置于
`sys.path`首位，`bin/test`导入同目录`get_sympy`失败，所有SymPy公开测试启动即失败（单元测试的伪造`bin/test`未覆盖该导入）。
已在任何计分使用前原地修正v9（真实SymPy/Django镜像中验证：选择器运行通过、空选择器给出明确原因），并补充覆盖该导入的回归测试。
中止的v61运行配置记录的是有缺陷的v9。随后以同一冻结题集重跑为v61r：缺陷属于测试基础设施而非Agent行为，重跑前未改动任何Agent逻辑；
v61中已执行的2项在报告中单独标注。

**v61r（新鲜25项，pro＋v36，Profile v9修正后）**：25项全部执行，[官方结果](../../benchmarks/swebench/generalization-25-v61r/official-summary.json)
**12/25 = 48%**（django 7/11、sympy 5/12、sphinx 0/2；此前从未执行的23项为11/23）；已知35.02元＋预留4.72元。空补丁4
（2项预算耗尽、1项传输故障、1项纯文本截断）。题集只剩django/sympy/sphinx（sympy占12项），难度高于此前新鲜集。
两轮完整新鲜测量合计26/50 = 52%（v57p 14/25、v61r 12/25），未达65%目标。证据中“最终公开测试失败”标记与官方结果不一致
（4项标记失败者官方已解决），只作诊断参考。

**v37（宽输出上限）**：v61r的13项未解决中8项并非修复错误——输出截断2、传输故障2、预算耗尽4。v37在v36之上把非思考模式
单次响应输出上限由4096提高到8192（DeepSeek经代理实测接受），单Case最坏预留随之由约27.7元升至约32.7元；工作流不变。
用户再次追加40元（周期上限180元）用于v37的新鲜测量v62。

**v62（新鲜25项，pro＋v37，8192输出上限）**：25项全部执行、全部非空补丁，已知30.30元；[官方结果](../../benchmarks/swebench/generalization-25-v62/official-summary.json)
**18/25 = 72%**（django 9/13、sympy 9/12），空补丁0、error 0，**首次在完整预注册新鲜集上达到≥65%目标**。
注意：题集只含django/sympy（剩余候选池组成），单轮25项的抽样波动较大；三轮完整pro新鲜测量合计
44/75 = 58.7%（v57p 14/25、v61r 12/25、v62 18/25）。

**P0-1反事实评测（零模型费用，诊断性）**：在v57p/v61r/v62共75项上，按序重放Agent自身成功的Patch调用重建各时点补丁
（重放全部调用与实际交付补丁逐字节一致75/75）。首次Review时补丁与最终交付不同的19项（3项首次Review时为空），其首次Review补丁经
[官方评测](../../benchmarks/swebench/counterfactual-p0-first-review/official-first-review.json)：Review后的继续修改**挽救5项、改坏3项**、
两者皆对6项、皆错5项，净+2，自我校验应保留。“未再Review即交付最后一次已Review状态”的策略只影响4项（+2/−1），净+1，属噪声级。
首次Review后的阶段占已Review题Token的49%；限制其步数（10/20/30步）可省26%/14%/9% Token，但会丢失5项挽救中的3/2/1项。
结论：工作流层面的收尾与预算策略已接近收益上限，剩余差距主要来自修复本身的正确性。

**v38（方向3：复现门禁）**：反事实与逐题审查显示，“问题示例本可抓到错误补丁”的9项中8项未复现即改源码、2项复现未原样使用问题示例，
既有复现指令（v21）基本未被执行（75项中仅26项写了复现草稿，且未带来正向差异）。v38把建议改为可验证的门禁：Runtime新增视图调用准入
（`ModelToolCallAdmission`），首次改源码前须有复现草稿测试以代码级失败结束，有界自动解锁；自我校验要求原样运行问题示例。
预期净收益约+3～6pp（中心约+4pp），尚未测量；单轮25项无法分辨该幅度，需配对验证。

**d38（v38复现门禁的配对开发验证）**：费用停止线在第11项后触发（已知20.75元＋预留2.47元）；[11项官方评测](../../benchmarks/swebench/deepseek-dev-d38/attempted-official-summary.json)
3/11。预注册标准（6个目标中≥3项转为通过）**未达成**：已运行的5个目标中仅django-11433由错转对（1/5），sympy-23262未运行到。
门禁按设计生效——5个目标全部先写复现草稿并确认失败，再改源码——但随后均反复“修改→测试失败”，复现正确而修复仍不正确。
伤害对照3项无门禁导致的退化（sympy-11618为首个请求的传输故障），随机翻转对照4项均无变化；同11项成本20.75元对基线17.99元（+15%）。
结论：剩余错误的瓶颈是修复能力本身，不是是否复现；方向3单独的预期收益（约+4pp）未得到支持，v38不作为下一轮新鲜测量的默认配置。

**方向2可行性（候选选择器，诊断性）**：从历史运行中取同一Case两份非空补丁且官方结果一对一错的[19个决定性配对](../../benchmarks/swebench/judge-feasibility-direction2/summary.json)，
让deepseek-v4-pro仅凭问题描述与两份diff选择（A/B顺序各一次）。非思考模式两次独立运行：两种顺序都选对11/19，顺序相关6～7/19，
预期选择准确率约75%（随机50%），每次比较约0.01元；存在明显首位偏好（A被选24/38），双顺序一致性可抵消。思考模式在9次调用中5次
用满16384输出Token仍未给出答案、每次约0.36元，判为不适用并提前停止。首条轨迹信号：异常结束（预算耗尽/截断/传输）的题仅3/19通过，
是补采第二候选的首选对象。

### 百炼部署的DeepSeek与v39全程思考（2026-10-27，100元新周期）

用户决定：以阿里云百炼连接DeepSeek，预算重置为100元新周期（此前费用不计入），目标为提升新鲜泛化集上的任务完成率（完成率优先、成本次之）。
DeepSeek官方价格页写明`deepseek-v4-pro`即`DeepSeek-V4-Pro-0813`，与百炼`deepseek-v4-pro-0813`为同一模型版本；同一前缀两端Token数逐一相同
（非思考7235、思考7316）。百炼与直连的未命中输入与输出单价相同，差异在缓存命中：直连0.30、百炼隐式缓存按输入单价20%（忙时1.8）；
按v57p/v61r/v62共75项实际用量（命中86%）折算，同时段百炼贵约75%。百炼忙时为北京08:00～22:00、闲时22:00～次日08:00（全部单价减半），
DeepSeek直连高峰只在工作日9:00～12:00、14:00～18:00。

经本机代理的协议探测（合计约0.5元，诊断性）：

| 事实 | 结果 |
|---|---|
| 切换思考对前缀缓存 | 直连与百炼相同：开启思考后整段未命中，切回非思考原缓存仍在；思考/非思考各维护一份缓存 |
| 百炼思考与强制工具选择 | `tool_choice="required"`与指定函数均被接受（直连思考只支持`auto`）；历史助手消息无需`reasoning_content` |
| 推理长度上限 | `max_tokens`包含推理（推理用满300并以`length`结束）；`thinking_budget`不约束（预算200时推理1122） |
| 百炼流式用量 | 只有`prompt_tokens_details.cached_tokens`，无缓存创建字段、无命中/未命中拆分 |
| 推理长度样例 | 简单步骤50～300 Token，需要分析的步骤约1200 Token |

实现（通用规则，无逐题逻辑）：

- [模型目录](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/run_settings.py)新增`deepseek-v4-pro-0813`（公开名`harnessix-deepseek-v4-pro-0813-bailian`）：按百炼闲时单价冻结
  （未命中4.5、命中0.9、创建4.5、输出13.5元/百万Token），并绑定计价时段`BillingWindow(Asia/Shanghai, 22:00, 08:00)`；
  [执行循环](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/execution.py)在每个未终态Case开始前要求“当前处于窗口内且剩余时长≥Case墙钟预算＋10分钟”，
  否则以`swebench_billing_window_closed`停在Case之间，已完成Case保持终态，下一窗口内原样恢复。由此每个请求都按冻结的闲时单价发生。
- `OpenAIChatConfig.implicit_cache_usage`：百炼隐式缓存只报告命中数时，创建记0、未缓存为输入减命中，使成本口径完整；其他端点不变。
- [v39全程思考](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)只建立在v37之上（不与v38复现门禁或v30原生思考组合）：每个模型步骤开启思考，
  工作流与强制工具选择不变；输出上限16384（在宽输出8192之上再留8192推理余量），SSE帧上限40000、响应字节上限12 MiB；推理内容不回传历史，
  不混用思考与非思考，缓存只维护一份。只开放给实测思考时仍接受强制`tool_choice`的端点（当前仅百炼`deepseek-v4-pro-0813`）。
- 单Case最坏预留（2M Token、100步、Case外未知请求各一）随输出上限上升：v39按闲时单价25.09元，v37同端点17.61元。

验证：新增[百炼与v39测试](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/tests/evals/swebench/test_bailian_full_thinking.py)、隐式缓存用量与思考保留强制选择的
[映射/流测试](https://github.com/carrie1988/Harnessix/blob/e1ea8af7faa93e93c5ee4d1bc3626189ec4b5bd1/tests/models/test_prompt_cache.py)、计价窗口停于Case之间并可恢复的[执行测试](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/tests/evals/swebench/test_failure_isolation.py)；
`tests/models`与`tests/evals/swebench`全部通过，仅4项重试相关用例失败，与改动前HEAD完全相同（既有问题）；`tests/product_config`中的git用例
因本机`/usr/bin/git` 2.24不支持`--object-format`在HEAD上同样失败，与本改动无关。

**单题Token上限反事实（零模型费用，诊断性）**：对v57p/v61r/v62共75项，按每步累计Token（模型步骤＋压缩）重放Agent自身成功的
Patch调用，重建“累计Token最后一次不超过上限时”的补丁快照（全量重放与实际交付逐字节一致75/75，Token与执行摘要逐项对平75/75），
超过上限的Case以快照经[官方评测](../../benchmarks/swebench/token-cap-counterfactual/summary.json)（空快照记未解决），未超上限的Case保持原官方结果：

| 单题上限 | 官方通过 | 变化 | 费用（按Token比例近似） | 每解决一题 |
|---|---|---|---|---|
| 2M（现行） | 44/75（58.7%） | — | 95.22元 | 2.16元 |
| 1.5M | 45/75（60.0%） | 失1得2 | 83.70元（-12%） | 1.86元 |
| 1M | 45/75（60.0%） | 失3得4 | 67.08元（-30%） | 1.49元 |

超过1M的24项占总费用71%而只贡献7项通过；其中4项在1M时的补丁正确、此后继续修改反而改坏（django-11433、matplotlib-25311、
sphinx-8269、sympy-18763）。局限：真实1M预算会更早触发预算压力收尾，轨迹与“截断快照”不完全相同；样本内比较，非新鲜测量。
据此v63两臂的单题上限取1M（两臂相同，配对不受影响），d39冒烟保持已冻结的2M。

**d39冒烟（v39，百炼，开发集前3项）未通过门槛**：首项第12步（首次修改源码后、只开放验证工具的强制步骤）被百炼以HTTP 400拒绝，
无用量，`swebench_cost_incomplete`停止整轮（已知0.41元＋预留1.35元）。按会话Item以生产历史映射重放得到原始错误：
`InternalError.Algo: grammar validation or compilation failed: sandbox grammar compile timed out`——百炼对`tool_choice="required"`
编译约束解码语法间歇超时（同一状态思考/非思考共9次中3次），与思考与否无关；同一状态不发送`tool_choice`的6次采样（思考与非思考各3次）全部返回工具调用、
无纯文本回复。修复（通用、按端点绑定）：目录为百炼DeepSeek设`omit_tool_choice`，Provider不发送`tool_choice`，`required`/指定工具
由可执行集收窄、目录说明与Runtime校验约束（同DeepSeek思考模式路径）。v37/v39在百炼上均受影响，故v63两臂在修复后重新冻结，
并先以d39b重跑冒烟（同开发集，同门槛）。

**d39b（v39，修复tool_choice后重跑同一冒烟）未通过门槛**：3项均跑完（11～13分钟/项，共3.41元，成本完整、无传输与语法超时故障），
但全部以失败结束、官方0/3：2项在历史超过约6.5万Token触发压缩时，摘要请求（无工具、输出上限2048）开启了思考，2048 Token全被推理
用尽而无摘要正文（`invalid_provider_output`）；1项单步推理用满16384被截断（另1项单步达16134）。修复为[v40](https://github.com/carrie1988/Harnessix/blob/4992c2e7937ef7da35fad6468e0acee7940a9cbc/src/harnessix/evals/swebench/compact_surface_config.py)：
只在提供工具的步骤开启思考（`thinking_tool_steps_only`，摘要与收尾回复不思考），单次输出上限放宽到32768（百炼流式约60字节/Token，
字节上限不变、帧数上限80000）；1M单题预算下单Case最坏预留仍约15元。v39保持冻结语义（d39/d39b记录可复核，宿主副本见
`benchmarks/swebench/deepseek-dev-d39b/hosts/`）。v63思考臂改用v40，并先以d39c重跑同一冒烟。

**d39c（v40冒烟）**：执行2项（费用停止线35元按2M预算下v40单Case最坏预留约28.6元只够容纳2项，属停止线设置偏低），两项均正常完成
（无协议、传输、计费与截断失败；压缩摘要4次全部成功）：django-14017 34步、25分钟、2.59元、**官方通过**（该题在v57p与d38非思考运行中
均未解决）；astropy-13977 64步、32.5分钟、4.11元、未通过。门槛中“每项≤4元”超出0.11元（2M预算下用了182万Token；v63的1M上限下
同一轨迹约2.2元），其余全部满足，判定机制门槛满足并如实记录该偏差。思考使单步平均约45秒、单步推理最长约1.35万Token。
据此把带计价时段的价格快照有效期由24小时放宽到72小时（思考配置25项约需两个夜间窗口，仍逐Case按窗口准入），其余价格仍为24小时。
`benchmarks/swebench/deepseek-dev-d39*`保存三次冒烟的执行摘要与已执行Case的官方诊断结果。

**v63t（新鲜25项，百炼deepseek-v4-pro-0813＋v40工具步骤思考，1M Token/题）**：[官方结果](../../benchmarks/swebench/generalization-25-v63t/official-summary.json)
**17/25 = 68%**（django 10/14、sympy 7/11），达到预注册成功标准（≥17/25）；25项一次跑完、无基础设施失败，error 0，空补丁2；
已知30.93元（闲时单价，平均1.24元/项，最高3.19元）。结局：正常收尾19项（14通过）、1M预算耗尽5项（3通过，与1M截断反事实一致）、
单次输出用满32768截断1项（空补丁）。推理占输出Token的91%。题集与v62同为django/sympy（剩余候选池组成）。
配对臂v63n（同25项、v37非思考）首晚执行20项后按计价时段停在Case之间，当晚22:01续跑剩余5项；v40是否成为默认按预注册规则
（v63t比v63n多解决≥2项）在v63n官方评测后判定，此前不作采用结论。

**默认配置决定（2026-10-28，用户拍板）**：后续新鲜测量的默认配置由v37改为**v40**（百炼deepseek-v4-pro-0813、工具步骤思考、
单次输出32768、1M Token/题、闲时计价窗口）。该决定在v63n完成前作出，未等待预注册的配对采用规则（v63t−v63n≥+2）；v63n仍按冻结配置
跑完并作为同题对照披露，配对结果不改变本决定的记录。产品（非评测）侧的Provider配置尚无思考相关字段，百炼DeepSeek的思考开关、
不发送`tool_choice`与工具步骤思考尚未进入产品默认值，需另行设计。
