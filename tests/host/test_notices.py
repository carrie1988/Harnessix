"""主动告诉模型的事：开始前已有的改动、它们后来不见了、上一轮已取消、限额快用完。"""

import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
from agentweft.testing.models import ScriptedModel, call_tool

from harnessix.coding import existing_changes
from harnessix.protocol.contracts import PublicBudget, TurnRetryParams
from harnessix.protocol.host_notices import HOST_NOTICE
from tests.host.sessions import Session

_LIMITS = {
    "max_steps": 100,
    "max_tokens": 1_000_000,
    "timeout_seconds": 60,
    "max_output_chars": 10_000,
    "max_tool_calls_per_step": 8,
}
_CHANGED, _CANCELLED = "already had the uncommitted changes", "cancelled the previous task"
_GONE = "those changes are gone now"


def git(workspace: Path, *command: str) -> None:
    """在工作区中执行 git，不使用本机的配置。"""
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    subprocess.run(["git", *identity, *command], cwd=workspace, check=True, capture_output=True)


def notices(session: Session) -> list[str]:
    """列出对话中的提示，不含固定的开头。"""
    said = [item.content for item in session.items("user_message")]
    return [
        content.text.removeprefix(HOST_NOTICE) for content in said if content.origin == "harnessix"
    ]


def lost(notice: str) -> dict[str, str]:
    """取出提示中不见了的文件，以及副本中的内容；没有副本时内容为空。

    含空格的名称是否加引号取决于 git 的版本，这里去掉。
    """
    lines = [line.removesuffix(")").partition(" (copy: ") for line in notice.splitlines()[1:]]
    return {
        name.strip('"'): copy and Path(copy).read_text(encoding="utf-8") for name, _, copy in lines
    }


@pytest.fixture
def repository(workspace: Path) -> Path:
    """有一次提交的工作区。"""
    git(workspace, "init", "-q")
    (workspace / "a.txt").write_text("旧", encoding="utf-8")
    git(workspace, "add", "a.txt")
    git(workspace, "commit", "-qm", "first")
    return workspace


async def test_earlier_changes_are_announced_once(
    session: Session, model: ScriptedModel, repository: Path
) -> None:
    (repository / "a.txt").write_text("用户改的", encoding="utf-8")
    (repository / "b.txt").write_text("用户加的", encoding="utf-8")
    model.steps = ["第一轮", "第二轮"]
    await session.ask("看看")
    assert (await session.ask("继续")).status == "completed"
    (notice,) = notices(session)
    assert _CHANGED in notice and "incomplete" not in notice
    assert notice.splitlines()[1:] == [" M a.txt", "?? b.txt"]
    # 第一次调用就能看到，之后留在对话中，不再重复。
    assert [str(request.messages).count(_CHANGED) for request in model.requests] == [1, 1]


async def test_a_long_list_of_changes_is_shortened(
    session: Session, model: ScriptedModel, repository: Path
) -> None:
    for number in range(70):
        (repository / f"new-{number:02}.txt").touch()
    model.steps = ["好"]
    await session.ask("看看")
    (notice,) = notices(session)
    assert "The list is incomplete" in notice
    assert len(notice.splitlines()) == 65


async def test_new_files_are_listed_one_by_one_with_their_real_names(
    session: Session, model: ScriptedModel, repository: Path
) -> None:
    (repository / "资料").mkdir()
    (repository / "资料" / "说明.txt").touch()
    model.steps = ["好"]
    await session.ask("看看")
    assert notices(session)[0].splitlines()[1:] == ["?? 资料/说明.txt"]


async def test_removed_changes_can_be_restored_from_copies(
    session: Session, model: ScriptedModel, repository: Path
) -> None:
    (repository / "资料").mkdir()
    contents = {"a.txt": "用户改的", "b c.txt": "用户加的", "资料/说明.txt": "说明", ".env": "K=1"}
    for name, content in contents.items():
        (repository / name).write_text(content, encoding="utf-8")
    model.steps = ["第一轮", "第二轮", "说明"]
    await session.ask("看看")
    git(repository, "checkout", "--", "a.txt")
    git(repository, "clean", "-qfd")
    await session.ask("继续")
    # 不能提供给模型的 `.env` 只列出名称，不保存副本。
    assert lost(notices(session)[1]) == {
        "a.txt": "用户改的",
        ".env": "",
        "b c.txt": "用户加的",
        "资料/说明.txt": "说明",
    }


async def test_copies_are_limited_in_size_and_number(
    opened, model: ScriptedModel, repository: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(existing_changes, "_MAX_COPY_BYTES", 8)
    monkeypatch.setattr(existing_changes, "_KEPT_SESSIONS", 2)
    (repository / "big.txt").write_text("超过上限的内容", encoding="utf-8")
    (repository / "small.txt").write_text("小", encoding="utf-8")
    model.steps = ["好"] * 3
    for _ in range(3):
        async with opened() as session:
            await session.ask("看看")
    kept = repository.parent / "private" / "existing"
    assert [path.name for path in kept.rglob("*.txt")] == ["small.txt"] * 2


async def test_the_agent_is_told_when_it_removed_earlier_changes(
    opened, model: ScriptedModel, repository: Path
) -> None:
    (repository / "a.txt").write_text("用户改的", encoding="utf-8")
    (repository / "b.txt").write_text("用户加的", encoding="utf-8")
    remove = call_tool("delete", file_path=str(repository / "b.txt"))
    model.steps = [remove, "清理好了", "b.txt 被我误删，已经恢复", "不客气"]
    async with opened() as session:
        turn = await session.start("清理")
        await session.decide(turn, await session.approval(), "approved")
        assert (await session.finished(turn)).status == "completed"
        assert lost(notices(session)[1]) == {"b.txt": "用户加的"}
        # 每个文件只提示一次，之后的各轮不再重复。
        await session.ask("谢谢")
        assert [_GONE in notice for notice in notices(session)] == [False, True]
    assert _GONE in str(model.requests[2].messages[-1])


async def test_removed_changes_are_noticed_before_the_calls_run_out(
    opened, model: ScriptedModel, repository: Path
) -> None:
    (repository / "b.txt").write_text("用户加的", encoding="utf-8")
    look = call_tool("ls", path=str(repository))
    model.steps = [call_tool("execute", command="rm b.txt"), look, look]
    async with opened(trusted=True) as session:
        budget = PublicBudget(**(_LIMITS | {"max_steps": 3}))
        assert (await session.ask("清理", budget=budget)).status == "failed"
        assert [_GONE in notice for notice in notices(session)].count(True) == 1
    assert [_GONE in str(request.messages) for request in model.requests] == [False, True, True]


@pytest.mark.parametrize(
    ("commands", "expected"),
    [
        (["checkout", "--", "a.txt"], ["a.txt"]),
        (["rm", "-qf", "a.txt"], ["a.txt"]),
        (["add", "-A"], []),
        # 提交之后改动仍在历史中。
        (["commit", "-qam", "second"], []),
    ],
)
async def test_what_counts_as_removed(
    session: Session, model: ScriptedModel, repository: Path, commands: list, expected: list
) -> None:
    (repository / "a.txt").write_text("用户改的", encoding="utf-8")
    model.steps = ["第一轮", "第二轮", "说明"]
    await session.ask("看看")
    git(repository, *commands)
    await session.ask("继续")
    found = [[*lost(notice)] for notice in notices(session) if _GONE in notice]
    assert found == ([expected] if expected else [])


async def test_restoring_a_file_the_user_deleted_counts_as_removed(
    session: Session, model: ScriptedModel, repository: Path
) -> None:
    (repository / "a.txt").unlink()
    model.steps = ["第一轮", "第二轮", "说明"]
    await session.ask("看看")
    git(repository, "checkout", "--", "a.txt")
    await session.ask("继续")
    assert lost(notices(session)[1]) == {"a.txt": ""}


async def test_a_turn_without_calls_left_still_completes(
    session: Session, model: ScriptedModel, repository: Path
) -> None:
    (repository / "b.txt").write_text("用户加的", encoding="utf-8")
    model.steps = ["第一轮", "第二轮"]
    await session.ask("看看")
    (repository / "b.txt").unlink()
    turn = await session.ask("继续", budget=PublicBudget(**(_LIMITS | {"max_steps": 1})))
    assert turn.status == "completed"
    assert not any(_GONE in notice for notice in notices(session))


async def test_nothing_to_announce_in_a_clean_or_plain_workspace(
    session: Session, model: ScriptedModel, workspace: Path
) -> None:
    (workspace / "a.txt").write_text("不是 Git 仓库", encoding="utf-8")
    model.steps = ["好", "好"]
    await session.ask("看看")
    assert notices(session) == []


async def test_changes_made_by_the_agent_are_not_announced(
    opened, model: ScriptedModel, repository: Path
) -> None:
    write = call_tool("write_file", file_path=str(repository / "c.txt"), content="新")
    model.steps = [write, "写好了", "好"]
    async with opened() as session:
        turn = await session.start("写 c.txt")
        await session.decide(turn, await session.approval(), "approved")
        await session.finished(turn)
        await session.ask("继续")
        assert notices(session) == []


async def test_a_cancelled_turn_is_not_resumed(
    session: Session, model: ScriptedModel, workspace: Path
) -> None:
    write = call_tool("write_file", file_path=str(workspace / "a.txt"), content="内容")
    model.steps = [write, "三点了", "不客气"]
    turn = await session.start("写 a.txt")
    await session.approval()
    await session.cancel(turn)
    await session.finished(turn)
    await session.ask("现在几点")
    assert _CANCELLED in str(model.requests[-1].messages[-1])
    await session.ask("谢谢")
    assert [_CANCELLED in notice for notice in notices(session)] == [True]


async def test_retrying_a_cancelled_turn_goes_on_with_it(
    session: Session, model: ScriptedModel, workspace: Path
) -> None:
    write = call_tool("write_file", file_path=str(workspace / "a.txt"), content="内容")
    model.steps = [write, "这次写好了"]
    turn = await session.start("写 a.txt")
    await session.approval()
    await session.cancel(turn)
    await session.finished(turn)
    params = TurnRetryParams(
        thread_id=session.thread_id, request_id=uuid4().hex, source_turn_id=turn.turn_id
    )
    await session.finished((await session.service.retry_turn(params)).turn)
    assert notices(session) == []


@pytest.mark.parametrize(
    ("limits", "steps", "expected"),
    [
        # 每次调用用掉 15 个令牌。
        ({"max_steps": 60}, 52, ["30 of 60 model calls", "15 of 60", "10 of 60"]),
        (
            {"max_tokens": 150},
            9,
            [
                "95 of 100 model calls and 75 of 150 tokens",
                "92 of 100 model calls and 30 of 150 tokens",
                "91 of 100 model calls and 15 of 150 tokens",
            ],
        ),
        ({"max_steps": 60}, 29, []),
    ],
)
async def test_the_remaining_budget_is_announced_at_each_stage(
    opened, model: ScriptedModel, workspace: Path, limits: dict, steps: int, expected: list
) -> None:
    model.steps = [*[call_tool("ls", path=str(workspace)) for _ in range(steps)], "做完了"]
    async with opened() as session:
        turn = await session.ask("一直看", budget=PublicBudget(**(_LIMITS | limits)))
        found = notices(session)
    assert turn.status == "completed", turn
    assert len(found) == len(expected)
    advice = ("About half", "About a quarter", "Stop exploring")
    for notice, facts, stage in zip(found, expected, advice, strict=False):
        assert notice.startswith(f"Budget checkpoint: {facts}") and stage in notice, notice
    assert str(model.requests[-1].messages).count("Budget checkpoint") == len(expected)


async def test_subagents_do_not_get_notices(opened, model: ScriptedModel, workspace: Path) -> None:
    look = call_tool("ls", path=str(workspace))
    delegate = call_tool("task", description="看看", subagent_type="general-purpose")
    model.steps = [delegate, look, look, "子任务完成", "做完了"]
    async with opened() as session:
        await session.ask("看看", budget=PublicBudget(**(_LIMITS | {"max_steps": 6})))
        assert len(notices(session)) == 1
    mentioned = ["Budget checkpoint" in str(request.messages) for request in model.requests]
    assert mentioned == [False, False, False, False, True]
