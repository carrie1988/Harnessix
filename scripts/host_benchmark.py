"""宿主基准：真实的服务进程配上立即回复的模型，测量产品自身的开销与长时间运行的稳定性。

模型立即回复，所以相邻两次模型请求的间隔就是产品和工具所用的时间。共四个场景，参数是规模：

- `steps`：一轮对话中交替读文件和在沙箱中执行命令，历史不断变长；
- `turns`：同一个会话中的许多轮，期间会压缩历史；
- `sessions`：许多会话各一轮，同时进行 8 个，然后重新启动；
- `restarts`：命令执行到一半时强行结束服务进程，再启动并继续原来的会话。

用法（在仓库根目录，不能以 root 运行）：
    python -m scripts.host_benchmark steps=100 turns=200 sessions=200 restarts=5

标准输出是 JSON，耗时单位是毫秒。超出 `LIMITS` 时退出码为 1。
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from harnessix.protocol.contracts import PublicBudget, TurnView
from harnessix.sdk import AgentClient, AgentSDKError, SubprocessAgentTransport
from scripts.scripted_openai_server import (
    KEY_VARIABLE,
    Step,
    scripted_config,
    start_scripted_model,
)

# 各项结果的上限。取值约为实测的三倍，用来发现明显的退步，不用于比较细小的差别。
LIMITS = {
    "steps.step_ms.p95": 300,
    "steps.slowdown": 3,
    "turns.turn_ms.p95": 1_500,
    "turns.slowdown": 2,
    "sessions.list_ms.p95": 500,
    "sessions.start_ms": 6_000,
    "restarts.start_ms.p95": 6_000,
    "restarts.replayed": 0,
}

_FILES = 40
_WINDOW_TOKENS = 128_000
_PARALLEL_SESSIONS = 8
_BUDGET = PublicBudget(
    max_steps=1000,
    max_tokens=1_000_000_000,
    timeout_seconds=3600.0,
    max_output_chars=65_536,
    max_tool_calls_per_step=16,
)


class Model:
    """脚本化模型：每轮先调用工具，再结束；记录每次请求到达的时刻。"""

    def __init__(self, workspace: Path) -> None:
        self.calls_per_turn = 2
        # 总共最多调用几次工具。历史压缩后看不到全部步骤，不能只按历史计数。
        self.calls_in_total: float = math.inf
        self.summaries = 0
        # 不为 None 时，每轮只执行这一条命令。
        self.command: str | None = None
        self.arrivals: list[float] = []
        self._workspace = workspace
        self._lock = threading.Lock()

    def __call__(self, request: dict[str, Any]) -> Step | None:
        """决定下一次工具调用。压缩历史的请求不提供工具。"""
        with self._lock:
            if not request.get("tools"):
                self.summaries += 1
                return None
            self.arrivals.append(time.perf_counter())
            step = len(self.arrivals)
        roles = [message["role"] for message in request["messages"]]
        latest = len(roles) - 1 - roles[::-1].index("user")
        done = roles[latest:].count("assistant")
        if self.command is not None:
            return ("execute", {"command": self.command}) if done == 0 else None
        if done >= self.calls_per_turn or step > self.calls_in_total:
            return None
        if done % 2:
            return "execute", {"command": f"echo {step}"}
        name = f"{step % _FILES}.txt"
        return "read_file", {"file_path": str(self._workspace / name)}

    def intervals_ms(self) -> list[float]:
        """相邻两次请求的间隔。"""
        times = self.arrivals
        return [(after - before) * 1000 for before, after in zip(times, times[1:], strict=False)]


class Bench:
    """一个场景使用的工作区、配置和服务进程；每个场景单独准备。"""

    def __init__(self, folder: Path) -> None:
        self.workspace = folder.resolve() / "workspace"
        self.workspace.mkdir()
        for number in range(_FILES):
            text = "".join(f"line {line} of file {number}\n" for line in range(200))
            (self.workspace / f"{number}.txt").write_text(text, encoding="utf-8")
        self.model = Model(self.workspace)
        self._service, url = start_scripted_model(self.model)
        self.state = folder / "state"
        config = folder / "config.json"
        content = scripted_config(url, context_window_tokens=_WINDOW_TOKENS)
        config.write_text(content.model_dump_json(), encoding="utf-8")
        config.chmod(0o600)
        # 与 `harnessix code` 的默认启动方式相同：命令在本机沙箱中执行。
        self._command = [sys.executable, "-m", "harnessix", "agent-server", "--zero-config-actions"]
        self._command += ["--config", str(config), "--workspace", str(self.workspace)]
        self._command += ["--state-directory", str(self.state)]

    @asynccontextmanager
    async def server(self) -> AsyncIterator[AgentClient]:
        """启动服务进程并连接，结束时正常关闭。"""
        client = AgentClient(SubprocessAgentTransport(self._command))
        try:
            await client.initialize()
            yield client
        finally:
            with suppress(AgentSDKError):
                await client.close()

    async def session(self, client: AgentClient) -> UUID:
        """创建会话。"""
        created = await client.create_thread(str(self.workspace), request_id=uuid4().hex)
        return created.thread_id

    async def ask(self, client: AgentClient, session: UUID) -> TurnView:
        """进行一轮对话，直到结束。"""
        await client.start_turn(session, "继续", request_id=uuid4().hex, budget=_BUDGET)
        return await self.settled(client, session)

    async def settled(self, client: AgentClient, session: UUID) -> TurnView:
        """等待最近一轮结束。"""
        cursor = 0
        while (view := (await client.get_thread(session)).latest_turn) is not None:
            if view.completed_at is not None:
                return view
            page = await client.next_events(session, after_cursor=cursor, wait_ms=5_000, limit=256)
            cursor = max(cursor, page.replay.scanned_through)
        raise RuntimeError("会话中还没有对话")

    def usage(self) -> dict[str, float]:
        """服务进程及其子进程占用的内存，与状态目录的大小。"""
        size = sum(path.stat().st_size for path in self.state.rglob("*") if path.is_file())
        memory = sum(memory for memory, _ in _processes().values())
        return {"memory_mb": round(memory / 1024, 1), "state_mb": round(size / 1024**2, 1)}

    def close(self) -> None:
        """停止模型服务。"""
        self._service.shutdown()


def _processes() -> dict[int, tuple[int, str]]:
    """本进程启动的全部进程：进程号对应内存（KiB）与命令行。"""
    listing = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,rss=,args="], capture_output=True, text=True, check=True
    )
    rows = [line.split(None, 3) for line in listing.stdout.splitlines()]
    family = {os.getpid()}
    # 子进程的编号可能小于父进程，反复查找直到不再增加。
    while added := {int(row[0]) for row in rows if int(row[1]) in family} - family:
        family |= added
    family.discard(os.getpid())
    return {int(row[0]): (int(row[2]), row[3]) for row in rows if int(row[0]) in family}


def _spread(values: list[float]) -> dict[str, float]:
    """一组耗时的中位数、95 分位与最大值。"""
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]
    middle = statistics.median(ordered)
    return {"p50": round(middle, 1), "p95": round(p95, 1), "max": round(ordered[-1], 1)}


def _slowdown(values: list[float]) -> float:
    """最后五分之一的中位数是最前五分之一的几倍。"""
    part = max(1, len(values) // 5)
    return round(statistics.median(values[-part:]) / statistics.median(values[:part]), 2)


async def _timed[Value](work: Awaitable[Value]) -> tuple[Value, float]:
    """等待完成，返回结果与毫秒数。"""
    began = time.perf_counter()
    value = await work
    return value, (time.perf_counter() - began) * 1000


def _wait_for_lines(log: Path, count: int) -> None:
    """等待文件达到指定的行数。"""
    while not log.exists() or len(log.read_text().split()) < count:
        time.sleep(0.05)


def _finished(turn: TurnView) -> None:
    """正常结束才算数。"""
    if turn.status != "completed":
        raise RuntimeError(f"一轮对话没有正常完成：{turn.status} {turn.error}")


async def steps(bench: Bench, size: int) -> dict[str, Any]:
    """一轮对话中的许多步。"""
    bench.model.calls_per_turn = bench.model.calls_in_total = size
    async with bench.server() as client:
        _finished(await bench.ask(client, await bench.session(client)))
        spent = bench.model.intervals_ms()
        report = {"step_ms": _spread(spent), "slowdown": _slowdown(spent)}
        return {**report, "compactions": bench.model.summaries, **bench.usage()}


async def turns(bench: Bench, size: int) -> dict[str, Any]:
    """同一个会话中的许多轮。"""
    async with bench.server() as client:
        session, spent = await bench.session(client), []
        for _ in range(size):
            turn, elapsed = await _timed(bench.ask(client, session))
            _finished(turn)
            spent.append(elapsed)
        report = {"turn_ms": _spread(spent), "slowdown": _slowdown(spent)}
        return {**report, "compactions": bench.model.summaries, **bench.usage()}


async def sessions(bench: Bench, size: int) -> dict[str, Any]:
    """许多会话各一轮，然后重新启动。"""
    gate = asyncio.Semaphore(_PARALLEL_SESSIONS)

    async def one(client: AgentClient) -> float:
        async with gate:
            turn, elapsed = await _timed(bench.ask(client, await bench.session(client)))
            _finished(turn)
            return elapsed

    async with bench.server() as client:
        spent, total = await _timed(asyncio.gather(*(one(client) for _ in range(size))))
        used = bench.usage()
    began = time.perf_counter()
    async with bench.server() as client:
        started = (time.perf_counter() - began) * 1000
        listed = [(await _timed(client.list_threads(limit=50)))[1] for _ in range(20)]
    report = {"turn_ms": _spread(spent), "turns_per_second": round(size / total * 1000, 1)}
    return {**report, "start_ms": round(started, 1), "list_ms": _spread(listed), **used}


async def restarts(bench: Bench, size: int) -> dict[str, Any]:
    """命令执行到一半时强行结束，再启动并继续同一个会话。"""
    log, spent, ends = bench.workspace / "runs.log", [], []
    session: UUID | None = None
    for number in range(size):
        async with bench.server() as client:
            session = session or await bench.session(client)
            bench.model.command = f"echo start >> {log}; sleep 60"
            await client.start_turn(session, "执行", request_id=uuid4().hex, budget=_BUDGET)
            await asyncio.to_thread(_wait_for_lines, log, number + 1)
            for pid, (_, command) in _processes().items():
                if "agent-server" in command:
                    os.kill(pid, signal.SIGKILL)
        bench.model.command = None
        began = time.perf_counter()
        async with bench.server() as client:
            spent.append((time.perf_counter() - began) * 1000)
            ends.append((await bench.settled(client, session)).status)
            _finished(await bench.ask(client, session))
    replayed = len(log.read_text().split()) - size
    return {"start_ms": _spread(spent), "interrupted": sorted(set(ends)), "replayed": replayed}


SCENARIOS: dict[str, Callable[[Bench, int], Awaitable[dict[str, Any]]]] = {
    "steps": steps,
    "turns": turns,
    "sessions": sessions,
    "restarts": restarts,
}


def _exceeded(report: dict[str, Any]) -> list[str]:
    """列出超过上限的结果。"""
    problems = []
    for name, limit in LIMITS.items():
        value: Any = report
        for part in name.split("."):
            value = value.get(part) if value is not None else None
        if value is not None and value > limit:
            problems.append(f"{name} = {value}，上限 {limit}")
    return problems


async def _measure(name: str, size: int) -> dict[str, Any]:
    """准备并运行一个场景。"""
    with tempfile.TemporaryDirectory(prefix="hx-", ignore_cleanup_errors=True) as folder:
        bench = Bench(Path(folder))
        try:
            return {"size": size, **await SCENARIOS[name](bench, size)}
        finally:
            bench.close()


def main(arguments: list[str]) -> int:
    """依次运行各个场景。

    Args:
        arguments: 各个场景与规模，形如 `steps=100`。

    Returns:
        有结果超过上限时为 1。
    """
    os.environ.setdefault(KEY_VARIABLE, f"sk-local-{uuid4().hex}")
    report = {}
    for argument in arguments:
        name, _, size = argument.partition("=")
        report[name] = asyncio.run(_measure(name, int(size)))
    problems = _exceeded(report)
    print(json.dumps({"report": report, "exceeded": problems}, ensure_ascii=False, indent=2))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
