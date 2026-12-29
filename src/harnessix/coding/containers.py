"""在容器中执行命令：镜像、程序与资源上限由用户的执行配置固定，容器没有网络。"""

import asyncio
import csv
import io
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from uuid import uuid4

from deepagents.backends.local_shell import LocalShellBackend
from deepagents.backends.protocol import ExecuteResponse
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import Field

from harnessix.product_config.action_contracts import ProductProcessProfile
from harnessix.protocol.tool_names import RUN_IN_CONTAINER
from harnessix.sandbox.containers import ask_engine

# 没有指定时，工作区在容器中的位置。
_WORKSPACE = "/workspace"
# 跨命令保留的依赖目录在容器中的位置，以及告诉命令这个位置的环境变量。
_DEPENDENCIES, _DEPENDENCIES_VARIABLE = "/harnessix/deps", "HARNESSIX_DEPENDENCIES"
# 没有指定时 `/tmp` 的大小。
_TMPFS_BYTES = 64 * 1024 * 1024
# 以 root 运行本程序时容器中使用的用户，容器中不使用 root。
_NOBODY = "65532:65532"
# 容器引擎需要的环境变量：找到服务端与它自己的配置。
_ENGINE_VARIABLES = ("HOME", "PATH", "DOCKER_HOST", "DOCKER_CONTEXT", "XDG_RUNTIME_DIR")
# 复制工作区最多多久。
_COPY_S = 600
# 测试目标中不允许的内容：选项、绝对路径、上级目录与 shell 语法。
_UNSAFE_TARGET = re.compile(r"^[-/\\]|^[A-Za-z]:|[;&|`$<>\r\n\0]|(^|[/\\])\.\.([/\\]|$)")


class Container:
    """一项容器配置。每次执行都使用新的容器，结束后删除。

    Attributes:
        profile: 执行配置。
    """

    def __init__(
        self,
        profile: ProductProcessProfile,
        workspace: Path,
        private: Path,
        secrets: Mapping[str, str],
    ) -> None:
        """指定配置与要用到的目录。

        Args:
            profile: 执行配置。
            workspace: 工作区。
            private: 工作区的私有目录，存放工作区副本与跨命令保留的依赖。
            secrets: 密钥，按名称；只把配置中列出的交给容器。
        """
        self.profile = profile
        self._workspace = workspace
        self._copies = private / "copies"
        self._dependencies = private / "dependencies" / profile.profile_id
        given = {name: os.environ[name] for name in _ENGINE_VARIABLES if name in os.environ}
        wanted = {item.name for item in profile.secret_refs}
        granted = {name: value for name, value in secrets.items() if name in wanted}
        self._engine = LocalShellBackend(
            workspace,
            virtual_mode=False,
            timeout=profile.timeout_seconds,
            max_output_bytes=profile.max_output_bytes,
            env=given | granted,
        )

    async def run(self, command: str) -> ExecuteResponse:
        """执行一次。

        Args:
            command: 模型给出的内容，含义由配置决定，见 `_given`。

        Returns:
            输出与退出码。

        Raises:
            ToolException: 配置不接受模型给出的内容。
        """
        arguments = _given(self.profile, command)
        name = f"harnessix-{uuid4().hex}"
        async with self._mounted_workspace(name) as workspace:
            try:
                return await self._engine.aexecute(
                    shlex.join(self._engine_command(name, workspace, arguments))
                )
            finally:
                # 超时或取消时只结束了引擎的命令行程序，容器仍在运行。
                await asyncio.to_thread(
                    ask_engine, self.profile.container_engine, "rm", "--force", name
                )

    @asynccontextmanager
    async def _mounted_workspace(self, name: str) -> AsyncIterator[Path]:
        """得出要挂载的工作区。需要写入时使用一次性的副本，用完删除，不影响用户的文件。

        Args:
            name: 副本的名称。

        Yields:
            目录。
        """
        if self.profile.persistent_dependencies:
            await asyncio.to_thread(_shared_directory, self._dependencies)
        if self.profile.workspace_mode == "read_only":
            yield self._workspace
            return
        copy = self._copies / name
        try:
            await asyncio.to_thread(_copy, self._workspace, copy)
            yield copy
        finally:
            await asyncio.to_thread(shutil.rmtree, copy, ignore_errors=True)

    def _engine_command(self, name: str, workspace: Path, arguments: Sequence[str]) -> list[str]:
        """生成启动容器的命令。

        Args:
            name: 容器名称。
            workspace: 要挂载的工作区。
            arguments: 接在固定参数之后的参数。

        Returns:
            程序与参数。
        """
        profile, inside = self.profile, self.profile.workspace_path or _WORKSPACE
        writable = profile.workspace_mode == "snapshot"
        mounts = ["--mount", _mount(workspace, inside, writable=writable)]
        variables = {"LANG": "C", "LC_ALL": "C", **dict(profile.environment)}
        if profile.persistent_dependencies:
            mounts += ["--mount", _mount(self._dependencies, _DEPENDENCIES, writable=True)]
            variables[_DEPENDENCIES_VARIABLE] = _DEPENDENCIES
        # 编译型语言的测试要在 `/tmp` 中执行编译结果，只读检查不需要。
        execution = "" if writable else "noexec,"
        size = profile.tmpfs_bytes or _TMPFS_BYTES
        return [
            *(profile.container_engine, "run", "--rm", "--name", name, "--pull", "never"),
            *("--network", profile.network_mode, "--read-only", "--cap-drop", "ALL"),
            *("--security-opt", "no-new-privileges", "--ipc", "none", "--init"),
            *("--pids-limit", str(profile.process_limit), "--cpus", f"{profile.cpu_limit:g}"),
            *("--memory", str(profile.memory_bytes), "--user", _user()),
            *(*mounts, "--tmpfs", f"/tmp:rw,{execution}nosuid,nodev,size={size}"),
            *("--workdir", inside),
            *(f"--env={name}={value}" for name, value in variables.items()),
            # 密钥只写名称，内容由引擎从它自己的环境中读取，不出现在命令行中。
            *(f"--env={item.name}" for item in profile.secret_refs),
            *("--entrypoint", profile.program, profile.image, *profile.arguments, *arguments),
        ]


def container_tool(containers: Sequence[Container]) -> BaseTool:
    """创建在容器中执行命令的工具。

    Args:
        containers: 用户配置的容器，至少一项。

    Returns:
        工具，结果附带退出码。
    """
    known = {item.profile.profile_id: item for item in containers}
    listed = "\n".join(f"- {_described(item.profile)}" for item in containers)

    async def run_in_container(
        profile: Annotated[
            str, Field(description="使用哪一项", json_schema_extra={"enum": [*known]})
        ],
        command: Annotated[str, Field(description="命令或测试目标，各项的要求见工具说明")] = "",
    ) -> tuple[str, dict[str, int | None]]:
        if profile not in known:
            raise ToolException(f"没有 {profile} 这一项，可以使用：{'、'.join(known)}")
        done = await known[profile].run(command)
        return f"{done.output}\n[退出码 {done.exit_code}]", {"exit_code": done.exit_code}

    return StructuredTool.from_function(
        coroutine=run_in_container,
        name=RUN_IN_CONTAINER,
        description=f"在用户准备好的容器中执行，没有网络。可以使用：\n{listed}",
        response_format="content_and_artifact",
        handle_tool_error=True,
    )


def _described(profile: ProductProcessProfile) -> str:
    """说明一项配置，写进工具说明。

    Args:
        profile: 执行配置。

    Returns:
        一行说明。
    """
    usage = {
        "none": "固定的检查，command 留空",
        "bounded_test_selector": "command 可以填写要运行的测试，用空格分隔；留空时运行全部",
        "shell_command": "command 填写 shell 命令",
    }[profile.selector_policy]
    discarded = profile.workspace_mode == "snapshot"
    files = "对工作区的修改在结束后丢弃" if discarded else "工作区只读"
    kept = (
        f"；依赖装到 ${_DEPENDENCIES_VARIABLE} 可以保留" if profile.persistent_dependencies else ""
    )
    return f"{profile.profile_id}：{profile.description}（{usage}；{files}{kept}）"


def _given(profile: ProductProcessProfile, command: str) -> list[str]:
    """检查模型给出的内容，转换成接在固定参数之后的参数。

    Args:
        profile: 执行配置。
        command: 模型给出的内容。

    Returns:
        参数。

    Raises:
        ToolException: 配置不接受。
    """
    if profile.selector_policy == "shell_command":
        if not command.strip():
            raise ToolException("请在 command 中填写要执行的命令")
        return [command]
    if not command.strip():
        return []
    if profile.selector_policy == "none":
        raise ToolException("这是固定的检查，command 必须留空")
    try:
        targets = shlex.split(command)
    except ValueError as error:
        raise ToolException(f"无法解析测试目标：{error}") from error
    if unsafe := [target for target in targets if _UNSAFE_TARGET.search(target)]:
        raise ToolException(f"只能填写工作区内的测试，不能是选项或命令：{' '.join(unsafe)}")
    return targets


def _mount(source: Path, target: str, *, writable: bool) -> str:
    """生成挂载参数。按 CSV 转义，路径中的逗号不会被当成其他选项。

    Args:
        source: 本机目录。
        target: 容器中的位置。
        writable: 是否可以写入。

    Returns:
        `--mount` 的值。
    """
    line = io.StringIO()
    options = ["type=bind", f"src={source}", f"dst={target}", *([] if writable else ["readonly"])]
    csv.writer(line, lineterminator="").writerow(options)
    return line.getvalue()


def _user() -> str:
    """得出容器中使用的用户，与当前用户相同，才能读写挂载的目录。

    Returns:
        用户与组的编号。
    """
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return f"{uid}:{os.getgid()}" if uid else _NOBODY


def _shared_directory(path: Path) -> None:
    """创建容器可以写入的目录。

    Args:
        path: 目录。
    """
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    _hand_over(path)


def _copy(workspace: Path, target: Path) -> None:
    """复制工作区，文件系统支持时只复制有改动的部分。符号链接按原样复制，不会带出外面的文件。

    Args:
        workspace: 工作区。
        target: 副本，还不存在。
    """
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cloning = ("-c", "-R", "-p") if sys.platform == "darwin" else ("-a", "--reflink=auto")
    command = ["cp", *cloning, str(workspace), str(target)]
    subprocess.run(command, capture_output=True, check=True, timeout=_COPY_S)
    _hand_over(target)


def _hand_over(path: Path) -> None:
    """以 root 运行时，把目录交给容器中的用户。

    Args:
        path: 目录。
    """
    if _user() == _NOBODY and hasattr(os, "getuid"):
        command = ["chown", "-R", "-h", _NOBODY, str(path)]
        subprocess.run(command, capture_output=True, check=True, timeout=_COPY_S)
