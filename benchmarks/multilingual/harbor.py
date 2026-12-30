"""用 Harbor 完成一道 SWE-bench 任务：启动任务容器，安装 Agent，运行后取回补丁与事件。"""

import asyncio
import hashlib
import json
import os
import signal
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentweft_eval import Answer, Case, Response, Step, Unreachable, Usage
from pydantic import JsonValue, ValidationError

from benchmarks.steps import SERVICE_FAILURES, read_events, steps_of

# 由 Agent 负责的 Harbor 异常：退出码不为 0、拒绝执行与超时。其他异常是任务容器的故障。
_AGENT_EXCEPTIONS = {"NonZeroAgentExitCodeError", "AgentSafetyRefusalError", "AgentTimeoutError"}


@dataclass(frozen=True, slots=True, kw_only=True)
class Harbor:
    """一台评测机上的 Harbor，各组别共用。

    Attributes:
        program: Harbor 命令，安装在它自己的环境中。
        tasks: 任务目录，每个任务一个子目录。
        jobs: 保存运行结果的目录。
        compose: 任务容器使用的附加 Compose 文件。
        variables: Compose 文件使用的环境变量。
    """

    program: Path
    tasks: Path
    jobs: Path
    compose: tuple[Path, ...]
    variables: Mapping[str, str]


class HarborTarget:
    """一个组别：用指定的 Agent 完成任务。

    Attributes:
        harbor: 评测机上的 Harbor。
        agent: Harbor 的 Agent 配置。
        code: 提供 Agent 适配代码的仓库目录。
    """

    def __init__(self, harbor: Harbor, agent: Mapping[str, Any], code: Path) -> None:
        """绑定评测机与 Agent。

        Args:
            harbor: 评测机上的 Harbor。
            agent: Harbor 的 Agent 配置。
            code: 提供 Agent 适配代码的仓库目录。
        """
        self.harbor = harbor
        self.agent = agent
        self.code = code

    async def ask(self, case: Case, key: str) -> Response:
        """完成一道任务。

        Args:
            case: 用例，输入是任务目录的名称。
            key: 本次执行的标识，用作运行目录的前缀。

        Returns:
            补丁的位置与摘要、用量与步骤。没有正常结束时也带有补丁，官方判分仍会检查它。

        Raises:
            Unreachable: 任务容器或模型服务的故障，可以重跑。
        """
        self.harbor.jobs.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix=f"{key}-", dir=self.harbor.jobs))
        await self._run(str(case.input), folder)
        return read_response(folder, self.harbor.jobs)

    async def _run(self, task: str, folder: Path) -> None:
        """运行一次 Harbor，直到结束。

        Args:
            task: 任务目录的名称。
            folder: 本次执行的目录。
        """
        config = folder / "config.json"
        job = {
            "job_name": "job",
            "jobs_dir": str(folder),
            "n_attempts": 1,
            "n_concurrent_trials": 1,
            "retry": {"max_retries": 0},
            "environment": {"extra_docker_compose": [str(path) for path in self.harbor.compose]},
            "agents": [dict(self.agent)],
            "tasks": [{"path": str(self.harbor.tasks / task)}],
            # 由官方判分决定是否解决；Harbor 自带的判分要访问外网。
            "verifier": {"disable": True},
        }
        config.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
        variables = {
            **os.environ,
            **self.harbor.variables,
            **{"HARBOR_TELEMETRY": "0", "LITELLM_LOCAL_MODEL_COST_MAP": "True", "TZ": "UTC"},
            "PYTHONPATH": f"{self.code}{os.pathsep}{self.code / 'packages/evalkit/src'}",
        }
        with (folder / "harbor.log").open("wb") as log:
            process = await asyncio.create_subprocess_exec(
                *(str(self.harbor.program), "run", "--config", str(config)),
                env=variables,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=log,
                stderr=log,
            )
            try:
                await process.wait()
            finally:
                if process.returncode is None:
                    # 与 Ctrl+C 相同，让 Harbor 删除任务容器之后再退出。
                    process.send_signal(signal.SIGINT)
                    await process.wait()


def read_response(folder: Path, root: Path) -> Response:
    """读取一次运行的结果。

    Args:
        folder: 本次执行的目录。
        root: 保存全部运行结果的目录，补丁的位置相对它记录。

    Returns:
        执行结果。

    Raises:
        Unreachable: 任务容器或模型服务的故障，或没有导出补丁，可以重跑。
    """
    found = next(folder.glob("job/*/result.json"), None)
    if found is None:
        raise Unreachable("Harbor 没有给出结果")
    trial, result = found.parent, json.loads(found.read_text(encoding="utf-8"))
    agent = result.get("agent_result") or {}
    native = (agent.get("metadata") or {}).get("harnessix") or {}
    failure = _failure(result, native)
    patch = trial / "agent" / "patch.diff"
    # 没有改动时补丁是空文件；文件不存在说明导出失败，官方不能判分，也不能算作没有解决。
    if not patch.exists():
        raise Unreachable("没有导出补丁")
    body = patch.read_bytes()
    output: dict[str, JsonValue] = {
        "patch": str(patch.relative_to(root)),
        "sha256": hashlib.sha256(body).hexdigest(),
        "bytes": len(body),
    }
    usage = Usage(
        input_tokens=native.get("observed_input_tokens", agent.get("n_input_tokens")),
        output_tokens=native.get("observed_output_tokens", agent.get("n_output_tokens")),
    )
    answer = Answer(
        output=output,
        error={"code": failure} if failure else None,
        steps=_steps(trial / "agent" / "harnessix-events.jsonl"),
    )
    return Response("system_error" if failure else "completed", answer, usage)


def _failure(result: Mapping[str, Any], native: Mapping[str, Any]) -> str | None:
    """得出任务没有正常完成的原因。

    Args:
        result: Harbor 的结果。
        native: Harnessix 适配器写入的协议摘要；其他 Agent 没有。

    Returns:
        原因码；正常完成时为 None。

    Raises:
        Unreachable: 责任不在 Agent。
    """
    raised: str | None = (result.get("exception_info") or {}).get("exception_type")
    name = (result.get("agent_info") or {}).get("name")
    if name is None or (raised and raised not in _AGENT_EXCEPTIONS):
        raise Unreachable(raised or "Agent 没有启动")
    if name != "harnessix" or raised == "AgentTimeoutError":
        return raised
    reason, code = native.get("protocol_reason"), native.get("native_failure_code")
    if reason == "completed":
        return raised
    if reason == "server_unavailable" or code in SERVICE_FAILURES:
        raise Unreachable(code or reason)
    if reason in ("deadline_exceeded", "intervention_required"):
        return str(reason)
    if not raised:
        raise Unreachable("没有取得完整的结果")
    return str(code or raised)


def _steps(events: Path) -> tuple[Step, ...] | None:
    """读取步骤。

    Args:
        events: 事件文件，只有 Harnessix 会写。

    Returns:
        步骤；没有事件，或旧版本的事件已不能识别时为 None。
    """
    try:
        return steps_of(read_events(events)) or None
    except ValidationError:
        return None
