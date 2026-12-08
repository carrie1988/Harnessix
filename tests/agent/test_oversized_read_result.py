"""只读结果超过单个工具结果上限时只让那一次调用失败，本轮与同批调用照常继续（ADR 0213）。

0.10.0b65：结果超过上限时整轮以tool_output_too_large失败，例如正文大于上限的Skill。
带效果的调用的结果超过上限仍失败关闭；上限小到连替代说明都放不下时，提交前的核对同样失败关闭。
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.tool_gateway import ToolGateway
from harnessix.agent.tool_result_protection import (
    OVERSIZED_RESULT_FEEDBACK,
    fit_tool_result,
    validate_tool_result,
)
from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass
from harnessix.models.scripted import ScriptedProvider
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import Budget, ToolCallContent, ToolResultContent, TurnStatus
from harnessix.tools.runtime import CodingToolRuntime
from tests.agent.helpers import answer
from tests.agent.test_tool_result_protection_limit import model_text, tool_calls
from tests.artifacts.helpers import results

# 单个工具结果的上限：放得下小文件的读取结果与替代说明，放不下大文件的读取结果。
LIMIT = 2_000


async def test_an_oversized_read_fails_only_that_call_and_the_turn_goes_on(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "big.txt").write_text("".join(f"line-{n:04d}\n" for n in range(400)), "utf-8")
    (root / "notes.txt").write_text("hello\n", encoding="utf-8")
    store = SQLiteSessionStore(tmp_path / "session.db")
    provider = ScriptedProvider(
        [
            tool_calls(
                ("big", "read_file", {"path": "big.txt"}),
                ("small", "read_file", {"path": "notes.txt"}),
            ),
            answer("文件太大，已告诉用户"),
        ]
    )
    async with CodingToolRuntime(root) as tools:
        async with AgentRuntime(store, provider, ToolGateway(direct=tools)) as runtime:
            thread = await runtime.create_thread(str(tools.workspace_root))
            turn = await runtime.run_turn(
                thread.thread_id, "读文件", request_id="big", budget=Budget(max_output_chars=LIMIT)
            )

    assert turn.status is TurnStatus.COMPLETED, turn.error
    big, small = results(turn)
    assert big.outcome == "failed" and big.output is None
    assert big.error is not None and big.error.code == "tool_output_too_large"
    assert big.error.message == OVERSIZED_RESULT_FEEDBACK.format(limit=LIMIT)
    assert "line-0001" not in turn.model_dump_json()
    assert OVERSIZED_RESULT_FEEDBACK.format(limit=LIMIT) in model_text(big)
    assert small.outcome == "succeeded"
    assert len(provider.requests) == 2


@pytest.mark.parametrize(
    "effect_class",
    [EffectClass.IDEMPOTENT_WRITE, EffectClass.NON_IDEMPOTENT_WRITE, EffectClass.DESTRUCTIVE],
)
def test_an_oversized_result_of_a_call_with_effects_still_fails_closed(
    effect_class: EffectClass,
) -> None:
    call = ToolCallContent(
        call_id=uuid4(),
        provider_call_id="write",
        tool="write",
        tool_version="1",
        effect_class=effect_class,
    )
    oversized = ToolResultContent(call_id=call.call_id, outcome="succeeded", output="x" * LIMIT)

    with pytest.raises(KernelError) as error:
        fit_tool_result(oversized, call, LIMIT)

    assert error.value.code == "tool_output_too_large"


def test_a_limit_too_small_for_the_feedback_fails_when_the_result_is_recorded() -> None:
    call = ToolCallContent(
        call_id=uuid4(),
        provider_call_id="read",
        tool="read_file",
        tool_version="1",
        effect_class=EffectClass.READ_ONLY,
    )
    oversized = ToolResultContent(call_id=call.call_id, outcome="succeeded", output="x" * 400)

    replacement = fit_tool_result(oversized, call, 300)

    assert replacement.error is not None and replacement.error.code == "tool_output_too_large"
    with pytest.raises(KernelError) as error:
        validate_tool_result(replacement, call, 300)
    assert error.value.code == "tool_output_too_large"
