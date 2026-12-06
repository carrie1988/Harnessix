---
doc_type: module-design
status: current
version: 10
code_revision: b2d0a4a9e9de21caf8a0fc8955236336ab5c28fe
owners:
  - core
modules:
  - patches
related_adrs:
  - docs/adr/0200-beta-drops-old-data-compatibility.md
  - docs/adr/0197-the-kernel-loses-the-managed-patch-ports-and-six-switches.md
  - docs/adr/0172-key-and-certificate-files-are-writable-with-hidden-diffs.md
  - docs/adr/0027-prepared-patch-and-write-admission.md
  - docs/adr/0129-file-tool-leniency-and-correctable-rejections.md
  - docs/adr/0141-newline-aware-exact-edits.md
related_tests:
  - tests/patches/test_planner.py
  - tests/patches/test_planner_newlines.py
  - tests/patches/test_boundaries.py
  - tests/delivery/test_key_certificate_patch_policy.py
supersedes: []
---

# Patches模块设计

## 当前增量：只剩精确编辑算法与`ExactEdit`（ADR 0200）

- 删除受管副本Patch留下的六个历史合同模块（`bridge_contracts`、`managed_contracts`、`batch_contracts`、
  `batch_approval_contracts`、`batch_run_contracts`、`batch_bridge_contracts`）：Thread模型里引用它们的整组
  Patch审批与效果类型、Artifact的`batch_plan`/`batch_effect`读取分支同时删除，含这些内容的会话由启动前的
  旧数据检查拒绝。
- 删除单文件Patch的准备与复核入口：`prepare_patch`、`validate_prepared`、`verify_prepared`及其前镜像读取
  （`_read_image`、`_read_bounded`），合同`PatchProposal`、`PatchManifest`、`PreparedPatch`、`patch_path`，
  以及只用它们的`examples/patch_plan.py`。产品只调用`apply_exact_edits`，读取前镜像、复核与写入都在
  [Delivery事务](delivery.md)里。
- 随之删除14个Schema：`managed-*`、`patch-batch-*`、`patch-proposal-v1`与`patch-manifest-v1`。
  `apply_exact_edits`的算法、拒绝码与消息不变。

## 1. 文档摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/patches`](../../src/harnessix/patches/) |
| 职责 | 精确编辑（`old_text`→`new_text`）的计划算法`apply_exact_edits`与编辑合同`ExactEdit` |
| 非职责 | 不读写文件：现行产品的补丁工具`apply_patch_batch`由[Delivery事务](delivery.md)读取前镜像、复核与写入，只复用本包的算法；不提供Agent端口 |
| 使用者 | `delivery.trusted_action`与`delivery.trusted_action_contracts`（`apply_exact_edits`、`ExactEdit`） |

受管副本Patch的运行时（私有副本、账本、单文件与整组桥接、批次执行、Diff文档）与内核的专用端口已删除
（ADR 0197），代码保留在标签`archive/parked-features-b62`；它留下的历史合同与准备入口随ADR 0200删除。

### 1.1 模块上下文

```mermaid
flowchart LR
    Model[模型的apply_patch_batch调用] --> Delivery[delivery.trusted_action<br/>Workspace事务]
    Delivery --> Planner[patches.planner<br/>apply_exact_edits]
    Planner --> Contracts[patches.contracts<br/>ExactEdit]
```

## 2. 需求背景

模型对已读取的文件发出精确替换时，宿主必须在写入之前确定完整的前后镜像：每个锚点在原文件里恰好出现一次，
编辑互不重叠，改动确实发生，换行风格不被破坏。这套规则与写入方式无关，因此独立成包，供写入方复用。

## 3. 设计目标

1. 后像只依赖原始前镜像和编辑：同样的输入总得到同样的后像或同样的拒绝。
2. 拒绝要可行动：每类拒绝都指出`edits[j]`与可定位的事实，但不回显文件内容；密钥与证书文件连位置也不透露。
3. 纯计算：不访问文件系统；读取前镜像、复核已保存的事务与写入由调用方（Delivery）负责。

## 4. 接口与合同

### 4.1 `ExactEdit`

| 字段 | 类型 | 来源 | 约束与语义 |
|---|---|---|---|
| `old_text` | `str` | 模型 | 非空；合法UTF-8；不含禁用控制字符；在完整before中恰好出现一次（逐字节或忽略CRLF/LF差异） |
| `new_text` | `str` | 模型 | 合法UTF-8；可为空；与`old_text`相同时规划跳过（ADR 0179） |

两个字段的UTF-8合计不超过`MAX_EDIT_BYTES`（128 KiB），超过时报固定措辞的`harnessix_exact_edit_too_large`。
路径、读取时的revision与一次最多32条编辑由Delivery的`WorkspacePatchFile`约束。

源码：[contracts.py](../../src/harnessix/patches/contracts.py)中的`ExactEdit`与`text_bytes`。

### 4.2 `apply_exact_edits`

```text
apply_exact_edits(before: bytes, edits: tuple[ExactEdit, ...], operation: ReadOperation,
                  *, max_bytes: int | None = None, conceal_content: bool = False) -> bytes
```

`before`是调用方读到并确认为UTF-8文本的完整前镜像；返回编辑后的完整字节。`max_bytes`为`None`时上限取
`MAX_PATCH_BYTES`（1 MiB）。`operation`提供读取期限与取消；`conceal_content`见下文ADR 0172增量。

## 5. 流程：精确计划算法

```mermaid
flowchart TD
    A[Receive full before image and strict ExactEdit tuple] --> B[Checkpoint]
    B --> F[Find each old_text in original before: byte-exact, else CRLF/LF-insensitive]
    F --> G{each occurs exactly once?}
    G -- No --> X[Reject without write]
    G -- Yes --> H[Sort original byte ranges]
    H --> I{ranges non-overlapping and final size bounded?}
    I -- No --> X
    I -- Yes --> J[Build after from untouched slices and replacements in the newline style of each place]
    J --> K{before differs from after?}
    K -- No --> X
    K -- Yes --> M[Return after bytes]
```

### 5.1 关键语义

1. 每条编辑定位前检查读取期限与取消；
2. `_edit_ranges`始终在**同一原始before字节串**中查找全部`old_text`：先逐字节，一处也没有时忽略CRLF/LF差异
   再找一次并映射回原始字节区间（见“当前增量”）；
3. 每个锚点必须只出现一次（两步各自判定），缺失为`patch_context_not_found`，重复为
   `patch_ambiguous_context`；缺失消息附带可行动的定位事实（不含文件内容）：`new_text`已在文件中
   （编辑可能已应用）、`old_text`首个非空行所在行号（该处与文件的差异不只是换行），或首行不在文件中；
   `ExactEdit`的单编辑超限以固定措辞的`harnessix_exact_edit_too_large`报告，可经参数反馈原样告知模型（不含输入值）；
   `old_text`与`new_text`相同的编辑不定位锚点、直接跳过，全部编辑都是这种时为`patch_no_change`；
4. 编辑按原始字节起点排序，任意交叠为`patch_overlapping_edits`；
5. `_spliced`拼接未编辑切片和replacement，不做链式查找，因此前一个`new_text`不会成为后一个锚点；
   replacement是按被替换处换行风格改写后的`new_text`；
6. 完整after超过上限（默认1 MiB）或最终字节未变化均失败；
7. 读取前镜像、复核已保存的事务和写入由Delivery负责，落盘时再次核对前镜像。

### 5.2 核心伪代码

```text
apply_exact_edits(before, edits, operation, max_bytes=1 MiB):
    ranges = []
    for edit in edits:
        checkpoint(operation)
        skip edit if edit.old_text == edit.new_text
        require count(before, edit.old_text) == 1
            or count(before, edit.old_text) == 0 and count_ignoring_crlf(before, edit.old_text) == 1
        ranges += original_utf8_byte_range(edit), new_text_in_newline_style_of_that_range(edit)
    require sorted(ranges) do not overlap
    after = concatenate(original gaps and replacements)
    require after != before and len(after) <= max_bytes
    return after
```

验证入口：[test_planner.py](../../tests/patches/test_planner.py)中的
`test_multiple_edits_use_original_coordinates_not_chained_replacement`、
`test_invalid_matches_are_rejected`、`test_edited_file_is_byte_bounded`和
`test_stopped_or_expired_operation_is_reported`；换行相关的不变量见
[test_planner_newlines.py](../../tests/patches/test_planner_newlines.py)。

### 增量：密钥与证书文件的锚点拒绝不透露位置（ADR 0172）

- [`apply_exact_edits`](../../src/harnessix/patches/planner.py)新增`conceal_content`（默认False），经`_edit_ranges`、`_locate_edits`传到`_anchor_range`：锚点缺失、不唯一与编辑重叠的拒绝只用通用说明，不含行号、处数或片段，也不说改动是否已在文件里，建议改用`replace`整体发送新内容。错误码与`edits[j]`前缀不变。
- Delivery的`_apply_workspace_exact_edits`对末段以`.key`、`.pem`、`.p12`、`.pfx`结尾的路径传True（规划与复核已保存计划时相同）。

### 增量：CRLF与混合换行文件上的精确编辑（ADR 0141）

模型从`read_file`读到的正文带着原始的`\r\n`，发回的`old_text`与`new_text`却多是`\n`，有时两种混用。此前多行编辑在CRLF区永远匹配不上，单行编辑命中后把`\n`写进CRLF区（[ADR 0141](../adr/0141-newline-aware-exact-edits.md)）。现在：

- **匹配**（`_anchor_range`）：逐字节匹配仍是第一步，判定与区间不变。一处也没有时，把文件与`old_text`里的`\r\n`都折成`\n`再匹配一次，命中位置经`_FoldedNewlines.raw_offset`映射回原始字节区间，区间总是覆盖完整的`\r\n`。两步各自要求恰好一处，忽略换行后命中多处同样是`patch_ambiguous_context`。孤立的`\r`不算换行。以`\n`开头的`old_text`逐字节命中`\r\n`后半时，区间向前多取一个字节把`\r`纳入。
- **写入**（`_written_text`、`_newline_style`）：`new_text`里的换行按被替换处的风格写入。区域内有换行时取占多数的一种，一样多取区域内第一个；区域内没有换行时取所在行的行尾，所在行是没有行尾的末行时取上一行的行尾；整个文件没有换行时原样写入。折叠换行后`old_text`与`new_text`相同的编辑是有意转换换行，原样写入。
- **诊断**（`_missing_anchor_message`）：在折叠后的正文上比较。“可能已经应用”的判定忽略换行；首个非空行仍在文件中时陈述old_text在该处与文件的差异不只是换行，不再断言“其后内容不一致”；行号按`\n`计数，与`read_file`一致。三个分支不变，说明是写给模型的英文并以`edits[j]`开头（见下文“可定位的锚点拒绝”）。
- **已保存的事务**：复核只按当前语义重算（ADR 0200删除了`_edit_ranges`的`recorded_sha256`与`newline_aware`：此前按记录的后像摘要改用只逐字节匹配、`new_text`原样写入的旧语义）。Delivery的Workspace Patch事务里0.10.0b40及更早记录、当前语义复核不通过的edit报`workspace_patch_recorded_by_old_version`，见[Delivery模块设计](delivery.md)。
- 大小上限、重叠检测与无变化判定都在真实字节上进行；`ExactEdit`合同与各拒绝的错误码不变。回归见[换行测试](../../tests/patches/test_planner_newlines.py)。

### 增量：可定位的锚点拒绝（ADR 0129）

- 精确编辑的三类拒绝都以`edits[j]`下标开头，并给出模型下一步能用的事实：锚点未找到时指出首个非空行所在行号，或说明`new_text`已在文件中（该编辑看起来已应用）；锚点不唯一时列出各处行号（至多5处）；编辑重叠时指出两条编辑的下标与重叠所在行。
- 判定条件、计划算法与全部上限不变，只改变拒绝文本；文本为英文，不回显文件内容。见[`planner.py`](../../src/harnessix/patches/planner.py)。

## 6. 已删除的历史合同

受管副本Patch的计划、审批、批次运行与效果合同（`ManagedPatchCallPlan`、`ManagedPatchBatchPlan`、
`BatchExecutionResult`、`PatchRecord`、`CopyManifest`等）与单文件准备入口已随ADR 0200删除，见本文开头的
当前增量；需要研究原设计时读标签`archive/parked-features-b62`。

## 7. 失败与取消

计划阶段的拒绝都是确定性的编辑错误（`patch_context_not_found`、`patch_ambiguous_context`、`patch_overlapping_edits`、
`patch_no_change`、`patch_limit_exceeded`），不产生任何写入。每条编辑定位前检查读取操作：已取消时原样抛出
`TurnCancelled`，读取期限已到时报`patch_timeout`。

## 8. 安全与信任边界

编辑来自模型，按严格合同解析：单条编辑有字节上限，控制字符被拒绝；路径与编辑条数由Delivery的
`WorkspacePatchFile`约束。本包不访问文件系统，密钥与证书文件的拒绝不透露位置（ADR 0172）。

## 9. 测试与验证

| 范围 | 测试 |
|---|---|
| 计划算法、坐标与拒绝 | [`test_planner.py`](../../tests/patches/test_planner.py) |
| 换行处理 | [`test_planner_newlines.py`](../../tests/patches/test_planner_newlines.py) |
| `ExactEdit`合同上限 | [`test_boundaries.py`](../../tests/patches/test_boundaries.py) |
| 密钥与证书文件的拒绝措辞 | [`test_key_certificate_patch_policy.py`](../../tests/delivery/test_key_certificate_patch_policy.py) |

## 10. 源码阅读顺序

[`contracts.py`](../../src/harnessix/patches/contracts.py) → [`planner.py`](../../src/harnessix/patches/planner.py)
（`apply_exact_edits`、`_edit_ranges`、`_anchor_range`）→ Delivery的[`trusted_action.py`](../../src/harnessix/delivery/trusted_action.py)。

## 11. 限制与风险

- `apply_exact_edits`在内存里持有完整前镜像与后像；默认上限1 MiB（`MAX_PATCH_BYTES`），调用方可用`max_bytes`
  另设。

## 12. 变更记录

| 版本 | 日期 | 变更 |
|---|---|---|
| 10 | 2026-11-30 | 删除受管副本Patch的六个历史合同模块、单文件准备与复核入口（`prepare_patch`、`validate_prepared`、`verify_prepared`、`PatchProposal`、`PatchManifest`、`PreparedPatch`）与`examples/patch_plan.py`，以及14个Schema（ADR 0200）；本文只描述精确编辑算法 |
| 9 | 2026-11-30 | 删除ADR 0141之前编辑语义的复核（`recorded_sha256`、`newline_aware`），`_located_ranges`并入`_edit_ranges`（ADR 0200） |
| 8 | 2026-11-29 | 受管副本Patch运行时与内核专用端口删除（ADR 0197）；本文改写为只描述计划算法与历史合同 |
| 7 | 2026-11-28 | `ExactEdit`不再拒绝`old_text`与`new_text`相同的编辑（ADR 0179） |
| 4–5 | 2026-11-12～14 | 换行感知的精确编辑（ADR 0141）；可定位的锚点拒绝（ADR 0129） |
