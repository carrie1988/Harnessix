"""一道工程任务：准备独立的仓库，交给 Harnessix 完成，再查看仓库的实际状态。"""

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agentweft_eval import Answer, Case, Response, Unreachable, Usage
from pydantic import BaseModel, ConfigDict

from benchmarks.steps import SERVICE_FAILURES, read_events, steps_of
from harnessix.coding.containers import Container
from harnessix.product_config.action_contracts import (
    ProductProcessProfile,
    build_product_action_config,
    build_product_process_profile,
)
from harnessix.product_config.zero_config import zero_config_action_config
from harnessix.sandbox.containers import container_problem

# 任务仓库。
_REPOSITORIES = Path(__file__).parent / "repositories"
# 各语言的检查使用的镜像与程序。
IMAGES = {
    "python": "python@sha256:efcdfa6a6b2fd2afb9c7dfa9a5b288a6f68338b5cfdebe6b637d986067d85757",
    "javascript": "node@sha256:1b2479dd35a99687d6638f5976fd235e26c5b37e8122f786fcd5fe231d63de5b",
}
_PROGRAMS = {"python": "/usr/local/bin/python", "javascript": "/usr/local/bin/node"}
# 每道题的预算。
BUDGET = {"max-steps": 16, "max-tokens": 400_000, "timeout-seconds": 900}
# 不使用本机的 Git 配置，仓库内容在任何电脑上都相同。
_GIT_VARIABLES = {
    **{"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
    **{"GIT_AUTHOR_NAME": "benchmark", "GIT_AUTHOR_EMAIL": "benchmark@example.invalid"},
    **{"GIT_COMMITTER_NAME": "benchmark", "GIT_COMMITTER_EMAIL": "benchmark@example.invalid"},
}


class _Input(BaseModel):
    """数据集中的一道任务。

    Attributes:
        instruction: 任务说明。
        repository: 任务仓库的目录名。
        tree: 仓库内容的 Git 树编号，内容改变后任务不能再与以前的结果比较。
        editable: 允许修改的文件。
        language: 仓库的语言。
        check: 固定检查的说明与参数。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    instruction: str
    repository: str
    tree: str
    editable: tuple[str, ...]
    language: str
    check: Mapping[str, Any]


class Task:
    """一道任务与它的工作目录。

    Attributes:
        workspace: 任务仓库，已提交初始内容。
    """

    def __init__(self, case: Case, root: Path, images: Mapping[str, str]) -> None:
        """准备仓库。

        Args:
            case: 用例。
            root: 存放本次执行全部文件的空目录。
            images: 各语言使用的镜像。

        Raises:
            ValueError: 仓库内容与数据集记录的不同。
        """
        self._task = _Input.model_validate(case.input)
        self._check_id, self._root, self._image = check_id(case), root, images[self._task.language]
        self.workspace = root / "workspace"
        ignored = shutil.ignore_patterns("__pycache__")
        shutil.copytree(_REPOSITORIES / self._task.repository, self.workspace, ignore=ignored)
        for command in (("init", "--quiet"), ("add", "--all"), ("commit", "--quiet", "-m", "base")):
            self._git(*command)
        self._base = self._git("rev-parse", "HEAD")
        if self._git("rev-parse", "HEAD^{tree}") != self._task.tree:
            raise ValueError(f"仓库 {self._task.repository} 的内容与数据集记录的不同")

    @property
    def prompt(self) -> str:
        """交给 Agent 的说明，写明全部会判分的要求。"""
        files, check = "、".join(self._task.editable), self._check_id
        answer = {
            "summary": "实现说明",
            "changed_paths": list(self._task.editable),
            "tests": [{"profile": check, "passed": True}],
        }
        return (
            f"{self._task.instruction}\n\n"
            f"先运行固定的 {check} 检查，确认问题存在；只允许修改 {files}；修改之后再次运行检查，"
            "通过后核对 Git 状态和差异，不要暂存或提交。最终回答只能是一个 JSON 对象，"
            f"不包含 Markdown 围栏或其他文字，格式为：{json.dumps(answer, ensure_ascii=False)}"
        )

    def profile(self) -> ProductProcessProfile:
        """固定检查的容器配置。

        Returns:
            执行配置。

        Raises:
            Unreachable: 本机没有安装 Docker。
        """
        docker = shutil.which("docker")
        if docker is None:
            raise Unreachable("没有安装 Docker")
        return build_product_process_profile(
            profile_id=self._check_id,
            version="1",
            description=self._task.check["description"],
            container_engine=docker,
            image=self._image,
            program=_PROGRAMS[self._task.language],
            arguments=tuple(self._task.check["arguments"]),
            timeout_seconds=60,
            max_output_bytes=64 * 1024,
            cpu_limit=0.5,
            memory_bytes=128 * 1024 * 1024,
            process_limit=32,
        )

    async def check(self) -> bool:
        """运行固定检查。

        Returns:
            是否通过。
        """
        container = Container(self.profile(), self.workspace, self._root / "private", {})
        return (await container.run("")).exit_code == 0

    async def outcome(self) -> dict[str, Any]:
        """查看仓库现在的状态，不采信 Agent 自己的说法。

        Returns:
            检查是否通过、修改了哪些文件，以及是否保持原来的提交与暂存区。
        """
        changed = self._git("diff", "--name-only", "-z", self._base).split("\0")
        added = self._git("ls-files", "--others", "--exclude-standard", "-z").split("\0")
        staged = self._git("diff", "--cached", "--name-only")
        return {
            "fixed": await self.check(),
            "changed": sorted({*changed, *added} - {""}),
            "uncommitted": not staged and self._git("rev-parse", "HEAD") == self._base,
        }

    def _git(self, *arguments: str) -> str:
        """执行 Git 命令。

        Args:
            arguments: 参数。

        Returns:
            输出，去掉首尾空白。
        """
        done = subprocess.run(
            ["git", *arguments],
            cwd=self.workspace,
            env={**os.environ, **_GIT_VARIABLES},
            capture_output=True,
            check=True,
            encoding="utf-8",
        )
        return done.stdout.strip()


def check_id(case: Case) -> str:
    """固定检查的编号，Agent 用它运行检查。

    Args:
        case: 用例。

    Returns:
        编号。
    """
    return f"{case.item_id}-check"


@contextmanager
def _private_folder() -> Iterator[Path]:
    """创建临时目录，用完删除。

    Yields:
        目录的真实位置，不经过符号链接，与沙箱看到的相同。
    """
    with tempfile.TemporaryDirectory(prefix="harnessix-task-", ignore_cleanup_errors=True) as at:
        yield Path(at).resolve()


class Harnessix:
    """用当前环境中安装的 Harnessix 完成任务，每次使用新的仓库与状态目录。

    Attributes:
        config: 产品配置文件，决定使用的模型。
        images: 各语言的检查使用的镜像。
    """

    def __init__(self, config: Path, images: Mapping[str, str]) -> None:
        """指定配置。

        Args:
            config: 产品配置文件。
            images: 各语言的检查使用的镜像。
        """
        self.config = config
        self.images = images

    async def ask(self, case: Case, key: str) -> Response:
        """完成一道任务。

        Args:
            case: 用例。
            key: 本次执行的标识，这里用不到。

        Returns:
            仓库的最终状态、最终回答与全部步骤。

        Raises:
            Unreachable: 容器引擎、镜像或模型服务不可用。
        """
        with _private_folder() as root:
            task = await asyncio.to_thread(Task, case, root, self.images)
            profile = task.profile()
            if problem := await asyncio.to_thread(
                container_problem, profile.container_engine, profile.image
            ):
                raise Unreachable(problem)
            summary = await self._work(task, root)
            if (code := (summary.get("error") or {}).get("code")) in SERVICE_FAILURES:
                raise Unreachable(code)
            steps = steps_of(read_events(root / "events.jsonl"))
            usage = summary.get("usage") or {}
            spent = Usage(
                input_tokens=usage.get("inputTokens"), output_tokens=usage.get("outputTokens")
            )
            if summary["status"] != "completed":
                failure = {"status": summary["status"], "error": summary.get("error")}
                return Response("system_error", Answer(error=failure, steps=steps), spent)
            output = {**await task.outcome(), "answer": summary["final_answer"]}
            return Response("completed", Answer(output=output, steps=steps), spent)

    async def _work(self, task: Task, root: Path) -> dict[str, Any]:
        """运行 `harnessix exec`，直到任务结束。

        Args:
            task: 任务。
            root: 存放状态与结果的目录。

        Returns:
            `harnessix exec` 的摘要；没有启动成功时只有状态与错误说明。
        """
        actions = root / "actions.json"
        # 除了固定检查，还提供本机沙箱中的命令，与用户没有写执行配置时相同。
        commands = zero_config_action_config(os.environ).native_process_profiles
        allowed = build_product_action_config(
            native_process_profiles=commands, process_profiles=(task.profile(),)
        )
        # 产品不接受其他用户可以读取的执行配置。
        actions.touch(mode=0o600)
        actions.write_text(allowed.model_dump_json(), encoding="utf-8")
        places = {
            **{"workspace": task.workspace, "config": self.config, "action-config": actions},
            **{"state-directory": root / "state", "events-file": root / "events.jsonl"},
            **{"summary-file": root / "summary.json", "approval-mode": "auto"},
        }
        options = [f"--{name}={value}" for name, value in {**places, **BUDGET}.items()]
        command = [sys.executable, "-m", "harnessix", "exec", "--quiet", "--trust-workspace"]
        process = await asyncio.create_subprocess_exec(
            *(*command, *options, f"--prompt={task.prompt}"),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, errors = await process.communicate()
        finally:
            if process.returncode is None:
                # 与 Ctrl+C 相同，让它停止后台服务与容器之后再退出。
                process.send_signal(signal.SIGINT)
                await process.wait()
        if not (root / "summary.json").exists():
            message = errors.decode("utf-8", "replace")[-2000:]
            return {"status": "not_started", "error": {"message": message}}
        summary: dict[str, Any] = json.loads((root / "summary.json").read_text(encoding="utf-8"))
        return summary
