"""旧数据的用户入口（ADR 0200）：`code`与`exec`给出导出与清理的步骤，`data export`给出JSON错误，
`data delete`照样能清理当前版本读不了的状态目录。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from harnessix import exec_cli
from harnessix.product_config.state_owner.owner import product_state_owner
from harnessix.product_ui import cli as product_cli
from harnessix.product_ui import data_cli
from harnessix.product_ui.startup_failure import CLEANUP_COMMAND_LABEL
from harnessix.session.migration_catalog import current_migration_checksums
from tests.product_config.conftest import product_config, write_config

# Session库文件头的本产品标识（ASCII“HXSK”）。
_SESSION_APPLICATION_ID = 0x4858534B


def old_state_directory(path: Path) -> Path:
    """造一个跑过旧版本的状态目录：`runtime/sessions.db`只应用了前 28 个迁移，带状态锚。"""
    runtime = path / "runtime"
    runtime.mkdir(parents=True, mode=0o700)
    # 产品建状态目录时就收为仅本人可访问；不收紧时预检会另报“状态目录不可写”。
    path.chmod(0o700)
    checksums = current_migration_checksums()
    with closing(sqlite3.connect(runtime / "sessions.db")) as database, database:
        database.execute(f"PRAGMA application_id = {_SESSION_APPLICATION_ID}")
        database.execute(
            "CREATE TABLE agent_migrations (version INTEGER PRIMARY KEY, checksum TEXT NOT NULL)"
        )
        database.executemany(
            "INSERT INTO agent_migrations VALUES (?, ?)",
            [(version, checksums[version]) for version in range(1, 29)],
        )
    with product_state_owner(runtime):
        pass
    return path


def runtime_digest(state: Path) -> dict[str, str]:
    runtime = state / "runtime"
    return {
        item.relative_to(runtime).as_posix(): hashlib.sha256(item.read_bytes()).hexdigest()
        for item in sorted(runtime.rglob("*"))
        if item.is_file()
    }


def _run_data(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, object]:
    code = 0
    try:
        data_cli.data_main(list(argv))
    except SystemExit as exited:
        code = int(exited.code or 0)
    return code, json.loads(capsys.readouterr().out)


def test_data_export_refuses_old_state_as_json_without_starting_a_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    state = old_state_directory(tmp_path / "state")
    before = runtime_digest(state)
    started: list[object] = []
    monkeypatch.setattr(data_cli, "_client", lambda *args: started.append(args))
    output = tmp_path / "export.json"

    code, result = _run_data(
        capsys, "export", str(workspace), "--output", str(output), "--state-directory", str(state)
    )

    assert code == 2 and isinstance(result, dict)
    assert result["code"] == "product_state_version_unsupported"
    assert "sessions.db" in result["message"] and "harnessix data delete" in result["message"]
    assert started == [] and not output.exists()
    assert runtime_digest(state) == before


def test_data_diagnostics_names_the_old_state_in_both_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    state = old_state_directory(tmp_path / "state")
    monkeypatch.setattr(data_cli, "_client", lambda *args: pytest.fail("不得启动服务端"))
    output = tmp_path / "diagnostics.json"

    data_cli.data_main(
        ["diagnostics", str(workspace), "--output", str(output), "--state-directory", str(state)]
    )

    capsys.readouterr()
    diagnostics = json.loads(output.read_text(encoding="utf-8"))
    assert diagnostics["threads_error"] == "product_state_version_unsupported"
    checks = {item["check_id"]: item for item in diagnostics["doctor"]["checks"]}
    assert checks["product_state_format"]["code"] == "product_state_version_unsupported"


def test_data_delete_cleans_a_state_directory_the_current_version_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(data_cli, "workspaces_root", lambda: tmp_path / "root")
    monkeypatch.delenv("HARNESSIX_PRODUCT_STATE_DIRECTORY", raising=False)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    state = old_state_directory(tmp_path / "state")

    code, result = _run_data(
        capsys,
        "delete",
        "--workspace",
        str(workspace),
        "--state-directory",
        str(state),
        "--confirm",
        state.name,
    )

    assert code == 0 and result == [{"deleted": "state"}]
    assert not state.exists()


def _configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setenv("PRIMARY_API_KEY", "old-state-primary")
    monkeypatch.setenv("BACKUP_API_KEY", "old-state-backup")
    monkeypatch.delenv("HARNESSIX_PRODUCT_STATE_DIRECTORY", raising=False)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    return workspace, write_config(tmp_path / "config.json", product_config())


def test_code_explains_old_state_with_export_and_exact_cleanup_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace, config = _configured(tmp_path, monkeypatch)
    state = old_state_directory(tmp_path / "state")
    before = runtime_digest(state)
    monkeypatch.setattr(product_cli, "confirm_workspace_trust", lambda *args, **kwargs: True)
    monkeypatch.setattr(product_cli, "_product_app_type", lambda: pytest.fail("不得打开界面"))

    with pytest.raises(SystemExit) as refused:
        product_cli.code_main(
            [str(workspace), "--config", str(config), "--state-directory", str(state)]
        )

    assert refused.value.code == 2
    err = capsys.readouterr().err
    assert "状态目录里有旧版本写入的数据" in err
    assert "harnessix data export" in err and "--state-directory" in err
    expected = product_cli.data_delete_command(
        workspace.absolute(), state.absolute(), explicit_state_directory=True
    )
    assert f"{CLEANUP_COMMAND_LABEL}{expected}" in err
    assert "--confirm state" in expected
    assert runtime_digest(state) == before


def test_exec_explains_old_state_before_starting_a_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace, config = _configured(tmp_path, monkeypatch)
    state = old_state_directory(tmp_path / "state")
    monkeypatch.setattr(exec_cli, "_run_turn", lambda launch: pytest.fail("不得启动服务端"))

    with pytest.raises(SystemExit) as refused:
        exec_cli.exec_main(
            [
                "--prompt",
                "任务",
                "--workspace",
                str(workspace),
                "--trust-workspace",
                "--config",
                str(config),
                "--state-directory",
                str(state),
            ]
        )

    assert refused.value.code == exec_cli.EXIT_NOT_READY
    captured = capsys.readouterr()
    assert "状态目录里有旧版本写入的数据" in captured.err and CLEANUP_COMMAND_LABEL in captured.err
    assert captured.out == ""
