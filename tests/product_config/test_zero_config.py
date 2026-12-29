"""用户没有写执行配置时，按本机沙箱自动给出命令工具；评测启动不受影响。"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import pytest

from harnessix.product_config.action_codec import load_product_action_config
from harnessix.product_config.action_contracts import build_product_action_config
from harnessix.product_config.zero_config import (
    ZERO_CONFIG_ENVIRONMENT,
    zero_config_action_config,
    zero_config_shell,
)
from harnessix.product_ui import cli
from harnessix.sandbox.probe import SandboxStatus

pytestmark = pytest.mark.skipif(os.name != "posix", reason="零配置命令只在POSIX平台生成")


def test_sandbox_available_yields_sandboxed_and_host_commands() -> None:
    ready = SandboxStatus("bubblewrap")
    config = zero_config_action_config({"SHELL": "/bin/sh"}, sandbox=lambda: ready)
    profiles = {item.profile_id: item for item in config.native_process_profiles}
    assert [*profiles] == ["host-shell", "shell"]
    assert profiles["shell"].backend == "bubblewrap"
    assert profiles["shell"].workspace_mode == "read_write"
    assert profiles["host-shell"].backend == "host"
    assert config.workspace_patch_enabled


def test_sandbox_unavailable_yields_only_host_command_with_reason() -> None:
    broken = SandboxStatus("bubblewrap", "bubblewrap_preflight_failed")
    (profile,) = zero_config_action_config({}, sandbox=lambda: broken).native_process_profiles
    assert profile.backend == "host"
    assert "本机沙箱不可用（bubblewrap_preflight_failed）" in profile.description


def test_shell_follows_login_shell_only_when_supported(tmp_path: Path) -> None:
    assert zero_config_shell({"SHELL": "/usr/bin/fish"}) == "/bin/sh"
    assert zero_config_shell({"SHELL": "relative/zsh"}) == "/bin/sh"
    assert zero_config_shell({}) == "/bin/sh"
    for candidate in ("/bin/zsh", "/bin/bash"):
        if Path(candidate).is_file():
            assert zero_config_shell({"SHELL": candidate}) == candidate


def test_omitted_config_keeps_old_builtin_unless_explicitly_requested() -> None:
    """评测与程序化启动不请求零配置，内建配置与原来逐字相同。"""

    assert load_product_action_config(None).config == build_product_action_config()
    requested = load_product_action_config(None, zero_config=True, environ={"SHELL": "/bin/sh"})
    assert requested.source_kind == "builtin"
    assert requested.config.native_process_profiles


def test_user_entry_requests_zero_config_explicitly_without_touching_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def request(action_config: str | None):
        arguments = argparse.Namespace(
            config=str(tmp_path / "config.json"),
            action_config=action_config,
            profile=None,
            workspace=str(tmp_path),
            state_directory=str(tmp_path / "state"),
            git_executable=None,
        )
        return cli._preflight_request(arguments, mode="doctor", require_tui=False)

    def server(action_config: Path | None) -> tuple[str, ...]:
        return cli._server_command(
            config=tmp_path / "config.json",
            action_config=action_config,
            profile=None,
            workspace=tmp_path,
            runtime_state=tmp_path / "state",
            git_executable=None,
        )

    monkeypatch.delenv(ZERO_CONFIG_ENVIRONMENT, raising=False)
    monkeypatch.delenv("HARNESSIX_PRODUCT_ACTION_CONFIG", raising=False)
    before = dict(os.environ)
    assert request(None).zero_config_actions
    assert "--zero-config-actions" in server(None)
    assert not request(str(tmp_path / "actions.json")).zero_config_actions
    assert "--zero-config-actions" not in server(tmp_path / "actions.json")
    assert dict(os.environ) == before
    monkeypatch.setenv(ZERO_CONFIG_ENVIRONMENT, "0")
    assert not request(None).zero_config_actions
    assert "--zero-config-actions" not in server(None)
