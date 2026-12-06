"""Agent Server启动途中收到SIGTERM：先取消启动、结束已启动的MCP Server，再按SIGTERM退出。

客户端在启动途中退出时（终端界面启动期间按Ctrl+Q）关闭stdin，等10秒后发SIGTERM。MCP SDK在
POSIX上把Server放进独立的进程会话，Agent Server被SIGTERM直接结束时，不读输入的Server会一直
留着。Windows上SDK用Job Object，Agent Server结束时Server随之结束，不在这里测。
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from pathlib import Path

import pytest

from harnessix.product_config.mcp_status import mcp_server_statuses
from harnessix.product_config.mcp_trust import mcp_trust_path, trust_mcp_server
from tests.product_runtime.test_protocol_publication_cli import offline_config

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="Windows上SDK用Job Object，Agent Server结束时Server随之结束"
)

# 启动后写下自己的PID，然后不读输入、也不回应握手，一直睡。
_HUNG_SERVER = (
    "import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(600)\n"
)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _written_pid(pid_file: Path) -> int | None:
    text = pid_file.read_text(encoding="utf-8") if pid_file.exists() else ""
    return int(text) if text else None


async def _read_pid(pid_file: Path) -> int:
    async with asyncio.timeout(30):
        while (pid := _written_pid(pid_file)) is None:  # noqa: ASYNC110 - 等别的进程写文件
            await asyncio.sleep(0.05)
    return pid


async def _wait_gone(pid: int) -> bool:
    try:
        async with asyncio.timeout(10):
            while _alive(pid):  # noqa: ASYNC110 - 等别的进程退出，没有可订阅的事件
                await asyncio.sleep(0.05)
    except TimeoutError:
        return False
    return True


async def test_sigterm_during_mcp_startup_ends_the_server_that_is_still_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".harnessix").mkdir(parents=True)
    script, pid_file = tmp_path / "hung.py", tmp_path / "hung.pid"
    script.write_text(_HUNG_SERVER, encoding="utf-8")
    server = {"command": sys.executable, "args": [str(script), str(pid_file)]}
    (home / ".harnessix/mcp.json").write_text(json.dumps({"mcpServers": {"hung": server}}))
    monkeypatch.setenv("HOME", str(home))
    resolved = mcp_server_statuses(os.environ, home=home).servers[0].resolved
    assert resolved is not None
    trust_mcp_server(mcp_trust_path(home), "hung", resolved.fingerprint)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    process = await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "harnessix", "agent-server"),
        *("--config", str(offline_config(tmp_path, monkeypatch))),
        *("--workspace", str(workspace), "--state-directory", str(tmp_path / "state")),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    hung_pid = None
    try:
        hung_pid = await _read_pid(pid_file)
        # 客户端退出时的做法：先关闭stdin，等不到退出再发SIGTERM。
        assert process.stdin is not None
        process.stdin.close()
        process.send_signal(signal.SIGTERM)
        await asyncio.wait_for(process.wait(), 15)

        assert process.returncode == -signal.SIGTERM
        assert await _wait_gone(hung_pid), "启动中的MCP Server在Agent Server退出后仍在运行"
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        if hung_pid is not None and _alive(hung_pid):
            os.kill(hung_pid, signal.SIGKILL)
