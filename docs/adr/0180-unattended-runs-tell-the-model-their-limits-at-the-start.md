---
doc_type: adr
status: reviewing
version: 1
code_revision: pending
owners: [core]
modules: [agent, product_config]
related_adrs:
  - docs/adr/0132-append-only-requests-and-token-calibrated-compaction.md
  - docs/adr/0173-public-user-messages-say-whether-harnessix-sent-them.md
  - docs/adr/0124-completion-guard-for-unattended-turns.md
  - docs/adr/0148-interactive-run-time-checkpoint-and-wrap-up.md
related_tests:
  - tests/agent/test_request_notes.py
  - tests/agent/test_host_notice_identity.py
  - tests/product_config/test_server_and_cli.py
supersedes: []
---

# ADR 0180 无人值守运行在开头告诉模型它的上限

- 状态：评审中
- 日期：2026-11-28
- 修订：Runtime新增开关`limits_notice`（默认关闭，产品只在无人值守时开启）；Turn的首个模型请求之前写一条上限说明；
  开启后预算关口说明在所有Provider上落为历史；最后一个关口写明预算用完的后果。不做自动收尾。

## 背景

`harnessix exec`的Turn到时限直接以`time_budget_exceeded`结束，没有最终答复，任务记为失败。

**先更正一处说法。** 2026-11-28的NL2RepoBench逐题分析（39题，qwen3.8-flash-next，产品提交4150532e，每题300次调用、
120分钟）在报告里写了“模型事先不知道时限”。这不准确：[ADR 0132](0132-append-only-requests-and-token-calibrated-compaction.md)
的预算关口说明已经包含时间这一维，在用掉一半、剩四分之一、剩十分之一时各写一条，正文里有“about N of M minutes are left”，
最后一条还写明“预算用完任务就停，停止探索，检查一次后给出总结”。那次运行里39题有33题收到过关口说明。

**但模型不照做。** 跑满2小时的19题都在第108分钟前后收到了最后一条关口说明（剩12分钟）。只有2题随后很快交卷；
其余17题又做了6～46次模型调用，直到被中止。

**真正缺的有两处。**

1. **Turn开头没有任何说明。** 模型到预算过半才第一次知道有时限。ADR 0132第3节把“Turn开始时就告知预算总量”列为
   没有采用的做法，理由是“会从第一步起改变模型的做法，需要单独对照”。
2. **没有稳定前缀的Provider（云端）收不到任何预算或时间信息。** 关口说明只在`history_notes`开启时落为历史，产品只对
   声明`stable_prompt_prefix`的Provider（自托管端点）开启。其余Provider走逐请求的预算说明（`budget_instruction`），
   它只有Token与调用数、没有时间，而且只在Provider对象能估算输入Token时才生成——产品的Provider封装
   （`SafeFallbackProvider`）不属于这一类（ADR 0132第1.1节已记录这个既有缺陷）。

**负责人的决定（2026-11-28）。** 报告给出三个选项：A不做；B提醒加自动收尾（用到约85%时由宿主强制收尾）；C只提醒。
负责人批准的范围是“无人值守模式增加时间提醒”。自动收尾没有批准，本决策不做，留待负责人另行决定。

## 候选方案

1. **上限说明与关口说明落为历史Item，无人值守运行对所有Provider生效（本决策）。**
2. **经逐请求预算说明携带时间。** 产品路径上这条说明根本不生成（见上）；默认布局与Anthropic映射把逐请求说明放在请求
   开头的`system`里，时间每次都变，整段历史的前缀缓存每个请求都失效；还要给`ModelRequest`加字段。不采用。
3. **对所有Provider开启`history_notes`。** 会同时把逐请求的目录说明换成持久说明，改变云端请求的形态，超出本次范围
   （ADR 0132第3节：缺少评测依据）。不采用。
4. **自动收尾。** 未获批准，不做。

## 决策

1. **开关。** `AgentRuntime(limits_notice=True)`，默认关闭。产品Server只在`--unattended`启动时开启（`harnessix exec`）；
   终端界面不开启：它的时限由运行时间检查点负责（ADR 0148），用户在场。
2. **上限说明。** 本Turn还没有发起过模型请求、也还没有这条说明时，在首个请求之前写一条已完成的用户消息Item
   （与关口说明同一机制，[`request_notes`](../../src/harnessix/agent/request_notes.py)）。正文：

   ```text
   [Harnessix host notice] This run has fixed limits: about 120 minutes and 300 model calls (a token
   budget also applies). When a limit is reached the run is cut off at once and ends as failed,
   without a final answer. Have your work in place and give your final answer before then. Later
   notices will tell you how much is left.
   ```

   - 数字取自本Turn的预算（`timeout_seconds`不足120秒时按秒写）。只写整轮不变的事实，不读时钟。
   - 累计Token上限只提一句：数值对模型没有可操作的含义，用紧时由关口说明给出剩余量。
   - 措辞不写“无人值守”：`exec`在终端里人工审批时有人在场，成立的只是“上限固定、到了就中止”。
   - 身份为`uuid5(turn_id, "harnessix.request-notes/v1:limits")`，每个Turn至多一条。说明已写入、首个请求还没发出时
     崩溃，恢复重入不会重复；中途才开启的Turn（升级后续跑）不补发“开头”的说明。
3. **关口说明对所有Provider落为历史。** 开启`limits_notice`而没有开启`history_notes`时，预算关口说明按ADR 0132的判定、
   正文与身份照样落为历史Item。上限说明里“之后的说明会告诉你还剩多少”因此在每种Provider上都成立。目录说明不变：
   仍由Provider映射逐请求附加，`ModelRequest.notes_in_history`保持为假。
4. **最后一个关口写明后果。** 建议的第一句由“The task stops when the budget runs out.”改为
   “When the budget runs out the task is cut off at once and ends as failed, without a final answer.”，其余不变；
   一半与四分之一两条不变。这一条对所有写关口说明的运行生效（包括终端界面在自托管端点上的步数关口：
   步数用完同样以失败结束、没有答复）。
5. **身份登记。** 上限说明登记进`request_note_ids`与[`host_notice_identity`](../../src/harnessix/agent/host_notice_identity.py)：
   工具视图不把它当作用户的新输入，终端界面不把它显示为“你”的消息，公开事件与导出里它的`origin`是`harnessix`（ADR 0173）。

## 没有改变的

- 预算准入、时限的执行、关口的阈值与身份、已有说明的持久形状；不新增事件类型或版本。
- `ModelRequest`合同与各Provider映射；`history_notes`的含义；交互（终端界面）的行为。
- 说明写入后不再改写，位于历史末尾：请求仍然只在末尾追加，不影响前缀缓存。
- 宿主不替模型收尾：到时限仍然直接中止。

## 用户看到的变化

- **`harnessix exec`。** 过程文本（stderr）本来就不显示用户消息，这条说明与关口说明一样不出现在过程文本里；JSON摘要的
  字段不变。`--events-file`与`data export`里，每个Turn开头多一条`origin`为`harnessix`的`user_message`；云端模型的运行
  另外多出至多三条关口说明（此前一条也没有）。
- **终端界面。** 不变。打开由`exec`产生的会话时，这条说明按身份隐藏，与关口说明一致。
- **模型。** 从第一步起知道时限、调用上限，以及到上限的后果。

## 后果与风险

- **会从第一步起改变模型的做法**（ADR 0132当时没有采用的原因）：可能更早收手、少做探索。本次没有做对照实验，
  效果由评测工程师在正式评测集上度量。
- **只提醒，收效可能有限。** 背景里的数据（17/19）说明模型看到提醒后多半仍继续做。要保证拿到总结、工作区不停在
  坏状态，需要宿主强制收尾（选项B），等待负责人决定。
- **云端无人值守运行第一次收到关口说明**（步数、Token与时间）。每个Turn至多多出四条说明，每条不到100个Token，
  追加在历史末尾。
- **连续两条用户消息。** 首个请求里任务之后紧跟上限说明，与会话基线说明、运行中补充输入是同一形态。
- **一种重复。** 直接使用能估算输入Token的Provider、开启`limits_notice`而不开启`history_notes`的宿主，逐请求预算说明与
  持久关口说明会同时出现（内容一致）。产品路径不是这种组合。

## 验证

- `tests/agent/test_request_notes.py`：上限说明的正文与秒/分钟两种写法；只在Turn开头写一次、恢复重入不重复、中途开启
  不补发；与同一请求到期的关口说明的先后；未开启`history_notes`时上限与关口说明落为历史、目录说明仍逐请求附加、
  请求历史逐条是前缀关系、重放一致；开启`history_notes`时线上消息仍只追加；不开启时没有这条说明；界面不显示；
  最后一个关口的新措辞。
- `tests/agent/test_host_notice_identity.py`：上限说明在公开投影里`origin`为`harnessix`。
- `tests/product_config/test_server_and_cli.py`：只有`unattended`的产品Server开启；真实产品Server上，客户端传入的
  预算（300次、7200秒）出现在首个模型请求里、紧跟任务之后，公开事件标为`harnessix`；交互的Server没有这条说明。
- 既有的`tests/product_ui/test_cli.py::test_only_exec_marks_the_server_as_unattended`保证只有`exec`带`--unattended`。
