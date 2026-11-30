---
doc_type: module-design
status: current
version: 9
code_revision: b2d0a4a9e9de21caf8a0fc8955236336ab5c28fe
owners:
  - core
modules:
  - patches
related_adrs:
  - docs/adr/0197-the-kernel-loses-the-managed-patch-ports-and-six-switches.md
  - docs/adr/0172-key-and-certificate-files-are-writable-with-hidden-diffs.md
  - docs/adr/0027-prepared-patch-and-write-admission.md
  - docs/adr/0129-file-tool-leniency-and-correctable-rejections.md
  - docs/adr/0141-newline-aware-exact-edits.md
related_tests:
  - tests/patches/test_planner.py
  - tests/patches/test_planner_newlines.py
  - tests/patches/test_boundaries.py
  - tests/patches/test_batches.py
  - tests/patches/test_batch_bridge.py
  - tests/delivery/test_key_certificate_patch_policy.py
supersedes: []
---

# Patches模块设计

## 1. 文档摘要

| 项目 | 内容 |
|---|---|
| 源码包 | [`src/harnessix/patches`](../../src/harnessix/patches/) |
| 职责 | 精确编辑（`old_text`→`new_text`）的计划算法与计划合同；Session历史里受管副本Patch审批与效果的合同 |
| 非职责 | 不写文件：现行产品的补丁工具`apply_patch_batch`由[Delivery事务](delivery.md)执行，只复用本包的`apply_exact_edits`；不提供Agent端口 |
| 使用者 | `delivery.trusted_action`（`apply_exact_edits`、`ExactEdit`）、`thread`（历史审批与效果合同） |

受管副本Patch的运行时（私有副本、账本、单文件与整组桥接、批次执行、Diff文档）与内核的专用端口已删除
（ADR 0197），代码保留在标签`archive/parked-features-b62`。

### 1.1 模块上下文

```mermaid
flowchart LR
    Model[模型的apply_patch_batch调用] --> Delivery[delivery.trusted_action<br/>Workspace事务]
    Delivery --> Planner[patches.planner<br/>apply_exact_edits]
    Planner --> Contracts[patches.contracts<br/>ExactEdit / PatchProposal]
    Thread[thread.models<br/>历史事件] --> History[patches.*_contracts<br/>历史合同]
```

## 2. 需求背景

模型对已读取的文件发出精确替换时，宿主必须在写入之前确定完整的前后镜像：每个锚点在原文件里恰好出现一次，
编辑互不重叠，改动确实发生，换行风格不被破坏。这套规则与写入方式无关，因此独立成包，供写入方复用。

## 3. 设计目标

1. 计划只依赖原始前镜像和提案：同样的输入得到同样的后镜像与摘要。
2. 拒绝要可行动：每类拒绝都指出`edits[j]`与可定位的事实，但不回显文件内容；密钥与证书文件连位置也不透露。
3. 已保存的计划可复核：按保存时的语义算出的后像仍被认得。

## 4. 接口与合同

### 4.1 `ExactEdit`与`PatchProposal`

| 字段 | 类型 | 来源 | 约束与语义 |
|---|---|---|---|
| `old_text` | `str` | 模型 | 非空；合法UTF-8；不含禁用控制字符；在完整before中恰好出现一次 |
| `new_text` | `str` | 模型 | 合法UTF-8；可为空；必须与`old_text`不同 |
| `path` | `str` | 模型 | 1～1024字符的受限相对文件路径，不允许根路径 |
| `expected_revision` | 64位hex | 前序`read_file`结果 | 绑定Workspace、路径和文件身份/状态，不是正文SHA |
| `edits` | `tuple[ExactEdit]` | 模型 | 1～32项；所有区间按原始before坐标计算，不得重叠 |

源码：[contracts.py](../../src/harnessix/patches/contracts.py)中的`ExactEdit`、`PatchProposal`、
`text_bytes`和`patch_path`；计划语义由[planner.py](../../src/harnessix/patches/planner.py)中的
`_edit_ranges`实现。

### 4.2 `PatchManifest`

| 字段 | 含义 | 一致性规则 |
|---|---|---|
| `version` | 固定`patch-plan/v1` | 未知版本由合同拒绝 |
| `path` | 目标相对路径 | 必须仍为受限具体文件 |
| `workspace_scope` | 计划所属Workspace能力摘要 | 校验/执行Workspace必须完全相同 |
| `source_revision` | 计划读取到的前镜像revision | 执行前必须重新匹配 |
| `source_mode` | 原文件权限位 | 仅0～`0o777`；特殊权限拒绝 |
| `proposal_sha256` | 完整提案规范JSON摘要 | 防止编辑内容或顺序变化 |
| `before_sha256`/`after_sha256` | 完整镜像SHA-256 | 必须不同；公开结果可安全引用 |
| `before_bytes`/`after_bytes` | 完整镜像UTF-8字节数 | 各不超过1 MiB |
| `edit_count` | 原编辑数量 | 1～32且与提案一致 |
| `fingerprint` | 除自身外全部字段摘要 | 构造和重载时重算 |

### 4.3 `PreparedPatch`

`PreparedPatch`是`frozen=True, slots=True`的宿主私有dataclass：

```text
PreparedPatch
├── manifest : PatchManifest
├── proposal : PatchProposal      # repr隐藏
├── before   : bytes              # repr隐藏，完整镜像
└── after    : bytes              # repr隐藏，完整镜像
```

它不实现自定义序列化，不进入模型wire，也不代表审批或效果。任何从数据库重建、跨层返回或可能被
`model_copy`绕过的对象，都必须再经`validate_prepared`；真正执行前还必须经`verify_prepared`。

## 5. 流程：精确计划算法

```mermaid
flowchart TD
    A[Receive strict PatchProposal] --> B[Checkpoint]
    B --> C[Open target with Workspace no-follow]
    C --> D{revision and mode valid?}
    D -- No --> X[Fail without write]
    D -- Yes --> E[Read full UTF-8 image up to 1 MiB]
    E --> F[Find each old_text in original before: byte-exact, else CRLF/LF-insensitive]
    F --> G{each occurs exactly once?}
    G -- No --> X
    G -- Yes --> H[Sort original byte ranges]
    H --> I{ranges non-overlapping and final size bounded?}
    I -- No --> X
    I -- Yes --> J[Build after from untouched slices and replacements in the newline style of each place]
    J --> K{before differs from after?}
    K -- No --> X
    K -- Yes --> L[Hash proposal, images and manifest]
    L --> M[Return host-private PreparedPatch]
```

### 5.1 关键语义

1. `_read_image`使用Workspace逐段安全打开，拒绝超大文件、特殊权限、非法UTF-8和revision漂移；
2. `_edit_ranges`始终在**同一原始before字节串**中查找全部`old_text`：先逐字节，一处也没有时忽略CRLF/LF差异
   再找一次并映射回原始字节区间（见“当前增量”）；
3. 每个锚点必须只出现一次（两步各自判定），缺失为`patch_context_not_found`，重复为
   `patch_ambiguous_context`；缺失消息附带可行动的定位事实（不含文件内容）：`new_text`已在文件中
   （编辑可能已应用）、`old_text`首个非空行所在行号（该处与文件的差异不只是换行），或首行不在文件中；
   `ExactEdit`的无变化编辑与单编辑超限以固定措辞的`harnessix_exact_edit_*`错误报告，可经参数反馈原样告知模型（不含输入值）；
4. 编辑按原始字节起点排序，任意交叠为`patch_overlapping_edits`；
5. `_target`拼接未编辑切片和replacement，不做链式查找，因此前一个`new_text`不会成为后一个锚点；
   replacement是按被替换处换行风格改写后的`new_text`；
6. 完整after超过1 MiB或最终字节未变化均失败；
7. `validate_prepared`重算全部内容，不读取当前文件，并认得按此前编辑语义保存的计划；
   `verify_prepared`在前者之后重新读取当前文件；
8. 最后一次verify与写入之间仍有时间窗口；现行产品的写入由Delivery事务在落盘时再次核对前镜像。

### 5.2 核心伪代码

```text
prepare_patch(workspace, proposal, operation):
    proposal = strict_round_trip(proposal)
    before, revision, mode = read_full_image(
        path=proposal.path,
        expected_revision=proposal.expected_revision,
    )
    ranges = []
    for edit in proposal.edits:
        require count(before, edit.old_text) == 1
            or count(before, edit.old_text) == 0 and count_ignoring_crlf(before, edit.old_text) == 1
        ranges += original_utf8_byte_range(edit), new_text_in_newline_style_of_that_range(edit)
    require sorted(ranges) do not overlap
    after = concatenate(original gaps and replacements)
    require after != before and len(after) <= 1 MiB
    manifest = hash(path, scope, revision, mode, proposal, before, after)
    return PreparedPatch(manifest, proposal, before, after)
```

验证入口：[test_planner.py](../../tests/patches/test_planner.py)中的
`test_multiple_edits_use_original_coordinates_not_chained_replacement`、
`test_invalid_matches_fail_without_modification`、`test_corrupt_plan_rejected_before_source_read`和
`test_full_image_validation_includes_unpreviewed_tail`；换行相关的不变量见
[test_planner_newlines.py](../../tests/patches/test_planner_newlines.py)。

### 增量：密钥与证书文件的锚点拒绝不透露位置（ADR 0172）

- [`apply_exact_edits`](../../src/harnessix/patches/planner.py)新增`conceal_content`（默认False），经`_edit_ranges`、`_locate_edits`传到`_anchor_range`：锚点缺失、不唯一与编辑重叠的拒绝只用通用说明，不含行号、处数或片段，也不说改动是否已在文件里，建议改用`replace`整体发送新内容。错误码与`edits[j]`前缀不变。
- Delivery的`_apply_workspace_exact_edits`对末段以`.key`、`.pem`、`.p12`、`.pfx`结尾的路径传True（规划与复核已保存计划时相同）。

### 增量：CRLF与混合换行文件上的精确编辑（ADR 0141）

模型从`read_file`读到的正文带着原始的`\r\n`，发回的`old_text`与`new_text`却多是`\n`，有时两种混用。此前多行编辑在CRLF区永远匹配不上，单行编辑命中后把`\n`写进CRLF区（[ADR 0141](../adr/0141-newline-aware-exact-edits.md)）。现在：

- **匹配**（`_anchor_range`）：逐字节匹配仍是第一步，判定与区间不变。一处也没有时，把文件与`old_text`里的`\r\n`都折成`\n`再匹配一次，命中位置经`_FoldedNewlines.raw_offset`映射回原始字节区间，区间总是覆盖完整的`\r\n`。两步各自要求恰好一处，忽略换行后命中多处同样是`patch_ambiguous_context`。孤立的`\r`不算换行。以`\n`开头的`old_text`逐字节命中`\r\n`后半时，区间向前多取一个字节把`\r`纳入。
- **写入**（`_written_text`、`_newline_style`）：`new_text`里的换行按被替换处的风格写入。区域内有换行时取占多数的一种，一样多取区域内第一个；区域内没有换行时取所在行的行尾，所在行是没有行尾的末行时取上一行的行尾；整个文件没有换行时原样写入。折叠换行后`old_text`与`new_text`相同的编辑是有意转换换行，原样写入。
- **诊断**（`_missing_anchor_message`）：在折叠后的正文上比较。“可能已经应用”的判定忽略换行；首个非空行仍在文件中时陈述old_text在该处与文件的差异不只是换行，不再断言“其后内容不一致”；行号按`\n`计数，与`read_file`一致。三个分支不变，说明是写给模型的英文并以`edits[j]`开头（见下文“可定位的锚点拒绝”）。
- **已保存的计划**：复核只按当前语义重算（ADR 0200删除了`_edit_ranges`的`recorded_sha256`与`newline_aware`：此前按记录的后像摘要改用只逐字节匹配、`new_text`原样写入的旧语义）。按旧语义算出后像的计划在`validate_prepared`里是`patch_plan_corrupt`；Delivery的Workspace Patch事务里0.10.0b40及更早记录的这类edit报`workspace_patch_recorded_by_old_version`，见[Delivery模块设计](delivery.md)。
- 摘要、大小上限、重叠检测与无变化判定都在真实字节上进行；`ExactEdit`、`PatchManifest`等合同与各拒绝的错误码不变。回归见[换行测试](../../tests/patches/test_planner_newlines.py)。

### 增量：可定位的锚点拒绝（ADR 0129）

- 精确编辑的三类拒绝都以`edits[j]`下标开头，并给出模型下一步能用的事实：锚点未找到时指出首个非空行所在行号，或说明`new_text`已在文件中（该编辑看起来已应用）；锚点不唯一时列出各处行号（至多5处）；编辑重叠时指出两条编辑的下标与重叠所在行。
- 判定条件、计划算法与全部上限不变，只改变拒绝文本；文本为英文，不回显文件内容。见[`planner.py`](../../src/harnessix/patches/planner.py)。

## 6. 历史事件合同

下列模块只有合同，描述Session历史中受管副本Patch留下的审批与效果；事件模型（`harnessix.thread.models`）
引用它们，使旧记录仍能解析与校验。现行产品不再产生这些内容。

| 模块 | 合同 |
|---|---|
| [`bridge_contracts.py`](../../src/harnessix/patches/bridge_contracts.py) | `ManagedPatchCallPlan`、`ManagedPatchOutput` |
| [`batch_contracts.py`](../../src/harnessix/patches/batch_contracts.py) | `PatchBatchProposal`、`PatchBatchManifest`、`PreparedPatchBatch` |
| [`batch_approval_contracts.py`](../../src/harnessix/patches/batch_approval_contracts.py) | `PatchBatchMember`、`ManagedPatchBatchPlan`、`ManagedPatchBatchApproval` |
| [`batch_bridge_contracts.py`](../../src/harnessix/patches/batch_bridge_contracts.py) | `ManagedPatchBatchCallPlan`、`BatchFileOutput`、`ManagedPatchBatchOutput` |
| [`batch_run_contracts.py`](../../src/harnessix/patches/batch_run_contracts.py) | `BatchRunRecord`、`BatchMemberEffect`、`BatchExecutionResult` |
| [`managed_contracts.py`](../../src/harnessix/patches/managed_contracts.py) | `PatchRecord`、`CopyFile`、`CopyManifest` |

## 7. 失败与取消

计划阶段的拒绝都是确定性的提案错误（`patch_context_not_found`、`patch_ambiguous_context`、`patch_overlapping_edits`、
`patch_no_change`、`patch_limit_exceeded`等），不产生任何写入。读取前镜像时检查取消令牌；读取期间文件被替换或
revision漂移按源文件已变化拒绝。

## 8. 安全与信任边界

提案来自模型，按严格合同解析：路径必须是受限相对路径，编辑数量与字节数有上限，控制字符被拒绝。本包只读
文件（经Workspace安全打开、不跟随符号链接），不写入。

## 9. 测试与验证

| 范围 | 测试 |
|---|---|
| 计划算法、坐标与拒绝 | [`test_planner.py`](../../tests/patches/test_planner.py) |
| 换行处理 | [`test_planner_newlines.py`](../../tests/patches/test_planner_newlines.py) |
| 读取边界与合同上限 | [`test_boundaries.py`](../../tests/patches/test_boundaries.py) |
| 历史整组合同的上限 | [`test_batches.py`](../../tests/patches/test_batches.py)、[`test_batch_bridge.py`](../../tests/patches/test_batch_bridge.py) |
| 密钥与证书文件的拒绝措辞 | [`test_key_certificate_patch_policy.py`](../../tests/delivery/test_key_certificate_patch_policy.py) |

## 10. 源码阅读顺序

[`contracts.py`](../../src/harnessix/patches/contracts.py) → [`planner.py`](../../src/harnessix/patches/planner.py)
（`apply_exact_edits`、`_edit_ranges`、`_anchor_range`）→ Delivery的[`trusted_action.py`](../../src/harnessix/delivery/trusted_action.py)。

## 11. 限制与风险

- `prepare_patch`、`validate_prepared`、`verify_prepared`与`PreparedPatch`原是受管副本运行时的计划入口，现在只有
  测试和[`examples/patch_plan.py`](../../examples/patch_plan.py)使用；产品只调用`apply_exact_edits`。
- 历史合同模块会随支持的历史版本一起长期存在。

## 12. 变更记录

| 版本 | 日期 | 变更 |
|---|---|---|
| 9 | 2026-11-30 | 删除ADR 0141之前编辑语义的复核（`recorded_sha256`、`newline_aware`），`_located_ranges`并入`_edit_ranges`（ADR 0200） |
| 8 | 2026-11-29 | 受管副本Patch运行时与内核专用端口删除（ADR 0197）；本文改写为只描述计划算法与历史合同 |
| 7 | 2026-11-28 | `ExactEdit`不再拒绝`old_text`与`new_text`相同的编辑（ADR 0179） |
| 4–5 | 2026-11-12～14 | 换行感知的精确编辑（ADR 0141）；可定位的锚点拒绝（ADR 0129） |
