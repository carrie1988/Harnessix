"""工具网关的两层（ADR 0207）：层按来源决定，两层互不依赖。"""

from __future__ import annotations

import pytest

from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.tool_gateway import ToolGateway
from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass
from harnessix.models.scripted import FakeProvider, ScriptedProvider
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import ToolResultContent, TurnStatus
from tests.agent.helpers import RecordingTools, answer, tool_step


class DuplicateGoverned:
    """只登记一个与直接层同名工具的受管层；构造阶段就应被拒绝，不会被调用。"""

    def __init__(self, definitions):
        self._definitions = definitions

    def definitions(self):
        return self._definitions


def test_without_gateway_the_runtime_has_no_host_tools(tmp_path):
    runtime = AgentRuntime(SQLiteSessionStore(tmp_path / "s.db"), FakeProvider())

    assert runtime.tools == ToolGateway()
    assert runtime._collaborators.services.catalog.definitions == {}


def test_a_tool_name_belongs_to_only_one_tier(tmp_path):
    direct = RecordingTools()

    with pytest.raises(KernelError) as error:
        AgentRuntime(
            SQLiteSessionStore(tmp_path / "s.db"),
            FakeProvider(),
            ToolGateway(direct=direct, governed=DuplicateGoverned(direct.definitions())),
        )

    assert error.value.code == "duplicate_tool"


async def test_direct_tier_reads_run_without_a_governed_tier(tmp_path):
    tools = RecordingTools()
    gateway = ToolGateway(direct=tools)
    async with AgentRuntime(
        SQLiteSessionStore(tmp_path / "s.db"),
        ScriptedProvider([tool_step("test.read"), answer()]),
        gateway,
    ) as runtime:
        assert runtime.tools is gateway
        thread = await runtime.create_thread(str(tmp_path))
        turn = await runtime.run_turn(thread.thread_id, "读取", request_id="direct")

    assert turn.status is TurnStatus.COMPLETED
    assert len(tools.calls) == 1


async def test_direct_tier_never_executes_a_tool_with_side_effects(tmp_path):
    tools = RecordingTools(effect=EffectClass.IDEMPOTENT_WRITE)
    async with AgentRuntime(
        SQLiteSessionStore(tmp_path / "s.db"),
        ScriptedProvider([tool_step("test.read"), answer()]),
        ToolGateway(direct=tools),
    ) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
        turn = await runtime.run_turn(thread.thread_id, "写入", request_id="write")

    assert tools.calls == []
    results = [item.content for item in turn.items if isinstance(item.content, ToolResultContent)]
    assert results and all(result.outcome == "failed" for result in results)
