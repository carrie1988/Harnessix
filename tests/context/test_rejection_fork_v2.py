"""Fork快照（v2）只继承闭合的只读拒绝历史；第一版快照已不再读取（ADR 0200）。"""

from __future__ import annotations

from uuid import uuid4, uuid5

import pytest
from pydantic import ValidationError

from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.tool_gateway import ToolGateway
from harnessix.context.tool_result_contracts import ToolResultViewPolicy
from harnessix.context.tool_result_view import prepare_model_history
from harnessix.models.scripted import FakeProvider, ScriptedProvider
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.lifecycle import prepare_fork_snapshot, validate_fork_snapshot
from harnessix.thread.models import (
    EventDraft,
    ThreadForkSnapshotV2,
    ToolCallContent,
    ToolCallRejectionContent,
    ToolResultContent,
    TurnStatus,
)
from harnessix.thread.reducer import replay
from tests.agent.helpers import RecordingTools, answer
from tests.agent.test_tool_rejection_runtime import rejected_step


async def source_with_rejection(tmp_path):
    store = SQLiteSessionStore(tmp_path / "fork.db")
    async with AgentRuntime(store, ScriptedProvider([rejected_step(), answer()])) as runtime:
        source = await runtime.create_thread(str(tmp_path))
        turn = await runtime.run_turn(source.thread_id, "纠正目录调用", request_id="r")
    assert turn.status == TurnStatus.COMPLETED
    return store, await store.get_thread(source.thread_id)


async def test_fork_preserves_rejection_and_original_owners_without_execution(tmp_path):
    store, source = await source_with_rejection(tmp_path)
    tools = RecordingTools()
    provider = ScriptedProvider([answer()])
    async with AgentRuntime(store, provider, ToolGateway(direct=tools)) as runtime:
        child = await runtime.fork_thread(source.thread_id, request_id="fork")
        assert child.thread_id == uuid5(source.thread_id, "harnessix.thread-fork/v1:fork")
        assert isinstance(child.fork_snapshot, ThreadForkSnapshotV2)
        snapshot = child.fork_snapshot
        assert snapshot.authority == "none" and not child.turns
        assert (
            len([i for i in snapshot.items if isinstance(i.content, ToolCallRejectionContent)]) == 1
        )
        assert not any(isinstance(i.content, ToolCallContent) for i in snapshot.items)
        assert validate_fork_snapshot(source, snapshot) is not None
        assert await runtime.fork_thread(source.thread_id, request_id="fork") == child
        turn = await runtime.run_turn(child.thread_id, "读取继承历史", request_id="child")
        assert turn.status == TurnStatus.COMPLETED and tools.calls == []
    history = provider.requests[0].history
    assert any(isinstance(i.content, ToolCallRejectionContent) for i in history)
    assert any(isinstance(i.content, ToolResultContent) for i in history)
    reopened = SQLiteSessionStore(store.path)
    current = await reopened.get_thread(child.thread_id)
    assert replay(await reopened.events(child.thread_id)) == current
    async with AgentRuntime(reopened, FakeProvider()) as runtime:
        nested = await runtime.fork_thread(child.thread_id, request_id="nested")
    assert isinstance(nested.fork_snapshot, ThreadForkSnapshotV2)
    assert nested.fork_snapshot.artifact_owners == snapshot.artifact_owners


async def test_first_version_fork_snapshot_is_refused(tmp_path):
    """第一版Fork快照只由较早版本写入（ADR 0200），声明v1的快照解析失败。"""
    _, source = await source_with_rejection(tmp_path)
    snapshot = prepare_fork_snapshot(
        source, request_id="f", through_turn_id=None, policy=ToolResultViewPolicy()
    ).snapshot
    raw = snapshot.model_dump(mode="json")
    raw["spec_version"] = "harnessix.thread-fork/v1"
    with pytest.raises(ValidationError):
        EventDraft.model_validate(
            {"payload": {"type": "thread_forked", "workspace": source.workspace, "snapshot": raw}}
        )


async def test_smallest_formal_view_policy_keeps_rejection_result_fixed(tmp_path):
    _, source = await source_with_rejection(tmp_path)
    from harnessix.thread.tool_rejections import rejection_result

    prepared = prepare_model_history(source, 1, ToolResultViewPolicy(max_inline_utf8_bytes=1024))
    rejected = next(
        i.content for i in prepared.history if isinstance(i.content, ToolCallRejectionContent)
    )
    result = next(i.content for i in prepared.history if isinstance(i.content, ToolResultContent))
    assert result == rejection_result(rejected.call_id)
    assert not prepared.references
    decisions = source.turns[-1].tool_result_view_decisions
    assert len(decisions) == 1
    assert decisions[0].strategy == "inline" and decisions[0].replacement_output is None


@pytest.mark.parametrize("tamper", ["orphan", "success", "output", "call_id", "result_error"])
async def test_fork_v2_requires_fixed_non_effectful_results(tmp_path, tamper):
    _, source = await source_with_rejection(tmp_path)
    snapshot = prepare_fork_snapshot(
        source, request_id="f", through_turn_id=None, policy=ToolResultViewPolicy()
    ).snapshot
    raw = snapshot.model_dump(mode="json")
    result = next(i for i in raw["items"] if i["content"]["kind"] == "tool_result")
    if tamper == "orphan":
        raw["items"].remove(result)
    elif tamper == "success":
        result["content"]["outcome"] = "succeeded"
    elif tamper == "output":
        result["content"]["output"] = {"forged": True}
    elif tamper == "call_id":
        result["content"]["call_id"] = str(uuid4())
    else:
        result["error"] = {
            "code": "forged",
            "message": "非法外层错误",
            "category": "tool",
            "retryable": False,
        }
    with pytest.raises(ValidationError):
        ThreadForkSnapshotV2.model_validate(raw)
