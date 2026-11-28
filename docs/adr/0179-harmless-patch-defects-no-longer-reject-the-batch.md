---
doc_type: adr
status: reviewing
version: 1
code_revision: pending
owners: [core]
modules: [patches, delivery, execution, trusted_actions, models, agent]
related_adrs:
  - docs/adr/0129-file-tool-leniency-and-correctable-rejections.md
related_tests:
  - tests/product_config/test_patch_call_repair.py
  - tests/patches/test_planner.py
  - tests/patches/test_boundaries.py
  - tests/execution/test_public_tool_contracts.py
  - tests/trusted_actions/test_builtin_success_contracts.py
  - tests/models/test_tool_result_text.py
  - tests/tools/test_schema_argument_feedback.py
supersedes: []
---

# ADR 0179 补丁里无害的瑕疵不再让整批作废

- 状态：评审中
- 日期：2026-11-28
- 修订：取代ADR 0129第2.3节对Workspace Patch的结论（受管Patch不变）

## 背景

`apply_patch_batch`是整批生效的：一项不合格，整批不写，模型要把整批重新生成一遍。
2026-11-17的NL2RepoBench回归（39题，qwen3.8-flash-next，产品提交4150532e）里，被拒的补丁共242次，
被拒内容的70%本身没有问题。其中两类瑕疵不影响意图：

| 瑕疵 | 次数 | 白费的模型时间 | 被拒之后模型做了什么 |
|---|---|---|---|
| 某条编辑的`old_text`与`new_text`相同 | 21 | 18.4分钟 | 20次只是删掉这一条重发，1次改了`new_text` |
| delete条目多带了`content`（内容是`"delete"`之类的占位文字） | 5 | 13.3分钟 | 去掉`content`重发 |

ADR 0129第2.3节曾决定“相同的编辑仍然拒绝”，理由有两条：SWE-bench Multilingual的babel-14532里模型
随后改了`new_text`，说明它本想修改，静默去掉会让它以为改动已经生效；成功结果`PublicWorkspacePatchOutputV2`
没有可携带说明的字段，加字段是公共合同变更。第一条理由仍然成立，第二条是当时不愿付出的代价。
这一次的数据说明拒绝的代价更高：21次里只有1次模型本想修改，其余20次白白重写了整批。

## 候选方案

1. **维持拒绝。** 每次白写整批，平均约53秒模型时间。
2. **静默跳过。** 模型本想修改时（约二十分之一）会以为改动已经生效。ADR 0129已否决。
3. **跳过，并在成功结果里点名（本决策）。** 需要给成功结果加一个说明字段。
4. **保留为普通编辑，核对锚点后原样写回。** 相同的编辑若锚点不存在或不唯一，仍会让整批作废，
   而它本来就不改变任何内容。

## 决策

1. **`old_text`与`new_text`相同的编辑：跳过并点名。**
   - 合同接受这样的编辑（`patches/contracts.py::ExactEdit`不再拒绝）。规范化参数、审批展示与审计里
     保留模型发来的全部编辑，下标不变。
   - 规划时逐字节相同的编辑不定位锚点、不参与重叠判定（`patches/planner.py::_located_ranges`）：
     文件里没有这段文字、或有多处，都不影响结果。其余编辑的拒绝仍用模型所发`edits`数组里的下标。
   - 成功结果改用`harnessix.workspace-patch-output/v3`：比v2多一个`notes`字段（1到4条，每条至多600字符）。
     说明由规范化参数唯一确定（`execution/public_tool_contracts.py::workspace_patch_notes`）：
     > files[0].edits[1] changed nothing and was skipped: old_text and new_text are identical. The rest
     > of the patch was applied. If you meant to change that text, send the edit again with the
     > intended new_text.

     点名至多6处，其余只给个数；只引用下标，不回显路径或文本。
   - 没有说明的结果仍是v2，字节不变。公开边界（`trusted_actions/builtin_success.py`）按同一函数核对：
     有说明的计划只接受v3且说明必须逐字相等，没有说明的计划只接受v1/v2，说明不是可以任意填写的正文。
   - 发给模型的文本（`models/tool_result_text.py`）把说明排在文件摘要之后、Diff之前。
   - 一个文件项的全部编辑都不改变内容时，这一项没有可写的东西：照旧以`patch_no_change`拒绝并指出是哪一项。
2. **delete条目多带的`content`与`mode`：忽略。** 意图由`operation`与`expected_sha256`唯一确定，这两个字段对
   delete没有含义。在提案阶段的结构修复里去掉（`agent/call_repair.py::_repair_patch_file`，与ADR 0129第2.1节
   “delete带默认`mode`去掉”是同一入口），记录、审批与执行的都是规范调用。合同与公开Schema不变。
   delete带`edits`仍然拒绝：它可能是想删掉文件里的一段，删除整个文件会丢数据。
3. **受管Patch（`apply_patch`）不变。** 它的成功结果没有说明字段，相同的编辑仍然拒绝；检查从`ExactEdit`
   移到`PatchProposal`，说明照旧指出`edits[j]`。

## 没有做的

- **某个文件项的内容与当前文件完全相同（`delivery_no_change`）。** 这一次出现3次、共6.9分钟。跳过它需要让
  写入事务少于补丁的文件项，而事务校验（`delivery/trusted_action.py::_validate_transaction`）、
  成功结果校验（文件数与写资源逐一对应）都要求两者一一对应；这是交付里最需要保持严格的部分，收益与风险不相称。
  `notes`字段已经可以承载“这一项原本就是这个内容”的说明，以后要做时不必再改公共合同。
- **edit条目给了完整`content`、没有`edits`（28次）。** 多半是想整文件替换却写成了edit，但缺`mode`，
  且整文件替换有“明显短于现有文件即拒绝”的保护。意图不唯一，ADR 0129已明确不改写，本次不变。

## 后果

- 公共合同新增`spec/workspace-patch-output-v3.schema.json`；v1、v2的Schema不变。读取成功结果的其余代码
  （`agent/file_observations.py`、`product_config/command_ledger.py`）只读`changes`，对v3同样适用。
- 旧版本读不了v3的结果：只有降级后重放含这类补丁的会话才会遇到。
- 审批界面显示的Diff只含真实改动，与此前一致。

## 用户能看到的变化

- 之前：模型写了一批修改，其中一条前后文字相同，界面显示“参数无效，Agent 会调整后重试”，
  然后等模型把整批重写一遍（一分钟左右），期间没有任何文件被写入。
- 之后：这批修改直接写入；模型从结果里得知哪一条没有改动任何内容，本想修改时只需重发那一条。

## 验证

- 产品路径端到端（`tests/product_config/test_patch_call_repair.py`）：相同的编辑与真实编辑同批时写入成功、
  结果为v3并点名；文件里没有这段文字时同样成功；整项都不改变内容时仍拒绝；delete带`content`、`mode`时
  规范调用里不再有这两个字段并成功删除；delete带`edits`仍拒绝。
- 规划（`tests/patches/test_planner.py`）、合同（`tests/execution/test_public_tool_contracts.py`）、
  公开边界（`tests/trusted_actions/test_builtin_success_contracts.py`）、模型文本
  （`tests/models/test_tool_result_text.py`）各有用例。
- 模型是否据说明重发本想做的修改，离线测不出来；留给下一次评测观察。
