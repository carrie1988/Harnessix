---
doc_type: adr
status: reviewing
version: 1
code_revision: pending
owners: [core]
modules: [agent, context]
related_adrs:
  - docs/adr/0109-recoverable-truncation-and-read-guidance.md
  - docs/adr/0167-proactive-summary-request-reuses-the-main-request-prefix.md
  - docs/adr/0132-append-only-requests-and-token-calibrated-compaction.md
  - docs/adr/0058-compaction-windows-and-accounted-summary-attempts.md
related_tests:
  - tests/agent/test_concise_summary_retry.py
  - tests/context/test_compaction_runtime.py
  - tests/context/test_shared_prefix_summary.py
supersedes: []
---

# ADR 0182 摘要被输出上限截断后，下一步换成写短的请求再试一次

- 状态：评审中
- 日期：2026-11-28
- 修订：主动压缩的摘要第一次被截断时不再等历史增长四分之一，下一步改用写明容量的请求重试；错误码、账本、
  用量记账与“每个主步骤之前至多一次摘要请求”不变

## 背景

压缩摘要写满输出上限（产品配置下4096 Token，`max_summary_output_tokens`）时，Runtime拒绝使用半截摘要，
以`provider_summary_truncated`结束这条压缩记录（ADR 0109）。主动压缩遇到它时本步保留原历史继续，
并在历史再增长四分之一之前不再规划压缩（ADR 0109第6版、ADR 0132第3版）。

2026-11-17的NL2RepoBench回归（0.10.0b48加速度优化，39题，qwen3.8-flash-next，自托管vLLM，每题300次
调用、120分钟）里，66次压缩有5次失败，其中4次是摘要被截断：

- jinja连续3次、paillier 1次，每次约3分钟；
- 这段时间界面一直显示“正在压缩较早的对话”，结束后历史没有变短，之后每一步的请求仍然带着整段历史。

连续失败的原因有两个：

- **模型不知道能写多少。** 主动压缩用共用前缀的请求（ADR 0167），末尾的宿主说明
  `SHARED_PREFIX_SUMMARY_NOTE`只规定三段结构，没有提输出容量。
- **重试时请求不变。** 历史增长四分之一之后发出的还是同一份说明，模型照样写到上限。

## 候选方案

1. **下一步换成写短的请求再试一次（本决策）。** 第一次截断后记下这个Turn，下一个主步骤之前就重试，
   请求写明容量并要求写短。
2. **同一步立即重试。** 每个主步骤之前至多一次摘要请求：`require_summary_slot`在请求前核对，Reducer在
   `CompactionPlanned`入账时同样拒绝同一目标步骤的第二个计划。这条规则保证单个Turn的付费请求不超过
   `max_steps`次主请求加`max_steps`次摘要。同一步重试要放宽持久状态机的这条校验，本次不做。
3. **所有摘要请求一开始就写明容量。** 会改变每一次摘要的写法与长度。回归里66次压缩有61次按现有说明正常
   完成，没有证据表明要动它们；需要对照实验，本次不做。
4. **调高输出上限。** 摘要的字节预留（20480字节）要一起调高，摘要占用的窗口和每次压缩的等待都会变长；
   模型仍然不知道上限在哪里。
5. **维持现状。**

## 决策

1. **记下被截断过的Turn。** 主动压缩以`provider_summary_truncated`结束时，Runtime把这个Turn记入
   `_concise_summary_turns`（只在内存里，与ADR 0167的`_isolated_summary_turns`相同）。
   此后本Turn的摘要请求都用写短的形态。
2. **第一次截断不按历史增长退避。** 被截断的请求没有写明容量时（历史阈值触发的压缩、本Turn第一次截断），
   不记退避点：本步保留原历史继续，下一个主步骤之前照常判断是否需要压缩，需要就重试
   （`model_history_runtime._record_skipped_compaction`）。
3. **同一步不发第二次摘要请求。** 截断之后本步若因Session变化重新准备，`_proactive_compaction_paused`按
   “本步之前已经发过摘要请求”跳过压缩；没有这道检查，同一步会再次规划压缩并被第2条候选里的规则拒绝，
   整轮以`budget_exceeded`失败。
4. **写短的请求。** 在原说明后追加一段固定英文（`compaction_summary_request.concise_summary_text`）：
   - 此前有一份摘要写到输出上限被截断、已作废；
   - 这次请求的输出容量是多少Token，写到一半以内并正常结束；
   - 三段结构不变，每段写成紧凑的事实短语，保留确切标识、观察到的结果与失败做法，不抄源码、不重复日志、
     不写叙述。

   容量是这次请求实际允许的输出Token数：配置上限与剩余Token预算两者中较小的一个。两种请求形态都适用：
   共用前缀请求追加在`SHARED_PREFIX_SUMMARY_NOTE`之后，独立请求追加在摘要指令之后。
5. **已经写明容量仍被截断时照原规则退避。** 写短的请求再被截断，或预算压力压缩被截断（它的指令本来就
   写明容量，见`pressure_summary_instructions`），都按历史再增长四分之一退避，不再立即重试。
6. **预算压力压缩的请求不变。** 它的预付估算与请求里的指令逐字对应，不追加文字。
7. **被动压缩被截断仍以原错误结束本轮。** 主请求已经超出窗口，压缩必须在这一步完成，而同一步不能发第二次
   摘要请求。Turn已被记下时，被动压缩的独立请求一开始就是写短的形态。
8. **不变的部分。** 错误码、压缩账本事件、失败记录的用量记账、摘要校验与窗口激活、Reducer的各项校验、
   调用工具（`provider_summary_tool_call`）与没有正文（`provider_summary_empty`）的处理。

## 用户看到的变化

- **此前：** 摘要被截断后，界面显示约3分钟“正在压缩较早的对话”，结束后对话没有变短；过一段时间同样的
  等待再来一次，可能连续几次，其间每一步都带着整段历史。
- **现在：** 第一次截断的等待还在。下一步之前再压缩一次，这次要求模型只写一半以内，写得短也就结束得快；
  成功后对话变短，之后不再重复失败。每次压缩期间界面照常显示“正在压缩较早的对话”和已用时，两次压缩之间是
  正常的一步模型请求，没有无显示的间隔。

## 后果与限制

- 每个主步骤之前仍然至多一次摘要请求，单个Turn的付费请求上限不变。
- 第一次截断的那次请求照旧白费；本决策减少的是之后的重复失败。
- 被动压缩被截断仍然结束整轮。要解决它需要放宽“同一目标步骤只能有一个压缩计划”，单独评估。
- 记录只在内存里：进程重启后，该Turn的下一次摘要请求回到普通形态，再被截断时重新走上述流程。
- 模型是否按要求写短取决于模型。目前只有离线测试验证了流程与请求内容，还没有在真实模型上测量成功率；
  下一次NL2RepoBench回归里看`provider_summary_truncated`的次数与截断之后那次压缩的结果。

## 验证

- `tests/agent/test_concise_summary_retry.py`：
  - 第一次截断后下一步重试成功，窗口激活，两次摘要都已记账；
  - 写短的请求再被截断后按历史增长退避；
  - 同一步重新准备时不发第二次摘要请求；
  - 本Turn之后的压缩一开始就写明容量；
  - 被动压缩被截断仍以原错误结束，Turn已记下时独立请求的指令写明容量；
  - 剩余预算压低输出上限时，说明里写的是实际数量；
  - 调用工具与没有正文的摘要照原规则退避。
- `tests/context/test_compaction_runtime.py::test_truncated_proactive_summary_backs_off_after_the_concise_retry`
  取代原来“截断一次就退避”的用例。
