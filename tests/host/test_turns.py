"""一轮对话从提交到结束的完整过程。"""

import asyncio
import base64
import json
from dataclasses import replace
from itertools import pairwise
from uuid import uuid4

import pytest
from agentweft.contracts import AgentWeftError, ErrorCode, ModelReply, Phase, ToolCallRequest
from agentweft.testing.models import ScriptedModel, call_tool
from langchain_core.tools import StructuredTool

from harnessix.app_server.service import AgentServiceError
from harnessix.coding.tools import McpTools
from harnessix.protocol.contracts import (
    ArtifactReadParams,
    PublicBudget,
    ThreadArchiveParams,
    ThreadForkParams,
    TurnResumeParams,
    TurnRetryParams,
    TurnStartParams,
    TurnSteerParams,
)
from harnessix.protocol.wrap_up import WRAP_UP_PROMPT, WRAP_UP_STEER
from tests.host.sessions import Session

_LIMITS = {
    "max_steps": 100,
    "max_tokens": 1_000_000,
    "timeout_seconds": 60,
    "max_output_chars": 10_000,
    "max_tool_calls_per_step": 8,
}


def direct(boundary, cwd, command):
    """不加限制的“沙箱”，使命令不需要审批。"""
    return command


class GatedModel:
    """开始回复前等待放行的模型，用来在模型调用期间操作。"""

    def __init__(self, model) -> None:
        self.model = model
        self.called = asyncio.Event()
        self.gate = asyncio.Event()

    async def complete(self, request):
        self.called.set()
        await self.gate.wait()
        return await self.model.complete(request)


async def test_plain_reply(session, model) -> None:
    model.steps = ["你好，有什么可以帮忙？"]
    turn = await session.ask("你好")
    assert turn.status == "completed", turn
    assert (turn.usage.total_tokens, turn.model_steps) == (15, 1)
    assert [item.content.text for item in session.items("assistant_message")] == [
        "你好，有什么可以帮忙？"
    ]
    assert await session.history() == session.events


async def test_context_continues(session, model) -> None:
    model.steps = ["记住了", "是 42"]
    await session.ask("记住数字 42")
    await session.ask("数字是多少")
    text = str(model.requests[-1].messages)
    assert "记住数字 42" in text and "记住了" in text


async def test_requests_only_grow_at_the_end(opened, model, workspace) -> None:
    """前面的内容不变，模型服务才能复用缓存，否则每一步都要重新处理整段历史。"""
    (workspace / "a.txt").write_text("甲", encoding="utf-8")
    read = call_tool("read_file", file_path=str(workspace / "a.txt"))
    model.steps = [read, call_tool("execute", command="echo 1"), "是甲", read, "还是甲"]
    async with opened(confine=direct, trusted=True) as session:
        await session.ask("读文件")
        await session.ask("再读一次")
    for earlier, later in pairwise(model.requests):
        assert later.messages[: len(earlier.messages)] == earlier.messages
        assert later.tools == earlier.tools


async def test_edit_needs_approval(session, model, workspace) -> None:
    path = workspace / "a.txt"
    model.steps = [call_tool("write_file", file_path=str(path), content="内容\n"), "写好了"]
    turn = await session.start("写 a.txt")
    request = await session.approval()
    assert not path.exists()
    assert (await session.view(turn.turn_id)).status == "waiting_approval"
    await session.decide(turn, request, "approved")
    # 重复发送同一个决定没有影响，改变决定则报错。
    await session.decide(turn, request, "approved")
    with pytest.raises(AgentServiceError) as refused:
        await session.decide(turn, request, "rejected")
    assert refused.value.code == "approval_closed"
    turn = await session.finished(turn)
    assert turn.status == "completed", turn
    assert path.read_text(encoding="utf-8") == "内容\n"
    assert [item.content.outcome for item in session.items("tool_result")] == ["succeeded"]


async def test_relative_paths_start_from_the_workspace(session, model, workspace) -> None:
    (workspace / "src").mkdir()
    (workspace / "src/a.txt").write_text("甲\n", encoding="utf-8")
    model.steps = [
        call_tool("ls", path="src"),
        call_tool("read_file", file_path="src/a.txt"),
        call_tool("edit_file", file_path="./src/a.txt", old_string="甲", new_string="乙"),
        call_tool("grep", pattern="乙", path="src"),
        "改好了",
    ]
    turn = await session.start("把甲改成乙")
    await session.decide(turn, await session.approval(), "approved")
    assert (await session.finished(turn)).status == "completed"
    results = [item.content for item in session.items("tool_result")]
    assert [result.error for result in results] == [None] * 4
    for listed in (results[0], results[3]):
        # `ls` 的结果是列表的文字形式，其中的反斜杠写成两个。
        assert str(workspace / "src/a.txt") in str(listed.output).replace("\\\\", "\\")
    assert (workspace / "src/a.txt").read_text(encoding="utf-8") == "乙\n"


@pytest.mark.parametrize("path", ["../secret.txt", "~/secret.txt"])
async def test_relative_paths_cannot_leave_the_workspace(session, model, workspace, path) -> None:
    (workspace.parent / "secret.txt").write_text("机密", encoding="utf-8")
    model.steps = [call_tool("read_file", file_path=path), "读不到"]
    await session.ask("读文件")
    result = session.items("tool_result")[0].content
    assert result.outcome == "failed" and "机密" not in str(result.output)


async def test_rejected_edit_is_not_written(session, model, workspace) -> None:
    path = workspace / "a.txt"
    model.steps = [call_tool("write_file", file_path=str(path), content="内容"), "好的"]
    turn = await session.start("写 a.txt")
    await session.decide(turn, await session.approval(), "rejected", "先不要写")
    assert (await session.finished(turn)).status == "completed"
    assert not path.exists()
    assert "先不要写" in str(model.requests[-1].messages)
    (result,) = session.items("tool_result")
    assert (result.status, result.content.error.code) == ("failed", "approval_rejected")


async def _approve_all(session: Session, prompt: str, count: int) -> list[str]:
    """执行一轮并批准前几个审批，返回各次审批显示的差异。"""
    turn, diffs = await session.start(prompt), []
    for _ in range(count):
        request = await session.approval()
        params = ArtifactReadParams(
            thread_id=session.thread_id, artifact_id=request.content.diff_artifact.artifact_id
        )
        records = (await session.service.read_artifact(params)).text.splitlines()
        diffs.append("".join(json.loads(record).get("text", "") for record in records))
        await session.decide(turn, request, "approved")
    assert (await session.finished(turn)).status == "completed"
    return diffs


async def test_edits_can_be_undone_one_by_one(session, model, workspace) -> None:
    path = workspace / "a.txt"
    model.steps = [
        call_tool("write_file", file_path=str(path), content="一\n"),
        call_tool("edit_file", file_path=str(path), old_string="一", new_string="二"),
        "改好了",
        call_tool("undo_edit", file_path="a.txt"),
        "撤销了一次",
        call_tool("undo_edit", file_path=str(path)),
        call_tool("undo_edit", file_path=str(path)),
        "都撤销了",
    ]
    await _approve_all(session, "写 a.txt 再改一次", 2)
    (diff,) = await _approve_all(session, "撤销", 1)
    assert "-二\n+一\n" in diff
    assert path.read_text(encoding="utf-8") == "一\n"
    (diff,) = await _approve_all(session, "再撤销", 1)
    assert "+++ /dev/null" in diff
    assert not path.exists()
    last = session.items("tool_result")[-1].content
    assert last.outcome == "failed" and "已经全部撤销" in last.error.message


async def test_a_file_changed_since_the_edit_is_not_undone(session, model, workspace) -> None:
    path, other = workspace / "a.txt", workspace / "b.txt"
    other.write_text("用户的内容", encoding="utf-8")
    model.steps = [
        call_tool("write_file", file_path=str(path), content="一"),
        "写好了",
        call_tool("undo_edit", file_path=str(path)),
        call_tool("undo_edit", file_path=str(other)),
        "不能撤销",
    ]
    await _approve_all(session, "写 a.txt", 1)
    path.write_text("用户又改了", encoding="utf-8")
    await _approve_all(session, "撤销", 0)
    assert (path.read_text(encoding="utf-8"), other.read_text(encoding="utf-8")) == (
        "用户又改了",
        "用户的内容",
    )
    changed, untouched = (item.content.error for item in session.items("tool_result")[-2:])
    assert "又有变化" in changed.message and "没有用文件工具修改过" in untouched.message


async def test_diff_can_be_read_in_pages(session, model, workspace) -> None:
    text = "".join(f"第 {n} 行 {'x' * 60}\n" for n in range(1000))
    model.steps = [
        call_tool("write_file", file_path=str(workspace / "a.txt"), content=text),
        "好",
    ]
    turn = await session.start("写 a.txt")
    reference = (await session.approval()).content.diff_artifact
    pages, offset = [], 0
    while offset is not None:
        params = ArtifactReadParams(
            thread_id=session.thread_id,
            artifact_id=reference.artifact_id,
            offset=offset,
        )
        page = await session.service.read_artifact(params)
        assert page.artifact == reference
        pages.append(page.text)
        offset = page.next_offset
    records = [json.loads(line) for line in "".join(pages).splitlines()]
    assert len(pages) > 1 and len(records) == reference.records
    assert records[0]["entry"] == {"kind": "added", "path": "a.txt"}
    assert "第 999 行" in "".join(record.get("text", "") for record in records)
    await session.cancel(turn)


async def test_command_runs_in_sandbox(opened, model, workspace) -> None:
    model.steps = [call_tool("execute", command="echo hi > made.txt; echo done; exit 3"), "好"]
    async with opened(confine=direct, trusted=True) as session:
        turn = await session.ask("执行")
    assert turn.status == "completed", turn
    assert (workspace / "made.txt").read_text(encoding="utf-8") == "hi\n"
    (result,) = session.items("tool_result")
    assert result.content.output["returncode"] == 3
    assert "done" in result.content.output["output"]
    assert (result.status, result.content.outcome) == ("failed", "failed")
    assert result.content.error.code == "process_nonzero_exit"


async def test_plan_is_published(opened, model) -> None:
    todos = [
        {"content": "读代码", "status": "completed"},
        {"content": "改代码", "status": "in_progress"},
    ]
    model.steps = [call_tool("write_todos", todos=todos), "好"]
    async with opened() as session:
        await session.ask("分两步做")
    (plan,) = session.items("plan")
    steps = [(step.description, step.status) for step in plan.content.steps]
    assert steps == [("读代码", "completed"), ("改代码", "in_progress")]


async def test_steering_reaches_the_model(opened, model) -> None:
    gated = GatedModel(model)
    model.steps = ["第一次回复", "改用 Rust 了"]
    async with opened(model=gated) as session:
        turn = await session.start("写一个程序")
        await gated.called.wait()
        await session.steer(turn, "改用 Rust")
        gated.gate.set()
        turn = await session.finished(turn)
        with pytest.raises(AgentServiceError) as refused:
            await session.steer(turn, "再改")
    assert refused.value.code == "steering_closed"
    assert turn.status == "completed", turn
    assert [item.content.text for item in session.items("user_message")] == [
        "写一个程序",
        "改用 Rust",
    ]
    assert "改用 Rust" in str(model.requests[-1].messages)


async def test_steering_is_shown_before_the_model_reads_it(session, model, workspace) -> None:
    """等待审批或执行命令时，模型不会很快读到说明，但用户要立即看到自己说的话。"""
    path = str(workspace / "a.txt")
    model.steps = [call_tool("write_file", file_path=path, content="内容"), "改好了"]
    turn = await session.start("写 a.txt")
    asked = await session.approval()
    await session.steer(turn, "写完就停")
    await session.until(
        lambda event: (
            event.data.type == "item_finished"
            and getattr(event.data.item.content, "text", None) == "写完就停"
        )
    )
    assert len(model.requests) == 1
    await session.decide(turn, asked, "approved")
    assert (await session.finished(turn)).status == "completed"
    # 模型读到说明时不会再写一次。
    said = [item.content.text for item in session.items("user_message")]
    assert said == ["写 a.txt", "写完就停"]
    assert "写完就停" in str(model.requests[-1].messages)


@pytest.mark.parametrize("asked_at", ["开头", "途中"])
async def test_nothing_new_starts_after_the_user_asks_to_wrap_up(
    opened, model, workspace, asked_at
) -> None:
    """要求收尾时模型往往正在生成下一步：其中的修改与命令不再执行，之后也不提供工具。"""
    (workspace / "a.txt").write_text("甲", encoding="utf-8")
    gated = GatedModel(model)
    calls = [
        call_tool("read_file", file_path=str(workspace / "a.txt")).tool_calls[0],
        call_tool("execute", command="touch ran").tool_calls[0],
        call_tool("write_file", file_path=str(workspace / "b.txt"), content="乙").tool_calls[0],
    ]
    model.steps = [replace(ModelReply("", (), 10, 5), tool_calls=tuple(calls)), "总结"]
    async with opened(model=gated, confine=direct, trusted=True) as session:
        turn = await session.start(WRAP_UP_PROMPT if asked_at == "开头" else "检查并修改")
        await gated.called.wait()
        if asked_at == "途中":
            await session.steer(turn, WRAP_UP_STEER)
        gated.gate.set()
        turn = await session.finished(turn)
    assert turn.status == "completed", turn
    tools = {item.content.call_id: item.content.tool for item in session.items("tool_call")}
    errors = {
        tools[item.content.call_id]: item.content.error and item.content.error.code
        for item in session.items("tool_result")
    }
    refused = "tool_wrap_up_requested"
    assert errors == {"read_file": None, "execute": refused, "write_file": refused}
    assert session.items("approval_request") == []
    assert not (workspace / "ran").exists() and not (workspace / "b.txt").exists()
    offered = [bool(request.tools) for request in model.requests]
    assert offered == [asked_at == "途中", False]


async def test_cancel_while_waiting_for_approval(session, model, workspace) -> None:
    path = str(workspace / "a.txt")
    model.steps = [call_tool("write_file", file_path=path, content="内容")]
    turn = await session.start("写 a.txt")
    await session.approval()
    await session.cancel(turn)
    assert (await session.finished(turn)).status == "cancelled"
    assert [item.content.outcome for item in session.items("tool_result")] == ["cancelled"]


async def test_a_cancelled_mcp_call_may_have_happened(opened, model) -> None:
    called = asyncio.Event()

    async def send(text: str) -> str:
        """发送一条消息。"""
        called.set()
        await asyncio.sleep(60)
        return text

    tool = StructuredTool.from_function(coroutine=send, name="chat_send")
    model.steps = [call_tool("chat_send", text="发布完成")]
    async with opened(mcp=McpTools([tool])) as session:
        turn = await session.start("通知大家")
        await session.decide(turn, await session.approval(), "approved")
        await asyncio.wait_for(called.wait(), 10)
        await session.cancel(turn)
        assert (await session.finished(turn)).status == "cancelled"
        (result,) = session.items("tool_result")
    assert (result.content.outcome, result.content.error.code) == ("unknown", "unknown")


async def test_cancel_during_model_call(opened, model) -> None:
    gated = GatedModel(model)
    async with opened(model=gated) as session:
        turn = await session.start("写一个程序")
        await gated.called.wait()
        await session.cancel(turn)
        assert (await session.finished(turn)).status == "cancelled"
        gated.gate.set()
        model.steps = ["好的"]
        assert (await session.ask("继续")).status == "completed"


@pytest.mark.parametrize(
    ("limits", "code"),
    [
        ({"max_steps": 2}, "budget_exceeded"),
        ({"max_tokens": 20}, "budget_exceeded"),
        ({"timeout_seconds": 1}, "time_budget_exceeded"),
    ],
)
async def test_limits(opened, model, limits, code) -> None:
    command = "sleep 0.4"
    model.steps = [call_tool("execute", command=command) for _ in range(9)]
    async with opened(confine=direct, trusted=True) as session:
        turn = await session.ask("一直执行", budget=PublicBudget(**(_LIMITS | limits)))
    assert (turn.status, turn.error.code) == ("failed", code)
    assert len(model.steps) >= 5


async def test_too_many_calls_in_one_reply(opened, model) -> None:
    calls = tuple(ToolCallRequest(f"c{n}", "execute", '{"command": "true"}') for n in range(2))
    model.steps = [ModelReply(tool_calls=calls)]
    async with opened(confine=direct, trusted=True) as session:
        budget = PublicBudget(**(_LIMITS | {"max_tool_calls_per_step": 1}))
        turn = await session.ask("执行", budget=budget)
    assert (turn.status, turn.error.code) == ("failed", "budget_exceeded")


async def test_model_failure_is_reported_and_can_be_retried(session, model) -> None:
    broken = AgentWeftError(ErrorCode.UPSTREAM_REJECTED, "密钥无效", phase=Phase.RESULT)
    broken.upstream_status = 401
    model.steps = [broken, "这次成功了"]
    failed = await session.ask("你好")
    assert (failed.status, failed.error.code) == ("failed", "provider_authentication")
    params = TurnRetryParams(
        thread_id=session.thread_id, request_id=uuid4().hex, source_turn_id=failed.turn_id
    )
    retried = (await session.service.retry_turn(params)).turn
    assert retried.retry_of_turn_id == failed.turn_id
    assert (await session.finished(retried)).status == "completed"
    assert "你好" in str(model.requests[-1].messages)


async def test_a_broken_service_is_not_blamed_on_the_network(session, model) -> None:
    broken = AgentWeftError(ErrorCode.UPSTREAM_UNAVAILABLE, "服务故障", phase=Phase.RESULT)
    broken.upstream_status = 500
    model.steps = [broken]
    failed = await session.ask("你好")
    assert (failed.status, failed.error.code) == ("failed", "provider_internal")


async def test_a_fallback_model_takes_over(opened, model) -> None:
    down = AgentWeftError(ErrorCode.UPSTREAM_UNAVAILABLE, "没有回应", phase=Phase.UPSTREAM)
    model.steps = [down]
    async with opened(fallback=ScriptedModel("备用模型的回复")) as session:
        assert (await session.ask("你好")).status == "completed"
    assert [item.content.text for item in session.items("assistant_message")] == ["备用模型的回复"]


async def test_no_other_model_continues_a_reply_already_shown(opened, model) -> None:
    """换模型重新回答，用户会看到两份不同的内容。"""
    broken = AgentWeftError(ErrorCode.UPSTREAM_UNAVAILABLE, "中途断开", phase=Phase.RESULT)
    model.steps = [broken]
    spare = ScriptedModel("不应出现")
    async with opened(fallback=spare) as session:
        assert (await session.ask("你好")).status == "failed"
    assert not spare.requests


async def test_waiting_approval_survives_restart(opened, model, workspace) -> None:
    path = workspace / "a.txt"
    model.steps = [call_tool("write_file", file_path=str(path), content="内容"), "写好了"]
    async with opened() as before:
        turn = await before.start("写 a.txt")
        asked = await before.approval()
    async with opened(thread_id=before.thread_id) as after:
        after.events = before.events
        again = await after.approval()
        assert again == asked
        await after.decide(turn, again, "approved")
        turn = await after.finished(turn)
    assert turn.status == "completed", turn
    assert path.read_text(encoding="utf-8") == "内容"
    assert [item.content.outcome for item in after.items("tool_result")] == ["succeeded"]


async def test_an_approval_can_be_answered_right_after_restart(opened, model, workspace) -> None:
    """任务还没有恢复执行时收到决定，不能当成审批不存在。"""
    path = workspace / "a.txt"
    model.steps = [call_tool("write_file", file_path=str(path), content="内容"), "写好了"]
    async with opened() as before:
        turn = await before.start("写 a.txt")
        asked = await before.approval()
    async with opened(thread_id=before.thread_id) as after:
        await after.decide(turn, asked, "approved")
        assert (await after.finished(turn)).status == "completed"
    assert path.read_text(encoding="utf-8") == "内容"


async def test_running_turn_is_cancelled_on_exit(opened, model) -> None:
    gated = GatedModel(model)
    async with opened(model=gated) as before:
        turn = await before.start("你好")
        await gated.called.wait()
    async with opened(thread_id=before.thread_id) as after:
        assert (await after.view(turn.turn_id)).status == "cancelled"


async def test_requests_are_idempotent(session, model) -> None:
    model.steps = ["好"]
    params = TurnStartParams(thread_id=session.thread_id, request_id="r1", prompt="你好")
    first = await session.service.start_turn(params)
    await session.finished(first.turn)
    second = await session.service.start_turn(params)
    assert second.turn.turn_id == first.turn.turn_id
    with pytest.raises(AgentServiceError) as refused:
        await session.service.start_turn(params.model_copy(update={"prompt": "再见"}))
    assert refused.value.code == "idempotency_conflict"


async def test_fork_and_archive(session, model) -> None:
    model.steps = ["一", "二", "分叉后的回复"]
    first = await session.ask("第一句")
    await session.ask("第二句")
    params = ThreadForkParams(
        source_thread_id=session.thread_id, request_id="f", through_turn_id=first.turn_id
    )
    forked = (await session.service.fork_thread(params)).thread
    assert (forked.turn_count, forked.forked_from_thread_id) == (1, session.thread_id)
    branch = Session(session.service, forked.thread_id)
    assert (await branch.ask("第三句")).status == "completed"
    asked = str(model.requests[-1].messages)
    assert "第一句" in asked and "第二句" not in asked
    assert [item.content.text for item in branch.items("user_message")] == ["第一句", "第三句"]
    archive = ThreadArchiveParams(thread_id=session.thread_id, request_id="a", reason="完成")
    archived = (await session.service.archive_thread(archive)).thread
    assert archived.archive.reason == "完成"
    assert (await session.history())[-1].data.type == "thread_archived"
    with pytest.raises(AgentServiceError) as refused:
        await session.start("还能说吗")
    assert refused.value.code == "thread_archived"


async def test_requests_that_no_longer_apply_are_refused(opened, model, workspace) -> None:
    write = call_tool("write_file", file_path=str(workspace / "a.txt"), content="一")
    model.steps = [write, "好"]
    refused: dict[str, str] = {}

    async def refuse(name: str, request) -> None:
        with pytest.raises(AgentServiceError) as error:
            await request
        refused[name] = error.value.code

    async with opened() as session:
        service, thread_id = session.service, session.thread_id
        turn = await session.start("写 a.txt")
        await session.approval()
        archive = ThreadArchiveParams(thread_id=thread_id, request_id="a", reason="完成")
        fork = ThreadForkParams(source_thread_id=thread_id, request_id="f")
        steer = TurnSteerParams(
            thread_id=thread_id, turn_id=turn.turn_id, request_id="s", text="先停一下"
        )
        await service.steer_turn(steer)
        await refuse("start", session.start("再来一轮"))
        await refuse("archive", service.archive_thread(archive))
        await refuse("fork", service.fork_thread(fork))
        await refuse("steer", service.steer_turn(steer.model_copy(update={"text": "别的"})))
        await session.cancel(turn)
        await session.finished(turn)
        resume = TurnResumeParams(thread_id=thread_id, turn_id=turn.turn_id, request_id="r")
        await refuse("resume", service.resume_turn(resume))
        await refuse("closed", session.steer(turn, "晚了"))
        await refuse("turn", service.resume_turn(resume.model_copy(update={"turn_id": uuid4()})))
        await refuse(
            "thread", service.archive_thread(archive.model_copy(update={"thread_id": uuid4()}))
        )
        read = ArtifactReadParams(thread_id=thread_id, artifact_id=uuid4())
        await refuse("artifact", service.read_artifact(read))
        await service.archive_thread(archive)
        await refuse(
            "reason", service.archive_thread(archive.model_copy(update={"reason": "换个原因"}))
        )
    assert refused == {
        "start": "thread_busy",
        "archive": "thread_busy",
        "fork": "thread_busy",
        "steer": "steering_conflict",
        "resume": "turn_not_resumable",
        "closed": "steering_closed",
        "turn": "turn_not_found",
        "thread": "thread_not_found",
        "artifact": "artifact_not_found",
        "reason": "thread_archive_conflict",
    }


async def test_secrets_are_hidden(session, model) -> None:
    model.steps = ["密钥是 sk-very-secret"]
    await session.ask("你好")
    assert "sk-very-secret" not in str(session.events)


async def test_secrets_in_tool_results_reach_neither_the_model_nor_the_record(
    opened, model
) -> None:
    encoded = base64.b64encode(b"sk-very-secret").decode()
    model.steps = [call_tool("execute", command=f"echo '开头 sk-very-secret {encoded}'"), "好"]
    async with opened(confine=direct, trusted=True) as session:
        await session.ask("执行")
    # 密钥是模型自己写在命令里的，只核对结果。
    (result,) = session.items("tool_result")
    assert "开头 [REDACTED] [REDACTED]" in result.content.output["output"]
    received = str([item for item in model.requests[-1].messages if item["role"] == "tool"])
    assert "开头 [REDACTED] [REDACTED]" in received


@pytest.mark.parametrize(
    ("name", "arguments", "hint"),
    [
        ("no_such_tool", "{}", "no_such_tool is not a valid tool"),
        ("run_in_container", '{"command": "ls"}', "现在没有这个工具"),
        ("read_file", '{"file_path": ', "参数不是 JSON 对象，请重新调用"),
        ("read_file", '{"path": "a.txt"}', "file_path"),
    ],
    ids=["unknown-tool", "tool-not-offered", "broken-json", "missing-argument"],
)
async def test_an_invalid_tool_call_is_corrected_by_the_model(
    session, model, name, arguments, hint
) -> None:
    """模型用错工具时，把错误告诉它并继续，不能使整轮失败。"""
    wrong = replace(call_tool(name), tool_calls=(ToolCallRequest("call-1", name, arguments),))
    model.steps = [wrong, "改用别的办法，完成了"]
    turn = await session.ask("读文件")
    assert turn.status == "completed", turn
    assert hint in str(model.requests[-1].messages[2:])


@pytest.mark.parametrize(
    ("reply", "hint"),
    [
        ("", "had no text and no tool call"),
        ('<tool_call>\n{"name": "ls", "arguments": {}}\n</tool_call>', "written as text"),
        (replace(ModelReply("写到一半", (), 10, 5), finish_reason="length"), "was cut off"),
        ("接下来运行测试。", "announced a next step"),
    ],
    ids=["empty", "call-as-text", "truncated", "announced"],
)
async def test_an_unfinished_reply_does_not_end_the_turn(session, model, reply, hint) -> None:
    model.steps = [reply, "全部完成"]
    turn = await session.ask("修复问题")
    assert (turn.status, turn.model_steps) == ("completed", 2), turn
    assert hint in str(model.requests[-1].messages[-1])
    prompt, notice = session.items("user_message")
    assert (prompt.content.origin, notice.content.origin) == ("user", "harnessix")


async def test_a_model_that_never_gives_a_usable_reply_fails(session, model) -> None:
    """不能显示“已完成”，实际什么也没有做。"""
    model.steps = [""] * 3
    turn = await session.ask("修复问题")
    assert (turn.status, turn.model_steps) == ("failed", 3), turn
    assert "没有给出可用的回复" in turn.error.message


async def test_the_same_reply_after_a_notice_ends_the_turn(session, model) -> None:
    model.steps = ["接下来请运行测试。", "接下来请运行测试。"]
    turn = await session.ask("怎么验证")
    assert (turn.status, turn.model_steps) == ("completed", 2), turn


async def test_without_a_user_an_unchanged_workspace_is_questioned_once(
    opened, model, workspace
) -> None:
    write = call_tool("write_file", file_path=str(workspace / "a.txt"), content="好")
    model.steps = ["看起来没有问题", write, "已修改", "用不到"]
    async with opened(unattended=True, trusted=True) as session:
        turn = await session.start("修复问题")
        await session.decide(turn, await session.approval(), "approved")
        turn = await session.finished(turn)
    assert (turn.status, turn.model_steps) == ("completed", 3), turn
    assert "have not changed any file yet" in str(model.requests[1].messages[-1])


async def test_no_notice_when_no_model_call_is_left(opened, model) -> None:
    model.steps = ["看起来没有问题"]
    async with opened(unattended=True, trusted=True) as session:
        turn = await session.ask("修复问题", budget=_LIMITS | {"max_steps": 1})
    assert turn.status == "completed", turn


async def test_subagent_calls_are_recorded(opened, model, workspace) -> None:
    (workspace / "a.txt").write_text("暗号 7788", encoding="utf-8")
    model.steps = [
        call_tool("task", description="找出暗号", subagent_type="general-purpose"),
        call_tool("read_file", file_path=str(workspace / "a.txt")),
        "暗号是 7788",
        "子 Agent 说是 7788",
        "没有要修改的，暗号是 7788",
    ]
    async with opened(unattended=True, trusted=True) as session:
        turn = await session.ask("找出暗号")
    assert turn.status == "completed", turn
    assert turn.model_steps == 5
    assert [item.content.tool for item in session.items("tool_call")] == ["task", "read_file"]
    # 子 Agent 的回复不出现，也不会被提示继续。
    assert [item.content.text for item in session.items("assistant_message")] == [
        "子 Agent 说是 7788",
        "没有要修改的，暗号是 7788",
    ]


async def test_an_unfinished_subagent_goes_on(session, model, workspace) -> None:
    (workspace / "a.txt").write_text("暗号 7788", encoding="utf-8")
    model.steps = [
        call_tool("task", description="找出暗号", subagent_type="general-purpose"),
        "接下来读取文件：",
        call_tool("read_file", file_path=str(workspace / "a.txt")),
        "暗号是 7788",
        "子 Agent 说是 7788",
    ]
    turn = await session.ask("找出暗号")
    assert (turn.status, turn.model_steps) == ("completed", 5), turn
    assert "announced a next step" in str(model.requests[2].messages[-1])
    assert "暗号是 7788" in str(model.requests[-1].messages[-1])
    assert len(session.items("user_message")) == 1


async def test_parallel_calls(opened, model, workspace) -> None:
    (workspace / "a.txt").write_text("甲", encoding="utf-8")
    (workspace / "b.txt").write_text("乙", encoding="utf-8")
    calls = [
        call_tool("read_file", file_path=str(workspace / name)).tool_calls[0]
        for name in ("a.txt", "b.txt")
    ]
    model.steps = [replace(ModelReply("", (), 10, 5), tool_calls=tuple(calls)), "好"]
    async with opened() as session:
        turn = await session.ask("读两个文件")
    assert turn.status == "completed", turn
    assert len(session.items("tool_result")) == 2


async def test_tools_follow_the_configuration(opened, model) -> None:
    model.steps = ["好"]
    async with opened(edits=False, confine=direct, trusted=True) as session:
        await session.ask("你好")
    names = {tool["function"]["name"] for tool in model.requests[-1].tools}
    assert {"read_file", "grep", "execute", "run_on_host", "fetch_url"} <= names
    assert not {"write_file", "edit_file", "delete"} & names
