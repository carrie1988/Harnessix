---
doc_type: change-design
status: reviewing
version: 1
code_revision: 334d02c96fea68faaef1e5f727799e36e98b0853
owners:
  - core
modules:
  - evals
  - models
  - governance
related_adrs:
  - docs/adr/0196-evaluation-code-keeps-only-the-engineering-task-pack-chain.md
  - docs/adr/0120-system-neutral-evaluation-platform.md
  - docs/adr/0018-versioned-token-cost.md
related_tests:
  - tests/governance/test_evals_package_boundary.py
  - tests/governance/test_contract_import_boundary.py
  - tests/governance/test_generated_specs.py
  - tests/evals/test_task_pack.py
  - tests/evals/test_engineering_task_pack.py
  - tests/evals/test_offline_suite_runner.py
  - tests/integration/test_task_pack_execution.py
  - tests/integrations/test_harnessix_eval.py
  - tests/models/test_costs.py
supersedes: []
---

# 评测代码移出产品安装包

## 1. 文档摘要

工程Task Pack、离线Suite与Compaction语义评测的代码从产品包`harnessix`移到仓库内的独立包
`harnessix-evals`（目录`packages/harnessix-evals`，导入名`harnessix_evals`）。只被评测使用的价格、计费上下文与
成本核算三个模块一并移入。产品wheel不再包含这些代码和Task Pack的Archive。各模块的行为、合同和接口描述
不变。决策见ADR 0196第9条。

## 2. 需求背景

ADR 0196的前一步删除了两套不再使用的评测子系统，保留的一套仍在`src/harnessix/evals`里随产品发布：24个
模块、约6,800行，外加三个Task Pack共约240 KiB的Archive。产品运行时不调用其中任何代码，`src/harnessix`下也
没有导入它的模块；它的使用者是CI脚本、测试和`integrations/harnessix_eval`。

`harnessix.models`里的`pricing.py`、`costs.py`和`billing.py`（约620行）情况相同：产品包里导入它们的只有评测
代码，其余使用者是接口描述生成脚本、一个升级探针脚本、一个离线示例和测试。

评测平台核心`evalkit`已经按ADR 0120放在`packages/evalkit`，不进入产品wheel、锁文件和SBOM。保留的评测代码
沿用同一做法。

## 3. 设计目标与非目标

目标：

- 产品wheel只包含产品运行时使用的代码；
- 评测代码作为一个依赖产品包的独立包存在，依赖方向只有“评测包 → 产品包”；
- CI的任务包校验、离线Suite、接口描述生成和全部测试在新位置照常运行；
- 移动的代码不改行为：除导入名、导入语句的排列和三个成本核算模块的模块说明外，模块内容逐语句相同。

非目标：

- 不把`harnessix-evals`发布到包索引，也不加入`uv.lock`；
- 不在产品包里保留`harnessix.evals`或`harnessix.models.pricing`等旧导入名的兼容入口；
- 不改模块文件名，不整理“Campaign”一词的含义，不修正已知的Campaign汇总缺陷（见第15节）；
- 不移动测试文件：`tests/evals`与`tests/models`下的测试只改导入名；
- 不修改`benchmarks/swebench`下已冻结的历史脚本。

## 4. 总体架构

```text
移动前                                      移动后
─────────────────────────────────────────   ───────────────────────────────────────────────────
src/harnessix/                 产品wheel     src/harnessix/                           产品wheel
├── evals/（24个模块、taskpacks/）           └── models/（Provider合同、适配器、用量）
└── models/
    ├── pricing.py                          packages/                                不进入wheel
    ├── costs.py                            ├── evalkit/src/evalkit/                 不导入harnessix
    └── billing.py                          └── harnessix-evals/
                                                ├── pyproject.toml                   依赖harnessix
packages/                      不进入wheel       └── src/harnessix_evals/
└── evalkit/src/evalkit/                            ├── 原evals的24个模块与taskpacks/
                                                    └── pricing.py、costs.py、billing.py
```

依赖方向：

```mermaid
flowchart LR
    Scripts[scripts与CI] --> Evals[harnessix_evals]
    Tests[tests] --> Evals
    Backfill[integrations/harnessix_eval] --> Evals
    Backfill --> Evalkit[evalkit]
    Evals --> Product[harnessix]
    Tests --> Product
```

`harnessix_evals`导入`harnessix`；`harnessix`不导入`harnessix_evals`与`evalkit`，由
`tests/governance/test_evals_package_boundary.py`检查。`evalkit`不导入`harnessix`（既有检查）。

## 5. 接口设计

| 接口 | 变化 |
|---|---|
| `harnessix.evals`及其子模块 | 导入名改为`harnessix_evals`及同名子模块；公共导出84个名字不变，延迟导出仍只有`run_coding_eval_suite` |
| `harnessix.models.pricing`、`harnessix.models.costs`、`harnessix.models.billing` | 导入名改为`harnessix_evals.pricing`、`harnessix_evals.costs`、`harnessix_evals.billing`；符号不变 |
| 旧导入名 | 不再存在，没有兼容入口 |
| 产品CLI | 不变；移动的代码没有产品子命令 |
| `make taskpacks`、`make contracts`、`make spec` | 命令不变；脚本自行找到评测包 |
| `make typecheck`与CI的`lint`任务 | `mypy`的目标增加`packages/harnessix-evals/src` |
| `python -m integrations.harnessix_eval from-suite` | 需要`PYTHONPATH`包含`packages/harnessix-evals/src`；`export-steps`不需要 |

评测包的三类使用者各有一处登记它的源码目录：

| 使用者 | 登记位置 |
|---|---|
| `pytest` | 根`pyproject.toml`的`pythonpath`增加`packages/harnessix-evals/src` |
| 直接运行的脚本 | `scripts/_source_packages.py`：导入时把`packages/evalkit/src`与`packages/harnessix-evals/src`加入模块搜索路径；`generate_engineering_task_pack.py`、`run_engineering_offline_suite.py`和`generate_specs.py`在导入评测包之前先导入它 |
| `integrations/harnessix_eval` | 调用方设置的`PYTHONPATH`，与evalkit相同 |

`scripts/recorded_task_pack.py`不是入口：它只被离线Suite脚本和测试导入，导入方已经登记了源码目录。

## 6. 数据结构与领域契约

合同的字段、校验和`spec/`下的接口描述逐字节不变，包括`coding-eval-*`、`compaction-semantic-eval-*`、
`price-snapshot-v1`和`cost-report-v1`～`v3`。三个内置Task Pack的清单与Archive随包移动，内容不变；
`scripts/generate_engineering_task_pack.py`的输出目录改为新位置，`--check`逐字节一致。

## 7. 流程与数据流

评测的执行流程不变：

```text
内置Task Pack ─► 物化固定Git基线 ─► Trial（正式Agent、Session、Trusted Action、Container检查）
      ─► Git证据 + 评分 ─► Run报告 ─► 同一Case多次Trial汇总（Campaign报告，按价格快照重算成本）
      ─► Suite进度账本与Case报告 ─► Suite报告 ─► 发布前检查后写入公开证据目录
```

变化的只有代码被找到的方式。直接运行脚本时：

```mermaid
sequenceDiagram
    participant U as make或CI
    participant S as 脚本
    participant H as scripts/_source_packages.py
    participant E as harnessix_evals
    U->>S: 以脚本路径运行入口脚本
    S->>H: 导入
    H->>H: 把packages下两个包的源码目录加入模块搜索路径
    S->>E: 导入评测模块
    E->>E: 导入harnessix（已安装的产品包）
```

内置Task Pack的资源目录由`task_pack.py`相对自身文件定位，随包移动后不需要调整。

## 8. 失败、恢复、取消与超时

评测链的失败分类、Suite恢复、取消与各处超时不变。新增的一种失败是找不到评测包：没有登记源码目录的进程
导入`harnessix_evals`时以`ModuleNotFoundError`失败，不会退回到旧导入名。

## 9. 持久化与事务

不涉及产品状态目录。Suite、Case与Run的私有目录布局、文件权限和写入顺序不变；已有的评测运行目录可以由
移动后的代码继续读取和恢复，因为落盘内容里没有模块路径。

## 10. 安全与信任边界

- 产品wheel不再携带评测代码与Task Pack的Archive，安装后的产品里没有可以物化仓库、自动回复审批的评测入口。
- Task Pack的可信来源规则不变：只按代码里登记的ID与版本加载，资源根目录由模块自身位置决定，调用方不能
  指定路径。
- 参考答案仍在`benchmarks/taskpacks/*/solutions`，不进入任何wheel，并被排除在产品的源码分发包之外。
- `scripts/_source_packages.py`只加入本仓库`packages`下的两个固定目录，路径由脚本自身位置推出，不读取环境
  变量或命令行参数。

## 11. 可观测与错误分类

错误码与遥测不变。评测一侧向Agent Runtime注入观测端口的位置随文件移动，行为不变。

## 12. 测试与验证

| 检查 | 结果 |
|---|---|
| `ruff check`、`ruff format --check` | 通过 |
| `mypy src packages/evalkit/src packages/harnessix-evals/src` | 通过 |
| 可读性策略 | 通过；只统计`src`，评测包不在统计范围内 |
| `scripts/generate_specs.py --check` | 通过；`spec/`没有差异 |
| `scripts/generate_engineering_task_pack.py --check` | 通过 |
| 文档门禁、SBOM校验、许可证扫描 | 通过 |
| 移动的27个模块与只改导入名的测试、脚本 | 逐文件比较语法树：除导入名、导入语句的排列和三个成本核算模块的模块说明外没有差异 |
| `tests/evals`、Task Pack集成测试、`tests/integrations`、`tests/models`、`tests/governance`、`tests/unit` | 失败集合与移动前一致 |
| `tests/governance/test_evals_package_boundary.py` | 产品源码不导入`harnessix_evals`与`evalkit`；产品包目录下没有评测与成本模块 |
| `tests/governance/test_contract_import_boundary.py` | 合同导入与接口描述生成仍不加载执行模块；延迟导出仍返回原对象 |
| 三个入口脚本 | 以脚本路径直接运行、以`python -m scripts.<名称>`运行都能导入评测包；`generate_specs.py`被测试按文件路径加载时同样可以 |

## 13. 源码与测试映射

| 变更 | 位置 |
|---|---|
| 新包 | `packages/harnessix-evals/pyproject.toml`、`packages/harnessix-evals/src/harnessix_evals` |
| 移动的评测模块与数据 | 原`src/harnessix/evals`下24个模块、`__init__.py`与`taskpacks/` |
| 移动的成本核算模块 | 原`src/harnessix/models/pricing.py`、`costs.py`、`billing.py` |
| 源码目录登记 | `scripts/_source_packages.py`；根`pyproject.toml`的`pythonpath` |
| 入口脚本 | `scripts/generate_engineering_task_pack.py`（含输出目录）、`scripts/run_engineering_offline_suite.py`、`scripts/generate_specs.py` |
| 只改导入名的使用者 | `scripts/recorded_task_pack.py`、`scripts/compaction_ledger_upgrade_probe.py`、`examples/kernel_cost_offline.py`、`integrations/harnessix_eval/suite.py`、`tests/evals`、`tests/models`、`tests/integration`、`tests/integrations`、`tests/agent`、`tests/context`下的相关测试 |
| Suite回填入口 | `integrations/harnessix_eval/__main__.py`：评测包只在`from-suite`分支里导入 |
| 类型检查 | `Makefile`的`typecheck`、`.github/workflows/ci.yml`的`lint`任务 |
| 治理 | `governance/readability-policy-v1.json`去掉`harnessix.evals`的公共导出快照、起止于`evals`的13条包依赖、只由`costs.py`产生的`models->context`，以及移动文件的1项超大文件与7项超大符号登记；`governance/sbom.cyclonedx.json`与`governance/license-scan-v2.json`随`pyproject.toml`摘要更新 |
| 测试 | 新增`tests/governance/test_evals_package_boundary.py`；`tests/governance/test_contract_import_boundary.py`为子进程登记评测包源码目录；`tests/governance/test_product_error_exposure.py`去掉对`evals`的排除；`tests/evals/test_task_pack.py`的Task Pack路径改为新位置 |

## 14. 部署、兼容与回退

- 产品wheel变小：少了约7,400行Python和约240 KiB的Archive；产品功能与CLI不变。
- 已安装用户不受影响：状态目录里没有这些模块产生的数据。
- 直接导入`harnessix.evals`或`harnessix.models.pricing`、`costs`、`billing`的外部代码需要改用`harnessix_evals`，
  并让`packages/harnessix-evals/src`可被导入。
- `examples/kernel_cost_offline.py`运行前需要把`packages/harnessix-evals/src`加入`PYTHONPATH`。
- `scripts/compaction_ledger_upgrade_probe.py`的`append`模式使用成本报告，在只安装了产品wheel的环境里不再可用。
- Harbor评测的宿主环境只装产品与evalkit：它使用的结果解析器与`export-steps`不导入评测包，不需要调整。
- 回退即撤销本次提交。

## 15. 风险与取舍

- 评测包不在锁文件里，没有独立的安装与发布步骤，只能从仓库源码使用。取舍：它只服务本仓库的CI与测试，
  与evalkit的处理一致；需要对外分发时再补构建步骤。
- 入口脚本靠导入`scripts/_source_packages.py`找到评测包，新增的入口脚本如果忘记这一步，会在没有登记源码
  目录的环境里导入失败。失败是立即且明确的，不会静默用错代码。
- 可读性门禁只统计`src`，移出的代码不再受超大文件、超大符号和包依赖登记的约束。类型检查与`ruff`仍覆盖它。
- 成本核算的测试仍在`tests/models`，与源码目录不再对应；测试目录的整理单独进行。
- “Campaign”在保留代码里指“同一Case的多次Trial及其汇总”，命名没有在这次整理。Turn以Provider类错误失败且
  单次报告结论为`invalid`时Campaign报告无法生成，这一既有缺陷保持原样，录制的Provider不会触发它。
