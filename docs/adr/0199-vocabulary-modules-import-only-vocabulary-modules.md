---
doc_type: adr
status: reviewing
version: 1
code_revision: 96a6835da3c98292515ce37fd1ec79c4383272dc
owners: [core]
modules: [governance, domain, tools, thread, patches, processes]
related_adrs:
  - docs/adr/0193-shared-vocabulary-lives-in-the-domain-package.md
  - docs/adr/0198-thread-model-and-reducers-become-their-own-package.md
  - docs/adr/0076-code-readability-and-structural-governance.md
related_tests:
  - tests/governance/test_module_layers.py
supersedes: []
---

# ADR 0199 词汇模块只依赖词汇模块

- 状态：评审中
- 日期：2026-11-29
- 修订：新增模块级分层规则并由治理测试强制；已知例外逐条登记、只减不增；规范JSON摘要函数`digest`由
  `tools.workspace`移入`domain.digests`，解开其中6条

## 背景

可读性策略只检查一级包之间的依赖边。包级的环（ADR 0198后仍有11个包互相成环）说明不了是哪个模块把依赖方向
弄反了。逐个模块统计后，原因很集中：被所有层共用的合同与纯模型模块（`domain`、`thread`、各包的`*_contracts`）
导入了运行时模块里的一两个纯函数或常量，最常见的是`tools.workspace.digest`（7处）。

## 候选方案

1. **只靠包级依赖边。** 不采纳：看不出该拆哪一条边，新的反向导入也不会被单独指出。
2. **一次解开全部例外。** 本轮时间内做不完，且每一条都要单独判断归属。暂不采纳。
3. **先立规则并登记现有例外，只减不增（本决策）。** 新增违例立即失败；解开一条就删掉一条登记。

## 决策

1. 词汇模块是`harnessix.domain`与`harnessix.thread`的全部模块，以及任何名为`contracts`或以`_contracts`结尾的
   模块。词汇模块在运行期只能导入词汇模块和包的`__init__`；`if TYPE_CHECKING:`下的导入不计。
2. `tests/governance/test_module_layers.py`强制这条规则。现有例外登记在`APPROVED_EXCEPTIONS`，写明被导入的内容；
   出现新违例或登记的例外已不存在都会失败。
3. `digest`移入新模块`harnessix.domain.digests`，全部导入方改从这里导入；`tools.workspace`自己也从这里导入。
   函数实现逐字节不变，因此所有已持久化的指纹不变。
4. 登记的例外（27条）分属：Thread归约器对context视图函数的依赖（8条）、workspace快照合同对路径与编码函数的依赖
   （7条）、product_config配置合同对选项与Provider配置的依赖（8条）、delivery与patches合同对路径函数的依赖（4条）。

## 后果

- 新代码不能再让合同或纯模型模块依赖运行时实现；评审时能直接看到要解开的是哪一条边。
- 直接从`harnessix.tools.workspace`导入`digest`的外部代码需要改为`harnessix.domain.digests`。

## 验证

- `tests/governance/test_module_layers.py`：当前源码满足规则；登记的例外都被检测到（规则的正控）。
- `ruff`、`mypy`、接口描述冻结通过；工具、Patch、内核、交付与治理测试通过（`tests/patches/test_boundaries.py`
  的`special_mode`用例在本沙箱的基线里本就失败）。
