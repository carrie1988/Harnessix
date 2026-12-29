"""在容器中执行命令：隔离参数、模型能给出什么、工作区副本与清理。

除最后一项之外，容器引擎用脚本代替。
"""

import asyncio
import json
import os
import shlex
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from langchain_core.tools import ToolException

from harnessix.coding.containers import Container, container_tool
from harnessix.product_config.action_contracts import (
    ProductProcessProfile,
    build_product_process_profile,
)
from harnessix.product_config.contracts import SecretReference
from harnessix.sandbox.containers import container_problem

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="用 shell 脚本代替容器引擎")

IMAGE = f"sha256:{'a' * 64}"
_FIXED = {"program": "/usr/bin/pytest", "arguments": ("-q",)}
_SHELL = {"program": "/bin/sh", "arguments": ("-c",), "selector_policy": "shell_command"}
# 记下每次调用的参数与密钥，然后执行 `run.sh` 中的内容，其中 `$SOURCE` 是挂载到工作区的目录。
_ENGINE = """#!/bin/sh
{python} -c '
import json, os, sys
line = json.dumps([sys.argv[1:], os.environ.get("TOKEN")])
open("{log}", "a").write(line + chr(10))
' "$@"
SOURCE=$(printf '%s\\n' "$@" | sed -n 's/^type=bind,src=\\([^,]*\\),dst=\\/workspace.*/\\1/p')
[ -f "{folder}/$1.sh" ] && . "{folder}/$1.sh"
exit 0
"""


class Engine:
    """代替容器引擎的脚本。"""

    def __init__(self, folder: Path) -> None:
        folder.mkdir()
        self.folder, self.path = folder, folder / "docker"
        self._log = folder / "calls.jsonl"
        text = _ENGINE.format(python=shlex.quote(sys.executable), log=self._log, folder=folder)
        self.path.write_text(text, encoding="utf-8")
        self.path.chmod(0o755)

    def on(self, action: str, script: str) -> None:
        """指定一种操作要做什么。"""
        (self.folder / f"{action}.sh").write_text(script, encoding="utf-8")

    def calls(self, action: str) -> list[tuple[list[str], str | None]]:
        """列出一种操作的参数与收到的密钥。"""
        lines = self._log.read_text(encoding="utf-8").splitlines() if self._log.exists() else []
        found = [json.loads(line) for line in lines]
        return [(arguments, token) for arguments, token in found if arguments[0] == action]

    def left(self) -> set[str]:
        """列出启动后没有删除的容器。"""
        started = {arguments[arguments.index("--name") + 1] for arguments, _ in self.calls("run")}
        return started - {arguments[-1] for arguments, _ in self.calls("rm")}


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    return Engine(tmp_path / "engine")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "work"
    folder.mkdir()
    (folder / "a.txt").write_text("原样\n", encoding="utf-8")
    return folder


@pytest.fixture
def container(tmp_path: Path, engine: Engine, workspace: Path) -> Callable[..., Container]:
    """按修改过的配置创建。"""

    def create(**changes: object) -> Container:
        return Container(
            _profile(engine, **changes), workspace, tmp_path / "private", {"TOKEN": "sk-container"}
        )

    return create


def _problem(engine: Engine) -> str | None:
    profile = _profile(engine)
    return container_problem(profile.container_engine, profile.image)


def _profile(engine: Engine, **changes: object) -> ProductProcessProfile:
    return build_product_process_profile(
        **{
            "profile_id": "tests",
            "version": "1",
            "description": "运行单元测试",
            "container_engine": str(engine.path),
            "image": IMAGE,
            **_FIXED,
            **changes,
        }
    )


async def test_a_command_runs_isolated_and_leaves_nothing_behind(container, engine) -> None:
    engine.on("run", "echo 通过; exit 3")
    done = await container(secret_refs=(SecretReference(name="TOKEN", version="1"),)).run("")
    assert (done.output.strip().splitlines()[0], done.exit_code) == ("通过", 3)

    ((arguments, token),) = engine.calls("run")
    text = " ".join(arguments)
    for required in (
        "--pull never --network none --read-only --cap-drop ALL",
        "--security-opt no-new-privileges",
        "--memory 536870912",
        "dst=/workspace,readonly",
        f"--entrypoint /usr/bin/pytest {IMAGE} -q",
    ):
        assert required in text
    assert arguments[arguments.index("--user") + 1].split(":")[0] != "0"
    # 密钥经环境变量交给引擎，命令行中只有名称。
    assert token == "sk-container"
    assert "--env=TOKEN" in arguments and "sk-container" not in text
    assert engine.left() == set()


async def test_only_listed_secrets_are_given(container, engine) -> None:
    await container().run("")
    ((_, token),) = engine.calls("run")
    assert token is None


@pytest.mark.parametrize(
    ("policy", "command", "given"),
    [
        (_FIXED, "", []),
        ({**_FIXED, "selector_policy": "bounded_test_selector"}, "", []),
        (
            {**_FIXED, "selector_policy": "bounded_test_selector"},
            "tests/test_a.py::test_b 'tests/x y.py'",
            ["tests/test_a.py::test_b", "tests/x y.py"],
        ),
        (_SHELL, "make test | tail -5", ["make test | tail -5"]),
    ],
    ids=["fixed", "all-tests", "some-tests", "shell"],
)
async def test_what_the_model_gives_follows_the_fixed_arguments(
    container, engine, policy, command, given
) -> None:
    made = container(**policy)
    await made.run(command)
    ((arguments, _),) = engine.calls("run")
    assert arguments[arguments.index(IMAGE) + 1 :] == [*made.profile.arguments, *given]


@pytest.mark.parametrize(
    ("policy", "command"),
    [
        ({}, "tests/test_a.py"),
        ({"selector_policy": "bounded_test_selector"}, "--rootdir=/"),
        ({"selector_policy": "bounded_test_selector"}, "/etc/passwd"),
        ({"selector_policy": "bounded_test_selector"}, "tests/../../x"),
        ({"selector_policy": "bounded_test_selector"}, "a.py;id"),
        ({"selector_policy": "bounded_test_selector"}, "'没有结束"),
        (_SHELL, "  "),
    ],
)
async def test_anything_else_is_refused_before_starting(container, engine, policy, command) -> None:
    with pytest.raises(ToolException):
        await container(**policy).run(command)
    assert engine.calls("run") == []


async def test_changes_in_a_copy_do_not_reach_the_workspace(
    container, engine, workspace, tmp_path
) -> None:
    engine.on("run", 'cat "$SOURCE/a.txt"; echo 改动 > "$SOURCE/a.txt"; touch "$SOURCE/new"')
    done = await container(**_SHELL, workspace_mode="snapshot").run("make")
    assert "原样" in done.output
    assert [item.name for item in workspace.iterdir()] == ["a.txt"]
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "原样\n"
    assert [*(tmp_path / "private" / "copies").iterdir()] == []


async def test_dependencies_are_kept_between_commands(container, engine) -> None:
    made = container(**_SHELL, persistent_dependencies=True)
    await made.run("pip install x")
    await made.run("pip list")
    mounts = {
        item
        for arguments, _ in engine.calls("run")
        for item in arguments
        if "dst=/harnessix/deps" in item
    }
    assert len(mounts) == 1
    folder = Path(mounts.pop().split("src=")[1].split(",")[0])
    assert folder.stat().st_mode & 0o077 == 0  # noqa: ASYNC240 测试中可以阻塞


async def test_a_container_that_takes_too_long_is_removed(container, engine) -> None:
    engine.on("run", "exec sleep 30")
    done = await container(timeout_seconds=1).run("")
    assert done.exit_code == 124
    assert engine.left() == set()


async def test_a_cancelled_container_is_removed(container, engine) -> None:
    engine.on("run", "exec sleep 30")
    running = asyncio.create_task(container().run(""))
    async with asyncio.timeout(10):
        while not engine.calls("run"):  # noqa: ASYNC110 等待另一个进程写文件
            await asyncio.sleep(0.02)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert engine.left() == set()


async def test_the_tool_explains_each_choice_and_reports_mistakes(container) -> None:
    tool = container_tool([container(), container(**_SHELL, profile_id="shell")])
    assert "tests：运行单元测试（固定的检查，command 留空；工作区只读）" in tool.description
    assert "shell：运行单元测试（command 填写 shell 命令；工作区只读）" in tool.description
    call = {"type": "tool_call", "id": "1", "name": tool.name, "args": {"profile": "other"}}
    refused = await tool.ainvoke(call)
    assert refused.status == "error" and "tests、shell" in refused.content


@pytest.mark.parametrize(
    ("failing", "problem"),
    [(None, None), ("version", "container_unavailable"), ("image", "container_image_unavailable")],
)
def test_the_engine_and_image_can_be_checked(engine, failing, problem) -> None:
    if failing:
        engine.on(failing, "exit 1")
    assert _problem(engine) == problem


def test_a_missing_engine_is_reported(engine) -> None:
    os.remove(engine.path)
    assert _problem(engine) == "container_unavailable"


# 在容器中尝试越界，列出成功的操作。写 `/tmp` 是允许的，用来说明脚本本身能执行。
_ATTEMPTS = """
import os, socket
def allowed(attempt):
    try:
        attempt()
    except OSError:
        return False
    return True
attempts = {
    "tmp": lambda: open("/tmp/x", "w"),
    "network": lambda: socket.create_connection(("1.1.1.1", 443), 3),
    "name": lambda: socket.getaddrinfo("example.com", 443),
    "workspace": lambda: open("a.txt", "w"),
    "system": lambda: open("/etc/x", "w"),
    "root": lambda: os.setuid(0),
}
print(" ".join(name for name, attempt in attempts.items() if allowed(attempt)))
"""


@pytest.mark.skipif(
    "HARNESSIX_TEST_CONTAINER_IMAGE" not in os.environ, reason="需要 Docker 与检查镜像"
)
async def test_a_real_container_allows_nothing_outside(container, workspace: Path) -> None:
    image = os.environ["HARNESSIX_TEST_CONTAINER_IMAGE"]
    made = container(container_engine=shutil.which("docker"), image=image, **_SHELL)
    done = await made.run(shlex.join(["python", "-c", _ATTEMPTS]))
    assert (done.output.strip(), done.exit_code) == ("tmp", 0)
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "原样\n"
