from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from harnessix.product_state.owner import product_state_owner
from harnessix.product_ui import data_cli
from harnessix.product_ui.data_cli import (
    _all_threads,
    _thread_events,
    _write_private_json,
    delete_workspace_state,
    list_workspaces,
    thread_diagnostics,
)
from harnessix.product_ui.errors import ProductUIError
from harnessix.protocol.contracts import (
    PublicBudget,
    PublicFailure,
    PublicUsage,
    ThreadListResult,
    ThreadView,
    TurnView,
)

_FINGERPRINT = "a" * 64


def _state(root: Path, name: str = _FINGERPRINT) -> Path:
    target = root / name
    (target / "runtime").mkdir(parents=True, mode=0o700)
    (target / "runtime" / "sessions.db").write_bytes(b"12345")
    return target


def test_list_reports_size_without_reading_content(tmp_path: Path) -> None:
    _state(tmp_path)

    entries = list_workspaces(tmp_path)

    assert [item["fingerprint"] for item in entries] == [_FINGERPRINT]
    assert entries[0]["size_bytes"] == 5
    assert list_workspaces(tmp_path / "missing") == []


def test_delete_requires_matching_confirmation(tmp_path: Path) -> None:
    target = _state(tmp_path)

    with pytest.raises(ProductUIError) as refused:
        delete_workspace_state(tmp_path, _FINGERPRINT, confirm="b" * 64)

    assert refused.value.code == "data_delete_unconfirmed" and target.is_dir()
    delete_workspace_state(tmp_path, _FINGERPRINT, confirm=_FINGERPRINT)
    assert not target.exists()


def test_delete_refuses_a_running_workspace(tmp_path: Path) -> None:
    target = _state(tmp_path)

    with product_state_owner(target / "runtime"):
        with pytest.raises(ProductUIError) as busy:
            delete_workspace_state(tmp_path, _FINGERPRINT, confirm=_FINGERPRINT)

    assert busy.value.code == "data_workspace_busy" and target.is_dir()


@pytest.mark.parametrize("name", ["../escape", "missing"])
def test_delete_refuses_paths_outside_the_root(tmp_path: Path, name: str) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "escape").mkdir()

    with pytest.raises(ProductUIError) as missing:
        delete_workspace_state(root, name, confirm=name)

    assert missing.value.code == "data_workspace_missing"
    assert (tmp_path / "escape").is_dir()


def test_delete_refuses_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    (root / _FINGERPRINT).symlink_to(other, target_is_directory=True)

    with pytest.raises(ProductUIError):
        delete_workspace_state(root, _FINGERPRINT, confirm=_FINGERPRINT)

    assert other.is_dir()


def _explicit_state(path: Path) -> Path:
    """用`--state-directory`或环境变量跑过`harnessix code`的目录：带runtime与状态锚。"""

    (path / "runtime").mkdir(parents=True, mode=0o700)
    (path / "runtime" / "sessions.db").write_bytes(b"123")
    with product_state_owner(path / "runtime"):
        pass
    return path


def _run_data(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, object]:
    code = 0
    try:
        data_cli.data_main(list(argv))
    except SystemExit as exited:
        code = int(exited.code or 0)
    return code, json.loads(capsys.readouterr().out)


def test_list_also_shows_the_state_directory_given_like_harnessix_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 0.10.0b63及以前：list只看~/.harnessix/workspaces，不认--state-directory与环境变量，用过自定义
    # 状态目录的会话列不出来。
    root = tmp_path / "root"
    _state(root)
    custom = _explicit_state(tmp_path / "custom")
    monkeypatch.setattr(data_cli, "workspaces_root", lambda: root)
    monkeypatch.delenv("HARNESSIX_PRODUCT_STATE_DIRECTORY", raising=False)
    for argv, environment in ((("--state-directory", str(custom)), None), ((), str(custom))):
        if environment is not None:
            monkeypatch.setenv("HARNESSIX_PRODUCT_STATE_DIRECTORY", environment)
        code, entries = _run_data(capsys, "list", *argv)
        assert code == 0 and isinstance(entries, list)
        assert [item["fingerprint"] for item in entries] == [_FINGERPRINT, "custom"]
        assert entries[1]["state_directory"] == str(custom)
    # 不是状态目录（没有runtime与状态锚）时不列出，只列默认目录。
    plain = tmp_path / "plain"
    plain.mkdir()
    code, entries = _run_data(capsys, "list", "--state-directory", str(plain))
    assert code == 0 and isinstance(entries, list)
    assert [item["fingerprint"] for item in entries] == [_FINGERPRINT]


def test_delete_follows_the_same_state_directory_rule_as_harnessix_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 0.10.0b63及以前：delete不认--state-directory与环境变量，自定义状态目录里的会话删不掉。
    monkeypatch.setattr(data_cli, "workspaces_root", lambda: tmp_path / "root")
    monkeypatch.delenv("HARNESSIX_PRODUCT_STATE_DIRECTORY", raising=False)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    flagged = _explicit_state(tmp_path / "flagged")
    given = ("--workspace", str(workspace), "--state-directory", str(flagged))
    code, result = _run_data(capsys, "delete", *given, "--confirm", "x")
    assert code == 2 and flagged.is_dir()
    assert result == {
        "code": "data_delete_unconfirmed",
        "message": "确认删除请加上 --confirm flagged",
    }
    code, result = _run_data(capsys, "delete", *given, "--confirm", "flagged")
    assert code == 0 and result == [{"deleted": "flagged"}] and not flagged.exists()

    configured = _explicit_state(tmp_path / "configured")
    monkeypatch.setenv("HARNESSIX_PRODUCT_STATE_DIRECTORY", str(configured))
    code, result = _run_data(
        capsys, "delete", "--workspace", str(workspace), "--confirm", "configured"
    )
    assert code == 0 and result == [{"deleted": "configured"}] and not configured.exists()
    # --fingerprint只指默认目录下的目录，环境变量不改变它（与此前相同）：默认目录下没有就报找不到。
    other = _explicit_state(tmp_path / "other")
    monkeypatch.setenv("HARNESSIX_PRODUCT_STATE_DIRECTORY", str(other))
    code, result = _run_data(
        capsys, "delete", "--fingerprint", _FINGERPRINT, "--confirm", _FINGERPRINT
    )
    assert code == 2 and result["code"] == "data_workspace_missing"  # type: ignore[index]
    assert other.is_dir()


def test_delete_refuses_a_given_directory_that_is_not_a_harnessix_state_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 用户给出的目录可能填错（例如项目目录）：没有runtime与状态锚时一律不删。
    monkeypatch.setattr(data_cli, "workspaces_root", lambda: tmp_path / "root")
    plain = tmp_path / "project"
    (plain / "runtime").mkdir(parents=True)
    (plain / "keep.txt").write_text("keep", encoding="utf-8")
    code, result = _run_data(
        capsys,
        "delete",
        "--workspace",
        str(plain),
        "--state-directory",
        str(plain),
        "--confirm",
        "project",
    )
    assert code == 2 and result["code"] == "data_workspace_missing"  # type: ignore[index]
    assert (plain / "keep.txt").read_text(encoding="utf-8") == "keep"


def _thread(*, error: bool = False) -> ThreadView:
    now = datetime.now(UTC)
    return ThreadView(
        thread_id=uuid4(),
        workspace="/secret/path",
        cursor=3,
        turn_count=1,
        latest_turn=TurnView(
            turn_id=uuid4(),
            request_id="secret-request",
            status="failed" if error else "completed",
            budget=PublicBudget(
                max_steps=1,
                max_tokens=1,
                timeout_seconds=1.0,
                max_output_chars=1,
                max_tool_calls_per_step=1,
            ),
            usage=PublicUsage(input_tokens=4, output_tokens=2, total_tokens=6),
            model_steps=2,
            error=(
                PublicFailure(
                    code="provider_transport",
                    message="包含路径 /secret/path",
                    retryable=True,
                    category="provider",
                )
                if error
                else None
            ),
            created_at=now,
        ),
        created_at=now,
        updated_at=now,
    )


def test_diagnostics_keep_codes_and_drop_content() -> None:
    summary = json.dumps(thread_diagnostics(_thread(error=True)), ensure_ascii=False)

    assert "provider_transport" in summary and '"model_steps": 2' in summary
    assert "/secret/path" not in summary and "secret-request" not in summary


async def test_export_pages_through_threads_and_events() -> None:
    threads = [_thread(), _thread()]

    class Client:
        async def list_threads(self, *, cursor, limit, archived):
            if archived:
                return ThreadListResult(threads=(threads[1],))
            if cursor is None:
                return ThreadListResult(threads=(threads[0],), next_cursor="next")
            return ThreadListResult(threads=())

        async def replay_events(self, _thread_id, *, after_cursor, limit):
            event = SimpleNamespace(model_dump=lambda **_: {"cursor": after_cursor + 1})
            return SimpleNamespace(
                events=(event,), scanned_through=after_cursor + 1, has_more=after_cursor < 1
            )

    client = Client()

    assert await _all_threads(client) == threads  # type: ignore[arg-type]
    events = await _thread_events(client, threads[0])  # type: ignore[arg-type]
    assert [item["cursor"] for item in events] == [1, 2]


def test_output_is_private_and_never_overwrites(tmp_path: Path) -> None:
    output = tmp_path / "export.json"

    _write_private_json(output, {"a": 1})

    # Windows以ACL保护私有文件，st_mode不表示访问权限。
    if os.name == "posix":
        assert stat.S_IMODE(output.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        _write_private_json(output, {"a": 2})


def test_diagnostics_reads_the_state_directory_the_session_was_started_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Beta反馈HX-07：会话用--state-directory启动后，诊断只查默认目录，得到0个会话且没有任何提示。"""
    workspace = tmp_path / "project"
    workspace.mkdir()
    custom = tmp_path / "custom-state"
    commands: list[dict[str, object]] = []
    doctor_state: list[object] = []

    def server_command(**options: object) -> tuple[str, ...]:
        commands.append(options)
        return ("true",)

    async def no_threads(_workspace: Path, arguments: object, *, with_events: bool) -> list[object]:
        data_cli._client(workspace, arguments)  # type: ignore[arg-type]
        return []

    monkeypatch.setattr(data_cli, "_server_command", server_command)
    monkeypatch.setattr(data_cli, "_read_threads", no_threads)
    monkeypatch.setattr(
        data_cli,
        "_doctor",
        lambda arguments: doctor_state.append(arguments.state_directory) or {"status": "ok"},
    )

    data_cli.data_main(
        [
            "diagnostics",
            str(workspace),
            "--output",
            str(tmp_path / "diag.json"),
            "--state-directory",
            str(custom),
        ]
    )

    assert commands[0]["runtime_state"] == custom / "runtime"
    assert doctor_state == [str(custom)]
    receipt = json.loads(capsys.readouterr().out)[0]
    # 一个会话也没读到时，回执写明查的是哪个目录，并提示可能要指定状态目录。
    assert receipt["threads"] == 0 and receipt["state_directory"] == str(custom)
    assert "--state-directory" in receipt["note"]
    assert json.loads((tmp_path / "diag.json").read_text(encoding="utf-8"))["threads"] == []


def test_a_receipt_with_sessions_stays_short(tmp_path: Path) -> None:
    arguments = SimpleNamespace(state_directory=None)
    receipt = data_cli._receipt(tmp_path / "out.json", [{"thread_id": "t"}], tmp_path, arguments)  # type: ignore[arg-type]
    assert receipt == {"written": str(tmp_path / "out.json")}


def test_export_and_diagnostics_say_to_quit_the_running_session_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Beta Issue #41：harnessix code仍开着时导出返回server_closed并建议运行doctor，
    doctor却全部通过。
    现在直接说明会话被占用、先按Ctrl+Q退出；不启动读取会话的服务端。修改前这里是server_closed。"""
    workspace, state = tmp_path / "repo", tmp_path / "state"
    workspace.mkdir()
    state.mkdir(mode=0o700)
    (state / "runtime").mkdir(mode=0o700)
    monkeypatch.setattr(data_cli, "_doctor", lambda arguments: {"ready": True})
    started: list[object] = []
    monkeypatch.setattr(data_cli, "_client", lambda *args: started.append(args))
    common = ["--state-directory", str(state)]
    with product_state_owner(state / "runtime"):
        with pytest.raises(SystemExit) as exported:
            data_cli.data_main(
                ["export", str(workspace), "--output", str(tmp_path / "e.json"), *common]
            )
        busy = json.loads(capsys.readouterr().out)
        data_cli.data_main(
            ["diagnostics", str(workspace), "--output", str(tmp_path / "d.json"), *common]
        )
    assert exported.value.code == 2 and busy["code"] == "data_workspace_busy"
    assert "Ctrl+Q" in busy["message"] and "doctor" not in busy["message"]
    diagnostics = json.loads((tmp_path / "d.json").read_text(encoding="utf-8"))
    assert diagnostics["threads_error"] == "data_workspace_busy" and started == []


async def test_export_shrinks_pages_the_server_rejects_as_too_large() -> None:
    """Beta Issue #43：工具输出大的会话，256个事件一页超过公开保护上限，导出以public_output_limit
    失败。现在与终端界面一样减半页长重读，此后沿用；修改前这里抛出public_output_limit。"""
    from harnessix.sdk import AgentSDKError

    asked: list[tuple[int, int]] = []

    class Client:
        async def replay_events(self, _thread_id, *, after_cursor, limit):
            asked.append((after_cursor, limit))
            if limit > 64:
                raise AgentSDKError("public_output_limit", "公开结果未通过保护校验")
            last = min(after_cursor + limit, 100)
            events = tuple(
                SimpleNamespace(model_dump=lambda n=n, **_: {"cursor": n})
                for n in range(after_cursor + 1, last + 1)
            )
            return SimpleNamespace(events=events, scanned_through=last, has_more=last < 100)

    events = await _thread_events(Client(), _thread())  # type: ignore[arg-type]
    assert [item["cursor"] for item in events] == list(range(1, 101))
    assert asked[:3] == [(0, 256), (0, 128), (0, 64)] and asked[3:] == [(64, 64)]


async def test_a_single_event_too_large_still_fails() -> None:
    from harnessix.sdk import AgentSDKError

    class Client:
        async def replay_events(self, _thread_id, *, after_cursor, limit):
            raise AgentSDKError("public_output_limit", "公开结果未通过保护校验")

    with pytest.raises(AgentSDKError) as caught:
        await _thread_events(Client(), _thread())  # type: ignore[arg-type]
    assert caught.value.code == "public_output_limit"
