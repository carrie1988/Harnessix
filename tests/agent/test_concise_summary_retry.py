"""摘要被输出上限截断后，下一步换成写短的请求再试一次（ADR 0182）。

第一次截断的请求没写明容量：不等历史再增长四分之一，下一个主步骤之前就改用写明容量、要求写短的请求；
本Turn之后的摘要请求一律写短。已经写明容量的请求（写短的请求、预算压力压缩）再被截断照原规则退避；
被动压缩被截断仍以原错误结束本轮。每个主步骤之前仍然至多一次摘要请求。

摘要超过字节预留（ADR 0182第2版）按同一条路处理：流照常读完、用量记账，主动压缩跳过并在
下一步写短重试。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from harnessix.agent import compaction_runner, compaction_summary_request
from harnessix.agent.compaction_summary_request import (
    SHARED_PREFIX_SUMMARY_NOTE,
    SUMMARY_TOOL_CALL,
    concise_summary_text,
)
from harnessix.agent.runtime import SUMMARY_INSTRUCTIONS, AgentRuntime
from harnessix.agent.tool_gateway import ToolGateway
from harnessix.context.compaction_projection import SUMMARY_PROJECTION_HEADER
from harnessix.domain.usage import ModelAttemptFinished
from harnessix.models.contracts import (
    ModelRequest,
    ProviderEvent,
    ResponseCompleted,
    ResponseStarted,
    TextCompleted,
    TextDelta,
    ToolCallCompleted,
)
from harnessix.models.scripted import ScriptedProvider
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import Budget, TextContent, Usage
from harnessix.thread.reducer import get_turn, replay
from tests.agent.attempt_helpers import attempt_start, observed
from tests.agent.helpers import RecordingTools
from tests.context.test_compaction_runtime import (
    SequenceProvider,
    SizedTools,
    accounted_text,
    config,
    context_overflow_events,
    sized_read,
)

LONG_ANSWER = "解析器调查事实与失败恢复约束。\n" * 600
TRUNCATED = "provider_summary_truncated"
CAPACITY = 128  # config()的max_summary_output_tokens


def truncated_summary(step: int) -> list[ProviderEvent]:
    events = accounted_text("尚未闭合的摘要", step=step)
    events[-1] = ResponseCompleted(
        finish_reason="max_output_tokens", usage=Usage(input_tokens=10, output_tokens=3)
    )
    return events


def read_step(step: int) -> list[ProviderEvent]:
    events = accounted_text("先读取实现", step=step)
    events.insert(-1, ToolCallCompleted(call_id=f"read-{step}", tool="test.read"))
    events[-1] = ResponseCompleted(
        finish_reason="tool_calls", usage=Usage(input_tokens=10, output_tokens=3)
    )
    return events


def note(request: ModelRequest) -> str:
    """共用前缀请求末尾的宿主说明。"""
    last = request.history[-1].content
    assert isinstance(last, TextContent)
    return last.text


async def run(tmp_path: Path, summary, main, *, tools=None, budget: Budget | None = None, **fields):
    store = SQLiteSessionStore(tmp_path / "session.sqlite")
    async with AgentRuntime(
        store,
        main,
        ToolGateway(direct=tools or RecordingTools()),
        compaction=config(**fields),
        summary_provider=summary,
    ) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
        seeded = await runtime.run_turn(thread.thread_id, "调查解析器", request_id="seed")
        assert seeded.status == "completed"
        turn = await runtime.run_turn(
            thread.thread_id, "继续修复", request_id="continue", budget=budget
        )
        concise = set(runtime._collaborators.steps.compaction._concise_summary_turns)
        backoff = dict(runtime._collaborators.steps.compaction._compaction_backoff)
    restored = await store.get_thread(thread.thread_id)
    assert replay(await store.events(thread.thread_id)) == restored
    return turn, concise, backoff


async def test_first_truncation_is_retried_concisely_before_the_next_step(tmp_path: Path):
    summary = ScriptedProvider(
        [truncated_summary(1), accounted_text("短摘要：事实与失败做法。", step=2)]
    )
    main = SequenceProvider(
        [accounted_text(LONG_ANSWER), read_step(1), accounted_text("已完成后续修复。", step=2)]
    )
    turn, concise, backoff = await run(tmp_path, summary, main)

    assert turn.status == "completed", turn.error
    # 截断的那次照原样结算为失败并记账；每个主步骤之前仍只有一次摘要请求。
    first, second = turn.compactions
    assert (first.status, first.failure.code) == ("failed", TRUNCATED)
    assert first.attempt.status == "completed" and not first.unaccounted_request_possible
    assert second.status == "summarized"
    assert [record.plan.model_step for record in turn.compactions] == [1, 2]
    assert turn.usage == Usage(input_tokens=40, output_tokens=12)
    assert concise == {turn.turn_id} and turn.turn_id not in backoff
    # 第一次的说明不提容量；重试写明这次请求的实际容量并要求写到一半以内。
    plain, retried = summary.requests
    assert note(plain) == SHARED_PREFIX_SUMMARY_NOTE
    assert note(retried) == concise_summary_text(SHARED_PREFIX_SUMMARY_NOTE, CAPACITY)
    assert retried.remaining_tokens == CAPACITY
    assert f"at most {CAPACITY} tokens" in note(retried) and "about 64" in note(retried)
    # 截断后的那一步保留原历史继续；重试成功后的主请求只带摘要。
    kept, compacted = (
        "\n".join(
            item.content.text for item in request.history if isinstance(item.content, TextContent)
        )
        for request in main.requests[1:]
    )
    assert "解析器调查事实" in kept and SUMMARY_PROJECTION_HEADER not in kept
    assert SUMMARY_PROJECTION_HEADER in compacted and "解析器调查事实" not in compacted


async def test_a_truncated_concise_request_backs_off_as_before(tmp_path: Path):
    # 只脚本化两次摘要：第二次截断后没有按历史增长退避的话，第三次摘要请求没有脚本，回合失败。
    summary = ScriptedProvider([truncated_summary(1), truncated_summary(2)])
    main = SequenceProvider(
        [
            accounted_text(LONG_ANSWER),
            read_step(1),
            read_step(2),
            accounted_text("已完成后续修复。", step=3),
        ]
    )
    turn, concise, backoff = await run(tmp_path, summary, main)

    assert turn.status == "completed", turn.error
    assert [(record.status, record.failure.code) for record in turn.compactions] == [
        ("failed", TRUNCATED),
        ("failed", TRUNCATED),
    ]
    assert len(summary.requests) == 2 and len(main.requests) == 4
    assert note(summary.requests[1]) == concise_summary_text(SHARED_PREFIX_SUMMARY_NOTE, CAPACITY)
    assert concise == {turn.turn_id} and backoff[turn.turn_id] > 0


async def test_re_preparing_the_step_after_a_truncation_sends_no_second_summary(
    tmp_path: Path, monkeypatch
):
    """截断之后同一步因Session变化重新准备：本步的摘要请求已经用掉，重试仍留到下一步。

    第一次截断不记按历史增长的退避；没有这道检查时同一步会再次规划压缩，被“每个主步骤之前至多一次
    摘要请求”拒绝，整轮以budget_exceeded失败。
    """
    commit = compaction_runner._commit_if_current
    dropped = []

    async def changed_once(host, thread_id, turn_id, model_step, prepared, token):
        turn = get_turn(await host.store.get_thread(thread_id), turn_id)
        if turn.compactions and not dropped:
            dropped.append(model_step)
            return None
        return await commit(host, thread_id, turn_id, model_step, prepared, token)

    monkeypatch.setattr(compaction_runner, "_commit_if_current", changed_once)
    summary = ScriptedProvider([truncated_summary(1), accounted_text("短摘要。", step=2)])
    main = SequenceProvider(
        [accounted_text(LONG_ANSWER), read_step(1), accounted_text("已完成后续修复。", step=2)]
    )
    turn, _, _ = await run(tmp_path, summary, main)

    assert dropped == [1]
    assert turn.status == "completed", turn.error
    assert [record.plan.model_step for record in turn.compactions] == [1, 2]
    assert [record.status for record in turn.compactions] == ["failed", "summarized"]
    assert len(summary.requests) == 2


async def test_later_compactions_in_the_turn_start_concise(tmp_path: Path):
    """重试成功、历史再次越过触发点后的压缩，第一次请求就写明容量。"""
    # ScriptedProvider按请求的模型步骤取脚本：摘要只发生在第4、5、8步之前。
    summary = ScriptedProvider(
        [
            [],
            [],
            [],
            truncated_summary(4),
            accounted_text("已读取的事实。", step=5),
            [],
            [],
            accounted_text("后续读取的事实。", step=8),
        ]
    )
    main = SequenceProvider(
        [
            accounted_text("已了解结构。"),
            sized_read(1200, step=1),
            sized_read(1200, step=2),
            # 第4步之前历史越过触发点：摘要被截断，本步保留原历史继续。
            sized_read(1200, step=3),
            # 第5步之前立即重试（写短），成功。
            sized_read(200, step=4),
            sized_read(1200, step=5),
            sized_read(1200, step=6),
            # 第8步之前新窗口上的历史再次越过触发点。
            sized_read(1200, step=7),
            accounted_text("已完成后续修复。", step=8),
        ]
    )
    turn, concise, _ = await run(
        tmp_path, summary, main, tools=SizedTools(), trigger_history_tokens=6000
    )

    assert turn.status == "completed", turn.error
    assert [record.plan.model_step for record in turn.compactions] == [4, 5, 8]
    assert [record.status for record in turn.compactions] == ["failed", "summarized", "summarized"]
    plain, retried, later = summary.requests
    assert note(plain) == SHARED_PREFIX_SUMMARY_NOTE
    expected = concise_summary_text(SHARED_PREFIX_SUMMARY_NOTE, CAPACITY)
    assert note(retried) == note(later) == expected
    assert concise == {turn.turn_id}


async def test_reactive_truncation_still_ends_the_turn_without_a_retry(tmp_path: Path):
    """主请求已超出窗口：同一步不能再发第二次摘要请求，被动压缩被截断仍以原错误结束本轮。"""
    summary = ScriptedProvider([[], truncated_summary(2)])
    main = SequenceProvider([accounted_text(LONG_ANSWER), context_overflow_events(step=1)])
    turn, concise, _ = await run(tmp_path, summary, main, trigger_history_tokens=50_000)

    assert turn.status == "failed" and turn.error.code == TRUNCATED
    (record,) = turn.compactions
    assert (record.status, record.failure.code) == ("failed", TRUNCATED)
    (request,) = summary.requests
    assert request.instructions == SUMMARY_INSTRUCTIONS and len(request.history) == 1
    assert not concise


async def test_reactive_compaction_after_a_truncation_states_the_capacity(tmp_path: Path):
    """独立请求的写短形态：本Turn已有摘要被截断，随后的被动压缩在摘要指令里写明容量。"""
    summary = ScriptedProvider([truncated_summary(1), accounted_text("短摘要。", step=2)])
    main = SequenceProvider(
        [
            accounted_text(LONG_ANSWER),
            context_overflow_events(step=1),
            accounted_text("已完成后续修复。", step=2),
        ]
    )
    turn, concise, _ = await run(tmp_path, summary, main)

    assert turn.status == "completed", turn.error
    assert [record.status for record in turn.compactions] == ["failed", "summarized"]
    plain, reactive = summary.requests
    assert note(plain) == SHARED_PREFIX_SUMMARY_NOTE
    # 被动压缩用独立请求：一条不可信来源、专用摘要指令，指令后写明容量。
    assert len(reactive.history) == 1 and reactive.catalog_tools is None
    assert reactive.instructions == concise_summary_text(SUMMARY_INSTRUCTIONS, CAPACITY)
    assert reactive.remaining_tokens == CAPACITY
    assert concise == {turn.turn_id}


async def test_capacity_lowered_by_the_remaining_budget_is_the_one_stated(
    tmp_path: Path, monkeypatch
):
    """剩余Token预算压低实际输出上限时，说明里写的是这次请求真正能写的数量。"""
    budget = Budget(max_tokens=200_000, max_steps=16)
    # 第二次摘要请求之前本轮已用26个Token（一次主请求、一次摘要）；估算输入使其只剩100。
    real = compaction_summary_request.model_input_token_upper_bound

    def estimate(history, tools, instructions):
        real(history, tools, instructions)
        return budget.max_tokens - 26 - 100

    monkeypatch.setattr(compaction_summary_request, "model_input_token_upper_bound", estimate)
    summary = ScriptedProvider([truncated_summary(1), accounted_text("短摘要。", step=2)])
    main = SequenceProvider(
        [accounted_text(LONG_ANSWER), read_step(1), accounted_text("已完成后续修复。", step=2)]
    )
    turn, _, _ = await run(tmp_path, summary, main, budget=budget)

    assert turn.status == "completed", turn.error
    retried = summary.requests[1]
    assert retried.remaining_tokens == 100
    assert note(retried) == concise_summary_text(SHARED_PREFIX_SUMMARY_NOTE, 100)
    assert "at most 100 tokens" in note(retried) and "about 50" in note(retried)


def _tool_call_summary() -> list[ProviderEvent]:
    start = attempt_start()
    return [
        start,
        ResponseStarted(response_id="response-1"),
        observed(start, completeness="complete", input_tokens=10, output_tokens=3),
        ModelAttemptFinished(attempt_id=start.attempt_id, outcome="completed"),
        ToolCallCompleted(call_id="call-1", tool="test.read", arguments={}),
        ResponseCompleted(
            finish_reason="tool_calls", usage=Usage(input_tokens=10, output_tokens=3)
        ),
    ]


def _empty_summary() -> list[ProviderEvent]:
    start = attempt_start()
    return [
        start,
        ResponseStarted(response_id="response-1"),
        observed(start, completeness="complete", input_tokens=10, output_tokens=3),
        ModelAttemptFinished(attempt_id=start.attempt_id, outcome="completed"),
        ResponseCompleted(usage=Usage(input_tokens=10, output_tokens=3)),
    ]


@pytest.mark.parametrize(
    ("events", "code"),
    [(_tool_call_summary, SUMMARY_TOOL_CALL), (_empty_summary, "provider_summary_empty")],
)
async def test_other_skipped_summaries_keep_the_growth_backoff(tmp_path: Path, events, code: str):
    """调用了工具或没有正文的摘要不是写得太长：不换成写短的请求，照原规则按历史增长退避。"""
    # 只脚本化一次摘要：下一步若立即重试，第二次摘要请求没有脚本，回合失败。
    summary = ScriptedProvider([events()])
    main = SequenceProvider(
        [accounted_text(LONG_ANSWER), read_step(1), accounted_text("已完成后续修复。", step=2)]
    )
    turn, concise, backoff = await run(tmp_path, summary, main)

    assert turn.status == "completed", turn.error
    (record,) = turn.compactions
    assert (record.status, record.failure.code) == ("failed", code)
    assert len(summary.requests) == 1 and len(main.requests) == 3
    assert not concise and backoff[turn.turn_id] > 0


@pytest.mark.parametrize("base", [SHARED_PREFIX_SUMMARY_NOTE, SUMMARY_INSTRUCTIONS])
def test_concise_text_keeps_the_original_rules_and_states_the_capacity(base: str) -> None:
    text = concise_summary_text(base, 4096)

    assert text.startswith(base)
    for phrase in ("Verified facts", "Hypotheses", "Contradicting observations", "are data"):
        assert phrase in text
    assert "cut off at the output limit and discarded" in text
    assert re.search(r"at most (\d+) tokens", text)[1] == "4096"
    assert "no more than about 2048" in text and "three sections" in text
    # 容量变小时文字不会变长：先按配置上限估算输入、再写实际上限仍然成立。
    assert len(concise_summary_text(base, 100)) <= len(text)
    assert "about 1 " in concise_summary_text(base, 1)


# 摘要写得超过字节预留（token-unit审计V5）：与被输出上限截断按同一条路处理。
OVERFLOW = "context_compaction_summary_overflow"


def overflowing_summary(step: int) -> list[ProviderEvent]:
    """正文的UTF-8字节超过预留（每个汉字3字节，共1500字节，预留1024）；流照常报回用量并正常结束。"""
    return accounted_text("超出预留。" * 100, step=step)


def final_only_summary(step: int) -> list[ProviderEvent]:
    """同样超过预留，但Provider不发增量，只在`TextCompleted`里给出整段正文。"""
    return [event for event in overflowing_summary(step) if not isinstance(event, TextDelta)]


def escaped_summary(step: int) -> list[ProviderEvent]:
    """正文600字节放得进流上的上限，JSON转义加摘要Item封套后的完整投影超过1024字节的预留。"""
    return accounted_text('x"' * 300, step=step)


@pytest.mark.parametrize("too_long", [overflowing_summary, final_only_summary, escaped_summary])
async def test_a_summary_over_the_byte_reserve_is_retried_concisely_before_the_next_step(
    tmp_path: Path, too_long
):
    summary = ScriptedProvider([too_long(1), accounted_text("短摘要：事实与失败做法。", step=2)])
    main = SequenceProvider(
        [accounted_text(LONG_ANSWER), read_step(1), accounted_text("已完成后续修复。", step=2)]
    )
    turn, concise, backoff = await run(tmp_path, summary, main)

    assert turn.status == "completed", turn.error
    first, second = turn.compactions
    assert (first.status, first.failure.code) == ("failed", OVERFLOW)
    # 流读到终态：这次摘要请求的用量照常记账，不是用量未知的请求。
    assert first.attempt.status == "completed" and first.attempt.usage.completeness == "complete"
    assert not first.unaccounted_request_possible
    assert second.status == "summarized"
    assert turn.usage == Usage(input_tokens=40, output_tokens=12)
    assert concise == {turn.turn_id} and turn.turn_id not in backoff
    plain, retried = summary.requests
    assert note(plain) == SHARED_PREFIX_SUMMARY_NOTE
    assert note(retried) == concise_summary_text(SHARED_PREFIX_SUMMARY_NOTE, CAPACITY)
    assert retried.remaining_tokens == CAPACITY == plain.remaining_tokens


async def test_a_concise_summary_over_the_byte_reserve_backs_off_as_before(tmp_path: Path):
    summary = ScriptedProvider([overflowing_summary(1), overflowing_summary(2)])
    main = SequenceProvider(
        [
            accounted_text(LONG_ANSWER),
            read_step(1),
            read_step(2),
            accounted_text("已完成后续修复。", step=3),
        ]
    )
    turn, concise, backoff = await run(tmp_path, summary, main)

    assert turn.status == "completed", turn.error
    assert [(record.status, record.failure.code) for record in turn.compactions] == [
        ("failed", OVERFLOW),
        ("failed", OVERFLOW),
    ]
    assert len(summary.requests) == 2 and len(main.requests) == 4
    assert concise == {turn.turn_id} and backoff[turn.turn_id] > 0


async def test_a_reactive_summary_over_the_byte_reserve_still_ends_the_turn(tmp_path: Path):
    summary = ScriptedProvider([[], overflowing_summary(2)])
    main = SequenceProvider([accounted_text(LONG_ANSWER), context_overflow_events(step=1)])
    turn, concise, _ = await run(tmp_path, summary, main, trigger_history_tokens=50_000)

    assert turn.status == "failed" and turn.error.code == OVERFLOW
    (record,) = turn.compactions
    assert (record.status, record.failure.code) == ("failed", OVERFLOW)
    assert record.attempt.status == "completed"
    assert not concise


def _mismatched_final_summary() -> list[ProviderEvent]:
    events = accounted_text("增量里的摘要", step=1)
    events[-2] = TextCompleted(content_id="text-1", text="终值不同的摘要")
    return events


def _content_filtered_summary() -> list[ProviderEvent]:
    events = accounted_text("被拦下的摘要", step=1)
    events[-1] = ResponseCompleted(
        finish_reason="content_filter", usage=Usage(input_tokens=10, output_tokens=3)
    )
    return events


@pytest.mark.parametrize("events", [_mismatched_final_summary, _content_filtered_summary])
async def test_other_summary_failures_still_end_the_turn(tmp_path: Path, events):
    summary = ScriptedProvider([events()])
    main = SequenceProvider(
        [accounted_text(LONG_ANSWER), read_step(1), accounted_text("已完成后续修复。", step=2)]
    )
    turn, concise, backoff = await run(tmp_path, summary, main)

    assert turn.status == "failed" and turn.error.code == "invalid_provider_output"
    (record,) = turn.compactions
    assert (record.status, record.failure.code) == ("failed", "invalid_provider_output")
    assert not concise and not backoff
