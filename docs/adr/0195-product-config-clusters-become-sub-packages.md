---
doc_type: adr
status: reviewing
version: 1
code_revision: bc21fc9d79ddcb9135ed84d5ee94ac87be404b4c
owners: [core]
modules: [product_config, governance]
related_adrs:
  - docs/adr/0076-code-readability-and-structural-governance.md
  - docs/adr/0192-parked-features-leave-main-and-stay-under-an-archive-tag.md
  - docs/adr/0193-shared-vocabulary-lives-in-the-domain-package.md
related_tests:
  - tests/governance/test_vocabulary_layer.py
  - tests/governance/test_readability_policy.py
supersedes: []
---

# ADR 0195 product_config里自成一体的功能簇收进子包

- 状态：评审中
- 日期：2026-11-29
- 修订：Session密钥保管、状态目录独占锁、停机备份、整体恢复、启动前检查五组共28个模块，由
  `product_config`顶层按前缀命名的文件改为五个子包；模块内容不变，不保留旧路径

## 背景

移出未接入产品的功能后（ADR 0192），`product_config`顶层仍有93个文件，靠文件名前缀分组：
`session_key_*`、`state_backup_*`、`state_restore_*`、`state_owner_*`、`preflight_*`。读者需要从文件名
推断哪些文件属于同一件事、哪个是入口；包的`__init__.py`写着“不承载运行时编排”，实际上包里同时有配置
合同、组合根、进程执行器、状态备份恢复、密钥保管、提示词和工具视图。

逐个阅读后，其中五组文件是自成一体的：各自有清楚的入口，对包内其他部分的依赖少，文件之间互相引用多。

| 功能簇 | 模块数 | 行数 |
|---|---:|---:|
| Session密钥保管 | 8 | 725 |
| 状态目录独占锁 | 3 | 294 |
| 停机备份与验真 | 7 | 1805 |
| 整体恢复 | 5 | 696 |
| 启动前检查 | 5 | 1082 |

## 候选方案

1. **保持顶层平铺。** 不采纳：前缀是在用文件名表达包结构。
2. **拆成新的一级包（如`harnessix.state_backup`）。** 一级包之间的依赖边需要逐条批准，并要求各自的模块
   设计文档；这五组目前只被产品装配层使用，放在`product_config`之下更符合实际的依赖关系。暂不采纳，
   待包的整体划分确定后再评估。
3. **在`product_config`之下建立子包（本决策）。** 文件归属由目录表达，子包的`__init__.py`写明职责与
   文件分工；一级包的依赖关系不变。

## 决策

1. 建立五个子包并按下表移动模块；模块内容除导入位置外不变。

   | 子包 | 成员（原文件名去掉前缀；括号内为改名） |
   |---|---|
   | `session_key` | `binding`（原`session_key`）、`loader`（原`session_key_store`）、`codec`、`dpapi`、`posix`、`windows`、`windows_files`、`windows_security` |
   | `state_owner` | `owner`（原`state_owner`）、`posix`、`windows` |
   | `state_backup` | `operations`（原`state_backup`）、`cli`、`contracts`、`files`、`records`、`validation`、`windows` |
   | `state_restore` | `operations`（原`state_restore`）、`contracts`、`flow`、`journal`、`prepare` |
   | `preflight` | `runner`（原`preflight`）、`actions`、`configuration`、`environment`、`support` |

   `session_key_store`改名为`loader`：它不保存任何东西，只按宿主平台选择密钥后端并读取。
2. 子包的`__init__.py`只有说明：职责、不负责什么、各文件的分工。不在`__init__`里转导出，每个名字只有
   一个导入位置。
3. `harnessix.product_config`的公共导出（`__all__`）不变；`ProductPreflightRequest`与
   `run_product_preflight`改从`preflight.runner`导入后继续导出。
4. 全部源码、测试、脚本的导入同步更新，不保留旧模块。冻结的历史源码仍使用旧名，测试进程内的别名表
   增加这23个可别名的旧模块名（旧名与新子包同名的五个入口模块无法别名）。
5. `tests/governance/test_vocabulary_layer.py`扩展为检查全部移动过的模块：当前代码不再出现旧名，旧位置
   没有文件，新位置有文件。
6. 包内其余文件暂留顶层：提示词与工具视图受实验开关清理影响，评测适配受评测框架去留影响，组合根与
   进程执行器的划分与包的整体定位一起决定。

## 后果

- `product_config`顶层从93个文件降到65个；五个子包各自可以独立阅读。
- 直接导入这些旧模块路径的外部代码需要调整；公共导出不受影响。
- 从主干合入仍使用旧路径的新提交后，需要再次执行同一份改名映射；治理测试会指出遗漏。

## 验证

- `ruff`、`mypy`、可读性策略、接口描述冻结、文档门禁通过；
- 全量功能测试的失败集合与移动前一致；
- 改名工具对同一映射第二次执行时不改写任何文件。
