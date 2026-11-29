---
doc_type: adr
status: reviewing
version: 1
code_revision: 65af0386dc94d47f3c73d0ee3cd30ad4265b6d8b
owners: [core]
modules: [domain, agent, governance]
related_adrs:
  - docs/adr/0076-code-readability-and-structural-governance.md
  - docs/adr/0192-parked-features-leave-main-and-stay-under-an-archive-tag.md
related_tests:
  - tests/governance/test_vocabulary_layer.py
  - tests/governance/test_readability_policy.py
supersedes: []
---

# ADR 0193 公共词汇定义在domain包

- 状态：评审中
- 日期：2026-11-29
- 修订：错误、取消令牌、身份生成、模型用量与计费观测、公开结果保护端口、宿主卡顿重试七个模块由
  `harnessix.agent`移入`harnessix.domain`；不保留旧路径的转发模块；`HarnessixError`去掉从未被读取的
  `status_code`

## 背景

可读性报告显示12个一级包互相成环（agent、artifacts、context、execution、models、patches、processes、
sandbox、secrets、session、tools、workspace）。逐条统计跨包导入后，原因之一很具体：各层都要用的词汇定义在
内核包里。

| 模块 | 被`agent`之外的包导入的次数 |
|---|---:|
| `agent.errors`（`KernelError`、`AgentFailure`） | 302 |
| `agent.cancellation`（`CancelToken`） | 73 |
| `agent.usage`、`agent.billing` | 13 |
| `agent.publication`（公开保护端口） | 9 |
| `agent.ids` | 7 |

而内核本身（`agent.runtime`）只被装配层导入。也就是说，存储、工具、沙箱这些下层包依赖“内核包”，
依赖的却只是几个与内核运行无关的小模块。读代码的人从包依赖图上看不出分层。

对这些模块做模块级的依赖闭包分析：`errors`只依赖`domain`；`cancellation`与`ids`没有内部依赖；
`usage`与`billing`只互相依赖并依赖`errors`；`publication`依赖`cancellation`、`errors`和
`domain.review_text`；`host_stall`只依赖`cancellation`。它们是真正的叶子，可以整体下移。

同一分析也说明仅靠这一步消除不了包级的环：

- 线程模型`agent.models`聚合了artifacts、context、patches、processes、tools各包的内容合同，而这些包的
  存储又要用线程模型；
- 归约器、审批指纹等纯逻辑放在`agent`里，Session与Artifact存储需要它们；
- 基础设施包之间通过各自的合同模块互相引用。

这些需要另行决策，不在本ADR内。

## 候选方案

1. **维持现状。** 不采纳：最常被导入的错误类型继续让全部下层包依赖内核包。
2. **把叶子词汇移入`domain`（本决策）。** 改动是导入位置的机械替换，行为不变；任何后续方案都以此为前提。
3. **建立包含全部合同模块的独立词汇包。** 按命名约定模拟：59个模块、约8800行，另有14处合同模块导入
   运行时模块需要先解开；即便如此包级的环仍然存在。范围和取舍超出本次改动，单独评估。
4. **移动后在`agent`下保留转发模块。** 不采纳：同一个类型有两个导入位置，新代码会继续使用旧位置；
   `harnessix.agent`不在公共导出清单内，没有兼容义务。

## 决策

1. 下列模块由`harnessix.agent`移入`harnessix.domain`，模块名不变：`cancellation`、`ids`、`usage`、
   `billing`、`publication`、`host_stall`。`agent/errors.py`的内容并入已有的`domain/errors.py`，
   错误类型从此只有一个模块。
2. 全部源码、测试、脚本、示例和集成代码改从`harnessix.domain`导入。`harnessix.agent`下不保留旧模块。
3. `HarnessixError`的`status_code`参数与属性删除。它来自早期的HTTP入口，源码与测试里没有任何读取方；
   `KernelError`的构造参数不变。
4. 冻结的历史源码仍使用旧模块名：部分测试直接执行Git历史里的旧文件或`tests`下`fixtures`目录里逐字节
   冻结的原件，与当前实现做差分。`tests/conftest.py`在测试进程内把旧名指向现在的模块；产品代码不提供
   这些别名。针对旧版本源码运行的程序文本保持旧名。
5. `tests/governance/test_vocabulary_layer.py`检查：当前代码不再出现旧模块名（别名表、冻结原件和上述
   程序文本除外）；`agent`包内不再有这七个模块；测试进程内旧名解析到现在的模块。
6. `tests/workspace/fixtures/ruff.toml`让该目录沿用根配置但不重排导入块：冻结原件里的旧导入指向已经
   移走的模块，重排会改变冻结的字节。根配置`pyproject.toml`不改动。
7. 可读性策略的已批准依赖边同步更新：新增`product_ui->domain`、`secrets->domain`、`session->domain`，
   删除不再存在的`execution->agent`、`processes->agent`、`sandbox->agent`、`secrets->agent`、
   `workspace->agent`。

## 后果

- execution、processes、sandbox、secrets、workspace五个包不再导入内核包；跨包导入中约310条模块级的边
  改为指向`domain`。
- 12个包的环在报告里没有变化：它们仍通过线程模型、归约器和彼此的合同模块相连。仍然导入`agent`的下层包
  是artifacts、context、delivery、mcp、models、patches、protocol、session、skills、tools、
  trusted_actions，导入的是`models`、`approvals`、`reducer`、`ports`等模块。
- 直接导入`harnessix.agent.errors`等旧路径的外部代码需要改为`harnessix.domain`；读取
  `error.status_code`的外部代码不再可用。
- 从主干合入仍使用旧路径的新提交后，需要再做一次同样的导入替换；治理测试会指出遗漏。

## 验证

- `ruff check`、`ruff format --check`、`mypy`、`scripts/readability_report.py --check`、
  `scripts/generate_specs.py --check`通过；生成的接口描述不变。
- 全量功能测试的失败集合与移动前一致；执行冻结历史源码的测试（Provider预算读取器、Snapshot与路径算法
  差分、旧版本二进制兼容）通过。
- `tests/governance/test_vocabulary_layer.py`通过。
