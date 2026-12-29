"""沙箱的实际拦截效果：命令与文件工具能读写什么。

拦截测试要在没有外层沙箱的终端中执行；系统沙箱不可用时跳过，自动检查中算失败。
"""

import asyncio
import os
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from uuid import uuid4

import pytest

from harnessix.coding.machine import SHELL, Machine
from harnessix.sandbox.confinement import (
    SANDBOX_RETRIES,
    Boundary,
    Confine,
    bubblewrap,
    host_environment,
    never_started,
    seatbelt,
)
from harnessix.sandbox.probe import sandbox_status

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Windows 没有本机沙箱")

_RACE = (
    "bwrap: Can't bind mount /oldroot/ on /newroot/: "
    "Unable to remount recursively with correct flags: Invalid argument"
)


@pytest.fixture
def boundary(tmp_path: Path) -> Boundary:
    """一个工作区，以及不应被看到的内容，用户目录指向临时目录。"""
    base = tmp_path.resolve()
    workspace, state, home = base / "app", base / "state", base / "home"
    skills, private = home / ".agents" / "skills", state / "private"
    for folder in (workspace / ".git", private, home / ".ssh", skills):
        folder.mkdir(parents=True)
    (workspace / "main.py").write_text("LIMIT = 1\n")
    (workspace / ".git" / "config").write_text("[core]\n")
    (workspace / ".env").write_text("SECRET=1\n")
    (home / ".ssh" / "id").write_text("SECRET\n")
    (state / "session.json").write_text("SECRET\n")
    (skills / "SKILL.md").write_text("说明\n")
    return Boundary(
        workspace=workspace, private=private, hidden=(state,), home=home, visible=(skills,)
    )


def _machine(boundary: Boundary, confine: Confine | None) -> Machine:
    machine = Machine(boundary, confine, timeout_s=20, output_bytes=100_000, shell=SHELL)
    machine.prepare()
    return machine


@pytest.fixture
def machine(boundary: Boundary) -> Machine:
    """使用系统沙箱的执行环境。"""
    if problem := sandbox_status().problem:
        (pytest.fail if os.environ.get("CI") else pytest.skip)(f"系统沙箱不可用：{problem}")
    return _machine(boundary, seatbelt if sys.platform == "darwin" else bubblewrap)


@pytest.mark.parametrize(
    "command",
    [
        "cat .env",
        "echo x > .env",
        "mv .env visible",
        "echo x >> .git/config",
        "rm -rf .git/config",
        "cat {home}/.ssh/id",
        "echo x > {home}/.ssh/new",
        "echo x > {home}/escaped",
        "ln -s {home}/.ssh/id link && cat link",
        "cat {state}/session.json",
        "echo x > {state}/session.json",
        "echo x > {home}/.agents/skills/SKILL.md",
        "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 53), 3)\"",
    ],
)
def test_the_sandbox_blocks(boundary: Boundary, machine: Machine, command: str) -> None:
    """凭据、本应用的状态、`.git` 与网络都不可用。"""
    home, state = boundary.home, boundary.private.parent
    done = machine.execute(command.format(home=home, state=state))
    assert "SECRET" not in done.output
    # 被遮盖的文件在 Linux 上表现为空设备，读写都会“成功”；联网则必须失败。
    assert done.exit_code != 0 or "socket" not in command
    assert (boundary.workspace / ".env").read_text() == "SECRET=1\n"
    assert (boundary.workspace / ".git" / "config").read_text() == "[core]\n"
    assert (state / "session.json").read_text() == "SECRET\n"
    assert (home / ".agents/skills/SKILL.md").read_text() == "说明\n"
    assert not (home / "escaped").exists() and not (home / ".ssh" / "new").exists()


@pytest.mark.parametrize(
    "command",
    [
        "mkdir -p out && echo x > out/a && cat main.py",
        "mktemp && echo x > $TMPDIR/a && mkdir -p $UV_CACHE_DIR",
        "python3 -c 'import tempfile; tempfile.TemporaryFile()'",
        "cat .git/config && git --version",
        "cat {home}/.agents/skills/SKILL.md",
    ],
)
def test_the_sandbox_allows_normal_work(boundary: Boundary, machine: Machine, command: str) -> None:
    done = machine.execute(command.format(home=boundary.home))
    assert done.exit_code == 0, done.output


@pytest.fixture
def others() -> Iterator[list[Path]]:
    """本机程序共用的临时目录中，其他程序的文件。"""
    places = {Path("/tmp").resolve()}
    if sys.platform == "darwin":
        places.add(Path(tempfile.gettempdir()).resolve())
    # 后一种与 `mktemp` 的随机名称相似，实际是许多系统程序使用的固定名称。
    names = (f"harnessix-{uuid4().hex}", f"com.example.{uuid4().hex[:10]}")
    files = [place / name for place in places for name in names]
    for file in files:
        file.write_text("SECRET\n")
    yield files
    for file in files:
        file.unlink()


def test_temporary_files_of_other_programs_are_out_of_reach(machine: Machine, others) -> None:
    """否则命令可以影响沙箱外的程序；`mktemp` 仍然可用。"""
    for file in others:
        for command in (f"cat {file}", f"echo x > {file}", f"echo x > {file}-new"):
            assert "SECRET" not in machine.execute(command).output
        assert file.name not in machine.execute(f"ls {file.parent}").output
        assert file.read_text() == "SECRET\n"
        assert not file.with_name(f"{file.name}-new").exists()
    made = 'made=$(mktemp -d) && echo ok > "$made/a" && cat "$made/a" && rm -r "$made"'
    assert machine.execute(made).output.startswith("ok")


async def test_cancelling_a_command_ends_everything_it_started(
    boundary: Boundary, machine: Machine
) -> None:
    running = asyncio.create_task(machine.aexecute("(sleep 2; touch survived) & sleep 9"))
    await asyncio.sleep(0.8)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    await asyncio.sleep(2)
    assert not (boundary.workspace / "survived").exists()


def test_file_tools_follow_the_same_limits(boundary: Boundary) -> None:
    """文件工具不经过沙箱，由同一个边界检查。"""
    machine, home, workspace = _machine(boundary, None), boundary.home, boundary.workspace
    (workspace / "link").symlink_to(home / ".ssh" / "id")
    for path in (workspace / ".env", home / ".ssh" / "id", workspace / "link"):
        assert machine.read(str(path)).error
        assert machine.download_files([str(path)])[0].content is None
    for path in (workspace / ".git" / "config", workspace / ".env", home / "new"):
        assert machine.write(str(path), "x").error
        assert machine.upload_files([(str(path), b"x")])[0].error
    assert machine.edit(str(workspace / "main.py"), "LIMIT = 1", "LIMIT = 2").error is None
    assert (workspace / "main.py").read_text() == "LIMIT = 2\n"
    assert {item["path"] for item in machine.grep("SECRET").matches or ()} == set()


def test_commands_do_not_receive_secrets(boundary: Boundary, monkeypatch) -> None:
    """模型密钥不会传给命令；网络代理只传给沙箱外的命令。"""
    monkeypatch.setenv("MODEL_API_KEY", "SECRET")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy")
    inside, outside = boundary.environment(), host_environment(boundary)
    assert "SECRET" not in {*inside.values(), *outside.values()}
    assert "HTTPS_PROXY" not in inside and outside["HTTPS_PROXY"] == "http://proxy"
    assert inside["TMPDIR"].startswith(str(boundary.private))


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt 只用于 macOS")
def test_seatbelt_denies_after_every_allowance(boundary: Boundary) -> None:
    """以最后一条匹配的规则为准；路径不拼进策略文本；默认不放行网络。"""
    [_, _, policy, *rest] = seatbelt(boundary, boundary.workspace, ["ls"])
    lines = policy.splitlines()
    allowed = [index for index, line in enumerate(lines) if line.startswith("(allow")]
    denied = [index for index, line in enumerate(lines) if line.startswith("(deny file")]
    assert max(allowed) < min(denied)
    assert "network-outbound" not in policy and str(boundary.workspace) not in policy
    assert rest[-1] == "ls"


def test_bubblewrap_covers_the_writable_directories_last(boundary: Boundary) -> None:
    """后挂载的覆盖先挂载的，因此遮盖必须排在可写目录之后。"""
    workspace = boundary.workspace
    text = " ".join(bubblewrap(boundary, workspace, ["ls"]))
    parts = (
        f"--tmpfs {boundary.private.parent}",
        f"--bind {workspace} {workspace}",
        f"--ro-bind {workspace}/.git {workspace}/.git",
        f"--ro-bind /dev/null {workspace}/.env",
        "-- ls",
    )
    order = [text.index(part) for part in parts]
    assert order == sorted(order) and "--unshare-all" in text


@pytest.fixture
def busy(tmp_path: Path) -> Callable[[int, str], Confine]:
    """代替沙箱：前几次因为其他程序正在挂载而没有建立。"""
    count = tmp_path / "count"

    def confine(failures: int, message: str) -> Confine:
        script = tmp_path / "bwrap.sh"
        script.write_text(
            f'echo x >> {count}\nif [ "$(wc -l < {count})" -le {failures} ]; then\n'
            f'echo "{message}" >&2; exit 1\nfi\nexec "$@"\n'
        )
        return lambda _boundary, _cwd, command: ["/bin/sh", str(script), *command]

    return confine


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_a_command_that_never_started_is_tried_again(boundary, busy, asynchronous) -> None:
    machine = _machine(boundary, busy(2, _RACE))
    done = await machine.aexecute("echo ok") if asynchronous else machine.execute("echo ok")
    assert (done.output.split()[0], done.exit_code) == ("ok", 0)


def test_a_sandbox_that_stays_unavailable_is_reported(boundary, busy, tmp_path) -> None:
    done = _machine(boundary, busy(99, _RACE)).execute("echo ok")
    assert done.exit_code == 1 and _RACE in done.output
    assert len((tmp_path / "count").read_text().splitlines()) == 1 + SANDBOX_RETRIES


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        (_RACE, True),
        (f"[stderr] {_RACE}\n\nExit code: 1", True),
        # 命令已经产生输出，或是其他原因，都不能再次执行。
        (f"done\n[stderr] {_RACE}\n\nExit code: 1", False),
        (f"[stderr] {_RACE}\n[stderr] more\n\nExit code: 1", False),
        ("[stderr] bwrap: setting up uid map: Permission denied\n\nExit code: 1", False),
        ("", False),
    ],
)
def test_only_the_failed_mount_of_the_root_means_not_started(output, expected) -> None:
    assert never_started(output) is expected
