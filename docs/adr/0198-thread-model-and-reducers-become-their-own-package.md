---
doc_type: adr
status: reviewing
version: 1
code_revision: b2d0a4a9e9de21caf8a0fc8955236336ab5c28fe
owners: [core]
modules: [thread, agent, session, artifacts, tools, models, context, protocol, trusted_actions, delivery, governance]
related_adrs:
  - docs/adr/0193-shared-vocabulary-lives-in-the-domain-package.md
  - docs/adr/0076-code-readability-and-structural-governance.md
related_tests:
  - tests/governance/test_vocabulary_layer.py
  - tests/governance/test_readability_policy.py
  - tests/agent/test_schemas.py
supersedes: []
---

# ADR 0198 Thread模型与归约规则独立成包

- 状态：评审中
- 日期：2026-11-29
- 修订：`harnessix.agent`下的15个模块（Thread模型、事件兼容、归约器、审批指纹、执行作用域、生命周期等）移入新包
  `harnessix.thread`；不保留旧路径

## 背景

ADR 0193把公共词汇移到`domain`之后，下层包仍然依赖内核包：它们导入的是Thread模型、归约器和审批指纹。对内核
模块做依赖闭包分析：被`agent`之外的下层包导入的模块，加上它们在`agent`内的传递依赖，共26个；其中15个只依赖
`domain`和各包的合同模块，不依赖内核的任何运行时模块，是可以整体移出的纯模型与纯函数。

## 候选方案

1. **全部合同移入一个叶子包。** 模拟后仍有14处合同模块导入运行时模块，需要先逐一解开；暂不采纳。
2. **新建`thread`包，只移这15个模块（本决策）。** 移动是导入位置的机械替换，行为不变。
3. **维持现状。** 不采纳：下层包继续依赖内核包。

## 决策

1. 移入`harnessix.thread`：`models`、`event_compatibility`、`reducer`、`reducer_support`、`item_reducer`、
   `turn_reducer`、`compaction_reducer`、`trusted_action_reducer`、`attempt_accounting`、`approvals`、`lifecycle`、
   `tool_rejections`、`trusted_action_contracts`，以及改名的`batch_patching`→`patch_batch_effects`、
   `execution`→`execution_scope`（旧名不说明内容）。
2. 全部源码、测试、脚本的导入同步更新，不保留转发模块。冻结的历史源码与针对旧版本运行的程序文本仍用旧名，
   测试进程内的别名表增加这15个旧名。
3. `tests/governance/test_vocabulary_layer.py`同样检查这15个模块：当前代码不再出现旧名，旧位置没有文件。
4. 可读性策略按新依赖重新生成；高风险入口表里的归约器条目改为新位置。

## 后果

- 下层包（artifacts、context、session、tools、delivery、mcp、skills）不再导入内核包；仍导入`agent`的是
  产品装配层（product_config、product_ui、app_server、smoke）以及models、protocol、trusted_actions里个别引用内核
  端口或判定的模块。
- 包级的依赖环仍在：`thread.models`聚合了artifacts、context、patches、processes、tools的内容合同，而这些包的存储
  又依赖`thread`。这是下一步要解开的部分。
- 直接导入`harnessix.agent.models`等旧路径的外部代码需要改为`harnessix.thread`。

## 验证

- `ruff`、`mypy`、可读性策略、接口描述冻结（生成的Schema逐字节不变）通过；
- `tests/agent`、`tests/context`、`tests/session`、`tests/artifacts`、`tests/tools`、`tests/protocol`、
  `tests/trusted_actions`、`tests/governance`通过；改名工具对同一映射第二次执行不改写任何文件。
