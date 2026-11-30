"""把产品投影转换为不含终端框架语义的有界展示行。

`transcript_lines`决定对话区显示哪些行、每行的角色与文字、是否定稿；`turn_status_label`与
`thread_label`给状态栏和会话列表用。全部是纯函数，不依赖Textual。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Final
from uuid import UUID, uuid5

from harnessix.agent.cancelled_turn_notice import cancelled_turn_notice_item_id
from harnessix.agent.completion_guard import completion_notice_item_id
from harnessix.agent.request_notes import request_note_ids
from harnessix.agent.session_baseline import is_session_baseline_notice
from harnessix.agent.step_notices import step_notice_item_id
from harnessix.agent.truncation_recovery import (
    recovery_notice_item_id,
    truncated_call_notice_item_id,
)
from harnessix.product_ui.projection import ProductViewState, ProjectedItem, TransientItemStream
from harnessix.product_ui.tool_summary import approval_text, tool_call_text, tool_result_text
from harnessix.product_ui.verification import unverified_notice
from harnessix.protocol.contracts import (
    PublicApprovalRequestContent,
    PublicCompactionContent,
    PublicErrorContent,
    PublicItem,
    PublicPlanContent,
    PublicProcessStateContent,
    PublicQuestionAnswerContent,
    PublicQuestionRequestContent,
    PublicTextContent,
    PublicToolCallContent,
    PublicToolCallRejectionContent,
    PublicToolResultContent,
    ThreadView,
)

# 工具调用被运行时拒绝（不执行）的原因码到中文说明；键是`PublicToolCallRejectionContent.reason`
# 的全部取值，查不到会抛出`KeyError`。
_REJECTION_REASONS = {
    "unregistered_tool": "工具未注册",
    "invalid_arguments_json": "工具参数不是合法JSON",
}
# 一轮结束后“修改之后没有检查”提示的稳定身份（由轮次派生）。
_COMPLETION_NOTICE_VERSION: Final = "harnessix.completion-evidence-notice/v1"
# 计划步骤状态到行首符号：已完成、进行中、未开始。
_PLAN_MARKS: Final = {"completed": "✓", "in_progress": "▸", "pending": "○"}
# 文本Item按种类显示的角色标签。
_TEXT_ROLES: Final = {
    "user_message": "你",
    "assistant_message": "Harnessix",
    "reasoning_summary": "推理摘要",
}
# 宿主在Turn中途补发给模型的英文说明。它们是持久的用户消息Item，但不是用户说的话：
# 界面各用一行中文交代发生了什么，不显示英文正文。按派生的Item身份识别，不看正文前缀。
_HOST_NOTICE_TEXT: Final = (
    (completion_notice_item_id, "模型停下时任务还没有做完，已提示它继续"),
    (recovery_notice_item_id, "模型的回复被截断、没有内容或把工具调用写成了文字，已提示它继续"),
    (step_notice_item_id, "已把重复或前后结果不一致的命令、修改告知模型"),
    (
        truncated_call_notice_item_id,
        "模型写工具调用时用满了输出上限，调用被截断未执行，已提示它拆小重发",
    ),
)
# 常见失败的白话说明与处理办法；其余失败显示原始说明并附错误码。
_FAILURE_TEXT: Final = {
    "provider_authentication": (
        "模型服务拒绝了 API Key，请检查密钥是否正确（harnessix code doctor --probe-model 可核对）"
    ),
    "provider_rate_limit": "模型服务限流，请稍后重试",
    "provider_transport": (
        "连不上模型服务，请检查网络或代理设置；已完成的修改都保留着，直接发送“继续”就能接着做"
    ),
    "provider_internal": "模型服务内部错误，请稍后重试",
    "provider_provider_internal": "模型服务内部错误，请稍后重试",
    "provider_context_overflow": "对话超出模型的上下文长度，请按 Ctrl+N 新建会话继续",
    "provider_invalid_provider_output": (
        "模型服务返回的内容不完整或格式不对，本轮已停止；已完成的修改都保留着，直接发送“继续”就能接着做"
    ),
    "context_budget_exceeded": (
        "会话内容已经放不进配置的上下文窗口，本轮已停止，已完成的修改都保留着。"
        "模型支持更大的窗口时，退出后重新运行 harnessix code configure 调大窗口"
        "（--context-window-tokens，如 131072），再打开即可在这个会话里继续；"
        "否则按 Ctrl+N 新建会话，简要说明进展后继续"
    ),
    "provider_max_output_tokens": "模型单次输出达到长度上限，可以让它分步完成",
    "context_artifact_timeout": (
        "核对会话记录超时，本轮已停止，已完成的修改都保留着；可以先发送“继续”，"
        "再次出现时多半是会话里的命令输出太多，请按 Ctrl+N 新建会话，简要说明进展后继续"
    ),
    "budget_exceeded": "已达到本轮的 Token 上限，可以继续发送任务开始新一轮",
    "time_budget_exceeded": "已达到本轮的时间上限，可以继续发送任务开始新一轮",
    "uncertain_effect": (
        "操作结果无法确认，本轮已停止且不会自动重做；请先检查工作区改动（如 git status）再继续"
    ),
}
# 思考预览只显示最近的内容，避免长思考把对话挤出屏幕：最多取最后3个非空行。
_REASONING_TAIL_LINES: Final = 3
# 并成一行后最多保留的Unicode字符数；超过时只留末尾这么多字符并以省略号开头。
_REASONING_TAIL_CHARS: Final = 240
# Turn状态到状态栏与会话列表里的中文说明；不在表里的状态原样显示。
_TURN_STATUS_LABELS: Final = {
    "accepted": "准备中",
    "preparing_context": "准备中",
    "calling_model": "思考中",
    "executing_tools": "执行中",
    "waiting_approval": "等待你审批",
    "waiting_action": "等待操作完成",
    "waiting_input": "等待你回答",
    "finalizing": "收尾中",
    "cancelling": "正在取消",
    "completed": "已完成",
    "failed": "未完成",
    "cancelled": "已取消",
    "interrupted": "已中断",
}


def turn_status_label(status: str) -> str:
    """给出Turn状态的中文说明；未知状态原样显示。

    Args:
        status: Turn的状态值，例如`calling_model`。

    Returns:
        `_TURN_STATUS_LABELS`里的中文说明；表里没有时返回`status`本身。
    """

    return _TURN_STATUS_LABELS.get(status, status)


@dataclass(frozen=True, slots=True)
class TranscriptLine:
    """对话区的一行。

    Attributes:
        item_id: 这一行所属的Item或实时流的身份。
        role: 行首的角色标签，如“你”“Harnessix”“操作”；界面按它选择样式。
        text: 这一行的文字。
        transient: 来自还没有持久化的实时流。
        final: 内容是否已经定稿。
    """

    item_id: UUID
    role: str
    text: str
    transient: bool = False
    # 内容不会再变化；界面把开头连续的定稿行追加进历史区，其余行在下方实时区显示。
    final: bool = True


def _tool_call_line(
    entry: ProjectedItem,
    content: PublicToolCallContent,
    results: dict[UUID, ProjectedItem],
) -> tuple[TranscriptLine, ...]:
    """操作与其结果合成一行；并行调用时也能看出哪个结果属于哪个操作。

    Args:
        entry: 工具调用的持久条目。
        content: 该条目的工具调用正文。
        results: 按调用ID索引的工具结果条目。

    Returns:
        没有对应说明（`tool_call_text`返回None，例如`update_plan`由计划行展示）时为空元组；
        结果还没到时为一行“<操作> …”，不定稿；结果已到时为一行“<操作> → <结果>”，调用与结果都
        已结束才定稿。
    """

    text = tool_call_text(content)
    if text is None:
        return ()
    result = results.get(content.call_id)
    if result is None:
        return (TranscriptLine(entry.item.item_id, "操作", f"{text} …", final=False),)
    assert isinstance(result.item.content, PublicToolResultContent)
    return (
        TranscriptLine(
            entry.item.item_id,
            "操作",
            f"{text} → {tool_result_text(result.item.content)}",
            final=entry.final and result.final,
        ),
    )


def _entry_lines(
    entry: ProjectedItem, results: dict[UUID, ProjectedItem]
) -> tuple[TranscriptLine, ...]:
    """一个持久条目的展示行：工具调用与结果并成一行，审批按决定显示，其余按正文种类显示。

    Args:
        entry: 持久条目。
        results: 按调用ID索引的工具结果条目，供工具调用合并结果。

    Returns:
        这个条目的展示行；审批行在已结束且有决定时才定稿；`approval_text`返回None的审批
        （系统自动放行）不显示，返回空元组。
    """
    content = entry.item.content
    if isinstance(content, PublicToolCallContent):
        return _tool_call_line(entry, content, results)
    if isinstance(content, PublicApprovalRequestContent):
        text = approval_text(content)
        if text is None:
            return ()
        decided = entry.final and content.decision is not None
        return (TranscriptLine(entry.item.item_id, "审批", text, final=decided),)
    return tuple(
        TranscriptLine(line.item_id, line.role, line.text, final=entry.final)
        for line in _item_lines(entry.item)
    )


def _item_lines(item: PublicItem) -> tuple[TranscriptLine, ...]:
    """一个Item按正文种类得到的展示行（角色与文字）；没有可显示的内容时为空。

    Args:
        item: 持久Item；工具调用与审批由`_entry_lines`处理，不会传到这里。

    Returns:
        展示行，`final`取默认值True，由调用方按条目是否结束改写。上下文压缩行里的数字取自
        `tokens_before`/`tokens_after`，单位由`content.tokenizer`决定。
    """
    item_id = item.item_id
    content = item.content
    if isinstance(content, PublicTextContent):
        return _text_lines(item, content)
    if isinstance(content, PublicPlanContent):
        return _plan_lines(item_id, content)
    if isinstance(content, PublicToolCallRejectionContent):
        reason = _REJECTION_REASONS[content.reason]
        text = f"第 {content.model_step} 步：{reason}，调用已拒绝"
        return (TranscriptLine(item_id, "工具调用拒绝", text),)
    if isinstance(content, PublicToolResultContent):
        # 对应的操作不在投影里时单独显示结果。
        return (TranscriptLine(item_id, "结果", tool_result_text(content)),)
    if isinstance(content, PublicQuestionRequestContent):
        options = "" if not content.options else " · 选项：" + " / ".join(content.options)
        return (TranscriptLine(item_id, "提问", content.question + options),)
    if isinstance(content, PublicQuestionAnswerContent):
        return (TranscriptLine(item_id, "回答", content.answer),)
    if isinstance(content, PublicProcessStateContent):
        return (TranscriptLine(item_id, "进程", f"{content.status} · {content.origin}"),)
    if isinstance(content, PublicErrorContent):
        return _error_lines(item_id, content)
    assert isinstance(content, PublicCompactionContent)
    text = (
        f"已压缩 {content.source_items} 项 · {content.tokens_before}→{content.tokens_after} tokens"
    )
    return (TranscriptLine(item_id, "上下文", text),)


def _text_lines(item: PublicItem, content: PublicTextContent) -> tuple[TranscriptLine, ...]:
    """文本Item显示为一行，角色按文本种类取`_TEXT_ROLES`；失败且没有正文的文本Item不显示。

    Args:
        item: 文本Item，提供身份与状态。
        content: 它的文本正文。

    Returns:
        一行展示；Item状态为`failed`且正文为空时为空元组。
    """
    if item.status == "failed" and not content.text:
        # 断开后作废的半截回复（ADR 0144第5版）或失败时尚无正文：没有可显示的内容。
        return ()
    return (TranscriptLine(item.item_id, _TEXT_ROLES[content.kind], content.text),)


def _plan_lines(item_id: UUID, content: PublicPlanContent) -> tuple[TranscriptLine, ...]:
    """计划的每一步显示为一行：从1起的序号、状态符号（见`_PLAN_MARKS`）与步骤说明。

    Args:
        item_id: 计划Item的身份，各行共用。
        content: 计划正文。

    Returns:
        每个步骤一行，顺序与计划相同。
    """
    return tuple(
        TranscriptLine(item_id, "计划", f"{index}. {_PLAN_MARKS[step.status]} {step.description}")
        for index, step in enumerate(content.steps, 1)
    )


def _error_lines(item_id: UUID, content: PublicErrorContent) -> tuple[TranscriptLine, ...]:
    """错误Item显示为一行：用户主动取消显示为“任务已取消”提示；其余失败优先显示`_FAILURE_TEXT`
    里的白话说明，没有对应说明时显示原始说明并附错误码。

    Args:
        item_id: 错误Item的身份。
        content: 错误正文，提供公开失败的错误码与说明。

    Returns:
        一行展示：取消时角色为“提示”，其余为“错误”。
    """
    failure = content.failure
    if failure.code == "cancelled":
        # 用户主动取消不是错误。
        return (TranscriptLine(item_id, "提示", "任务已取消"),)
    text = _FAILURE_TEXT.get(failure.code) or f"{failure.message}（{failure.code}）"
    return (TranscriptLine(item_id, "错误", text),)


def transcript_lines(view: ProductViewState | None) -> tuple[TranscriptLine, ...]:
    """按持久Item顺序输出正文，再附加尚未持久完成的临时流。

    输出顺序：先是按持久Item顺序展开的展示行（已并入操作行的结果、只给模型看的宿主说明与
    会话基线说明不显示），再是还没有被持久Item取代的实时流，最后是一轮完成后的检查提示。

    Args:
        view: 当前Thread视图；None表示没有选中会话。

    Returns:
        对话区的全部行；`view`为None时为空元组。界面把开头连续的定稿行追加进历史区，其余行
        在实时区显示。
    """

    if view is None:
        return ()
    # 1. 预先算出：有调用的结果、按调用索引的结果、只给模型看的说明、宿主说明的中文短句。
    paired_call_ids = _tool_call_ids(view)
    results = _tool_results_by_call_id(view)
    model_only = _model_only_item_ids(view)
    host_notices = _host_notice_texts(view)
    # 2. 持久条目按顺序展开。
    lines = [
        line
        for entry in view.items
        if _is_entry_shown(entry, paired_call_ids, model_only)
        for line in _shown_lines(entry, results, host_notices)
    ]
    # 3. 还没有被定稿Item取代的实时流，以及一轮完成后的检查提示。
    final_ids = {entry.item.item_id for entry in view.items if entry.final}
    lines.extend(
        _stream_line(stream) for stream in view.streams if _is_stream_shown(stream, final_ids)
    )
    lines.extend(_completion_notice(view))
    return tuple(lines)


def _tool_call_ids(view: ProductViewState) -> set[UUID]:
    """收集投影里全部工具调用的调用身份。

    Args:
        view: 当前Thread视图。

    Returns:
        全部工具调用的`call_id`集合；没有工具调用时为空集合。
    """
    return {
        entry.item.content.call_id
        for entry in view.items
        if isinstance(entry.item.content, PublicToolCallContent)
    }


def _tool_results_by_call_id(view: ProductViewState) -> dict[UUID, ProjectedItem]:
    """按调用身份索引投影里的工具结果条目；同一调用有多个结果时保留最后一个。

    Args:
        view: 当前Thread视图。

    Returns:
        `call_id`到工具结果条目的映射。
    """
    return {
        entry.item.content.call_id: entry
        for entry in view.items
        if isinstance(entry.item.content, PublicToolResultContent)
    }


def _is_entry_shown(
    entry: ProjectedItem, paired_call_ids: set[UUID], model_only: set[UUID]
) -> bool:
    """判断持久条目是否单独显示。

    这三类条目不单独显示：调用也在投影里的工具结果（结果已并入调用那一行）；只给模型看的宿主
    说明；会话基线的两条英文说明（同样只给模型看，不当作用户发言显示）。

    Args:
        entry: 持久条目。
        paired_call_ids: 投影里全部工具调用的`call_id`。
        model_only: 只给模型看的说明的Item身份。

    Returns:
        需要单独显示时为True。
    """
    content = entry.item.content
    is_paired_result = (
        isinstance(content, PublicToolResultContent) and content.call_id in paired_call_ids
    )
    return (
        not is_paired_result
        and entry.item.item_id not in model_only
        and not is_session_baseline_notice(entry.turn_id, entry.item.item_id)
    )


def _is_stream_shown(stream: TransientItemStream, final_ids: set[UUID]) -> bool:
    """判断实时流是否显示：对应Item已经定稿、有缺口的思考预览与生成进度都不显示。

    进度流（含压缩进度）由运行提示与底栏显示，不进入对话区。

    Args:
        stream: 实时文本流。
        final_ids: 已定稿的持久Item身份。

    Returns:
        需要显示时为True。
    """
    return (
        stream.item_id not in final_ids
        and not (stream.reasoning and stream.gap)
        and not stream.progress
    )


def _completion_notice(view: ProductViewState) -> tuple[TranscriptLine, ...]:
    """刚以“已完成”结束的一轮：最后一次修改之后没有检查、或检查没有通过时，在对话末尾如实说明。

    只在实时区显示（不定稿），下一轮开始后消失，不改动已经追加到历史区的内容（Beta Issue #9）。

    Args:
        view: 当前Thread视图。

    Returns:
        需要提示时为一行“提示”，身份由Turn ID与`_COMPLETION_NOTICE_VERSION`派生；当前Turn
        不是`completed`或`unverified_notice`没有提示时为空元组。
    """
    turn = view.current_turn
    if turn is None or turn.status != "completed":
        return ()
    notice = unverified_notice(
        [entry.item for entry in view.items if entry.turn_id == turn.turn_id]
    )
    if notice is None:
        return ()
    item_id = uuid5(turn.turn_id, _COMPLETION_NOTICE_VERSION)
    return (TranscriptLine(item_id, "提示", notice, final=False),)


def _model_only_item_ids(view: ProductViewState) -> set[UUID]:
    """收集只给模型看的宿主说明的Item身份：取消后的说明，以及预算与目录说明。

    取消后的说明不显示，因为对话里上一轮已显示“任务已取消”。目录说明按序号递增识别，视图里
    该Turn的Item不完整时可能漏掉个别说明（ADR 0132）。

    Args:
        view: 当前Thread视图。

    Returns:
        要隐藏的Item身份集合（按Turn派生，含视图里实际不存在的身份）。
    """

    by_turn: dict[UUID, list[UUID]] = {}
    for entry in view.items:
        by_turn.setdefault(entry.turn_id, []).append(entry.item.item_id)
    hidden: set[UUID] = set()
    for turn_id, item_ids in by_turn.items():
        hidden.add(cancelled_turn_notice_item_id(turn_id))
        hidden |= request_note_ids(turn_id, item_ids)
    return hidden


def _shown_lines(
    entry: ProjectedItem, results: dict[UUID, ProjectedItem], host_notices: dict[UUID, str]
) -> tuple[TranscriptLine, ...]:
    """宿主补发的说明换成一行中文提示；其余条目照常显示。

    Args:
        entry: 要显示的持久条目。
        results: 按调用ID索引的工具结果条目。
        host_notices: 宿主说明的Item身份到中文短句。

    Returns:
        这个条目的展示行。
    """
    notice = host_notices.get(entry.item.item_id)
    if notice is None:
        return _entry_lines(entry, results)
    return (TranscriptLine(entry.item.item_id, "提示", notice, final=entry.final),)


def _host_notice_texts(view: ProductViewState) -> dict[UUID, str]:
    """找出视图里的宿主补发说明，给出Item身份到界面短句的映射。

    身份由Turn与步骤派生（`_HOST_NOTICE_TEXT`里的派生函数）。一个Turn的步骤数不超过它的Item数，
    所以对每个Turn尝试步骤1到Item数即可覆盖全部可能。判定只看身份，不看正文前缀：用户自己输入
    同样的文字仍显示为“你”。

    Args:
        view: 当前Thread视图。

    Returns:
        出现在视图里、且是用户消息的宿主说明身份到中文短句；没有时为空字典。
    """

    by_turn: dict[UUID, list[ProjectedItem]] = {}
    for entry in view.items:
        by_turn.setdefault(entry.turn_id, []).append(entry)
    texts: dict[UUID, str] = {}
    for turn_id, entries in by_turn.items():
        user_messages = {
            entry.item.item_id
            for entry in entries
            if isinstance(entry.item.content, PublicTextContent)
            and entry.item.content.kind == "user_message"
        }
        # 只有用户自己那一条输入的Turn（绝大多数）不必逐步派生身份。
        if len(user_messages) < 2:
            continue
        for step in range(1, len(entries) + 1):
            for item_id, (_, text) in zip(
                _host_notice_item_ids(turn_id, step), _HOST_NOTICE_TEXT, strict=True
            ):
                if item_id in user_messages:
                    texts[item_id] = text
    return texts


@lru_cache(maxsize=8192)
def _host_notice_item_ids(turn_id: UUID, step: int) -> tuple[UUID, ...]:
    """派生一个Turn的某一步可能出现的全部宿主说明身份，并按参数缓存。

    界面每次刷新都重算展示行；派生身份是纯函数，按Turn与步骤记住即可（最多8192组）。

    Args:
        turn_id: Turn的ID。
        step: 模型步骤号，从1开始。

    Returns:
        与`_HOST_NOTICE_TEXT`同序的Item身份。
    """
    return tuple(item_id_of(turn_id, step) for item_id_of, _ in _HOST_NOTICE_TEXT)


def _stream_line(stream: TransientItemStream) -> TranscriptLine:
    """正文流显示全部已收到的文字；思考预览只显示最近几行，弱化处理且不落入历史。

    Args:
        stream: 要显示的实时文本流。

    Returns:
        一行不定稿的临时行：思考预览角色为“思考”；正文流角色为“Harnessix（生成中）”，有缺口
        时文字换成固定提示。
    """

    if stream.reasoning:
        return TranscriptLine(
            stream.item_id, "思考", _reasoning_tail(stream.text), transient=True, final=False
        )
    return TranscriptLine(
        stream.item_id,
        "Harnessix（生成中）",
        stream.text if not stream.gap else "实时文本存在缺口，等待持久事件恢复",
        transient=True,
        final=False,
    )


def _reasoning_tail(text: str) -> str:
    """思考预览的最后几行并成一行，过长时只留末尾并以省略号开头。

    Args:
        text: 思考预览的全部文本。

    Returns:
        最后`_REASONING_TAIL_LINES`个非空行以空格连接；超过`_REASONING_TAIL_CHARS`个字符时
        为“…”加最后这么多字符；文本为空时为空字符串。
    """
    lines = [line for line in text.strip().splitlines() if line.strip()]
    tail = " ".join(lines[-_REASONING_TAIL_LINES:])
    return tail if len(tail) <= _REASONING_TAIL_CHARS else "…" + tail[-_REASONING_TAIL_CHARS:]


def thread_label(view: ThreadView, status: str | None = None) -> str:
    """会话列表标签：创建时间、状态和轮数，不显示内部ID或Workspace路径。

    选中会话的状态由调用方传入当前Turn的实时状态，列表快照可能落后。

    Args:
        view: 会话列表里的Thread元数据。
        status: 选中会话当前Turn的实时状态；None表示取快照里最近Turn的状态。

    Returns:
        “月-日 时:分 · 状态 · N轮”；时间按本机时区显示，没有任何Turn时状态为“新会话”。
    """

    created = view.created_at.astimezone().strftime("%m-%d %H:%M")
    if status is None and view.latest_turn is not None:
        status = view.latest_turn.status
    label = "新会话" if status is None else turn_status_label(status)
    return f"{created} · {label} · {view.turn_count}轮"
