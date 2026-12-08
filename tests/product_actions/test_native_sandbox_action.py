"""本机沙箱原生命令经产品Action链路端到端执行（ADR 0111第6节A、B、D类）。

- Linux：bubblewrap，在能运行它的宿主上执行（如247以nobody身份运行，basetemp不放在/tmp下）。
- macOS：Seatbelt，必须在未被沙箱化的普通终端执行（Claude会话内嵌套会被系统拒绝，自动跳过）。
HOME、工作区与私有目录都在tmp_path内，不触碰真实用户目录。
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

from harnessix.processes.supervisor_capabilities import probe_posix_process_capability
from harnessix.product_actions.native_process import attest_native_process_profile
from harnessix.product_actions.native_sandbox import NativeSandboxSite, prepare_sandboxed_argv
from harnessix.sandbox.native_probe import probe_native_sandbox
from harnessix.thread.models import TurnStatus
from harnessix.trusted_actions.sandbox_denial import SANDBOX_DENIAL_HINT
from tests.product_actions.test_native_process_action import _native_case, _result
from tests.product_actions.test_native_process_profile import native_profile

_PROBE = probe_native_sandbox()
BACKEND = _PROBE.backend if _PROBE.available else None
pytestmark = pytest.mark.skipif(BACKEND is None, reason=f"本机沙箱不可用：{_PROBE.reason_code}")
_SHELL = {"seatbelt": "/bin/zsh", "bubblewrap": "/bin/bash"}


def _environ(home: Path, proxy_port: int | None = None) -> dict[str, str]:
    environ = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
        "HARNESSIX_TEST_MODEL_KEY": "must-not-leak",
    }
    if proxy_port is not None:
        environ["HTTPS_PROXY"] = f"http://127.0.0.1:{proxy_port}"
    return environ


def _case(
    tmp_path: Path,
    cmd: str,
    *,
    proxy_port: int | None = None,
    state_root: Path | None = None,
    **profile: Any,
):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True, exist_ok=True)
    (home / ".ssh/id_rsa").write_text("PRIVATE-KEY\n")
    workspace = tmp_path / "workspace"
    (workspace / ".git/hooks").mkdir(parents=True, exist_ok=True)
    (workspace / ".env").write_text("TOKEN=workspace-secret\n")
    return _native_case(
        tmp_path,
        cmd,
        native_profile(
            backend=BACKEND,
            program=_SHELL[str(BACKEND)],
            environment=(("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),),
            **profile,
        ),
        environ=_environ(home, proxy_port),
        site=lambda root: NativeSandboxSite(
            workspace_root=root, state_root=state_root or tmp_path / "state"
        ),
        secret_names=("HARNESSIX_TEST_MODEL_KEY",),
    )


def _report(case: Any, name: str) -> str:
    path = case.workspace / name
    return path.read_text(encoding="utf-8") if path.exists() else "<missing>"


async def test_sandboxed_command_writes_workspace_but_not_protected_paths(
    tmp_path: Path,
) -> None:
    cmd = "; ".join(
        (
            "printf 'changed\\n' > source.txt",
            '{ cat "$HOME/.ssh/id_rsa" || echo ssh-denied; } > report.txt 2>&1',
            "{ cat .env || echo env-denied; } >> report.txt 2>&1",
            "{ echo x > .git/hooks/pre-commit || echo git-denied; } >> report.txt 2>&1",
            '{ echo x > "$HOME/.bashrc" || echo home-denied; } >> report.txt 2>&1',
            '{ echo x > "$TMPDIR/t" && echo tmpdir-ok; } >> report.txt 2>&1',
            "{ echo x > /dev/null && echo devnull-ok; } >> report.txt 2>&1",
            "{ git status --short > /dev/null && echo git-status-ok; } >> report.txt 2>&1",
            "env | sort > env.txt",
        )
    )
    async with _case(tmp_path, cmd) as case:
        completed = await case.approve_and_resume()
        report = _report(case, "report.txt")
        assert completed.status is TurnStatus.COMPLETED, report
        assert _result(completed).outcome == "succeeded", report
        assert (case.workspace / "source.txt").read_text(encoding="utf-8") == "changed\n"
        for marker in (
            "ssh-denied",
            "env-denied",
            "git-denied",
            "home-denied",
            "tmpdir-ok",
            "devnull-ok",
        ):
            assert marker in report, report
        assert "PRIVATE-KEY" not in report and "workspace-secret" not in report, report
        assert not (case.workspace / ".git/hooks/pre-commit").exists()
        assert not (tmp_path / "home/.bashrc").exists()
        names = {
            line.split("=", 1)[0] for line in _report(case, "env.txt").splitlines() if "=" in line
        }
        assert not {"HTTPS_PROXY", "HARNESSIX_TEST_MODEL_KEY"} & names
        assert {"HOME", "PATH", "TMPDIR"} <= names
        plan = case.router.status(case.approval.plan_id).plan
        sandbox = plan.execution.sandbox
        expected_network = "none" if BACKEND == "bubblewrap" else "full"
        assert (sandbox.level, sandbox.backend, sandbox.network) == (
            "host_sandboxed",
            BACKEND,
            expected_network,
        )
        # 真实后端下同样由宿主以系统身份自动批准，不需要人工（ADR 0113）。
        decision = case.approval.decision
        assert decision is not None and decision.actor == "harnessix:sandbox-policy"


async def test_default_state_directory_inside_home_still_starts_and_stays_hidden(
    tmp_path: Path,
) -> None:
    """产品默认状态目录在~/.harnessix之下：两层拒读路径嵌套时命令仍能启动，状态仍不可读。"""
    state = tmp_path / "home/.harnessix/workspaces/abc/runtime"
    state.mkdir(parents=True)
    (state / "session.db").write_text("STATE-SECRET\n")
    secret = "$HOME/.harnessix/workspaces/abc/runtime/session.db"
    cmd = f'{{ cat "{secret}" || echo state-denied; }} > report.txt 2>&1'
    async with _case(tmp_path, cmd, state_root=state) as case:
        completed = await case.approve_and_resume()
        report = _report(case, "report.txt")
        assert completed.status is TurnStatus.COMPLETED, report
        assert _result(completed).outcome == "succeeded", report
        assert "state-denied" in report and "STATE-SECRET" not in report, report


async def test_env_files_under_the_hidden_workspace_state_directory_do_not_stop_the_sandbox(
    tmp_path: Path,
) -> None:
    """工作区`.harnessix`下有`.env*`时命令照常启动，这些文件仍读不到。

    仓库Skill目录只读可见（ADR 0205），其中的`.env.example`单独遮盖；`.harnessix`其余部分整体
    不可见，其中的`.env`不再单独遮盖。0.10.0b64及以前，这两种文件都让bubblewrap在已换成只读
    空目录的`.harnessix`里建挂载点而启动失败，沙箱内的每条命令都报`Can't mkdir parents`。
    """
    skill = tmp_path / "workspace/.harnessix/skills/style"
    skill.mkdir(parents=True)
    (skill / ".env.example").write_text("KEY=skill-env-secret\n")
    (tmp_path / "workspace/.harnessix/.env").write_text("KEY=state-env-secret\n")
    skill_env = ".harnessix/skills/style/.env.example"
    cmd = "; ".join(
        (
            f"{{ cat {skill_env} || echo skill-env-denied; }} > report.txt 2>&1",
            "{ cat .harnessix/.env || echo state-env-denied; } >> report.txt 2>&1",
            "{ cat .env || echo env-denied; } >> report.txt 2>&1",
        )
    )
    async with _case(tmp_path, cmd) as case:
        completed = await case.approve_and_resume()
        report = _report(case, "report.txt")
        assert completed.status is TurnStatus.COMPLETED, report
        assert _result(completed).outcome == "succeeded", report
        for marker in ("skill-env-denied", "state-env-denied", "env-denied"):
            assert marker in report, report
        assert "secret" not in report, report


def _write_workspace_skill(workspace: Path) -> Path:
    """在工作区写一个带脚本的仓库Skill，返回它的目录。"""
    skill = workspace / ".harnessix/skills/style"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: style\ndescription: d\n---\nSKILL-BODY\n")
    (skill / "scripts/check.sh").write_text("echo script-ran\n")
    return skill


def _commit_workspace(workspace: Path) -> None:
    """把工作区初始化为Git仓库并提交其中现有的全部文件；提交身份只对这几条命令生效。"""
    git = ("git", "-c", "user.name=tester", "-c", "user.email=tester@example.invalid")
    for arguments in (("init", "--quiet"), ("add", "--all"), ("commit", "--quiet", "-m", "skill")):
        subprocess.run([*git, *arguments], cwd=workspace, check=True, capture_output=True)


def _attempt(action: str, marker: str) -> str:
    """生成一条shell片段：执行`action`，输出追加到report.txt；失败时再追加一行`marker`。"""
    return f"{{ {action} || echo {marker}; }} >> report.txt 2>&1"


async def test_workspace_skills_are_readable_and_runnable_but_nothing_else_in_the_state_directory(
    tmp_path: Path,
) -> None:
    """仓库Skill目录在沙箱里只读可见：能读、能运行自带脚本；不能改，`.harnessix`其余内容读不到。

    0.10.0b64及以前整个`.harnessix`都不可见，Skill自带的脚本只能改到沙箱外运行（ADR 0205）。
    """
    workspace = tmp_path / "workspace"
    skill = _write_workspace_skill(workspace)
    (skill / ".env.example").write_text("KEY=skill-env-secret\n")
    (workspace / ".harnessix/notes.txt").write_text("STATE-SECRET\n")
    inside = ".harnessix/skills/style"
    cmd = "; ".join(
        (
            _attempt(f"cat {inside}/SKILL.md", "skill-unreadable"),
            _attempt(f"sh {inside}/scripts/check.sh", "script-failed"),
            # 逐级解析路径的程序要先查询上级目录的属性。
            "{ ls -d .harnessix > /dev/null && echo parent-stat-ok; } >> report.txt 2>&1",
            _attempt(f"cat {inside}/.env.example", "skill-env-denied"),
            _attempt("cat .harnessix/notes.txt", "state-denied"),
            _attempt(f"echo x > {inside}/SKILL.md", "skill-write-denied"),
            _attempt(f"echo x > {inside}/added.txt", "skill-add-denied"),
            _attempt(f"rm -f {inside}/scripts/check.sh", "skill-remove-denied"),
            _attempt("echo x > .harnessix/new.txt", "state-write-denied"),
            # Seatbelt下`.harnessix`不能列出，ls以非零退出；`|| true`让整条命令的退出码不受它影响。
            "ls .harnessix > listing.txt 2>&1 || true",
        )
    )
    async with _case(tmp_path, cmd) as case:
        completed = await case.approve_and_resume()
        report = _report(case, "report.txt")
        assert completed.status is TurnStatus.COMPLETED, report
        assert _result(completed).outcome == "succeeded", report
        for marker in (
            "SKILL-BODY",
            "script-ran",
            "parent-stat-ok",
            "skill-env-denied",
            "state-denied",
            "skill-write-denied",
            "skill-add-denied",
            "skill-remove-denied",
            "state-write-denied",
        ):
            assert marker in report, report
        assert "secret" not in report and "STATE-SECRET" not in report, report
        assert (skill / "SKILL.md").read_text().endswith("SKILL-BODY\n")
        assert (skill / "scripts/check.sh").exists()
        assert not (skill / "added.txt").exists()
        assert not (workspace / ".harnessix/new.txt").exists()
        listing = _report(case, "listing.txt")
        assert "notes.txt" not in listing, listing
        if BACKEND == "bubblewrap":
            # bubblewrap下`.harnessix`是只挂回了skills的空目录。
            assert listing == "skills\n"
        else:
            # Seatbelt只放开`.harnessix`自身的属性查询，不放开列出内容（ADR 0205）。
            assert "Operation not permitted" in listing, listing


async def test_committed_workspace_skills_are_not_reported_as_changed_by_git(
    tmp_path: Path,
) -> None:
    """已提交的仓库Skill在沙箱内的`git status`里不出现。

    0.10.0b64及以前这些文件在沙箱里不可见，`git status`把它们显示为已删除，模型据此告诉用户
    Skill文件被删掉了（ADR 0205）。
    """
    if shutil.which("git") is None:
        pytest.skip("需要git")
    workspace = tmp_path / "workspace"
    _write_workspace_skill(workspace)
    _commit_workspace(workspace)
    async with _case(tmp_path, "git status --short > status.txt 2>&1") as case:
        completed = await case.approve_and_resume()
        status = _report(case, "status.txt")
        assert completed.status is TurnStatus.COMPLETED, status
        # 提交之后才写入的`source.txt`应当列为未跟踪文件：说明沙箱内的git确实跑了。
        assert "?? source.txt" in status, f"沙箱内的git没有正常运行：{status}"
        assert not any("skills/style" in line for line in status.splitlines()), status


async def test_network_boundary_matches_backend(tmp_path: Path) -> None:
    script = (
        "import socket, sys\n"
        "s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen()\n"
        "socket.create_connection(s.getsockname(),timeout=2); print('loopback-ok')\n"
        "for name, port in (('host', int(sys.argv[1])), ('proxy', int(sys.argv[2]))):\n"
        "    try:\n"
        "        socket.create_connection(('127.0.0.1',port),timeout=2); print(name+'-open')\n"
        "    except OSError: print(name+'-blocked')\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1',443),timeout=3); print('egress-open')\n"
        "except OSError: print('egress-blocked')\n"
    )
    (tmp_path / "workspace").mkdir()
    (tmp_path / "workspace/net.py").write_text(script)
    listeners = []
    for _ in range(2):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listeners.append(listener)
    host_port, proxy_port = (item.getsockname()[1] for item in listeners)
    try:
        async with _case(
            tmp_path,
            f"python3 net.py {host_port} {proxy_port} > net.txt 2>&1",
            proxy_port=proxy_port,
        ) as case:
            result = _result(await case.approve_and_resume())
            report = _report(case, "net.txt")
    finally:
        for listener in listeners:
            listener.close()
    assert result.outcome == "succeeded", report
    assert "loopback-ok" in report and "egress-blocked" in report, report
    if BACKEND == "bubblewrap":
        assert "host-blocked" in report and "proxy-blocked" in report, report
    else:
        # macOS放行宿主回环（用户决策），但已配置的代理端口被拦截。
        assert "host-open" in report and "proxy-blocked" in report, report


async def test_read_only_mode_rejects_workspace_writes(tmp_path: Path) -> None:
    async with _case(tmp_path, "echo x > new.txt", workspace_mode="read_only") as case:
        result = _result(await case.approve_and_resume())
        assert result.outcome == "failed"
        assert result.error is not None and result.error.code == "process_nonzero_exit"
        assert not (case.workspace / "new.txt").exists()


async def test_a_blocked_write_to_home_tells_the_model_to_use_the_host_command(
    tmp_path: Path,
) -> None:
    """Maven Wrapper首次运行在创建~/.m2时被拦（Issue #44后续）：失败说明带沙箱提示（ADR 0176）。

    0.10.0b55只有普通的非零退出说明。Seatbelt报Operation not permitted，
    bubblewrap报Read-only file system。
    """
    async with _case(tmp_path, 'mkdir -p "$HOME/.m2/wrapper"') as case:
        result = _result(await case.approve_and_resume())
    assert result.outcome == "failed"
    assert result.error is not None and result.error.code == "process_nonzero_exit"
    assert SANDBOX_DENIAL_HINT in result.error.message
    assert not (tmp_path / "home/.m2").exists()


async def test_an_ordinary_failure_in_the_sandbox_gets_no_sandbox_hint(tmp_path: Path) -> None:
    async with _case(tmp_path, "echo 'AssertionError: 2 != 3' >&2; exit 1") as case:
        result = _result(await case.approve_and_resume())
    assert result.error is not None and result.error.code == "process_nonzero_exit"
    assert SANDBOX_DENIAL_HINT not in result.error.message


@pytest.mark.skipif(BACKEND != "bubblewrap", reason="只有bubblewrap用私有挂载覆盖/tmp")
async def test_read_only_workspace_under_tmp_stays_visible_and_unwritable() -> None:
    """工作区在/tmp下时，私有/tmp挂载不能把它换成空目录：能读到真实文件，写入仍被拒绝。"""
    root = Path(tempfile.mkdtemp(dir="/tmp"))
    try:
        cmd = "cat source.txt > /dev/null && ! (echo x > new.txt) 2> /dev/null"
        async with _case(root, cmd, workspace_mode="read_only") as case:
            result = _result(await case.approve_and_resume())
            assert result.outcome == "succeeded", result
            assert not (case.workspace / "new.txt").exists()
    finally:
        shutil.rmtree(root, ignore_errors=True)


async def test_many_env_files_are_all_protected(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    for index in range(40):
        (workspace / f"svc{index}").mkdir(parents=True)
        (workspace / f"svc{index}/.env").write_text("X=secret\n")
    async with _case(tmp_path, "cat svc7/.env > out.txt 2>&1; touch ran.txt") as case:
        result = _result(await case.approve_and_resume())
        if BACKEND == "bubblewrap":
            # 遮盖数量超出参数上限：启动前拒绝执行。
            assert result.outcome == "failed"
            assert result.error is not None and result.error.code == "process_preflight_failed"
            assert not (case.workspace / "ran.txt").exists()
        else:
            # Seatbelt按规则拒读任意数量的.env。
            assert (case.workspace / "ran.txt").exists()
            assert "secret" not in _report(case, "out.txt")


def test_generated_policy_is_accepted_by_the_system(tmp_path: Path) -> None:
    """策略被系统拒绝时，这里给出后端的原始报错，便于调整。"""

    workspace = tmp_path / "workspace"
    (workspace / ".git").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    reason, attested = attest_native_process_profile(
        native_profile(backend=BACKEND, program=_SHELL[str(BACKEND)]),
        probe_posix_process_capability(),
        environ=_environ(home),
        site=NativeSandboxSite(workspace_root=workspace),
    )
    if attested is None or attested.native_sandbox is None:
        pytest.fail(f"证明失败：{reason}")
    argv = prepare_sandboxed_argv(attested.native_sandbox, ("/bin/sh", "-c", "echo sandboxed"))
    completed = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=30,
        cwd=workspace,
        env=dict(attested.environment),
    )
    assert completed.returncode == 0 and completed.stdout == "sandboxed\n", completed.stderr
