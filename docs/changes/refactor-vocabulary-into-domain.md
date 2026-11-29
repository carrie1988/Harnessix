---
doc_type: change-design
status: reviewing
version: 1
code_revision: 65af0386dc94d47f3c73d0ee3cd30ad4265b6d8b
owners:
  - core
modules:
  - domain
  - agent
  - governance
related_adrs:
  - docs/adr/0193-shared-vocabulary-lives-in-the-domain-package.md
related_tests:
  - tests/governance/test_vocabulary_layer.py
  - tests/governance/test_readability_policy.py
  - tests/agent/test_cancel_settlement.py
supersedes: []
---

# 结构整理第二阶段：公共词汇下沉到domain

## 1. 文档摘要

把各层都要用的七个词汇模块——错误、取消令牌、身份生成、模型用量、计费观测、公开结果保护端口、宿主卡顿
重试——从`harnessix.agent`移到`harnessix.domain`，并把它们的说明补到可以独立阅读的程度。除
`HarnessixError`去掉一个从未被读取的属性外，运行时行为不变。决策见ADR 0193。

## 2. 需求背景

下层包（存储、工具、沙箱、模型适配等）为了抛出`KernelError`或接收`CancelToken`而导入内核包
`harnessix.agent`：`agent.errors`被其他包导入302次，`agent.cancellation`73次。包依赖图上因此看不出
“谁在谁之上”，可读性策略里也只能把这些向上的边逐条批准。这些模块本身不依赖内核运行时，位置放错了。

## 3. 设计目标与非目标

目标：

- 公共词汇只有一个定义位置，且位于不依赖其他Harnessix包的`domain`；
- 下层包抛错、取消、生成ID时不再导入内核包；
- 被移动的模块有完整的模块说明和行为说明。

非目标：

- 不移动线程模型`agent.models`、归约器、审批指纹与端口定义；它们牵涉各包的内容合同，需要单独决策；
- 不消除基础设施包之间的互相引用；
- 不改变任何持久格式、协议或生成的接口描述。

## 4. 总体架构

```text
移动前                                   移动后
session/tools/sandbox/... ──▶ agent      session/tools/sandbox/... ──▶ domain
        （只为errors、cancellation等）              （errors、cancellation、ids、usage、
agent ──▶ domain                                      billing、publication、host_stall）
                                          agent ──▶ domain
```

`domain`保持叶子：它的模块只互相导入。被移动的七个模块在移动前就满足这一点（模块级依赖闭包只含
`domain`与它们彼此）。

## 5. 接口设计

| 旧位置 | 新位置 | 说明 |
|---|---|---|
| `harnessix.agent.errors` | `harnessix.domain.errors` | 并入已有模块；`KernelError`、`AgentFailure`、`FailureCategory`、`failure_category`名称不变 |
| `harnessix.agent.cancellation` | `harnessix.domain.cancellation` | `CancelToken`、`TurnCancelled`、`parent_cancel_checkpointer` |
| `harnessix.agent.ids` | `harnessix.domain.ids` | `new_id` |
| `harnessix.agent.usage` | `harnessix.domain.usage` | 模型尝试事件与用量观测 |
| `harnessix.agent.billing` | `harnessix.domain.billing` | `ResponseBillingMetadata` |
| `harnessix.agent.publication` | `harnessix.domain.publication` | 公开结果保护端口 |
| `harnessix.agent.host_stall` | `harnessix.domain.host_stall` | 宿主卡顿重试 |

`HarnessixError.__init__`不再接受`status_code`。旧位置不保留转发模块。

## 6. 数据结构与领域契约

合同类的字段、校验器和已有的类文档字符串全部不变，生成的接口描述逐字节不变。Pydantic合同与枚举的
说明写成类上方的注释而不是文档字符串——类文档字符串会进入JSON Schema的`description`（ADR 0076
第2.3节）。行为类和函数补充了文档字符串：`HarnessixError`、`KernelError`、`failure_category`、
`CancelToken`及其方法、`parent_cancel_checkpointer`、`ResponseBillingMetadata`的校验方法、`new_id`。

## 7. 流程与数据流

导入改写是文本替换，由可重复执行的脚本完成：`harnessix.agent.<名称>`替换为`harnessix.domain.<名称>`，
`from harnessix.agent import <名称>`同样处理；`tests`下`fixtures`目录里的冻结原件和针对旧版本源码
运行的程序文本不改写。改写后由ruff重排导入块。

## 8. 失败、恢复、取消与超时

错误分类规则、取消令牌的语义和卡顿重试的时序都没有变化。测试进程里冻结的历史源码通过别名解析旧模块名；
别名缺失时这些测试以`ModuleNotFoundError`失败，不会静默跳过。

## 9. 持久化与事务

不涉及。`AgentFailure`、用量与尝试事件的序列化形状不变。

## 10. 安全与信任边界

没有新增入口或权限。公开结果保护端口只是换了定义位置；实现仍在`secrets`与`artifacts`。

## 11. 可观测与错误分类

错误码与`failure_category`的归类不变。异常对象上不再有`status_code`属性。

## 12. 测试与验证

| 检查 | 结果 |
|---|---|
| `ruff check`、`ruff format --check`、`mypy` | 通过 |
| `scripts/readability_report.py --check` | 通过；依赖边按ADR 0193第7项更新 |
| `scripts/generate_specs.py --check` | 通过，接口描述不变 |
| 全量功能测试 | 失败集合与移动前一致 |
| `tests/governance/test_vocabulary_layer.py` | 通过：当前代码不含旧模块名；`agent`包内无这七个模块；测试内旧名可解析 |
| 执行冻结历史源码的测试 | 通过 |

## 13. 源码与测试映射

| 变更 | 位置 | 测试 |
|---|---|---|
| 词汇模块 | `src/harnessix/domain/errors.py`、`cancellation.py`、`ids.py`、`usage.py`、`billing.py`、`publication.py`、`host_stall.py` | `tests/agent/test_cancel_settlement.py`及各包既有测试 |
| 旧名别名（仅测试进程） | `tests/conftest.py` | `tests/governance/test_vocabulary_layer.py` |
| 冻结原件不重排导入 | `tests/workspace/fixtures/ruff.toml` | `ruff check` |
| 已批准依赖边 | `governance/readability-policy-v1.json` | `tests/governance/test_readability_policy.py` |

## 14. 部署、兼容与回退

- 安装包内的模块位置变化；命令行与协议不受影响。
- 直接导入旧路径或读取`error.status_code`的外部代码需要调整。
- 回退：撤销本次提交即可恢复原位置，没有数据层面的影响。

## 15. 风险与取舍

- 包级的12包环没有因此消失；剩余的向上依赖（线程模型、归约器、审批、端口）需要后续决策。
- 主干上新提交若仍从旧路径导入，合入后要再次执行替换；治理测试负责指出遗漏。
- 不保留转发模块使外部直接导入旧路径的代码立即失效，换来的是每个类型只有一个导入位置。
