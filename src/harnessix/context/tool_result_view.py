"""模型历史视图：从Session的模型历史得出发给模型的有界视图，并冻结、核对各Tool Result的视图决定。

超过上限的Tool Result必须在首次提交时已绑定完整Artifact，视图换成预览加引用；已冻结的决定在之后的
步骤与重放里逐项核对，结果、调用、决定与策略的内容都没变时复用进程内的核对结果（`model_view_memo`）。
没有模型历史检查记录的旧Turn里的结果不能改换成引用：模型已经看过原文。

不负责：写入Artifact、发布决定事件、Compaction窗口与工作集投影（`compaction_window`、
`working_set_view`）。
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal, cast
from uuid import UUID

from pydantic import ValidationError

from harnessix.artifacts.contracts import ArtifactOmittedField, ArtifactPage, ArtifactRef
from harnessix.context.model_view_memo import (
    ModelViewMemo,
    SourceFacts,
    VerifiedDecision,
    content_fingerprint,
    memo_key,
)
from harnessix.context.tool_result_contracts import (
    TOOL_RESULT_OMISSION_VERSION,
    ModelHistoryInspection,
    ModelHistoryInspectionRecord,
    ToolResultArtifactBinding,
    ToolResultViewDecision,
    ToolResultViewPolicy,
)
from harnessix.domain.errors import KernelError
from harnessix.thread.models import (
    Item,
    ItemStatus,
    TextContent,
    Thread,
    ToolCallContent,
    ToolCallRejectionContent,
    ToolResultContent,
)
from harnessix.thread.tool_rejections import require_rejection_result
from harnessix.tools.search_contracts import (
    GlobOutput,
    GrepOutput,
    GrepSnapshotOutput,
    WholeRepositoryGlobOutput,
)

# 计入模型视图大小与摘要的Tool Result字段；宿主私有的效果证据不在其中。
_PUBLIC_RESULT_FIELDS = {"outcome", "output", "error", "diff_artifact"}
# 进程内共用：键是内容指纹，不含Thread身份，同一Item在Fork、重放与各步骤之间都能复用。
_MEMO = ModelViewMemo()


@dataclass(frozen=True, slots=True)
class ModelHistoryArtifactReference:
    """模型视图引用的一个Artifact；使用视图前调用方据此核对Artifact仍然可读。

    Attributes:
        call_id: 引用它的Tool Result所属的调用。
        binding: Artifact及其用途。
        omitted_field: 结果被替换时预览里省略的字段；只用于tool_result引用，其余为None。
        owner_thread_id: Fork继承的Artifact所属的来源Thread；属于本Thread时为None。
    """

    call_id: UUID
    binding: ToolResultArtifactBinding
    omitted_field: Literal["preview", "matches", "paths"] | None = None
    owner_thread_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class PreparedModelHistory:
    """准备好的模型历史视图。

    Attributes:
        history: 发给模型的Item，Tool Result已按决定换成视图正文。
        inspection: 本步骤的模型历史检查记录。
        new_decisions: 本次新冻结的决定，须随ModelHistoryPrepared、CompactionPlanned或Fork快照写入
            Session。
        references: 视图引用的全部Artifact。
    """

    history: tuple[Item, ...]
    inspection: ModelHistoryInspectionRecord
    new_decisions: tuple[ToolResultViewDecision, ...]
    references: tuple[ModelHistoryArtifactReference, ...]


def _canonical(value: object) -> bytes:
    """把值序列化为规范JSON的UTF-8字节：键排序、无多余空白、保留非ASCII字符、拒绝NaN与无穷大。

    本模块所有大小与摘要都基于这一种编码，相同的值总得到逐字节相同的结果。

    Args:
        value: 由字典、列表、字符串、数字、布尔与None组成的JSON值。

    Returns:
        规范JSON的UTF-8字节。

    Raises:
        KernelError: `context_tool_result_invalid`，值含非有限数字、不能序列化的对象或不能编码为
            UTF-8的字符串（如孤立代理码位）。
    """
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    except (TypeError, ValueError, UnicodeError):
        raise KernelError(
            "context_tool_result_invalid", "模型历史不能规范化为有限值UTF-8 JSON"
        ) from None


def _array_digest(elements: list[bytes]) -> str:
    """列表规范JSON的SHA-256：规范JSON数组就是各元素的规范JSON以逗号相连。

    这样各元素的规范JSON可以逐项缓存，拼接后的摘要与对整个列表序列化再求摘要逐字节相同。

    Args:
        elements: 各元素的规范JSON字节，按列表顺序。

    Returns:
        `[` + 以逗号连接的元素 + `]`的SHA-256十六进制摘要（64个小写字符）。
    """
    return hashlib.sha256(b"[" + b",".join(elements) + b"]").hexdigest()


def canonical_json_bytes(value: object) -> bytes:
    """模型视图统一使用的有限值规范 JSON 字节。

    供其他模块（如工作集视图）计算与本模块一致的大小与摘要。

    Args:
        value: JSON值。

    Returns:
        规范JSON的UTF-8字节，编码规则见`_canonical`。

    Raises:
        KernelError: `context_tool_result_invalid`，值不能规范化为有限值UTF-8 JSON。
    """
    return _canonical(value)


def view_history_sha256(history: tuple[Item, ...]) -> str:
    """实际模型历史的检查摘要；所有视图版本共用同一算法。

    Args:
        history: 实际发给模型的Item，按顺序。

    Returns:
        各Item以JSON模式导出后的规范JSON数组的SHA-256十六进制摘要。

    Raises:
        KernelError: `context_tool_result_invalid`，某个Item不能规范化。
    """
    return _array_digest([_canonical(item.model_dump(mode="json")) for item in history])


def history_items(thread: Thread) -> tuple[Item, ...]:
    """Thread的原始模型历史：Fork继承的历史，加各Turn里已完成的文本、调用、拒绝与结果Item，按顺序。

    未完成的Item，以及审批请求、进程动作状态、提问与回答、计划、压缩与错误Item不属于模型历史；
    文本Item包括用户消息、助手消息与`reasoning_summary`。

    Args:
        thread: 要取历史的Thread。

    Returns:
        Fork快照里的Item（不是Fork时为空）在前，本Thread各Turn的模型历史Item在后；Item对象不拷贝。
    """
    inherited = thread.fork_snapshot.items if thread.fork_snapshot is not None else ()
    local = tuple(
        item
        for turn in thread.turns
        for item in turn.items
        if item.status == ItemStatus.COMPLETED
        and isinstance(
            item.content,
            TextContent | ToolCallContent | ToolCallRejectionContent | ToolResultContent,
        )
    )
    return (*inherited, *local)


def history_document(item: Item) -> str:
    """一个Item的规范JSON文档；Compaction与窗口用它的UTF-8字节数估算大小。

    输出与参数取原值放入，非有限数字因此被拒绝，而不是被JSON模式静默写成null。

    Args:
        item: 历史Item。

    Returns:
        Item的规范JSON文本；工具结果的`output`与工具调用的`arguments`取未经JSON模式转换的原值。

    Raises:
        KernelError: `context_tool_result_invalid`，Item含非有限数字或不能序列化的值。
    """
    data = item.model_dump(mode="json")
    if isinstance(item.content, ToolResultContent):
        data["content"]["output"] = item.content.output
    elif isinstance(item.content, ToolCallContent):
        data["content"]["arguments"] = item.content.arguments
    return _canonical(data).decode()


def _public_result(content: ToolResultContent) -> dict[str, Any]:
    """取Tool Result里计入模型视图的公开字段（`_PUBLIC_RESULT_FIELDS`）。

    Args:
        content: Tool Result内容。

    Returns:
        只含`outcome`、`output`、`error`、`diff_artifact`的字典；`output`是原值，留给`_canonical`
        做有限值校验。
    """
    data = content.model_dump(mode="json", include=_PUBLIC_RESULT_FIELDS)
    # Pydantic的JSON模式会把NaN/Infinity转成null；原始JSON值必须先经过有限值校验。
    data["output"] = content.output
    return data


def _artifact(value: object) -> ArtifactRef:
    """把结果输出里的`artifact`值按`ArtifactRef`合同校验并转换。

    Args:
        value: 结果输出里`artifact`键的值。

    Returns:
        校验通过的Artifact引用。

    Raises:
        KernelError: `context_tool_result_artifact_invalid`，值不符合`ArtifactRef`合同；
            `context_tool_result_invalid`，值不能规范化。
    """
    try:
        return ArtifactRef.model_validate_json(_canonical(value))
    except (ValueError, TypeError):
        raise KernelError(
            "context_tool_result_artifact_invalid",
            "Tool Result包含不符合契约的Artifact引用",
        ) from None


def _bindings(
    content: ToolResultContent, call: ToolCallContent | ToolCallRejectionContent
) -> tuple[ToolResultArtifactBinding, ...]:
    """Tool Result引用的Artifact：输出里的artifact（按调用与效果判定用途）与diff_artifact。

    目录拒绝的结果没有引用，且必须是固定结果。

    输出里`artifact`的用途：`read_artifact`调用的结果为`artifact_page`（输出须符合`ArtifactPage`）；
    其余调用按效果判定，带Trusted Action效果为`action_output`，带进程效果为`process_output`，
    否则为`tool_result`。`diff_artifact`的用途：带Trusted Action效果为`action_review`，否则为
    `batch_effect`。

    Args:
        content: Tool Result内容。
        call: 结果对应的工具调用或目录拒绝。

    Returns:
        按“输出Artifact在前、diff_artifact在后”排列的绑定；没有引用时为空元组。

    Raises:
        KernelError: `context_tool_result_artifact_invalid`，Artifact引用或分页结果不符合合同；
            以及`require_rejection_result`对目录拒绝结果的拒绝。
    """
    if isinstance(call, ToolCallRejectionContent):
        require_rejection_result(content)
        return ()
    found: list[ToolResultArtifactBinding] = []
    output = content.output
    # 输出里的Artifact：先按调用判定是不是分页结果，再按效果判定用途。
    if isinstance(output, dict) and "artifact" in output:
        if call.tool == "read_artifact":
            try:
                ArtifactPage.model_validate_json(_canonical(output))
            except ValueError:
                raise KernelError(
                    "context_tool_result_artifact_invalid", "Artifact分页结果不符合契约"
                ) from None
            purpose: Literal["tool_result", "process_output", "action_output", "artifact_page"] = (
                "artifact_page"
            )
        else:
            purpose = (
                "action_output"
                if content.trusted_action is not None
                else "process_output"
                if content.process is not None
                else "tool_result"
            )
        found.append(
            ToolResultArtifactBinding(
                purpose=purpose,
                artifact=_artifact(output["artifact"]),
            )
        )
    # 差异Artifact：Trusted Action的审查差异与旧专用Batch的效果差异用途不同，不能互换。
    if content.diff_artifact is not None:
        found.append(
            ToolResultArtifactBinding(
                purpose=("action_review" if content.trusted_action is not None else "batch_effect"),
                artifact=content.diff_artifact,
            )
        )
    return tuple(found)


def _preview_metadata(preview: object) -> tuple[object, Literal["preview", "matches", "paths"]]:
    """替换后保留的预览元数据：搜索类预览去掉matches或paths列表、保留其余字段；其他预览整体省略。

    依次尝试`GrepSnapshotOutput`、`GrepOutput`（省略`matches`）、`WholeRepositoryGlobOutput`、
    `GlobOutput`（省略`paths`），取第一个能校验通过的模型。

    Args:
        preview: 原结果输出里`preview`的值。

    Returns:
        （保留的元数据, 省略的字段名）：搜索类预览为（去掉列表后的字典副本, `matches`或`paths`）；
        其他预览为（None, `preview`）。
    """
    if isinstance(preview, dict):
        for field, model in (
            ("matches", GrepSnapshotOutput),
            ("matches", GrepOutput),
            ("paths", WholeRepositoryGlobOutput),
            ("paths", GlobOutput),
        ):
            if field not in preview:
                continue
            try:
                model.model_validate_json(_canonical(preview))
            except ValidationError:
                continue
            return (
                {key: deepcopy(value) for key, value in preview.items() if key != field},
                cast(ArtifactOmittedField, field),
            )
    return None, "preview"


def _replacement(
    content: ToolResultContent,
    source_sha256: str,
    source_utf8_bytes: int,
    bindings: tuple[ToolResultArtifactBinding, ...],
) -> ToolResultContent:
    """超限结果的替换正文：预览元数据、省略说明与完整Artifact引用。

    替换后的`output`有三个键：`preview`（`_preview_metadata`保留的元数据）、`model_view`
    （`TOOL_RESULT_OMISSION_VERSION`省略说明：原因、原字节数、原摘要与省略字段）、`artifact`
    （唯一的`tool_result`用途Artifact引用）；其余字段原样保留。

    Args:
        content: 超过内联上限的Tool Result内容。
        source_sha256: 原公开字段规范JSON的SHA-256。
        source_utf8_bytes: 原公开字段规范JSON的UTF-8字节数。
        bindings: 结果引用的全部Artifact绑定。

    Returns:
        替换输出后的Tool Result内容副本。

    Raises:
        KernelError: `context_tool_result_unsupported`，结果带旧专用效果或结构不能安全替换；
            `context_tool_result_artifact_required`，没有唯一的结果Artifact；
            `context_tool_result_artifact_incomplete`，Artifact不完整。
    """
    # 替换前提：没有专用效果证据、恰有一个完整的结果Artifact、输出恰好是preview与artifact两项。
    result_bindings = [binding for binding in bindings if binding.purpose == "tool_result"]
    if content.process is not None or content.patch is not None or content.patch_batch is not None:
        raise KernelError(
            "context_tool_result_unsupported",
            "Patch或Process Tool Result超过模型视图上限且没有全结果替换契约",
        )
    if len(result_bindings) != 1 or not isinstance(content.output, dict):
        raise KernelError(
            "context_tool_result_artifact_required",
            "超限Tool Result必须在首次提交时绑定完整Artifact",
        )
    binding = result_bindings[0]
    if set(content.output) != {"preview", "artifact"}:
        raise KernelError(
            "context_tool_result_unsupported",
            "超限Tool Result结构不能由完整结果Artifact安全替换",
        )
    if not binding.artifact.complete:
        raise KernelError(
            "context_tool_result_artifact_incomplete",
            "不完整Artifact不能替代超限Tool Result",
        )
    # 组装替换输出：保留的预览元数据、省略说明与完整Artifact引用。
    metadata, omitted_field = _preview_metadata(content.output["preview"])
    return content.model_copy(
        deep=True,
        update={
            "output": {
                "preview": metadata,
                "model_view": {
                    "spec_version": TOOL_RESULT_OMISSION_VERSION,
                    "reason": "inline_budget_exceeded",
                    "source_utf8_bytes": source_utf8_bytes,
                    "source_sha256": source_sha256,
                    "omitted_field": omitted_field,
                },
                "artifact": binding.artifact.model_dump(mode="json"),
            }
        },
    )


def _new_decision(
    item: Item,
    call: ToolCallContent | ToolCallRejectionContent,
    policy: ToolResultViewPolicy,
    *,
    legacy: bool,
) -> tuple[ToolResultViewDecision, ToolResultContent]:
    """为首次进入模型历史的结果新建视图决定与视图正文；legacy结果超限时不能替换，直接失败。

    流程：
    1. 计算公开字段的规范JSON（来源）；来源字节数不超过`policy.max_inline_utf8_bytes`时取`inline`
       策略，视图就是原结果副本；
    2. 超过上限时，legacy结果直接失败；否则换成Artifact引用视图（`_replacement`）；
    3. 视图的规范JSON也不能超过上限；最后记录来源与视图的摘要和字节数、Artifact绑定与替换输出。

    Args:
        item: 首次进入模型历史的Tool Result Item。
        call: 结果对应的调用或目录拒绝。
        policy: 当前视图策略，其上限写入决定。
        legacy: 为真表示结果属于旧Turn（模型已看过原文），只能取`inline`策略。

    Returns:
        （新决定, 视图正文）。

    Raises:
        KernelError: `context_tool_result_decision_mismatch`，legacy结果超限；
            `context_tool_result_unsupported`，引用视图仍超过上限；以及`_replacement`、`_bindings`的错误。
    """
    assert isinstance(item.content, ToolResultContent)
    content = item.content
    # 1. source是原结果公开字段的规范JSON字节，它的长度就是来源字节数。
    source = _canonical(_public_result(content))
    source_sha256 = hashlib.sha256(source).hexdigest()
    bindings = _bindings(content, call)
    if len(source) <= policy.max_inline_utf8_bytes:
        view = content.model_copy(deep=True)
        strategy: Literal["inline", "artifact_reference"] = "inline"
        replacement_output = None
    # 2. 超限：旧Turn的结果模型已看过原文，不能事后换成引用。
    else:
        if legacy:
            raise KernelError(
                "context_tool_result_decision_mismatch", "旧历史没有替换证据，不能改变已见模型前缀"
            )
        view = _replacement(content, source_sha256, len(source), bindings)
        strategy = "artifact_reference"
        replacement_output = view.output
    # 3. 视图本身也不能超过上限，然后冻结决定。
    encoded_view = _canonical(_public_result(view))
    if len(encoded_view) > policy.max_inline_utf8_bytes:
        raise KernelError(
            "context_tool_result_unsupported",
            "Tool Result引用模型视图仍超过配置上限",
        )
    return (
        ToolResultViewDecision(
            item_id=item.item_id,
            call_id=content.call_id,
            strategy=strategy,
            limit_utf8_bytes=policy.max_inline_utf8_bytes,
            source_sha256=source_sha256,
            source_utf8_bytes=len(source),
            view_sha256=hashlib.sha256(encoded_view).hexdigest(),
            view_utf8_bytes=len(encoded_view),
            references=bindings,
            replacement_output=replacement_output,
        ),
        view,
    )


def _decided_content(
    content: ToolResultContent, decision: ToolResultViewDecision
) -> ToolResultContent:
    """按决定给出结果正文的独立副本：inline保留原输出，引用策略换成冻结的替换输出。

    Args:
        content: 原Tool Result内容。
        decision: 已核对的视图决定。

    Returns:
        结果内容的深拷贝；引用策略时`output`换成`decision.replacement_output`的深拷贝。
    """
    if decision.strategy == "inline":
        return content.model_copy(deep=True)
    return content.model_copy(deep=True, update={"output": deepcopy(decision.replacement_output)})


def _apply_decision(
    item: Item,
    call: ToolCallContent | ToolCallRejectionContent,
    decision: ToolResultViewDecision,
    policy: ToolResultViewPolicy,
) -> tuple[ToolResultViewDecision, ToolResultContent]:
    """对结果Item完整核对一条冻结决定，返回重新校验后的决定与视图正文。

    依次核对：决定绑定的Item、调用、来源摘要与字节数、Artifact绑定都与结果事实相同；引用策略只替换
    已归档的字段；视图不超过当前上限，字节数与摘要都与决定记录的相同。

    Args:
        item: Tool Result Item。
        call: 结果对应的调用或目录拒绝。
        decision: 冻结的视图决定。
        policy: 当前视图策略。

    Returns:
        (重新校验后的决定, 视图正文)。

    Raises:
        KernelError: `context_tool_result_decision_mismatch`，任一项不一致。
    """
    assert isinstance(item.content, ToolResultContent)
    content = item.content
    # 1. 决定绑定的身份、来源摘要与大小、Artifact绑定都必须与当前结果事实相同。
    source = _canonical(_public_result(content))
    decision = ToolResultViewDecision.model_validate_json(decision.model_dump_json())
    bindings = _bindings(content, call)
    if (
        decision.item_id != item.item_id
        or decision.call_id != content.call_id
        or decision.source_sha256 != hashlib.sha256(source).hexdigest()
        or decision.source_utf8_bytes != len(source)
        or decision.references != bindings
    ):
        raise KernelError(
            "context_tool_result_decision_mismatch",
            "冻结的Tool Result模型视图决定与Session事实不一致",
        )
    # 2. 按决定得出视图；引用策略只能替换已归档的字段。
    view = _decided_content(content, decision)
    if decision.strategy == "artifact_reference":
        _require_reference_keeps_unarchived_fields(content, view)
    # 3. 视图不超过当前上限，大小与摘要都与决定记录的相同。
    encoded = _canonical(_public_result(view))
    if (
        len(encoded) > policy.max_inline_utf8_bytes
        or len(encoded) != decision.view_utf8_bytes
        or hashlib.sha256(encoded).hexdigest() != decision.view_sha256
    ):
        raise KernelError(
            "context_tool_result_decision_mismatch",
            "冻结的Tool Result模型视图不满足当前边界或摘要校验",
        )
    return decision, view


def _require_reference_keeps_unarchived_fields(
    content: ToolResultContent, view: ToolResultContent
) -> None:
    """引用策略只能替换已归档的输出：原结果没有效果证据，输出恰好是`preview`与`artifact`两项，
    视图保留的预览元数据与省略字段都与原输出推出的相同。

    Args:
        content: 原Tool Result内容。
        view: 按引用策略生成的视图正文。

    Raises:
        KernelError: `context_tool_result_decision_mismatch`。
    """
    assert isinstance(content.output, dict)
    metadata, omitted_field = _preview_metadata(content.output.get("preview"))
    assert isinstance(view.output, dict)
    omission = view.output["model_view"]
    has_effect_evidence = (
        content.patch is not None or content.patch_batch is not None or content.process is not None
    )
    if (
        has_effect_evidence
        or set(content.output) != {"preview", "artifact"}
        or view.output["preview"] != metadata
        or not isinstance(omission, dict)
        or omission["omitted_field"] != omitted_field
    ):
        raise KernelError("context_tool_result_decision_mismatch", "替换决定改变了未归档字段")


def _source_facts(item: Item, fingerprint: bytes | None) -> SourceFacts:
    """返回Item的历史文档UTF-8字节数与规范JSON；按内容指纹在进程内缓存。

    Args:
        item: 历史Item。
        fingerprint: Item的内容指纹；None表示不缓存。

    Returns:
        文档字节数与规范JSON。
    """
    return _MEMO.recall(
        memo_key("source", fingerprint),
        lambda: SourceFacts(
            len(history_document(item).encode()), _canonical(item.model_dump(mode="json"))
        ),
    )


def _view_item(item: Item, view: ToolResultContent) -> tuple[Item, bytes]:
    """把视图正文放进原Item的独立副本，返回视图Item与它的规范JSON。

    Args:
        item: 原Item。
        view: 视图正文。

    Returns:
        (视图Item, 视图Item的规范JSON)。
    """
    prepared = item.model_copy(deep=True, update={"content": view})
    return prepared, _canonical(prepared.model_dump(mode="json"))


def _verify_decision(
    item: Item,
    call: ToolCallContent | ToolCallRejectionContent,
    decision: ToolResultViewDecision,
    policy: ToolResultViewPolicy,
) -> VerifiedDecision:
    """完整核对一条冻结决定，返回可缓存的核对结果（不含视图对象）。

    Args:
        item: Tool Result Item。
        call: 结果对应的调用或目录拒绝。
        decision: 冻结的视图决定。
        policy: 当前视图策略。

    Returns:
        核对后的决定、视图Item的规范JSON与传入决定的规范JSON。

    Raises:
        KernelError: `context_tool_result_decision_mismatch`，见`_apply_decision`。
    """
    verified, view = _apply_decision(item, call, decision, policy)
    return VerifiedDecision(
        decision=verified,
        view_canonical_json=_view_item(item, view)[1],
        decision_canonical_json=_canonical(decision.model_dump(mode="json")),
    )


def _frozen_view(
    item: Item,
    call: ToolCallContent | ToolCallRejectionContent,
    decision: ToolResultViewDecision,
    policy: ToolResultViewPolicy,
    key_fingerprints: tuple[bytes | None, ...],
    detached: bool,
) -> tuple[Item, VerifiedDecision]:
    """按冻结决定给出视图Item；核对只取决于结果、调用、决定与策略的内容，四个指纹都与某次
    通过的核对相同时不重做，任何一项变化都重新核对。视图对象不复用，由当前Item得出。

    Args:
        item: Tool Result Item。
        call: 结果对应的调用或目录拒绝。
        decision: 冻结的或随事件提交的视图决定。
        policy: 当前视图策略。
        key_fingerprints: （结果指纹, 调用指纹, 策略指纹）；任一为None时不缓存，每次重新核对。
        detached: 为假且决定是`inline`时直接返回原Item本身，不拷贝。

    Returns:
        （视图Item, 核对结果）。

    Raises:
        KernelError: `context_tool_result_decision_mismatch`，决定与事实不符。
    """
    assert isinstance(item.content, ToolResultContent)
    verified = _MEMO.recall(
        memo_key("decision", *key_fingerprints, content_fingerprint(decision)),
        lambda: _verify_decision(item, call, decision, policy),
    )
    if verified.decision.strategy == "inline":
        # inline视图与原Item内容相同：整体拷贝一次即可，不必先拷贝正文再拷贝Item。
        return (item.model_copy(deep=True) if detached else item), verified
    view = _decided_content(item.content, verified.decision)
    return item.model_copy(deep=True, update={"content": view}), verified


def prepare_model_history(
    thread: Thread,
    model_step: int,
    policy: ToolResultViewPolicy,
    *,
    decisions: tuple[ToolResultViewDecision, ...] | None = None,
    detached: bool = True,
) -> PreparedModelHistory:
    """用完整原始模型历史准备视图（不套用Compaction窗口），并要求已有决定全部属于这段历史。

    参数与错误同`prepare_model_history_items`。

    Args:
        thread: 要准备视图的Thread；历史取`history_items(thread)`。
        model_step: 写入检查记录的模型步骤。
        policy: 视图策略。
        decisions: None表示为没有决定的结果新建决定；给出时是随事件提交的新决定。
        detached: 为假时未改写的视图Item就是原Item本身，只能读完即弃。

    Returns:
        视图历史、检查记录、本次新建的决定与Artifact引用。

    Raises:
        KernelError: 同`prepare_model_history_items`。
    """
    return prepare_model_history_items(
        thread,
        history_items(thread),
        model_step,
        policy,
        decisions=decisions,
        require_all_prior_decisions=True,
        detached=detached,
    )


def _bounded_sources(
    source_history: tuple[Item, ...],
) -> tuple[list[bytes | None], list[SourceFacts]]:
    """核对项数与字节上限，返回各Item的内容指纹与派生字节。

    上限：至多8192项；各Item历史文档的UTF-8字节数合计至多8 MiB（8,388,608字节）。

    Args:
        source_history: 要准备的历史。

    Returns:
        （各Item的内容指纹，不可缓存的为None；各Item的文档字节数与规范JSON），与历史一一对应。

    Raises:
        KernelError: `empty_transcript`，历史为空；`context_budget_exceeded`，超过项数或字节上限。
    """
    if not source_history:
        raise KernelError("empty_transcript", "模型历史不能为空")
    too_large = KernelError("context_budget_exceeded", "模型历史超过8192项或8 MiB准备上限")
    if len(source_history) > 8192:
        raise too_large
    fingerprints = [content_fingerprint(item) for item in source_history]
    facts = [
        _source_facts(item, mark) for item, mark in zip(source_history, fingerprints, strict=True)
    ]
    if sum(fact.document_utf8_bytes for fact in facts) > 8_388_608:
        raise too_large
    return fingerprints, facts


def _supplied_decision(
    supplied: dict[UUID, ToolResultViewDecision],
    item: Item,
    policy: ToolResultViewPolicy,
    *,
    legacy: bool,
) -> ToolResultViewDecision:
    """取出随事件提交的新决定；它必须存在、绑定当前上限，且不重新裁剪旧历史。

    Args:
        supplied: 尚未取用的提交决定；取出的决定从中删除（原地修改）。
        item: 没有冻结决定的Tool Result Item。
        policy: 当前视图策略。
        legacy: 为真表示结果属于旧Turn，决定只能是`inline`。

    Returns:
        该结果的提交决定（尚未与事实核对，由`_frozen_view`核对）。

    Raises:
        KernelError: `context_tool_result_decision_mismatch`，没有该结果的提交决定、决定的上限与
            当前策略不同，或旧Turn结果的决定不是`inline`。
    """
    decision = supplied.pop(item.item_id, None)
    if decision is None or decision.limit_utf8_bytes != policy.max_inline_utf8_bytes:
        raise KernelError("context_tool_result_decision_mismatch", "缺少新结果决定或预算错绑")
    if legacy and decision.strategy != "inline":
        raise KernelError("context_tool_result_decision_mismatch", "旧历史不可重新裁剪")
    return decision


def prepare_model_history_items(
    thread: Thread,
    source_history: tuple[Item, ...],
    model_step: int,
    policy: ToolResultViewPolicy,
    *,
    decisions: tuple[ToolResultViewDecision, ...] | None = None,
    require_all_prior_decisions: bool = False,
    detached: bool = True,
) -> PreparedModelHistory:
    """准备显式活动历史；调用方必须证明被省略的旧事实来自已发布窗口。detached为False时未改写的
    视图Item就是传入的Item本身，只供读完即弃的核对使用：不得修改、保留或交给模型请求。

    步骤：
    1. 核对历史的项数与字节上限，算出各Item的内容指纹与规范JSON（`_bounded_sources`）。
    2. 收集Thread里已冻结的决定（含Fork继承的决定）与随事件提交的新决定，两者都不能重复。
    3. 逐个Item准备视图（`_HistoryViewAssembler`）：非结果Item原样进入视图；每个结果必须有唯一的
       前置调用，已有决定时按决定核对并给出视图，没有决定时新建（`decisions`为None）或取用随事件
       提交的那一条。
    4. 随事件提交的决定必须全部用上；`require_all_prior_decisions`为真时，已冻结的决定必须全部属于
       `source_history`。
    5. 汇总检查记录：结果数、各策略的结果数、Artifact绑定数、视图前后的Tool Result字节数，以及来源
       历史、视图历史与所用决定的摘要。

    Args:
        thread: 提供已冻结决定、Fork继承信息与旧Turn判定的Thread。
        source_history: 要准备的历史，例如窗口来源或Fork边界之前的历史。
        model_step: 写入检查记录的模型步骤。
        policy: 视图策略。
        decisions: None表示为没有决定的结果新建决定；给出时是随事件提交的新决定，每个缺少决定的
            结果都必须恰有一条，不能多出。
        require_all_prior_decisions: 是否要求Thread里已有的决定全部属于source_history。
        detached: 见上文。

    Returns:
        视图历史、检查记录、本次新建的决定与Artifact引用。

    Raises:
        KernelError: `empty_transcript`，历史为空；`context_budget_exceeded`，超过8192项或8 MiB；
            `context_tool_result_decision_mismatch`，决定与事实不符、重复或引用未知Item；以及新建
            替换时的`context_tool_result_*`错误。
    """
    # 1～2. 上限检查与决定收集。
    fingerprints, facts = _bounded_sources(source_history)
    decisions_by_item = _prior_decisions_by_item(thread)
    legacy_ids = _legacy_item_ids(thread)
    supplied = _supplied_decisions_by_item(decisions, decisions_by_item)
    assembler = _HistoryViewAssembler(
        policy,
        decisions_by_item,
        supplied,
        legacy_ids,
        is_creating_decisions=decisions is None,
        detached=detached,
    )
    # 3. 逐个Item准备视图。
    for item, mark, fact in zip(source_history, fingerprints, facts, strict=True):
        assembler.add(item, mark, fact)
    # `_supplied_decision`每取用一条就从`supplied`里删掉它；剩下的是没有对应结果的多余决定。
    if supplied or (
        require_all_prior_decisions
        and not set(decisions_by_item).issubset({i.item_id for i in source_history})
    ):
        raise KernelError("context_tool_result_decision_mismatch", "模型视图决定引用未知Item")
    # 5. 汇总Artifact引用与检查记录。
    references = _references(thread, assembler.used)
    return PreparedModelHistory(
        history=tuple(assembler.prepared),
        inspection=_build_inspection(assembler, model_step, source_history, facts, references),
        new_decisions=tuple(assembler.created),
        references=references,
    )


def _prior_decisions_by_item(thread: Thread) -> dict[UUID, ToolResultViewDecision]:
    """按结果Item ID索引Thread里已冻结的决定：先是Fork继承的决定，再是各Turn的决定。

    Args:
        thread: 当前Thread，提供活跃Turn与Session事实。

    Returns:
        结果Item ID到决定的映射。

    Raises:
        KernelError: `context_tool_result_decision_mismatch`，同一结果Item有多条决定。
    """
    prior = [
        *(thread.fork_snapshot.tool_result_view_decisions if thread.fork_snapshot else ()),
        *(decision for turn in thread.turns for decision in turn.tool_result_view_decisions),
    ]
    decisions_by_item = {decision.item_id: decision for decision in prior}
    if len(decisions_by_item) != len(prior):
        raise KernelError(
            "context_tool_result_decision_mismatch", "Tool Result模型视图决定身份重复"
        )
    return decisions_by_item


def _legacy_item_ids(thread: Thread) -> set[UUID]:
    """旧Turn里全部Item的ID：已经调用过模型（`model_steps`大于 0）却没有任何模型历史检查记录的Turn。

    这些Turn的结果模型已经看过原文，`_new_decision`与`_supplied_decision`只允许它们取`inline`策略。

    Args:
        thread: 当前Thread，提供活跃Turn与Session事实。

    Returns:
        旧Turn里全部Item的ID。
    """
    return {
        item.item_id
        for turn in thread.turns
        if turn.model_steps > 0 and not turn.model_history_inspections
        for item in turn.items
    }


def _supplied_decisions_by_item(
    decisions: tuple[ToolResultViewDecision, ...] | None,
    decisions_by_item: dict[UUID, ToolResultViewDecision],
) -> dict[UUID, ToolResultViewDecision]:
    """按结果Item ID索引随事件提交的新决定；None视为没有新决定。

    Args:
        decisions: 随事件提交的新决定；None表示没有。
        decisions_by_item: 已冻结的决定。

    Returns:
        结果Item ID到新决定的映射。

    Raises:
        KernelError: `context_tool_result_decision_mismatch`，新决定之间重复，或与已冻结的决定重复。
    """
    supplied = {decision.item_id: decision for decision in decisions or ()}
    if len(supplied) != len(decisions or ()) or set(supplied) & set(decisions_by_item):
        raise KernelError("context_tool_result_decision_mismatch", "新模型视图决定重复")
    return supplied


class _HistoryViewAssembler:
    """按历史顺序逐个Item准备模型视图，累积视图Item、视图规范JSON与用到和新建的决定。

    每个结果必须跟在它唯一的调用（Tool Call或目录拒绝）之后，且每个调用只有一个结果。结果的决定按
    以下顺序确定：已冻结的决定；`is_creating_decisions`为真时新建；否则取用随事件提交的那一条。

    只在`prepare_model_history_items`的一次调用内创建和使用，不跨调用复用。

    Attributes:
        policy: 视图策略。
        prepared: 已准备的视图Item，按历史顺序。
        view_json: 与`prepared`一一对应的视图Item规范JSON。
        used: 用到的决定（已冻结、新建与提交的），按结果顺序。
        used_json: 与`used`一一对应的决定规范JSON。
        created: 本次新建或取用的提交决定，需要随事件写入Session。
    """

    def __init__(
        self,
        policy: ToolResultViewPolicy,
        decisions_by_item: dict[UUID, ToolResultViewDecision],
        supplied: dict[UUID, ToolResultViewDecision],
        legacy_ids: set[UUID],
        *,
        is_creating_decisions: bool,
        detached: bool,
    ) -> None:
        """建立空的组装状态。

        Args:
            policy: 视图策略。
            decisions_by_item: 已冻结的决定。
            supplied: 随事件提交的新决定；取用的决定会从中删除。
            legacy_ids: 旧Turn里的Item ID（见`_legacy_item_ids`）。
            is_creating_decisions: 为真时为没有决定的结果新建决定。
            detached: 为假时未改写的视图Item就是原Item本身。
        """
        self.policy = policy
        self._decisions_by_item = decisions_by_item
        self._supplied = supplied
        self._legacy_ids = legacy_ids
        self._is_creating_decisions = is_creating_decisions
        self._detached = detached
        self._policy_fingerprint = content_fingerprint(policy)
        # 已见过的调用：调用ID到（调用内容, 调用的内容指纹）。
        self._calls: dict[
            UUID, tuple[ToolCallContent | ToolCallRejectionContent, bytes | None]
        ] = {}
        # 已经有结果的调用ID；同一调用出现第二个结果时拒绝。
        self._settled_call_ids: set[UUID] = set()
        self.prepared: list[Item] = []
        self.view_json: list[bytes] = []
        self.used: list[ToolResultViewDecision] = []
        self.used_json: list[bytes] = []
        self.created: list[ToolResultViewDecision] = []

    def add(self, item: Item, mark: bytes | None, fact: SourceFacts) -> None:
        """准备一个历史Item的视图；`mark`是它的内容指纹，`fact`是它的规范JSON与文档字节数。

        Args:
            item: 下一条历史Item。
            mark: 它的内容指纹；None表示不可缓存。
            fact: 它的规范JSON与文档字节数。

        Raises:
            KernelError: `context_tool_result_decision_mismatch`，调用ID重复、结果缺少唯一前置调用，
                或决定与事实不符。
        """
        content = item.content
        if isinstance(content, ToolCallContent | ToolCallRejectionContent):
            if content.call_id in self._calls:
                raise KernelError("context_tool_result_decision_mismatch", "历史调用身份重复")
            self._calls[content.call_id] = (content, mark)
        if not isinstance(content, ToolResultContent):
            self.prepared.append(item.model_copy(deep=True) if self._detached else item)
            # 视图与原Item内容相同，规范JSON也相同。
            self.view_json.append(fact.canonical_json)
            return
        # 结果：找到唯一前置调用后，按已冻结、新建或提交的决定得出视图。
        call, call_mark = self._calls.get(content.call_id, (None, None))
        if call is None or content.call_id in self._settled_call_ids:
            raise KernelError("context_tool_result_decision_mismatch", "历史结果缺少唯一前置调用")
        self._settled_call_ids.add(content.call_id)
        decision = self._decisions_by_item.get(item.item_id)
        if decision is None and self._is_creating_decisions:
            decision, view, encoded = self._create_view(item, call)
        else:
            decision, view, encoded = self._apply_frozen_view(item, call, decision, mark, call_mark)
        self.used.append(decision)
        self.prepared.append(view)
        self.view_json.append(encoded)

    def _create_view(
        self, item: Item, call: ToolCallContent | ToolCallRejectionContent
    ) -> tuple[ToolResultViewDecision, Item, bytes]:
        """为没有决定的结果新建决定并给出视图Item与它的规范JSON。

        Args:
            item: 没有决定的Tool Result Item。
            call: 结果对应的调用或目录拒绝。

        Returns:
            (新决定, 视图Item, 视图Item的规范JSON)。

        Raises:
            KernelError: `_new_decision`的错误。
        """
        decision, content = _new_decision(
            item, call, self.policy, legacy=item.item_id in self._legacy_ids
        )
        self.created.append(decision)
        view, encoded = _view_item(item, content)
        self.used_json.append(_canonical(decision.model_dump(mode="json")))
        return decision, view, encoded

    def _apply_frozen_view(
        self,
        item: Item,
        call: ToolCallContent | ToolCallRejectionContent,
        decision: ToolResultViewDecision | None,
        mark: bytes | None,
        call_mark: bytes | None,
    ) -> tuple[ToolResultViewDecision, Item, bytes]:
        """按已冻结或随事件提交的决定核对结果并给出视图；取用的提交决定记为新建。

        Args:
            item: Tool Result Item。
            call: 结果对应的调用或目录拒绝。
            decision: 已冻结的决定；None表示取用随事件提交的决定。
            mark: 结果的内容指纹。
            call_mark: 调用的内容指纹。

        Returns:
            (使用的决定, 视图Item, 视图Item的规范JSON)。

        Raises:
            KernelError: `context_tool_result_decision_mismatch`，缺少提交决定或决定与事实不符。
        """
        is_fresh = decision is None
        if decision is None:
            decision = _supplied_decision(
                self._supplied, item, self.policy, legacy=item.item_id in self._legacy_ids
            )
        view, verified = _frozen_view(
            item,
            call,
            decision,
            self.policy,
            (mark, call_mark, self._policy_fingerprint),
            self._detached,
        )
        self.used_json.append(verified.decision_canonical_json)
        if is_fresh:
            self.created.append(decision)
        return decision, view, verified.view_canonical_json


def _build_inspection(
    assembler: _HistoryViewAssembler,
    model_step: int,
    source_history: tuple[Item, ...],
    facts: list[SourceFacts],
    references: tuple[ModelHistoryArtifactReference, ...],
) -> ModelHistoryInspection:
    """汇总检查记录：各策略的结果数、视图前后的Tool Result字节数与三份摘要。

    三份摘要分别取来源历史各Item的规范JSON、视图历史各Item的规范JSON与所用决定的规范JSON。

    Args:
        assembler: 已处理完全部Item的组装器。
        model_step: 写入记录的模型步骤。
        source_history: 准备的来源历史。
        facts: 来源Item的规范JSON与字节数。
        references: 视图引用的Artifact。

    Returns:
        模型历史检查记录。
    """
    used = assembler.used
    return ModelHistoryInspection(
        model_step=model_step,
        policy=assembler.policy,
        history_items=len(source_history),
        tool_results=len(used),
        inline_results=sum(decision.strategy == "inline" for decision in used),
        artifact_reference_results=sum(
            decision.strategy == "artifact_reference" for decision in used
        ),
        artifact_bindings=len(references),
        source_tool_result_utf8_bytes=sum(decision.source_utf8_bytes for decision in used),
        view_tool_result_utf8_bytes=sum(decision.view_utf8_bytes for decision in used),
        source_history_sha256=_array_digest([fact.canonical_json for fact in facts]),
        view_history_sha256=_array_digest(assembler.view_json),
        decisions_sha256=_array_digest(assembler.used_json),
    )


def _references(
    thread: Thread, used: list[ToolResultViewDecision]
) -> tuple[ModelHistoryArtifactReference, ...]:
    """视图引用的全部Artifact，按决定顺序；Fork继承的Artifact带上历史所有者。

    Args:
        thread: 当前Thread，提供Fork快照里的Artifact所有者。
        used: 本次用到的决定，按结果顺序。

    Returns:
        每个决定的每个Artifact绑定一项；只有`tool_result`用途的引用带省略字段。
    """
    return tuple(
        ModelHistoryArtifactReference(
            decision.call_id,
            binding,
            _omitted_field(decision) if binding.purpose == "tool_result" else None,
            _artifact_owner(thread, binding.artifact.artifact_id),
        )
        for decision in used
        for binding in decision.references
    )


def _omitted_field(decision: ToolResultViewDecision) -> ArtifactOmittedField | None:
    """引用策略的决定里被省略的输出字段；`inline`决定没有替换输出，返回None。

    Args:
        decision: 视图决定。

    Returns:
        被省略的字段名；`inline`决定为None。
    """
    if not isinstance(decision.replacement_output, dict):
        return None
    omission = decision.replacement_output["model_view"]
    assert isinstance(omission, dict)
    return cast(ArtifactOmittedField, omission["omitted_field"])


def _artifact_owner(thread: Thread, artifact_id: UUID) -> UUID | None:
    """Fork继承的Artifact在源Thread里的所有者；不是Fork或不是继承的Artifact时返回None。

    Args:
        thread: 当前Thread，提供活跃Turn与Session事实。
        artifact_id: Artifact ID。

    Returns:
        所有者Thread ID；不是继承的Artifact时为None。
    """
    if thread.fork_snapshot is None:
        return None
    return next(
        (
            owner.owner_thread_id
            for owner in thread.fork_snapshot.artifact_owners
            if owner.artifact_id == artifact_id
        ),
        None,
    )
