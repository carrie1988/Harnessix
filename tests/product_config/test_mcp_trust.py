"""用户信任的是当时的 MCP 服务：定义或命令文件变化后，要重新确认才会启动。"""

import json
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from harnessix.product_config.mcp_config import mcp_config_path
from harnessix.product_config.mcp_status import mcp_server_statuses, trusted_mcp_servers
from harnessix.product_config.mcp_trust import mcp_trust_path, trust_mcp_server


@pytest.fixture
def command(tmp_path: Path) -> Path:
    """MCP 服务的命令文件。"""
    path = tmp_path / ("server.exe" if sys.platform == "win32" else "server")
    path.write_bytes(b"one")
    path.chmod(0o755)
    return path


@pytest.fixture
def configure(tmp_path: Path, command: Path) -> Callable[..., None]:
    """写入 MCP 配置，参数覆盖默认的定义。"""

    def write(**changes: object) -> None:
        path = mcp_config_path(tmp_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        server = {"command": str(command), "args": ["serve"], "env": {"MODE": "a"}, **changes}
        path.write_text(json.dumps({"mcpServers": {"notes": server}}), encoding="utf-8")

    return write


@pytest.fixture
def trusted(tmp_path: Path, configure: Callable[..., None]) -> None:
    """用户已经信任这个服务。"""
    configure()
    (status,) = mcp_server_statuses({}, home=tmp_path).servers
    assert (status.state, status.resolved is None) == ("untrusted", False)
    trust_mcp_server(mcp_trust_path(tmp_path), "notes", status.resolved.fingerprint)
    assert [item.definition.server_id for item in trusted_mcp_servers({}, home=tmp_path)] == [
        "notes"
    ]


def _state(home: Path) -> str:
    (status,) = mcp_server_statuses({}, home=home).servers
    return status.state


@pytest.mark.usefixtures("trusted")
def test_replacing_the_command_file_ends_the_trust(tmp_path: Path, command: Path) -> None:
    command.write_bytes(b"two")
    assert _state(tmp_path) == "changed"
    assert trusted_mcp_servers({}, home=tmp_path) == ()

    command.write_bytes(b"one")
    assert _state(tmp_path) == "trusted"


@pytest.mark.usefixtures("trusted")
@pytest.mark.parametrize("changes", [{"args": ["serve", "--all"]}, {"env": {"MODE": "b"}}])
def test_changing_the_definition_ends_the_trust(tmp_path: Path, configure, changes) -> None:
    configure(**changes)
    assert _state(tmp_path) == "changed"
    assert trusted_mcp_servers({}, home=tmp_path) == ()
