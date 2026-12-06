"""真实 Runtime 内提前压缩、结算及重放；不使用云模型或评测答案。"""

from contextlib import aclosing
from pathlib import Path

from harnessix.agent.compaction_summary_request import SHARED_PREFIX_SUMMARY_NOTE
from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.tool_gateway import ToolGateway
from harnessix.context.compaction_contracts import CompactionPolicy
from harnessix.context.compaction_projection import SUMMARY_PROJECTION_HEADER
from harnessix.context.compaction_runtime_contracts import CompactionRuntimeConfig
from harnessix.models.contracts import ResponseCompleted, ToolCallCompleted
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import Budget, TextContent, ToolCallContent, Usage
from harnessix.thread.reducer import replay
from tests.agent.helpers import RecordingTools
from tests.context.test_compaction_runtime import SequenceProvider, accounted_text


class BudgetSummaryProvider(SequenceProvider):
    async def stream(self, request, cancel):
        # 摘要使用规划时的原请求步骤，不在夹具中猜测何时满足摊销准入。
        self.responses = (
            *self.responses,
            tuple(accounted_text("已调查旧窗口；保留未完成事项。", step=request.step)),
        )
        async with aclosing(super().stream(request, cancel)) as stream:
            async for event in stream:
                yield event


def investigation_responses(groups):
    responses = []
    for step in range(1, groups + 1):
        events = accounted_text("a" * 2500, step=step)
        events.insert(-1, ToolCallCompleted(call_id=f"read-{step}", tool="test.read"))
        events[-1] = ResponseCompleted(
            finish_reason="tool_calls", usage=Usage(input_tokens=10, output_tokens=3)
        )
        responses.append(events)
    responses.append(accounted_text("完成复核", step=groups + 1))
    return responses


# 摘要请求的四种结束方式：正常、有正文的截断、没有正文的截断、正常结束却没有正文（后两种是
# 思考模型把输出额度用在推理上，或只推理不作答）。
_UNUSABLE_SUMMARIES = {
    "length": "provider_summary_truncated",
    "length_without_text": "provider_summary_truncated",
    "stop_without_text": "provider_summary_empty",
}


async def test_trigger_summaries_are_stamped_with_the_covered_main_step(tmp_path: Path):
    main = SequenceProvider(investigation_responses(9))
    summary = BudgetSummaryProvider([])
    store = SQLiteSessionStore(tmp_path / "session.sqlite")
    config = CompactionRuntimeConfig(
        policy=CompactionPolicy(
            target_history_tokens=10000,
            summary_reserve_tokens=2048,
            max_summary_input_tokens=262144,
            retain_recent_groups=2,
        ),
        trigger_history_tokens=15000,
        max_summary_output_tokens=256,
    )
    async with AgentRuntime(
        store,
        main,
        ToolGateway(direct=RecordingTools()),
        compaction=config,
        summary_provider=summary,
    ) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
        turn = await runtime.run_turn(
            thread.thread_id,
            "调查、修复并验证",
            request_id="stamped",
            budget=Budget(max_tokens=1_000_000, max_steps=16),
        )
    assert turn.status == "completed", turn.error
    assert len(turn.compactions) >= 2
    # 每个主步骤恰好一次工具调用：第i个调用来自第i步。
    calls = (item for item in turn.items if isinstance(item.content, ToolCallContent))
    call_step = {item.item_id: step for step, item in enumerate(calls, 1)}
    stamps = []
    for record, request in zip(turn.compactions, summary.requests, strict=True):
        assert record.status == "summarized"
        # 摘要写在主步骤K之前、覆盖到第N步：覆盖的最后一个调用来自第N步，第N+1步原样保留。
        covered_calls = [call_step[i] for i in record.plan.covered_item_ids if i in call_step]
        retained_calls = [call_step[i] for i in record.plan.retained_item_ids if i in call_step]
        through, before = max(covered_calls), record.plan.model_step
        assert min(retained_calls) == through + 1 and before == request.step
        stamp = (
            f"[Summary through step {through}, written before step {before}; "
            "later messages are newer and override it.]\n"
        )
        stamps.append((through, before))
        # 主动压缩沿用上一次主请求的前缀，末尾一条宿主说明（ADR 0167）。
        previous = main.requests[before - 2]
        assert request.instructions == previous.instructions
        assert request.history[: len(previous.history)] == previous.history
        assert request.history[-1].content.text == SHARED_PREFIX_SUMMARY_NOTE
        projected = [
            item.content.text.removeprefix(SUMMARY_PROJECTION_HEADER)
            for item in main.requests[before - 1].history
            if isinstance(item.content, TextContent)
            and item.content.text.startswith(SUMMARY_PROJECTION_HEADER)
        ]
        assert projected == [stamp + "已调查旧窗口；保留未完成事项。"]
    # 第二次摘要覆盖第一次摘要及其后的组，时点随之推进。
    assert stamps == [(3, 6), (6, 9)]
    # 摘要不占主请求槽位：十次主请求加摘要仍在16步预算内，每个主步骤之前至多一次摘要。
    assert len(main.requests) == 10 and len({before for _, before in stamps}) == len(stamps)
    restored = await store.get_thread(thread.thread_id)
    assert replay(await store.events(thread.thread_id)) == restored
