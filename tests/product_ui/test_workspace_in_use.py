"""工作区的会话正被另一个Harnessix使用时，`code`与`exec`在启动服务端之前说明原因和改法。

此前服务端启动即退出：`exec`只报`server_closed`，`code`的界面显示“连接中断，按 Ctrl+R 重新连接”，
重连仍然失败；第二个`code`窗口打印一行`client_state_busy`的JSON（2026-12-07 macOS复测）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from harnessix import exec_cli
from harnessix.product_runtime.server import _private_root
from harnessix.product_state.state_owner.owner import product_state_owner
from harnessix.product_ui import cli as product_cli
from harnessix.product_ui.startup_failure import workspace_in_use_text
from harnessix.product_ui.state_file import prepare_private_directory
from harnessix.product_ui.state_in_use import state_in_use
from harnessix.product_ui.state_store import ClientStateStore
from tests.product_config.conftest import product_config, write_config

_EXPLANATION = "这个工作区正被另一个 Harnessix 使用"


def _configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    """工作区、配置文件，以及一个产品已经建好`runtime`的状态目录（像运行过一次那样）。"""
    monkeypatch.setenv("PRIMARY_API_KEY", "in-use-primary")
    monkeypatch.setenv("BACKUP_API_KEY", "in-use-backup")
    monkeypatch.delenv("HARNESSIX_PRODUCT_STATE_DIRECTORY", raising=False)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    return (
        workspace,
        write_config(tmp_path / "config.json", product_config()),
        _used_state(tmp_path),
    )


def _used_state(tmp_path: Path) -> Path:
    """按产品的顺序建状态目录：客户端先建私有的状态目录，服务端再建`runtime`。"""
    state = tmp_path / "state"
    prepare_private_directory(state)
    _private_root(state / "runtime")
    return state


def _no_interface(*_: object) -> None:
    pytest.fail("不得打开界面")


def test_the_check_tells_a_held_session_from_a_free_or_missing_one(tmp_path: Path) -> None:
    runtime = tmp_path / "state" / "runtime"
    assert not state_in_use(runtime)
    runtime = _used_state(tmp_path) / "runtime"
    assert not state_in_use(runtime)
    with product_state_owner(runtime):
        assert state_in_use(runtime)
    assert not state_in_use(runtime)


def test_the_explanation_names_both_holders_and_how_to_continue() -> None:
    text = workspace_in_use_text()
    assert text.startswith(f"Harnessix 无法启动：{_EXPLANATION}")
    assert "Ctrl+Q" in text and "harnessix exec" in text and "重新运行" in text
    assert "server_closed" not in text and "product_state_busy" not in text


def test_exec_explains_a_held_session_before_starting_a_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace, config, state = _configured(tmp_path, monkeypatch)
    monkeypatch.setattr(exec_cli, "_run_turn", lambda launch: pytest.fail("不得启动服务端"))
    arguments = ["--prompt", "任务", "--workspace", str(workspace), "--trust-workspace"]
    arguments += ["--config", str(config), "--state-directory", str(state)]

    with product_state_owner(state / "runtime"), pytest.raises(SystemExit) as refused:
        exec_cli.exec_main(arguments)

    assert refused.value.code == exec_cli.EXIT_NOT_READY
    captured = capsys.readouterr()
    assert _EXPLANATION in captured.err and captured.out == ""


def test_code_explains_a_held_session_before_opening_the_interface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace, config, state = _configured(tmp_path, monkeypatch)
    monkeypatch.setattr(product_cli, "confirm_workspace_trust", lambda *args, **kwargs: True)
    monkeypatch.setattr(product_cli, "_product_app_type", lambda: _no_interface)
    arguments = [str(workspace), "--config", str(config), "--state-directory", str(state)]

    with product_state_owner(state / "runtime"), pytest.raises(SystemExit) as refused:
        product_cli.code_main(arguments)

    assert refused.value.code == 2
    captured = capsys.readouterr()
    assert _EXPLANATION in captured.err and "client_state_busy" not in captured.err


def test_a_second_interface_gets_the_same_explanation_even_if_the_first_lost_its_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """第一个界面还开着、它的服务端已经退出：服务端的锁是空的，但界面的状态锁仍被占着。"""
    workspace, config, state = _configured(tmp_path, monkeypatch)
    monkeypatch.setattr(product_cli, "confirm_workspace_trust", lambda *args, **kwargs: True)
    monkeypatch.setattr(product_cli, "_product_app_type", lambda: _no_interface)
    arguments = [str(workspace), "--config", str(config), "--state-directory", str(state)]

    first = ClientStateStore(state, workspace_identity=str(workspace.absolute()))
    with first, pytest.raises(SystemExit) as refused:
        product_cli.code_main(arguments)

    assert refused.value.code == 2
    captured = capsys.readouterr()
    assert _EXPLANATION in captured.err and "client_state_busy" not in captured.err
