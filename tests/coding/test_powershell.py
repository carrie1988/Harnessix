"""Windows 上用 PowerShell 执行命令：命令原样执行，超时后不留下进程。"""

import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from harnessix.coding.powershell import Script
from harnessix.product_config.native_shells import (
    NATIVE_EXIT_NOTE,
    POWERSHELL_ARGUMENTS,
    windows_powershell,
)

_SHELL = ("C:\\Program Files\\PowerShell\\7\\pwsh.exe", *POWERSHELL_ARGUMENTS)
_LONG = 40_000
_PATIENCE_S = 10.0


def test_the_command_is_kept_out_of_the_command_line(tmp_path: Path) -> None:
    folder = tmp_path / "it's here"
    folder.mkdir()
    command = 'echo "%PATH%" & del x\n' + "#" * _LONG
    script = Script(_SHELL, command, folder)
    saved = next(folder.iterdir())
    assert saved.read_text(encoding="utf-8").startswith(command)
    assert "%PATH%" not in script.line and len(script.line) < 1000
    assert "it''s here" in script.line
    script.discard()
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize(
    ("command", "called"),
    [
        ('"C:\\Program Files\\Git\\bin\\bash.exe" "x.sh"', True),
        ('"C:\\tool.exe"\ngit status', True),
        ('"a" + "b"', False),
        ('"a.exe is here" | Out-File x', False),
        ("git status", False),
    ],
)
def test_a_quoted_program_is_called(tmp_path: Path, command: str, called: bool) -> None:
    Script(_SHELL, command, tmp_path)
    saved = next(tmp_path.iterdir()).read_text(encoding="utf-8")
    assert saved.startswith(f"& {command}" if called else command)


def test_stopping_ends_the_whole_process_tree(tmp_path: Path) -> None:
    script = Script(_SHELL, "", tmp_path)
    name = next(tmp_path.iterdir()).name
    child = "import time; time.sleep(60)"
    parent = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
    with subprocess.Popen([sys.executable, "-c", parent, name]) as running:
        limit = time.monotonic() + _PATIENCE_S
        while not (children := psutil.Process(running.pid).children(recursive=True)):
            assert time.monotonic() < limit
            time.sleep(0.05)
        script.stop()
    gone, alive = psutil.wait_procs(children, timeout=_PATIENCE_S)
    assert gone and not alive


@pytest.mark.skipif(os.name != "nt", reason="只有 Windows 使用 PowerShell")
@pytest.mark.parametrize(
    ("command", "code", "expected"),
    [
        ("Write-Output '100% & <中文> \"q\"'", 0, '100% & <中文> "q"'),
        ("Write-Output 1\nWrite-Output 2 # 结尾的注释", 0, "2"),
        ("cmd /c exit 42", 42, ""),
        (f'"{sys.executable}" "-c" "print(6 * 7)"', 0, "42"),
        ("Get-Item no-such-file", 1, "no-such-file"),
        ("cmd /c exit 3; Write-Output done", 0, f"{NATIVE_EXIT_NOTE}3"),
    ],
)
def test_powershell_runs_the_command_as_written(
    tmp_path: Path, command: str, code: int, expected: str
) -> None:
    from harnessix.coding.machine import Machine
    from harnessix.sandbox.confinement import Boundary

    program = windows_powershell(os.environ)
    assert program
    workspace, private = tmp_path / "work", tmp_path / "private"
    workspace.mkdir()
    boundary = Boundary(workspace=workspace, private=private, hidden=(), home=tmp_path)
    shell = (program, *POWERSHELL_ARGUMENTS)
    machine = Machine(boundary, None, timeout_s=60, output_bytes=10_000, shell=shell)
    machine.prepare()
    done = machine.execute(command)
    assert (done.exit_code, expected in done.output) == (code, True), done.output
    assert list((private / "tmp").iterdir()) == []
    late = machine.execute("Start-Process -NoNewWindow -Wait ping '-n 60 127.0.0.1'", timeout=3)
    assert late.exit_code == 124
    pings = [one for one in psutil.process_iter(["name"]) if one.info["name"] == "PING.EXE"]
    assert not psutil.wait_procs(pings, timeout=_PATIENCE_S)[1]
