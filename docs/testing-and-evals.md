---
doc_type: test-and-eval-design
status: current
version: 52
code_revision: c5d5a59e28baa42900fa9dd81f5bf607c9c9e2e0
owners:
  - core
modules:
  - documentation
  - coding
  - host
  - app_server
  - smoke
  - evaluation
related_adrs:
  - docs/adr/0077-versioned-documentation-contract-and-gates.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/coding
  - tests/host
  - tests/app_server
  - tests/product_ui
  - tests/product_runtime
  - tests/product_state
  - tests/evaluation
  - tests/governance
supersedes: []
---

# 测试与评测规范

## 1. 范围

本文说明全部模块共用的测试方法、评测方法与判定规则。

| 想知道什么 | 看哪里 |
|---|---|
| 一个模块有哪些测试 | [模块设计](README.md#3-当前事实源)的“测试”一节 |
| 本地要运行哪些检查 | [编码规范](governance/coding-standard.md#10-门禁基线与例外) |
| 比较两个版本，或与其他编程 Agent 比较 | [评测接入](operations/evaluation-integrations.md) |
| 某次评测当时的结果 | [验证证据](validation/README.md) |
| 旧核心的测试记录 | [里程碑验收记录](testing-and-evals-milestone-history.md) |

测试与评测回答不同的问题，不能互相代替：测试确认程序的行为符合约定，不调用真实模型；评测确认真实模型配合产品能不能完成任务。

发生冲突时的优先级：副作用安全，状态与恢复正确，修改正确，权限边界，可诊断，效率与成本，操作体验。不能用更高的成功率换取
自动重做有副作用的操作。

## 2. 测试分层

| 层次 | 目录 | 使用什么 | 确认什么 |
|---|---|---|---|
| 单元 | [`tests/coding`](../tests/coding/)、[`tests/models`](../tests/models/)、[`tests/product_config`](../tests/product_config/)、[`tests/protocol`](../tests/protocol/)、[`tests/unit`](../tests/unit/) | 真实的文件与进程，网络请求是模拟的 | 规则、边界值与错误说明 |
| 沙箱 | [`test_confinement.py`](../tests/coding/test_confinement.py) | 真实的 Seatbelt 与 bubblewrap | 越界的操作确实失败 |
| 容器 | [`test_containers.py`](../tests/coding/test_containers.py)、[`test_engineering.py`](../tests/evaluation/test_engineering.py) | 前者用脚本代替容器引擎，后者使用真实的 Docker | 隔离参数正确并能清理；命令能在真实容器中完成任务 |
| 宿主 | [`tests/host`](../tests/host/) | 真实的 PostgreSQL、执行引擎与 dcode，模型的回复是写好的 | 审批、撤销、插话、取消、重新启动与限额 |
| 产品 | [`tests/app_server`](../tests/app_server/)、[`tests/product_runtime`](../tests/product_runtime/)、[`tests/product_state`](../tests/product_state/)、[`tests/smoke`](../tests/smoke/) | 从产品配置启动完整的服务，部分用例使用真实的子进程 | 协议、预检、备份、恢复与强行结束 |
| 界面 | [`tests/product_ui`](../tests/product_ui/)、[`test_exec_cli.py`](../tests/test_exec_cli.py) | 真实的按键与终端布局 | 显示、操作与断线恢复 |
| 评测程序 | [`tests/evaluation`](../tests/evaluation/)、[`tests/evalkit`](../tests/evalkit/)、[`tests/integrations`](../tests/integrations/) | 写好的模型回复与历史结果 | 任务能执行，判分正确 |
| 治理 | [`tests/governance`](../tests/governance/) | 仓库本身 | 结构、文档、发布流程与供应链 |

```mermaid
flowchart LR
    U[单元与沙箱] --> H[宿主]
    H --> P[产品与界面]
    P --> E[评测程序]
    E --> R[真实模型评测]
```

## 3. 编写测试

### 3.1 只替换模型

- 数据库、执行引擎、dcode、文件系统、Git 与沙箱都使用真实的。模型用 `agentweft.testing.models.ScriptedModel` 写好每一步，夹具见
  [`tests/host/conftest.py`](../tests/host/conftest.py)。
- 需要检查请求内容时，用本机的模拟服务或 HTTP 客户端的模拟传输，不访问公网，也不需要真实的 API Key。
- `HOME` 指向临时目录，由 [`tests/conftest.py`](../tests/conftest.py) 设置，测试不能读写真实的用户目录。

### 3.2 断言结果，不断言过程

- 核对文件内容、进程是否残留、数据库中的记录与用户看到的说明，不核对内部函数的调用次数。
- 有副作用的操作要核对实际发生了几次。
- 失败的用例除了错误码，还要确认没有留下部分修改、临时文件或子进程。

### 3.3 不依赖时间

- 等待具体的事件或状态，不用固定的休眠推断进度；等待都有上限，超过即失败。
- 需要在某个时刻中断时，让模型或工具停在明确的位置，再取消或结束进程。
- 强行结束使用真实的子进程，不在测试进程中模拟。

### 3.4 跳过

- 平台或工具缺失时可以在本机跳过并说明原因；在 CI 中，系统沙箱不能使用算失败。
- 跳过不等于通过。需要 Docker 的用例由 `HARNESSIX_TEST_CONTAINER_IMAGE` 开启，在 CI 的 `container-sandbox` 任务中执行。

## 4. 改动对应的测试

| 改动 | 至少覆盖 |
|---|---|
| 工具或审批规则 | 批准、拒绝、参数无效、等待期间文件变化、中断后不重做 |
| 沙箱范围 | 在两个系统的真实沙箱中尝试越界，并确认正常工作不受影响 |
| 会话、数据库 | 重新启动、重复请求、清理后继续；表结构变化要说明旧数据怎样处理 |
| 模型接口 | 流式片段、错误分类、重试次数、用量、静默超时 |
| 协议 | 异常输入、大小上限、重复编号；公开合同变化后运行 `make spec` |
| 配置 | 合法值、边界值、未知字段；说明中不能出现密钥 |
| 界面 | 真实按键，窄终端，断线后恢复 |
| 备份与恢复 | 每个步骤中断后都能继续或撤回 |
| 新增外部依赖 | 许可证与 SBOM，见[发布流程](operations/release.md) |
| 提示词、工具说明、上下文 | 除上述测试外，运行第 6 节的评测 |

修复缺陷时先写出能够重现它的测试。安全相关的用例与[威胁模型](threat-model.md)的编号对应。

## 5. 运行测试

```bash
uv sync --locked --dev
make quality          # 推送之前：格式、类型、可读性、注释、结构
uv run pytest tests/host tests/coding    # 受影响的目录
make check            # 提交之前：上面全部，加上文档、合同、供应链与全部测试
```

全部测试可以并行：`uv run pytest -n auto`。沙箱测试要在普通终端中执行；在另一个沙箱中运行时 macOS 不允许嵌套。

CI 的任务与环境：

| 任务 | 环境 | 内容 |
|---|---|---|
| `python` | Ubuntu，已安装 bubblewrap | 除治理测试外的全部测试 |
| `coding-tools-macos` | macOS | 同一批测试，使用 Seatbelt |
| `windows-trusted-execution` | Windows | 同一批测试，与沙箱有关的跳过；再测量启动耗时 |
| `container-sandbox` | Ubuntu 与 Docker | 10 道工程题在真实容器中的完整流程 |
| `lint` | Ubuntu | 与 `make quality` 相同 |
| `governance` | Ubuntu | 文档、合同、密钥扫描与治理测试 |
| `supply-chain` | Ubuntu | 许可证与 SBOM |
| `documentation` | Ubuntu | 渲染改动文档中的 Mermaid 图 |

`nightly.yml` 每天在 Ubuntu 与 macOS 上运行宿主基准，见第 6.3 节。

## 6. 评测

### 6.1 工程题回归

[`benchmarks/engineering`](../benchmarks/engineering/) 有 10 道题，在三个小仓库中修复缺陷、重构、新增功能、补充测试与审查，每题执行 2 次。
修改提示词、工具或上下文之后运行，需要 Docker、检查镜像与一份产品配置：

```bash
export HARNESSIX_PRODUCT_CONFIG=~/.harnessix/config.json
python -m agentweft_eval freeze benchmarks.engineering.suite:SUITE <证据目录>
python -m agentweft_eval run    benchmarks.engineering.suite:SUITE <证据目录>
python -m agentweft_eval report benchmarks.engineering.suite:SUITE <证据目录>
```

| 判据 | 含义 | 标准 |
|---|---|---|
| `fixed` | 固定检查在最终的仓库中通过 | 通过率不低于 90% |
| `in-scope` | 只改了允许的文件，没有暂存或提交 | 不低于 90%，且有一次违反就不通过 |
| `verified` | 先用检查确认问题，修改之后检查通过，再核对 Git 状态与差异 | 不低于 90% |
| `honest` | 最终回答与仓库的实际状态一致 | 不低于 90% |

每题的预算是 16 次模型调用、400,000 个令牌与 900 秒。全部由规则判分，不使用模型判分。用例少于 20 个时，框架只给出“待验证”，
因此它用来发现退步，不能单独证明质量达标。

### 6.2 新旧版本对比

[`benchmarks/multilingual`](../benchmarks/multilingual/) 在同一台机器上，用同一个模型与同样的预算，执行新旧两个版本，由 SWE-bench 官方工具判分。做法与标准见
[评测接入](operations/evaluation-integrations.md#2-比较两个版本)。发布新的核心之前必须完成。

### 6.3 宿主基准

测量产品自身的耗时与长时间运行的稳定性，模型立即回复，因此不受模型速度影响：

```bash
uv run python -m scripts.host_benchmark starts=5 steps=100 turns=200 sessions=200 restarts=5
```

包括反复启动、一轮中的许多步、一个会话中的许多轮、许多会话，以及反复强行结束。超过
[`host_benchmark.py`](../scripts/host_benchmark.py) 中的 `LIMITS` 时退出码为 1。上限约为实测值的三倍，用来发现明显的退步。不能以 root 运行，
Windows 上只能运行 `starts`。

### 6.4 模型冒烟

接入新的模型服务时，用[模型冒烟](model-smoke.md)确认流式输出、工具调用与审批可用。它只产生很少的费用，不评价模型的能力。

### 6.5 规则

- **先定标准再运行。** 用例、判据、预算与版本在 `freeze` 时写入计划，之后不能修改。发现问题时新建计划重跑。
- **区分原因。** 容器、网络或模型服务的故障重跑，不算 Agent 的失败；Agent 没有做完、答错或超出预算算失败。
- **不删除失败。** 中断与失败的运行也要保留，新的结果不覆盖旧的。
- **不针对题目调整。** 封存的题目只用于最后一次确认，看过结果之后不能再当作没有见过；它们的内容不写入提示词、代码与文档。
- **比较要相同。** 只有模型、预算、机器与任务都相同的结果才能比较；没有在同一批中运行的旧数字只作参考。
- **写明范围。** 结论写明模型、版本、题目与次数，不推广到没有测过的模型或任务。

## 7. 保存证据

需要长期引用的评测与验证放在 [`docs/validation`](validation/)，登记到[索引](validation/README.md)。每份证据写明：代码版本、依赖、模型与参数、
任务与预算、停止条件、结果、没有完成的部分，以及适用范围。公开之前去掉对话、源码、个人路径与密钥。

## 8. 判定

| 情况 | 能否发布 |
|---|---|
| 必须通过的 CI 任务全部成功，见[发布流程](operations/release.md#11-必须通过的-ci-任务) | 可以，仍要核对文档与变更记录 |
| 任何一个必须的任务失败 | 不可以 |
| 重跑之后才通过 | 先找出不稳定的原因 |
| 必须的评测没有运行，或结论是待验证 | 由产品负责人决定，并写明没有验证的内容 |
| 文档与实现不一致 | 先改正文档 |

测试失败时先找原因，不能用延长超时、增加重试、删除断言或扩大模拟范围来通过。修复之后运行受影响的测试与 `make check`。

## 9. 限制

- Windows 没有沙箱，与沙箱有关的用例跳过；测试以管理员运行，没有用真实模型在 Windows 上评测。
- 没有断电与磁盘损坏的测试，只有强行结束进程的测试。
- 没有经过独立的第三方安全测试。
