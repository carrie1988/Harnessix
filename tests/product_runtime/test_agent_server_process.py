"""把 `harnessix agent-server` 作为真实的子进程启动，不替换任何部分，也不调用模型。"""

import asyncio
import json
import os
import signal
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest

from harnessix.product_config.contracts import ProductConfigV2
from harnessix.product_config.mcp_config import mcp_config_path
from harnessix.product_config.mcp_status import mcp_server_statuses
from harnessix.product_config.mcp_trust import mcp_trust_path, trust_mcp_server
from tests.product_config.conftest import write_config

_KEY = "sk-primary-0123456789"
# 启动后写下自己的进程编号，然后不读输入、也不回应，一直睡。
_HUNG_SERVER = (
    "import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(600)\n"
)

type Launch = Callable[[], AsyncIterator[asyncio.subprocess.Process]]


@pytest.fixture
def launch(tmp_path: Path, config: ProductConfigV2, monkeypatch: pytest.MonkeyPatch) -> Launch:
    """启动服务端，退出时确保它已经结束。"""
    monkeypatch.setenv("PRIMARY_API_KEY", _KEY)
    monkeypatch.setenv("BACKUP_API_KEY", "sk-backup-0123456789")
    path = write_config(tmp_path / "config.json", config)
    (tmp_path / "workspace").mkdir()

    @asynccontextmanager
    async def start() -> AsyncIterator[asyncio.subprocess.Process]:
        process = await asyncio.create_subprocess_exec(
            *(sys.executable, "-m", "harnessix", "agent-server", "--config", str(path)),
            *("--workspace", str(tmp_path / "workspace")),
            *("--state-directory", str(tmp_path / "state")),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            yield process
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    return start


def _frame(method: str, params: dict, identity: object = None) -> bytes:
    """生成一条请求；没有编号的是通知。"""
    frame = {"jsonrpc": "2.0", "method": method, "params": params}
    return json.dumps(frame if identity is None else {**frame, "id": identity}).encode() + b"\n"


async def test_a_session_over_stdio_never_echoes_a_key(launch: Launch, tmp_path: Path) -> None:
    """客户端误把密钥写进请求时直接拒绝；输出、错误输出与状态目录中都没有密钥。"""
    hello = {
        "protocolVersion": "2.0",
        "clientInfo": {"name": "test", "version": "1"},
        "clientInstanceId": str(uuid4()),
    }
    async with launch() as process:
        received: list[bytes] = []

        async def exchange(frame: bytes) -> dict:
            process.stdin.write(frame)
            await process.stdin.drain()
            received.append(await asyncio.wait_for(process.stdout.readline(), 30))
            return json.loads(received[-1])

        for frame in (
            _frame("initialize", hello, _KEY),
            _frame("initialize", {**hello, _KEY: "x"}, 2),
        ):
            assert (await exchange(frame))["error"]["data"]["code"] == "public_input_secret_leak"
        assert "result" in await exchange(_frame("initialize", hello, 3))
        process.stdin.write(_frame("notifications/initialized", {}))
        assert (await exchange(_frame("thread/list", {}, 4)))["result"]["threads"] == []
        # 客户端关闭输入后，服务端自行退出。
        process.stdin.close()
        await asyncio.wait_for(process.wait(), 30)
        assert (process.returncode, await process.stderr.read()) == (0, b"")
    assert _KEY.encode() not in b"".join(received)
    files = [path for path in (tmp_path / "state").rglob("*") if path.is_file()]  # noqa: ASYNC240
    assert files and not any(_KEY.encode() in path.read_bytes() for path in files)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows 上 MCP 服务随服务端一起结束")
async def test_mcp_servers_end_when_the_client_leaves_during_startup(
    launch: Launch, tmp_path: Path
) -> None:
    """客户端在启动途中退出时先关闭输入，等不到退出再发 SIGTERM；MCP 服务不能留在系统中。"""
    script, pid_file = tmp_path / "hung.py", tmp_path / "hung.pid"
    script.write_text(_HUNG_SERVER, encoding="utf-8")
    server = {"command": sys.executable, "args": [str(script), str(pid_file)]}
    path, trust = mcp_config_path(), mcp_trust_path()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": {"hung": server}}), encoding="utf-8")
    (status,) = mcp_server_statuses(os.environ).servers
    trust_mcp_server(trust, "hung", status.resolved.fingerprint)
    try:
        async with launch() as process:
            pid = await _written_pid(pid_file)
            process.stdin.close()
            process.send_signal(signal.SIGTERM)
            await asyncio.wait_for(process.wait(), 20)
            assert process.returncode == -signal.SIGTERM
            await _gone(pid)
    finally:
        path.unlink()
        trust.unlink()


async def _written_pid(path: Path) -> int:
    """等待另一个进程写下编号。"""
    async with asyncio.timeout(30):
        while not (path.exists() and path.read_text()):  # noqa: ASYNC110, ASYNC240
            await asyncio.sleep(0.05)
    return int(path.read_text())  # noqa: ASYNC240


async def _gone(pid: int) -> None:
    """等待一个进程结束；超时说明它留了下来。"""
    try:
        async with asyncio.timeout(10):
            while True:
                os.kill(pid, 0)
                await asyncio.sleep(0.05)
    except ProcessLookupError:
        return
    except TimeoutError:
        os.kill(pid, signal.SIGKILL)
        raise AssertionError("服务端退出后，MCP 服务仍在运行") from None
