"""较早的上下文按期清理，会话仍能继续，对话记录不受影响。"""

from uuid import UUID

import pytest
from agentweft.testing.models import call_tool

from harnessix.app_server.service import AgentServiceError
from harnessix.protocol.contracts import ThreadForkParams
from harnessix.protocol.tool_names import UNDO
from tests.host.sessions import Session

_CHECKPOINTS = (
    "SELECT count(DISTINCT c.thread_id) AS kept FROM agentweft_checkpoint.checkpoints c"
    " JOIN harnessix.turns t ON t.run_id::text = c.thread_id"
)


async def _age(session: Session, days: int) -> None:
    """让已有的各轮看起来是几天前结束的。"""
    database = session.service.store.database
    past = "clock_timestamp() - make_interval(days => %s)"
    await database.call(f"UPDATE agentweft.runs SET finished_at = {past}", days)
    await database.call(f"UPDATE harnessix.turns SET created_at = {past}", days)


async def _fork(session: Session, turn_id: UUID, name: str) -> Session:
    params = ThreadForkParams(
        source_thread_id=session.thread_id, request_id=name, through_turn_id=turn_id
    )
    forked = (await session.service.fork_thread(params)).thread
    return Session(session.service, forked.thread_id)


async def _kept(session: Session) -> int:
    """仍保存着上下文的轮数。"""
    return (await session.service.store.database.call(_CHECKPOINTS))[0]["kept"]


async def test_old_contexts_are_dropped_and_the_session_goes_on(opened, model) -> None:
    model.steps = ["一", "二", "三", "四", "五"]
    async with opened() as before:
        first, second, third = [await before.ask(text) for text in ("甲", "乙", "丙")]
        # 从第二轮分出的会话还要用到它的上下文。
        branch = await _fork(before, second.turn_id, "kept")
        await _age(before, days=8)
    async with opened(thread_id=before.thread_id) as after:
        assert await _kept(after) == 2
        with pytest.raises(AgentServiceError) as refused:
            await _fork(after, first.turn_id, "too-late")
        assert refused.value.code == "turn_context_expired"
        assert (await _fork(after, third.turn_id, "latest")).thread_id != after.thread_id

        for session, prompt in ((after, "丁"), (Session(after.service, branch.thread_id), "戊")):
            assert (await session.ask(prompt)).status == "completed"
            asked = str(model.requests[-1].messages)
            assert "甲" in asked and ("丙" in asked) is (prompt == "丁")
        said = [item.content.text for item in after.items("user_message")]
        assert said == ["甲", "乙", "丙", "丁"]


async def test_recent_contexts_are_kept(opened, model) -> None:
    model.steps = ["一", "二"]
    async with opened() as before:
        first = await before.ask("甲")
        await before.ask("乙")
        await _age(before, days=6)
    async with opened(thread_id=before.thread_id) as after:
        assert await _kept(after) == 2
        assert await _fork(after, first.turn_id, "in-time")


async def test_old_edits_can_no_longer_be_undone(opened, model, workspace) -> None:
    path = str(workspace / "a.txt")
    model.steps = [call_tool("write_file", file_path=path, content="新"), "写好了"]
    async with opened() as before:
        turn = await before.start("写文件")
        await before.decide(turn, await before.approval(), "approved")
        await before.finished(turn)
        await _age(before, days=8)
    model.steps = [call_tool(UNDO, file_path=path), "没有可以撤销的修改"]
    async with opened(thread_id=before.thread_id) as after:
        assert (await after.ask("撤销")).status == "completed"
        (result,) = [item.content for item in after.items("tool_result")][-1:]
    assert result.outcome == "failed" and (workspace / "a.txt").read_text(encoding="utf-8") == "新"
