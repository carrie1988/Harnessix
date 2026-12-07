"""启动失败的说明：先说原因，再给可照做的命令；不再直接打印整张检查清单（0.10.0b9）。"""

from __future__ import annotations

import os
import shlex
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from harnessix.product_config.contracts import ProductConfigV2
from harnessix.product_config.product_contracts import ProductPreflightCheck, ProductPreflightReport
from harnessix.product_ui import startup_failure
from harnessix.product_ui.startup_failure import startup_failure_text
from tests.product_config.conftest import write_config


def _check(code: str, remediation: str | None, category="secret", status="failed"):
    return ProductPreflightCheck(
        check_id=f"product_{code}",
        category=category,
        requirement="required",
        status=status,
        code=code,
        remediation_id=remediation,
        duration_ms=0,
    )


def _report(*checks: ProductPreflightCheck) -> ProductPreflightReport:
    return ProductPreflightReport.model_construct(
        mode="startup",
        platform="posix",
        checks=checks,
        ready=False,
        generated_at=datetime.now(UTC),
        report_sha256="0" * 64,
    )


def test_missing_key_says_what_to_type_with_the_configured_variable(
    tmp_path: Path, config: ProductConfigV2
) -> None:
    path = write_config(tmp_path / "config.json", config)
    names = [source.environment_variable for source in config.secret_sources]
    text = startup_failure_text(
        _report(
            _check("config_ready", None, category="config", status="passed"),
            _check("secret_unavailable", "set_environment_secret"),
        ),
        path,
    )
    assert text.startswith("Harnessix 无法启动：缺少模型的 API Key。")
    posix, powershell = f"export {names[0]}=你的API Key", f'$env:{names[0]}="你的API Key"'
    command = powershell if os.name == "nt" else posix
    assert command in text
    assert "2. 重新运行刚才的命令。" in text and "harnessix code doctor" in text
    assert "[通过]" not in text and "secret_unavailable" not in text


def test_windows_gets_powershell_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(startup_failure.os, "name", "nt")
    text = startup_failure_text(
        _report(_check("secret_unavailable", "set_environment_secret")), None
    )
    assert '$env:MODEL_API_KEY="你的API Key"' in text and "setx MODEL_API_KEY" in text


def test_several_problems_are_numbered_and_unknown_ones_keep_their_code() -> None:
    text = startup_failure_text(
        _report(
            _check("secret_unavailable", "set_environment_secret"),
            _check("something_new", None, category="workspace"),
        ),
        None,
    )
    assert text.startswith("Harnessix 无法启动，有 2 个问题需要处理：")
    assert "1. 缺少模型的 API Key" in text
    assert "2. 启动检查未通过（something_new）" in text


@pytest.mark.parametrize(
    ("platform", "profile"), [("darwin", "~/.bash_profile（bash）"), ("linux", "~/.bashrc（bash）")]
)
def test_the_persistent_key_hint_names_the_shell_file_each_platform_reads(
    monkeypatch: pytest.MonkeyPatch, platform: str, profile: str
) -> None:
    # Linux的bash交互Shell读~/.bashrc，照macOS写~/.bash_profile会不生效（2026-11-11三平台对照）。
    monkeypatch.setattr(startup_failure.os, "name", "posix")
    monkeypatch.setattr(startup_failure.sys, "platform", platform)
    assert profile in startup_failure.api_key_setup_text(("DEEPSEEK_API_KEY",))


def test_a_failed_config_read_does_not_say_the_model_is_not_configured() -> None:
    """0.10.0b39 Windows：读配置偶尔失败时此前显示“还没有配置模型”，用户会去重新配置。"""
    text = startup_failure_text(
        _report(_check("product_config_unavailable", "retry_config_read", category="config")),
        None,
    )
    assert "还没有配置模型" not in text
    assert "这次没能读取配置文件" in text and "不需要重新配置" in text


def test_old_state_says_export_with_the_old_version_and_gives_the_cleanup_command() -> None:
    """ADR 0200：旧版本数据的说明写明不能读取也不能导出、用旧版本导出，再附上完整清理命令。"""
    check = _check(
        "product_state_version_unsupported", "export_and_delete_old_state", category="state"
    )
    text = startup_failure_text(_report(check), None, cleanup_command="harnessix data delete x")
    assert text.startswith("Harnessix 无法启动：状态目录里有旧版本写入的数据。")
    assert "不能读取，也不能导出" in text and "harnessix data export" in text
    assert f"{startup_failure.CLEANUP_COMMAND_LABEL}harnessix data delete x" in text
    assert startup_failure.CLEANUP_COMMAND_LABEL not in startup_failure_text(_report(check), None)


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_the_cleanup_command_is_quoted_for_the_platform_shell(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    monkeypatch.setattr(startup_failure.os, "name", platform)
    workspace, state = Path("/work/my repo"), Path("/state/dir with space")
    command = startup_failure.data_delete_command(workspace, state, explicit_state_directory=True)
    arguments = [
        "harnessix",
        "data",
        "delete",
        "--workspace",
        str(workspace),
        "--state-directory",
        str(state),
        "--confirm",
        "dir with space",
    ]
    if platform == "posix":
        assert shlex.split(command) == arguments
    else:
        assert command == subprocess.list2cmdline(arguments)
    default = startup_failure.data_delete_command(
        workspace, Path("/state/abc"), explicit_state_directory=False
    )
    assert "--state-directory" not in default and default.endswith("--confirm abc")


def test_non_private_state_directory_says_it_was_probably_copied_and_how_to_continue() -> None:
    """状态目录不是私有目录（常见于复制过来的目录）时，说明原因和两种改法，不再只说“不可写”。"""
    text = startup_failure_text(
        _report(_check("state_not_private", "use_private_state_directory", category="state")),
        None,
    )
    assert text.startswith("Harnessix 无法启动：状态目录不是 Harnessix 的私有目录。")
    assert "复制" in text and "原来的状态目录" in text and "--state-directory" in text
    assert "state_not_private" not in text
