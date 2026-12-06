---
doc_type: adr
status: reviewing
version: 1
code_revision: 198ad051de8e98bc0a3aaffc04d03bb765ccde55
owners: [core]
modules: [product_config, product_state, product_actions, product_runtime, product_ui, governance]
related_adrs:
  - docs/adr/0195-product-config-clusters-become-sub-packages.md
  - docs/adr/0190-the-readability-gate-checks-the-policy-not-a-snapshot.md
  - docs/adr/0076-code-readability-and-structural-governance.md
related_tests:
  - tests/governance/test_vocabulary_layer.py
  - tests/governance/test_readability_policy.py
  - tests/governance/test_quality_ratchet.py
  - tests/governance/test_module_layers.py
  - tests/governance/test_unit_names.py
  - tests/governance/test_sqlite_entry_point.py
  - tests/governance/test_product_runtime_convergence.py
supersedes: []
---

# ADR 0203 product_config按职责拆成四个包，包间依赖单向

- 状态：评审中
- 日期：2026-12-05
- 修订：`harnessix.product_config`拆成`product_config`、`product_state`、`product_actions`、`product_runtime`四个包，
  依赖方向只有`product_runtime → product_actions → product_state → product_config`；不保留旧路径；三个治理白名单里
  6个随路径改名的键按编码规范第10.3节登记（产品负责人2026-12-05批准；6条均为路径改名，例外总数不变）

## 背景

ADR 0195把`product_config`里五个自成一体的功能簇收成了子包，但包本身仍然是98个文件、约1.5万行代码，承担四件
互不相同的事：配置是什么（合同、编解码、存储、向导）；状态目录归谁、怎么备份和恢复；怎样把命令、进程、补丁与
扩展装配成Trusted Action并执行；怎样把这些接到内核与协议上并启动stdio服务。后果有三个：

1. 包名说的是“配置”，包里一多半是装配与执行代码，新读者无法从包名判断一段代码在哪里；
2. 配置合同所在的包反过来依赖内核、协议、会话、扩展等十多个包（`product_config->agent`、`->app_server`、
   `->protocol`、`->session`、`->mcp`、`->skills`等11条边），最底层的数据合同与最上层的组合根在包依赖图上是同一个节点；
3. 改一处组合根，评审与门禁看到的是“配置包变了”，文档门禁也只能要求同步同一份2700多行的模块设计。

对包内模块做导入分析（包括`TYPE_CHECKING`与函数内的导入）：按上述四件事分组之后，组间的导入没有反向边，
也就是说这个包本来就是四层，只是放在了一个目录里。

## 候选方案

1. **维持一个包，继续加子包。** 不采纳：子包之间的依赖方向不受可读性策略约束（策略只看一级包），配置包对内核的
   依赖也消不掉。
2. **拆成两个包（配置、其余）。** 不采纳：状态运维、Action装配与组合根仍然混在一起，后两者的规模都超过配置本身。
3. **按职责拆成四个包，依赖单向（本决策）。** 移动是文件位置与导入的机械替换，行为不变；分层由可读性策略的
   `approved_package_dependencies`逐边登记，出现反向边时门禁失败。

## 决策

1. 四个包及其职责：

   | 包 | 职责 | 文件数 | 代码行 |
   |---|---|---:|---:|
   | `harnessix.product_config` | 配置合同、编解码、存储、向导；Action配置的合同、解码与存储；MCP配置与信任记录；私有目录与私有JSON | 24 | 3567 |
   | `harnessix.product_state` | 状态目录的独占锁、Session签名密钥、停机备份与验真、整体恢复、旧数据预检 | 32 | 3356 |
   | `harnessix.product_actions` | 把命令、进程、补丁与扩展装配成Trusted Action并执行；Action运行时的生命周期与启动恢复 | 27 | 5094 |
   | `harnessix.product_runtime` | 组合根：启动前检查、Provider装配与安全Fallback、Agent上下文与工具视图、stdio服务与命令行 | 18 | 3217 |

   代码行按可读性报告的`code_lines`口径（不含注释、空行与文档字符串）；文件数含各包与子包的`__init__.py`。

2. 依赖方向只有`product_runtime → product_actions → product_state → product_config`，上层可以跨层导入下层，
   下层不导入上层。移动后实测的包间导入语句数：`product_runtime → product_config` 28、`→ product_state` 4、
   `→ product_actions` 5；`product_actions → product_config` 15、`→ product_state` 2；`product_state → product_config` 3；
   反向为0。
3. 74个文件原样移动，模块与子包保持原名；唯一改名的是`product_config/runtime.py` →
   `product_runtime/provider_bundle.py`：旧名在新包里会读成“运行时的运行时”，新名说明内容（Profile选择、诊断、
   Provider与Fallback）。各模块的去向见[变更设计](../changes/refactor-product-config-split.md)第5节。
4. 全部源码、测试、脚本、评测包与集成代码的导入同步更新，不保留转发模块，导入旧路径直接失败。测试文件仍在
   `tests/product_config/`，只改导入与字符串。
5. 公共导出：`ProductPreflightRequest`与`run_product_preflight`由`harnessix.product_config`的`__all__`移到
   `harnessix.product_runtime`的`__all__`（预检要调用Action诊断与状态检查，属于组合根）。`product_config`的其余
   导出不变，`ProductPreflightReport`、`ProductPreflightCheck`两个合同仍由它导出。
6. 可读性策略：`approved_package_dependencies`按实测边更新——移除`product_config`对`agent`、`app_server`、`artifacts`、
   `context`、`delivery`、`mcp`、`protocol`、`secrets`、`session`、`skills`、`thread`的11条边与`cli->product_config`，
   新增的边都落在三个新包及其调用方（`cli`、`exec_cli`、`product_ui`）上；`approved_dependency_cycles`不变（三个环的
   成员都不含这四个包）；`approved_oversized_files`不变；`approved_oversized_symbols`里5个符号只是所在模块换了名字
   （`_compose_product_actions`、`ProductProcessActionExecutor`、`TaskDependencyEnvironments`、`_serve_product_stdio`、
   `run_product_stdio`），批准值沿用，条数仍是77。
7. `tests/governance/test_vocabulary_layer.py`增加本次搬家的旧名→新名表：当前代码不再出现旧名，旧位置没有文件。
   `tests/governance/test_product_runtime_convergence.py`的“产品组合不导入旧Action运行时”检查覆盖四个产品包。
8. 文档：`docs/modules/product-config.md`拆成四份现行模块设计；`docs/architecture.md`的源码包边界表同步。

## 棘轮登记：6个只因路径改名而变化的白名单键

质量棘轮（ADR 0190）把三个治理测试里的白名单当作“只能收紧”的规则：新出现的键算放宽。这三个白名单的键里含有
模块路径，文件搬家之后键跟着变，棘轮报告6项“新增”，同时基线里对应的6个旧键消失。它们不是新的例外：

| 检查项 | 新键（棘轮报告的条目） | 对应的旧键 |
|---|---|---|
| `module_layers.APPROVED_EXCEPTIONS` | `('harnessix.product_actions.workspace_patch_source_contracts', 'harnessix.workspace.paths')` | `('harnessix.product_config.workspace_patch_source_contracts', 'harnessix.workspace.paths')` |
| `unit_names.KEPT_CONTRACT_FIELDS` | `('src/harnessix/product_runtime/context_budget.py', 'max_summary_input_tokens')` | `('src/harnessix/product_config/context_budget.py', 'max_summary_input_tokens')` |
| `unit_names.KEPT_CONTRACT_FIELDS` | `('src/harnessix/product_runtime/context_budget.py', 'summary_reserve_tokens')` | `('src/harnessix/product_config/context_budget.py', 'summary_reserve_tokens')` |
| `unit_names.KEPT_CONTRACT_FIELDS` | `('src/harnessix/product_runtime/context_budget.py', 'target_history_tokens')` | `('src/harnessix/product_config/context_budget.py', 'target_history_tokens')` |
| `unit_names.KEPT_CONTRACT_FIELDS` | `('src/harnessix/product_runtime/context_budget.py', 'trigger_history_tokens')` | `('src/harnessix/product_config/context_budget.py', 'trigger_history_tokens')` |
| `sqlite_entry_point._ALLOWED` | `product_state/state_backup/operations.py` | `product_config/state_backup/operations.py` |

- 为什么不能先整改：这6项各自的整改（合同模块不再导入`workspace.paths`、四个字段改名、备份改走统一的SQLite入口）
  都会改变代码或持久合同，与“只搬家、不改行为”的本次变更相冲突；它们原有的批准理由不变。
- 放宽了什么、放宽多少：没有放宽。每个白名单的条数与移动前相同，被豁免的代码逐字相同，只是键里的路径变了。
- 何时收回：随各自原有的例外一起收回，本次不新增收回义务。
- 批准：产品负责人2026-12-05批准；6条均为路径改名，例外总数不变。登记在`governance/quality-exceptions.toml`，
  每项一条，`adr`指向本文。

## 后果

- 配置包回到最底层：它不再导入内核、协议、会话与扩展包；`product_runtime`是四个产品包里唯一向上接内核与协议
  的一层。
- 直接导入`harnessix.product_config.server`、`.runtime`、`.preflight`、`.state_backup`等旧路径的外部代码需要改到
  新包；从`harnessix.product_config`导入`run_product_preflight`、`ProductPreflightRequest`的代码改为从
  `harnessix.product_runtime`导入。
- 以`__name__`命名的日志记录器随模块路径改名（例如`harnessix.product_config.server` →
  `harnessix.product_runtime.server`）；按记录器名过滤日志的外部配置需要同步。
- 生成的接口描述（`spec/`）逐字节不变；配置格式、错误码、文案与持久格式都不变。
- `product_ui`现在分别依赖四个产品包；其中对`product_actions`的依赖只是命令前缀规则与Skill清单两处纯函数。
- 四个包合计的依赖边比原来一个包多（策略里的边由157条变为199条），这是把原来藏在一个节点里的方向显式写出来的
  结果，不是新增的依赖。

## 验证

- `ruff`、`mypy`、可读性策略、注释门禁、接口描述冻结（生成的Schema逐字节不变）、文档门禁通过；
- `tests/governance`通过；质量棘轮在没有登记时恰好报告上表的6项，登记后通过；
- 全量功能测试的失败集合与移动前逐条一致（都是受本机环境限制的既有失败）；
- 改名工具对同一映射第二次执行不改写任何文件；脚本统计四个包之间的导入，反向边为0。
