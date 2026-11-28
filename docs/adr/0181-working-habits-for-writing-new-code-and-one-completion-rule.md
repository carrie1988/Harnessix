---
doc_type: adr
status: reviewing
version: 1
code_revision: pending
owners: [core]
modules: [product_config]
related_adrs:
  - docs/adr/0134-default-working-habits-and-thin-eval-template.md
  - docs/adr/0149-completion-rule-in-native-instructions.md
related_tests:
  - tests/product_config/test_working_habits.py
  - tests/product_config/test_zero_config.py
  - tests/product_config/test_generic_execution_context.py
supersedes: []
---

# ADR 0181 从头写新代码的默认做法，以及三种执行指令共用一条完成规则

- 状态：评审中
- 日期：2026-11-28

## 背景

默认工作习惯（ADR 0134，`harnessix.working-habits/v2`）每一句都针对“在已有代码里修问题”：先复现还是先改、
改后重跑最近的测试、与代码库同类做法一致。任务是按一份说明从头写一个模块或项目时，这些话大多用不上。

2026-11-17的NL2RepoBench回归（39题，每题按说明从空目录实现一个Python项目，120分钟、300次模型调用）
逐题复盘（`deliverables/2026-11-28-nl2repo-badcase-analysis`，对照同一模型上的mini-swe-agent）里，
失败集中在五种做法上：

| 现象 | 题数或次数 | 例子 |
|---|---|---|
| 主模块到时限还没写完，前面的时间花在反复重写辅助模块 | 5题整题丢分里的3题 | pyquery前100分钟把一个辅助模块重写了10次；jinja到时限还缺3个模块 |
| 全程没有可以重复运行的测试文件，只用一次性的脚本检查 | 13题（对照组2题） | pyjwt的缺陷只有成套测试连续运行才会暴露 |
| 说明里点名的导入路径或名字不存在，全部测试无法运行 | 2题，四次运行里各有3次得0分 | 包入口少导出一个名字；用了自己起的函数名 |
| 新写的代码死循环或死锁，一条命令占满命令时限 | pandarallel一题40分钟 | 多进程死锁，4条命令各等到上限 |
| 已经做完还在改，直到时限用完 | 9题（对照组在29–98分钟交卷） | 一题跑了77次测试，对着自己写的预期反复修改 |

建立了成套测试循环的20题与对照组持平（平均差−0.018），其余19题平均低0.203。这是相关性，不是因果。

另一方面，本机指令从ADR 0149起有一段完成规则（只做被要求的事、用已有的检查验证一次、做完立即给出最终回答），
当时只写进本机指令，“是否同步到另外两套指令，待评测确认对解决率没有负面影响后再定”。上面最后一行说明
评测使用的外部边界指令同样需要它。

## 决策

1. **工作习惯升为`harnessix.working-habits/v3`**：在“修改已有代码”的做法之后、“结束前复查”之前加一段，
   v2的各句不变。全文：

   > When the task is to write new code from a description or specification, not to fix existing
   > code: first create the whole structure, with every module, public name and entry point the
   > request names in place and importable, then fill it in, most important parts first, and keep
   > everything importable and runnable as you go. Early on, write a small test file for the new
   > code and rerun it after each part; it is part of the work, not an extra, so keep it. Give the
   > first run of freshly written code a short time limit of its own (a timeout option or command),
   > so that a hang costs seconds, not the whole command limit. Before finishing, go through the
   > request once more and confirm that every import path, name, signature and file it specifies
   > exists exactly as written, for example by importing each one. When your tests pass and all of
   > that is in place, the work is done: do not keep rewriting working code or adding tests for
   > cases nobody asked for.

   五条各对应上表一行：先搭好整体结构并始终保持能运行；尽早写一个可以反复运行的测试文件；新代码第一次
   运行自带短时限；结束前按说明逐项核对接口；测试通过、接口齐全就算做完。
2. **完成规则在三种命令执行指令里是同一段。** 通用指令升为`harnessix.generic-execution-instructions/v7`，
   外部边界指令升为`harnessix.external-boundary-execution-instructions/v4`，都在“交付前复核”之前加入
   ADR 0149的那一段，一字不改；三套指令引用同一个常量（`agent_context.py::_COMPLETION_AND_DELIVERY`）。
   本机指令的正文逐字节不变，版本仍是v5。
3. **两段不矛盾。** 完成规则说“不加用户没有要求的文件与检查”；新代码的测试文件在习惯里写明
   “是工作的一部分，不是额外的东西，留着”。
4. **长度上限放宽。** 工作习惯由1628字节、20行增加到2578字节、31行；测试里的上限由1800字节、20行改为
   2800字节、32行。增加约240个Token，位于可缓存的固定前缀。

## 取舍

- **只写对任何用户任务都成立的内容**（ADR 0134的原则）。不写评测的时限、判分方式或“测试会被替换”；
  不写具体语言、平台或命令（没有`pytest`、`timeout 60`）。真实用户让模型从头写一个工具或服务时，
  这五条同样适用。
- **没有另起一个片段。** Context按来源名排序，新片段要排在执行指令与原有习惯之后只能靠起名字；
  同一份“默认做法”分成两个片段也没有好处。
- **完成规则同步到评测使用的指令，没有先做对照实验。** ADR 0149留下的条件是“评测确认无负面影响”。
  负责人2026-11-28决定本轮直接实施，由随后的正式评测给出第一版基线；风险是在修已有代码的任务上
  少做一轮验证。结果不好时，把`_GENERIC`与`_EXTERNAL_BOUNDARY`两套指令退回上一版即可，互不牵连。
- **靠指令约束，模型不一定照做。** 同一轮评测里，模型在收到“只剩12分钟”的提醒之后仍继续工作到被终止
  （19题里17题），见ADR 0180。

## 后果

- 三种执行方式的系统指令都变了（本机只变工作习惯片段），服务商一侧的提示缓存按新的前缀重新建立。
- 会话记录、配置与公共合同没有兼容影响。

## 用户能看到的变化

- 让Harnessix从头写一个模块或小项目时：它会先把结构搭起来并保持能运行，早些写一个测试文件并反复运行，
  交付前逐项核对你点名的接口，做完就给出总结，而不是继续修改已经能用的代码。
- 使用容器命令配置、或在启动方提供的环境里直接运行命令时（例如CI容器、评测环境），任务做完后不再自己追加验证；终端界面与`harnessix exec`的本机模式此前已有这条规则，不变。
- 修改已有代码的任务：做法不变，多了“验证通过后不再重复验证”。

## 验证

- `tests/product_config/test_working_habits.py`：五条做法逐句在位、顺序正确、不含具体语言与评测用语；
  三套执行指令以同一段完成规则结尾；长度上限。
- `tests/product_config/test_zero_config.py`：本机指令版本与正文不变；通用与外部边界指令带完成规则；
  固定阶段工作流不带。
- 对解决率与耗时的实际影响由正式评测给出（开发集39题已逐题看过，只能作参考）。
