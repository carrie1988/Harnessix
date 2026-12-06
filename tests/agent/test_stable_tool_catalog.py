"""稳定工具目录：线上目录整轮不变，本步可执行集仍由视图决定；越权调用被拒绝且不执行。"""

from __future__ import annotations

import pytest

from harnessix.agent.ports import ModelToolSelection
from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.tool_gateway import ToolGateway
from harnessix.domain.models import ToolDescriptor
from harnessix.models._chat_mapping import build_request
from harnessix.models.config import OpenAIChatConfig
from harnessix.models.contracts import (
    ModelRequest,
    ResponseCompleted,
    ResponseStarted,
    ToolCallCompleted,
)
from harnessix.models.scripted import ScriptedProvider
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import ToolCallContent, ToolCallRejectionContent, TurnStatus
from tests.agent.helpers import RecordingTools, answer
from tests.contracts.provider import model_request


class TwoTools(RecordingTools):
    def definitions(self):
        (base,) = super().definitions()
        return (
            base,
            ToolDescriptor(**{**base.model_dump(), "name": "test.other"}),
        )


class OnlyFirst:
    """模拟阶段收窄：本步只允许test.read。"""

    def select(self, turn, definitions):
        return ModelToolSelection(tuple(d for d in definitions if d.name == "test.read"))


class RecordingProvider(ScriptedProvider):
    def __init__(self, steps):
        super().__init__(steps)
        self.seen = []

    def stream(self, request, cancel):
        self.seen.append(request)
        return super().stream(request, cancel)


def call(tool):
    return [
        ResponseStarted(response_id="r"),
        ToolCallCompleted(call_id="c", tool=tool, arguments={}),
        ResponseCompleted(finish_reason="tool_calls"),
    ]


async def test_out_of_phase_calls_are_rejected_and_the_wire_lists_callable_tools(tmp_path):
    tools = TwoTools()
    provider = RecordingProvider([call("test.other"), answer()])
    async with AgentRuntime(
        SQLiteSessionStore(tmp_path / "s.db"),
        provider,
        ToolGateway(direct=tools),
        model_tool_view=OnlyFirst(),
    ) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
        turn = await runtime.run_turn(thread.thread_id, "任务", request_id="s")
    assert turn.status is TurnStatus.COMPLETED
    first = provider.seen[0]
    assert [t.name for t in first.tools] == ["test.read"]
    assert [t.name for t in first.wire_tools] == ["test.read"]
    # 越权调用不执行。
    assert tools.calls == []
    assert any(isinstance(i.content, ToolCallRejectionContent) for i in turn.items)
    assert not any(isinstance(i.content, ToolCallContent) for i in turn.items)


def test_mapping_sends_the_catalog_but_lists_only_callable_tools():
    base = model_request(with_tools=True)
    (tool,) = base.tools
    other = ToolDescriptor(**{**tool.model_dump(), "name": "test.other"})
    request = base.model_copy(update={"catalog_tools": (tool, other)})
    request = ModelRequest.model_validate(request.model_dump())
    body, names = build_request(request, OpenAIChatConfig(model="m"))
    assert sorted(names.values()) == ["test.other", tool.name]
    assert len(body["tools"]) == 2
    note = next(
        (
            m["content"]
            for m in body["messages"]
            if "Current request tool catalog" in str(m["content"])
        ),
        "",
    )
    if note:
        other_alias = next(a for a, n in names.items() if n == "test.other")
        assert other_alias not in note


def test_executable_tools_must_belong_to_the_catalog():
    base = model_request(with_tools=True)
    with pytest.raises(ValueError):
        ModelRequest.model_validate({**base.model_dump(), "catalog_tools": ()})


def test_catalog_note_lists_only_the_callable_aliases():
    from harnessix.models._history import callable_aliases as _callable_aliases

    base = model_request(with_tools=True)
    (tool,) = base.tools
    other = ToolDescriptor(**{**tool.model_dump(), "name": "test.other"})
    request = base.model_copy(update={"catalog_tools": (tool, other)})
    _, names = build_request(request, OpenAIChatConfig(model="m"))
    callable_aliases = _callable_aliases(request, names)
    assert [names[a] for a in callable_aliases] == [tool.name]


class ForcedFirst:
    """模拟强制阶段：调用test.read之前本步只允许且必须调用它，之后开放目录。"""

    def select(self, turn, definitions):
        if any(
            isinstance(i.content, ToolCallContent) and i.content.tool == "test.read"
            for i in turn.items
        ):
            return ModelToolSelection(definitions)
        tools = tuple(d for d in definitions if d.name == "test.read")
        return ModelToolSelection(tools, "required", "test.read")


async def test_forced_choice_violation_fails_the_turn_without_execution(tmp_path):
    """强制选择某个工具时模型调用了其他工具：整Turn以Provider输出无效失败，越权调用不执行。"""
    tools = TwoTools()
    provider = RecordingProvider([call("test.other"), call("test.read"), answer()])
    async with AgentRuntime(
        SQLiteSessionStore(tmp_path / "s.db"),
        provider,
        ToolGateway(direct=tools),
        model_tool_view=ForcedFirst(),
    ) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
        turn = await runtime.run_turn(thread.thread_id, "任务", request_id="f")
    assert tools.calls == []
    assert turn.status is TurnStatus.FAILED
    assert turn.error is not None and turn.error.code == "invalid_provider_output"


async def test_malformed_argument_rejection_lets_the_model_resend(tmp_path):
    """d7：参数JSON畸形使整Turn失败（2/25空补丁）；改为只拒绝本次调用，模型重发后继续。"""
    from harnessix.models.contracts import ToolCallRejected

    malformed = [
        ResponseStarted(response_id="r0"),
        ToolCallRejected(call_id="bad", reason="invalid_arguments_json", argument_chars=12),
        ResponseCompleted(finish_reason="tool_calls"),
    ]
    tools = RecordingTools()
    provider = RecordingProvider([malformed, call("test.read"), answer()])
    async with AgentRuntime(
        SQLiteSessionStore(tmp_path / "s.db"), provider, ToolGateway(direct=tools)
    ) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
        turn = await runtime.run_turn(thread.thread_id, "任务", request_id="m")
    assert turn.status is TurnStatus.COMPLETED
    (rejection,) = [
        i.content for i in turn.items if isinstance(i.content, ToolCallRejectionContent)
    ]
    assert rejection.reason == "invalid_arguments_json"
    assert [c.tool for c in tools.calls] == ["test.read"]
