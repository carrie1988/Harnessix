from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.tool_gateway import ToolGateway
from harnessix.app_server.server import AgentProtocolServer
from harnessix.app_server.service import AgentApplicationService
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.models.contracts import ResponseCompleted, ResponseStarted, ToolCallCompleted
from harnessix.models.scripted import ScriptedProvider
from harnessix.protocol.contracts import ItemPublicEvent, PublicToolResultContent
from harnessix.protocol.requests import SQLiteProtocolRequestStore
from harnessix.sdk.agent_client import AgentClient, InProcessAgentTransport
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.tools.runtime import CodingToolRuntime
from tests.agent.helpers import answer
from tests.helpers import wait_for_turn_status
from tests.tools.test_files import call, execute

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows原生Handle运行时语义")


async def test_windows_runtime_executes_all_four_read_tools(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    # 固定LF字节，避免Windows文本写入把测试夹具隐式转换为CRLF。
    (tmp_path / "src/a.py").write_bytes(b"first\nneedle = 1\n")
    (tmp_path / "src/b.txt").write_bytes(b"needle\n")
    (tmp_path / ".env").write_text("secret", encoding="utf-8")

    async with CodingToolRuntime(tmp_path) as tools:
        assert {item.name for item in tools.definitions()} == {
            "list_files",
            "read_file",
            "glob",
            "grep",
        }
        listed = await execute(tools, "list_files")
        assert [item["name"] for item in listed.output["entries"]] == ["src"]
        read = await execute(tools, path="src/a.py", max_lines=1)
        assert read.output["text"] == "first\n"
        assert read.output["content_sha256"] == hashlib.sha256(b"first\nneedle = 1\n").hexdigest()
        assert read.output["file_bytes"] == len(b"first\nneedle = 1\n")
        assert read.output["digest_status"] == "complete"
        assert read.output["revision"] != read.output["content_sha256"]
        found = await execute(tools, "glob", pattern="**/*.py")
        assert found.output["paths"] == ["src/a.py"]
        matched = await execute(tools, "grep", query="needle", include="**/*.py")
        assert [(item["path"], item["line"]) for item in matched.output["matches"]] == [
            ("src/a.py", 2)
        ]


async def test_windows_product_server_sdk_reads_unicode_space_and_long_path(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "项目 workspace"
    relative = "/".join(["长路径segment" * 6] * 4) + "/主程序.py"
    target = workspace / Path(*relative.split("/"))
    target.parent.mkdir(parents=True)
    target.write_bytes("产品纵向读取\n".encode())
    assert len(str(target)) > 260

    provider = ScriptedProvider(
        [
            [
                ResponseStarted(response_id="windows-product-read"),
                ToolCallCompleted(
                    call_id="windows-product-read-call",
                    tool="read_file",
                    arguments={"path": relative, "max_lines": 1},
                ),
                ResponseCompleted(finish_reason="tool_calls"),
            ],
            answer("Windows产品读链完成"),
        ]
    )
    sessions = SQLiteSessionStore(tmp_path / "state" / "sessions.db")
    async with CodingToolRuntime(workspace) as tools:
        async with AgentRuntime(sessions, provider, ToolGateway(direct=tools)) as runtime:
            service = AgentApplicationService(
                runtime,
                sessions,
                SQLiteProtocolRequestStore(sessions.path),
                workspace=workspace,
            )
            client = AgentClient(InProcessAgentTransport(AgentProtocolServer(service)))
            await client.initialize()
            thread = await client.create_thread(str(workspace), request_id="windows-create")
            accepted = await client.start_turn(
                thread.thread_id,
                "读取Unicode长路径文件",
                request_id="windows-read",
            )
            assert accepted.status == "accepted"

            current = await wait_for_turn_status(client, thread.thread_id, "completed")
            await service.close()
            replay = await client.replay_events(thread.thread_id, limit=100)
            results = [
                event.data.item.content
                for event in replay.events
                if isinstance(event.data, ItemPublicEvent)
                and event.data.type == "item_finished"
                and isinstance(event.data.item.content, PublicToolResultContent)
            ]

            assert current.latest_turn is not None
            assert current.latest_turn.status == "completed"
            assert len(results) == 1
            assert results[0].outcome == "succeeded"
            assert results[0].output["text"] == "产品纵向读取\n"  # type: ignore[index]
            assert len(provider.requests) == 2
            await client.close()


async def test_windows_runtime_enforces_revision_denial_and_long_paths(tmp_path: Path) -> None:
    relative = "/".join(["segment" * 10] * 4) + "/main.py"
    target = tmp_path / Path(*relative.split("/"))
    target.parent.mkdir(parents=True)
    target.write_text("before\n", encoding="utf-8")
    assert len(str(target)) > 260

    async with CodingToolRuntime(tmp_path) as tools:
        first = await execute(tools, path=relative, max_lines=1)
        assert first.outcome == "succeeded"
        target.write_text("after\n", encoding="utf-8")
        changed = await execute(
            tools,
            path=relative,
            start_line=2,
            expected_revision=first.output["revision"],
        )
        assert changed.error.code == "tool_page_changed"
        denied = await execute(tools, path=".env")
        assert denied.error.code == "tool_path_denied"


async def test_windows_runtime_rejects_junction_and_relative_git(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("canary", encoding="utf-8")
    result = await asyncio.to_thread(
        subprocess.run,
        ["cmd", "/D", "/C", "mklink", "/J", str(tmp_path / "junction"), str(outside)],
        capture_output=True,
        check=False,
    )
    try:
        if result.returncode == 0:
            async with CodingToolRuntime(tmp_path) as tools:
                denied = await execute(tools, path="junction/secret.txt")
                assert denied.error.code == "tool_path_denied"
                assert "canary" not in denied.model_dump_json()
        with pytest.raises(KernelError) as git:
            CodingToolRuntime(tmp_path, git_executable=Path("git.exe"))
        assert git.value.code == "product_git_invalid"
    finally:
        if (tmp_path / "junction").exists():
            await asyncio.to_thread(
                subprocess.run,
                ["cmd", "/D", "/C", "rmdir", str(tmp_path / "junction")],
                capture_output=True,
                check=False,
            )
        (outside / "secret.txt").unlink(missing_ok=True)
        outside.rmdir()


async def test_windows_runtime_rejects_ads_reserved_names_and_hardlinks(tmp_path: Path) -> None:
    original = tmp_path / "original.txt"
    alias = tmp_path / "alias.txt"
    original.write_text("canary", encoding="utf-8")
    os.link(original, alias)

    async with CodingToolRuntime(tmp_path) as tools:
        for path in ("original.txt:secret", "CON", "C:/outside.txt", "alias.txt"):
            denied = await execute(tools, path=path)
            assert denied.error.code == "tool_path_denied"
            assert "canary" not in denied.model_dump_json()


async def test_windows_runtime_close_rejects_followup_calls(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("content", encoding="utf-8")
    tools = CodingToolRuntime(tmp_path)
    request = call(tools, path="a.txt")
    await tools.aclose()
    with pytest.raises(KernelError) as closed:
        await tools.execute(request, CancelToken())
    assert closed.value.code == "tool_runtime_closed"


def test_a_session_root_lets_other_programs_rename_inside_but_transactions_do_not(
    tmp_path: Path,
) -> None:
    # 2026-11-11 Windows 11实机：会话期间持有的工作区根只共享读，根目录内改名一律WinError 32，
    # TUI写客户端状态失败；npm、uv lock、IDE安全保存等“写临时文件再改名”的工具同样失败。
    from harnessix.workspace.windows import WindowsWorkspaceRoot

    moved = tmp_path.parent / (tmp_path.name + "-moved")
    (tmp_path / "package-lock.json").write_bytes(b"{}")
    session = WindowsWorkspaceRoot(tmp_path, allow_renames_inside=True)
    try:
        (tmp_path / ".package-lock.json.tmp").write_bytes(b'{"lockfileVersion": 3}')
        os.replace(tmp_path / ".package-lock.json.tmp", tmp_path / "package-lock.json")
        assert (tmp_path / "package-lock.json").read_bytes() == b'{"lockfileVersion": 3}'
        # 根本身仍被固定：不能改名，防止替换成Junction或其他目录。
        with pytest.raises(PermissionError):
            os.replace(tmp_path, moved)
    finally:
        session.close()
    # 交付事务等短时固定保持原语义：期间根目录内也不能改名。
    transaction = WindowsWorkspaceRoot(tmp_path)
    try:
        (tmp_path / "a.tmp").write_bytes(b"x")
        with pytest.raises(PermissionError):
            os.replace(tmp_path / "a.tmp", tmp_path / "b.tmp")
    finally:
        transaction.close()
    os.replace(tmp_path / "a.tmp", tmp_path / "b.tmp")
