---
doc_type: change-design
status: reviewing
version: 1
code_revision: 198ad051de8e98bc0a3aaffc04d03bb765ccde55
owners:
  - core
modules:
  - product_config
  - product_state
  - product_actions
  - product_runtime
  - product_ui
  - governance
related_adrs:
  - docs/adr/0203-product-config-splits-into-four-packages.md
  - docs/adr/0195-product-config-clusters-become-sub-packages.md
  - docs/adr/0190-the-readability-gate-checks-the-policy-not-a-snapshot.md
related_tests:
  - tests/governance/test_vocabulary_layer.py
  - tests/governance/test_readability_policy.py
  - tests/governance/test_quality_ratchet.py
  - tests/governance/test_product_runtime_convergence.py
  - tests/product_config/test_server_and_cli.py
  - tests/product_config/test_preflight.py
supersedes: []
---

# 结构整理：product_config按职责拆成四个包

## 1. 文档摘要

把`harnessix.product_config`（98个文件）按职责拆成四个包：`product_config`（配置合同、编解码、存储、向导）、
`product_state`（状态目录的锁、密钥、备份、恢复、旧数据预检）、`product_actions`（Trusted Action的装配与执行）、
`product_runtime`（组合根：预检、Provider装配、Agent上下文与工具视图、stdio服务）。包间依赖只有一个方向：
`product_runtime → product_actions → product_state → product_config`。74个文件原样移动，一个模块改名
（`runtime` → `provider_bundle`），两个预检入口改由`harnessix.product_runtime`导出；除此之外运行时行为、配置格式、
错误码、文案与生成的接口描述都不变。决策见[ADR 0203](../adr/0203-product-config-splits-into-four-packages.md)。

## 2. 需求背景

`product_config`这个包名说的是“配置”，包里却同时有状态目录运维、Action装配与执行、产品组合根。三个直接后果：
读代码的人不能从包名判断职责；配置合同所在的包反过来依赖内核、协议、会话与扩展（可读性策略里
`product_config`有11条指向这些包的批准边）；任何一处组合根的改动在评审与文档门禁里都表现为“配置包变了”。
ADR 0195已经把五个功能簇收成子包，但一级包之间的依赖方向才是可读性策略能约束的层次。

## 3. 设计目标与非目标

目标：

- 四个包各有一句话能说清的职责，包名与内容一致；
- 包间依赖单向，由可读性策略逐边登记，出现反向边时门禁失败；
- 配置包回到最底层，不再导入内核、协议、会话与扩展包；
- 移动之后每个模块只有一个位置，旧路径不保留别名；
- 已有的质量指标不退化：没有新的超限文件或符号，批准清单只改名不新增，依赖环不变。

非目标：

- 不改任何逻辑、文案、错误码、配置格式与持久格式；
- 不拆分模块、不改模块内的符号名（`runtime` → `provider_bundle`是唯一的模块改名）；
- 不移动测试文件：测试仍在`tests/product_config/`，只改导入与字符串；
- 不处理`product_ui`对四个包的依赖收敛，也不处理既有的三个包级依赖环。

## 4. 总体架构

```text
移动前                                      移动后

cli / exec_cli / product_ui                 cli / exec_cli / product_ui
          │                                           │
          ▼                                           ▼
   product_config ──▶ agent、app_server、      product_runtime ──▶ agent、app_server、protocol、
   （98个文件）        protocol、session、            │                models、session、tools …
                      mcp、skills、models …           ▼
                                               product_actions ──▶ trusted_actions、processes、
                                                      │                sandbox、delivery、mcp、skills …
                                                      ▼
                                               product_state ───▶ session、artifacts、trusted_actions、
                                                      │                delivery、processes、workspace
                                                      ▼
                                               product_config ──▶ domain、models（合同字段）、workspace（安全读取）…
```

上层可以跨层导入下层（例如`product_runtime`直接导入`product_config`），下层不导入上层。分组依据是对包内全部导入
（含`TYPE_CHECKING`与函数内导入）的分析：按职责分组之后，组间没有反向边，所以不需要为拆包改任何调用关系。

## 5. 接口设计

模块与子包的去向（旧位置都在`harnessix.product_config`下；名称不变的只换父包）：

| 新包 | 模块与子包 |
|---|---|
| `harnessix.product_state` | `session_key/`（子包）、`state_backup/`（子包）、`state_format/`（子包）、`state_owner/`（子包）、`state_restore/`（子包） |
| `harnessix.product_actions` | `action_catalog`、`action_composition`、`action_diagnostics`、`action_owner`、`action_recovery`、`action_runtime`、`action_runtime_types`、`command_rules`、`extension_composition`、`host_process_action`、`mcp_composition`、`native_process`、`native_process_text`、`native_sandbox`、`process_action`、`process_command`、`process_profile`、`process_tool`、`sandbox_approval`、`skill_composition`、`skill_diagnostics`、`task_dependencies`、`workspace_patch_review`、`workspace_patch_source`、`workspace_patch_source_contracts`、`workspace_rollback` |
| `harnessix.product_runtime` | `agent_context`、`cli`、`coding_tool_view`、`command_ledger`、`context_budget`、`model_identity`、`preflight/`（子包）、`runtime`（改名为`provider_bundle`）、`server`、`working_habits`、`wrap_up` |

留在`harnessix.product_config`的23个模块：`action_codec`、`action_contracts`、`action_store`、`cli_json`、`codec`、`contracts`、`endpoint_probe`、`errors`、`mcp_config`、`mcp_status`、`mcp_trust`、`native_shells`、`private_directory`、`private_json`、`product_contracts`、`profile_options`、`read_time_limit`、`reasoning_models`、`runtime_options`、`store`、`vendors`、`wizard`、`zero_config`。

公共导出的变化：

| 名称 | 移动前 | 移动后 |
|---|---|---|
| `ProductPreflightRequest` | `harnessix.product_config.__all__` | `harnessix.product_runtime.__all__` |
| `run_product_preflight` | `harnessix.product_config.__all__` | `harnessix.product_runtime.__all__` |

`harnessix.product_config`其余19个导出不变。命令行入口`harnessix config`、`harnessix agent-server`、`harnessix state`的
参数与输出不变，只是`harnessix/cli.py`改从新位置导入实现。旧位置不保留转发模块。

## 6. 数据结构与领域契约

合同类的字段、校验器与类文档字符串全部不变；`scripts/generate_specs.py --check`通过，`spec/`没有任何文件变化。
三个新包的`__init__.py`写明职责、不负责什么、依赖方向与文件分工；`product_config/__init__.py`的说明按新边界重写。
被移动的模块除导入语句外逐字不变；唯一的例外是`product_runtime/cli.py`模块说明的第一行，由“产品配置：…”改为
“产品命令行：…”，因为它不再属于配置包。

## 7. 流程与数据流

移动由可重复执行的脚本完成，分两步：

1. `git mv`子包目录与模块文件；
2. 一次扫描改写全部引用：完整的点分名（导入、`monkeypatch`目标字符串、策略里的符号ID）；
   `from harnessix.product_config import <模块>`形式的单名导入（保留代码里已经使用的名字）；仓库路径
   （带或不带`src/harnessix/`前缀的文件与子包目录，也包括省略`.py`后缀的模块路径）；活文档与代码注释里的
   短点分名（如`product_config.server`）。

改写范围是`src`、`tests`、`scripts`、`examples`、`integrations`、`packages`下的Python文件，`docs`下的活文档，可读性与
文档策略文件，以及`Makefile`与CI配置。时点型文档（ADR、变更设计、验证证据、源码调研）、`fixtures`目录里的冻结
原件和按历史提交读取源码的治理测试不改写。改写之后由ruff重排导入块。移动之前先把包内的相对导入改成绝对导入
（单独一个提交），否则相对导入在换包之后会指向不存在的模块，包间的依赖边也统计不到。

同一份映射第二次执行不改写任何文件；合入其他分支之后可以用`--no-move`只做第2步，把那些分支新写的旧路径一并
改掉。

## 8. 失败、恢复、取消与超时

运行时的失败、恢复、取消与超时语义没有变化。移动本身可能出的错与发现方式：

| 可能的错误 | 发现方式 |
|---|---|
| 某处仍导入旧路径 | 导入即`ModuleNotFoundError`；`tests/governance/test_vocabulary_layer.py`扫描全部源码树 |
| 包间出现反向依赖 | `scripts/readability_report.py --check`报告未批准的依赖边 |
| 字符串形式的模块路径漏改（`monkeypatch`目标等） | 对应测试失败；全量功能测试的失败集合与移动前逐条比较 |
| 文档仍指向旧路径 | 文档门禁对活文档的断链报错 |

## 9. 持久化与事务

不涉及。各Store的表结构、存储版本、事件与记录格式都不变；状态目录的布局不变。

## 10. 安全与信任边界

没有新增入口、权限或数据流。状态目录Owner、Session密钥、Secret作用域、审批与沙箱的实现只是换了包；包边界本身
不构成安全边界。

## 11. 可观测与错误分类

错误码与分类不变。以`__name__`命名的日志记录器随模块路径改名（例如`harnessix.product_config.server`变为
`harnessix.product_runtime.server`），按记录器名过滤日志的配置需要同步。

## 12. 测试与验证

| 检查 | 结果 |
|---|---|
| `ruff check`、`ruff format --check`、`mypy` | 通过 |
| `scripts/readability_report.py --check` | 通过；依赖边按实测更新，依赖环与超限批准条数不变 |
| `scripts/code_comment_check.py` | 通过 |
| `scripts/generate_specs.py --check` | 通过，`spec/`无变化 |
| `scripts/documentation_check.py` | 通过 |
| `tests/governance` | 通过 |
| `scripts/quality_ratchet.py` | 没有登记时恰好报告ADR 0203列出的6项路径改名；登记后通过 |
| 全量功能测试 | 失败集合与移动前逐条一致（72项，均受本机环境限制） |
| 改名工具第二次执行 | 改写0个文件 |
| 四个包之间的导入统计 | 只有正向边，反向为0 |

## 13. 源码与测试映射

| 变更 | 位置 | 测试 |
|---|---|---|
| 三个新包与各自的说明 | `src/harnessix/product_state/`、`src/harnessix/product_actions/`、`src/harnessix/product_runtime/` | 各包既有测试（`tests/product_config/`） |
| 预检入口的导出位置 | `src/harnessix/product_runtime/__init__.py`、`src/harnessix/product_config/__init__.py` | `tests/product_config/test_preflight.py`、`tests/governance/test_readability_policy.py` |
| 旧名→新名表 | `tests/governance/test_vocabulary_layer.py` | 同左 |
| 产品组合不导入旧Action运行时 | `tests/governance/test_product_runtime_convergence.py` | 同左 |
| 已批准依赖边与公共导出 | `governance/readability-policy-v1.json` | `tests/governance/test_readability_policy.py` |
| 6个路径改名的白名单键 | `tests/governance/test_module_layers.py`、`test_unit_names.py`、`test_sqlite_entry_point.py`、`governance/quality-exceptions.toml` | `tests/governance/test_quality_ratchet.py` |
| 模块设计 | `docs/modules/product-config.md`、`product-state.md`、`product-actions.md`、`product-runtime.md` | `tests/governance/test_documentation_policy.py` |

## 14. 部署、兼容与回退

- 安装包内的模块位置变化；命令行、协议、配置文件与状态目录不受影响，升级不需要任何迁移。
- 直接导入旧路径的外部代码需要调整；从`harnessix.product_config`导入两个预检入口的代码改从
  `harnessix.product_runtime`导入。
- 回退：撤销本次变更的提交即可恢复原位置，没有数据层面的影响。

## 15. 风险与取舍

- 同期的其他分支若仍在`product_config`下新增代码或引用旧路径，合入后要再执行一次改名工具；治理测试负责指出遗漏。
- 不保留转发模块使外部直接导入旧路径的代码立即失效，换来的是每个模块只有一个导入位置。
- 测试目录没有跟着拆：`tests/product_config/`现在覆盖四个包，目录名与包名不再一一对应；移动测试会让本次变更的
  差异翻倍，也会与同期分支大面积冲突，留待之后单独处理。
- `product_ui`现在分别依赖四个产品包，其中对`product_actions`的依赖只是两处纯函数；是否把它们下沉留待之后决定。
- 策略里的依赖边由157条变为199条：这是把原来藏在一个包节点里的方向显式登记，不是新增依赖。
