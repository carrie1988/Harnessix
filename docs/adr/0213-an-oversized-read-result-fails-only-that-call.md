---
doc_type: adr
status: reviewing
version: 1
code_revision: ade635f5815029878e75e614c2d6a457515de47e
owners: [core]
modules: [agent, skills, product_ui]
related_adrs:
  - docs/adr/0174-a-protection-check-that-cannot-finish-fails-only-that-call.md
  - docs/adr/0210-skill-tools-run-in-the-direct-tier.md
  - docs/adr/0129-file-tool-leniency-and-correctable-rejections.md
related_tests:
  - tests/agent/test_oversized_read_result.py
  - tests/product_runtime/test_product_skill_tools.py
  - tests/product_ui/test_tool_summary.py
supersedes: []
---

# ADR 0213 只读结果超过单个工具结果上限时只让那一次调用失败

- 状态：评审中
- 日期：2026-12-08

## 背景

- 内核提交每个工具结果之前按`turn.budget.max_output_chars`（默认65,536个字符，按结果去掉`trusted_action`后的JSON
  计）核对大小（`tool_result_protection.validate_tool_result`），超过就抛`tool_output_too_large`，整轮失败。
- 编码工具自己控制输出大小（分页读取、搜索结果的预览加完整存档），碰不到这个上限；Skill不是：Skill正文上限
  `MAX_SKILL_DOCUMENT_BYTES`是256 KiB，大于结果上限。正文在约6.4万到25.6万字符之间的Skill，每次`skill.load`都让
  整轮失败，同一步里其他调用的结果也没有交给模型（ADR 0210“后果”第6点，b65就是如此）。用户看到的是“上一轮任务
  未完成”，看不出是哪个Skill太大。
- ADR 0174已经为“公开保护检查做不完”定下同样的原则：不带效果的只读调用出问题，只让那一次调用失败，结果正文
  不交给模型，换成说明原因、可由模型调整请求的失败结果；本轮与同批其他调用照常继续。结果超过上限是同一类情况：
  只读调用没有效果，不交出正文就已安全，没有理由让整轮承担后果。
- 2026-12-08用户决定：Skill正文过大时只让这一次调用失败，并告诉模型（“都按推荐”）。根因在内核的结果大小核对，
  不在Skill，所以按ADR 0174的范围对所有不带效果的只读调用生效。

## 候选方案

1. **保持现状。** 不采纳。
2. **只在Skill里截断或拒绝过大的正文。** 不采纳：直接层的来源不知道本轮的`max_output_chars`（它是Turn预算，
   可以按Turn设置），只能写死一个数；截断后的Skill说明不完整，模型照着做可能出错；其他只读工具遇到同样情况
   仍会整轮失败。
3. **Skill正文分页读取。** 本轮不采纳：要新增工具参数，改变模型看到的工具定义；过大的Skill很少见，先让它不再
   拖垮整轮。
4. **内核对不带效果的只读结果只让那一次调用失败（本决策）。**

## 决策

1. 新增`tool_result_protection.fit_tool_result(result, call, max_chars)`：先按`validate_tool_result`核对；结果超过
   上限、且调用与结果都不带效果（调用为`READ_ONLY`、结果没有`diff_artifact`与`trusted_action`，与ADR 0174的
   `_without_effects`相同）时，换成同一`call_id`、`outcome`为`failed`、错误码`tool_output_too_large`的结果，
   说明为`OVERSIZED_RESULT_FEEDBACK`：

   > The result of this call was larger than the limit for one tool result ({limit} characters), so it was not
   > shown and nothing else was affected. If the request can be narrowed, for example a smaller range, a more
   > specific path or pattern, or fewer results, retry with a narrower request. Otherwise continue without this
   > result and tell the user that it was too large to show.

   `{limit}`是本Turn的上限。
2. `ToolCallExecutor._execute_and_validate`对普通结果改用`fit_tool_result`。以下情况照旧失败关闭：
   - 带效果的调用（写入、外部效果）或带Trusted Action效果的结果超过上限：效果已经发生，结果必须如实记下；
   - 带Artifact正文的结果，其中的预览超过上限：预览由工具按合同控制大小，超过说明工具有缺陷；
   - 上限小到连替代说明都放不下：提交前的再次核对以`tool_output_too_large`失败。
3. 对话区：[`tool_summary._ERRORS`](../../src/harnessix/product_ui/tool_summary.py)新增`tool_output_too_large`，
   显示“失败：结果超过单次结果的上限，没有交给 Agent”。

## 后果

1. **过大的Skill不再拖垮整轮。** `skill.load`那一次失败，模型被告知结果太大、无法缩小时不用它继续并告诉用户；
   同一步其他调用照常交给模型。
2. **其他不带效果的只读工具同样适用。** 产品的编码工具按默认上限控制了输出（例如`read_artifact`每页不超过24 KiB），
   一般碰不到；宿主把上限设得更小时（例如`harnessix exec --max-output-chars`），此前整轮失败，现在只这次调用失败，
   模型可以缩小范围重试。产品里的MCP工具都按有副作用处理（ADR 0127），不在此列。
3. **模型可见的变化只在超限时出现。** 结果不超限时一切与此前相同。超限时历史里多了一条失败结果和下一步的模型
   请求（此前这一轮就此失败）。
4. **遥测。** 这次调用的`tool`区间以`failed`、`tool_output_too_large`结束，与其他失败调用相同。

## 验证

1. `tests/agent/test_oversized_read_result.py`：同一步读一个大文件和一个小文件（上限2,000个字符），大文件那次失败、
   说明为`OVERSIZED_RESULT_FEEDBACK`、正文不进历史，小文件成功，本轮完成，共两次模型请求；写入、非幂等写入与
   破坏性调用的结果超限照旧抛错；上限小到放不下说明时提交前的核对失败关闭。
2. `tests/product_runtime/test_product_skill_tools.py::test_a_skill_larger_than_one_tool_result_fails_only_that_load`：
   真实产品启动，工作区Skill正文约10万字符；`skill.load`失败（`tool_output_too_large`），同一步`read_file`成功，
   本轮完成。修改前本轮以`tool_output_too_large`失败。
3. `tests/product_ui/test_tool_summary.py::test_an_oversized_read_result_says_it_was_not_given_to_the_agent`。
4. 真实TUI（macOS，qwen3.8-flash）：工作区Skill正文100,300个字符，要求先加载再只读检查一个文件；那次加载显示
   “失败：结果超过单次结果的上限，没有交给 Agent”，同一步读文件完成，模型告诉用户Skill太大、按通用规则给出结论，
   本轮“已完成”（见`docs/changes/startup-recovery-and-oversized-results.md`第12节）。
