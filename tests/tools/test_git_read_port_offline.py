"""Git只读端口的离线契约；模拟句柄和Owner不构成原生Windows验收证据。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call

import pytest

from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.processes import git_read_windows as windows_reader
from harnessix.processes.capture import CaptureProtocol
from harnessix.processes.contracts import ProcessRequest, ProcessResult, ProcessStream
from harnessix.processes.supervision_contracts import ProcessOutputObservation
from harnessix.processes.supervision_planner import build_process_capability
from harnessix.tools import git as git_reader
from harnessix.tools import git_line_endings as line_endings_module
from harnessix.tools.git_contracts import GitDiffInput, GitStatusInput
from harnessix.workspace import snapshot as workspace_snapshot

_MIB = 1024 * 1024
_POSIX_ARGUMENTS = (
    "--no-pager",
    "--no-optional-locks",
    "-c",
    "color.ui=false",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
)
_WINDOWS_ARGUMENTS = (
    *_POSIX_ARGUMENTS[:-1],
    "core.hooksPath=NUL",
    "-c",
    "core.attributesFile=NUL",
    "-c",
    "submodule.recurse=false",
)
_POSIX_ENVIRONMENT = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_LITERAL_PATHSPECS": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_PAGER": "cat",
    "GIT_TERMINAL_PROMPT": "0",
    "LANG": "C",
    "LC_ALL": "C",
    "PATH": "/usr/bin:/bin",
}
_PUBLIC_CONTRACT = {
    "timeout_seconds": 5.0,
    "max_capture_bytes": _MIB,
    "max_diff_text_bytes": 48 * 1024,
    "max_result_bytes": 60000,
    "pager": False,
    "optional_locks": False,
    "external_diff": False,
    "textconv": False,
    "full_index": True,
    "fsmonitor": False,
    "executable_filters": False,
    "configuration_includes": False,
    "submodule_queries": False,
}


@pytest.fixture(autouse=True)
def offline_process_guard(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """污染继承环境并禁止启动子进程，避免离线案例意外变成集成验证。"""
    for name in (
        *_POSIX_ENVIRONMENT,
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_NO_LAZY_FETCH",
        "GIT_ALLOW_PROTOCOL",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
        "GIT_EXTERNAL_DIFF",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "SSH_ASKPASS",
        "HTTP_PROXY",
    ):
        monkeypatch.setenv(name, "offline-untrusted")
    monkeypatch.setenv("SystemRoot", str(tmp_path / "Windows"))

    def forbidden_process(*_args, **_kwargs):
        pytest.fail("离线契约测试不得启动Git、模型或其他子进程")

    monkeypatch.setattr(subprocess, "Popen", forbidden_process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden_process)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden_process)
    monkeypatch.setattr(asyncio.BaseEventLoop, "subprocess_exec", forbidden_process)
    monkeypatch.setattr(asyncio.BaseEventLoop, "subprocess_shell", forbidden_process)


def _digest(payload: object) -> str:
    return hashlib.sha256(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


@pytest.fixture
def bound_python() -> Path:
    """只使用现有可执行文件构建POSIX绑定，不实际执行它。"""
    return Path(sys.executable).resolve(strict=True)


# POSIX读取端口的进程限额：单条命令 5 秒，stdout前缀 1 MiB、stderr前缀 16 KiB，两路合计 8 MiB 停流。
_LIMITS = {
    "max_timeout_seconds": 5.0,
    "stdout_bytes": _MIB,
    "stderr_bytes": 16 * 1024,
    "stop_output_bytes": 8 * _MIB,
    "terminate_grace_seconds": 0.2,
    "pipe_drain_seconds": 0.5,
}


def _arguments(platform: str) -> tuple[str, ...]:
    return _WINDOWS_ARGUMENTS if platform == "nt" else _POSIX_ARGUMENTS


def _posix_fingerprint(root: Path, executable: Path) -> str:
    root, executable = root.resolve(strict=True), executable.resolve(strict=True)
    info = executable.stat()
    # 独立重建原绑定载荷，不能仅与同一实现生成的第二个摘要比较。
    return _digest(
        {
            "implementation": "host-process-runtime/v1",
            "cwd": str(root),
            "cwd_identity": (root.stat().st_dev, root.stat().st_ino),
            "programs": {
                "git": {
                    "path": str(executable),
                    "identity": (
                        info.st_dev,
                        info.st_ino,
                        info.st_size,
                        info.st_mtime_ns,
                        info.st_ctime_ns,
                        info.st_mode,
                    ),
                }
            },
            "environment": _POSIX_ENVIRONMENT,
            "limits": _LIMITS,
        }
    )


def _windows_environment(executable: Path) -> dict[str, str]:
    system_root = os.environ["SystemRoot"]
    return {
        **_POSIX_ENVIRONMENT,
        "SystemRoot": system_root,
        "WINDIR": system_root,
        "PATH": os.pathsep.join((str(executable.parent), str(Path(system_root) / "System32"))),
        "GIT_CONFIG_GLOBAL": "NUL",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_ALLOW_PROTOCOL": "",
    }


@pytest.fixture
def simulated_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """仅替换原生句柄、能力探测和快照入口，保留正式配置及Plan构建。"""
    root = tmp_path / "workspace"
    root.mkdir()
    native = Mock(fingerprint="1" * 64)
    capability = build_process_capability(
        platform="windows", supports_pty=False, implementation_digest="2" * 64
    )
    monkeypatch.setattr(windows_reader, "pin_windows_git", lambda *_args: nullcontext(native))
    monkeypatch.setattr(windows_reader, "pin_windows_git_state", lambda _path: nullcontext())
    monkeypatch.setattr(windows_reader, "probe_windows_process_capability", lambda: capability)
    observation = SimpleNamespace(
        kind="directory",
        identity=("simulated-volume", "simulated-file"),
        binding=("simulated-volume", "simulated-file"),
        content=b"[]",
        size=0,
        entries=(),
    )
    snapshot_root = SimpleNamespace(
        path=root,
        root_identity=observation.identity,
        observe=lambda *_args, **_kwargs: observation,
        close=lambda: None,
    )
    monkeypatch.setattr(workspace_snapshot, "_open_native", lambda *_args, **_kwargs: snapshot_root)
    return SimpleNamespace(
        root=root,
        executable=tmp_path / "unused-git.exe",
        state=tmp_path / "private-state",
        native=native,
        capability=capability,
        redaction=Mock(),
    )


def _windows_fingerprint(fixture: SimpleNamespace) -> str:
    # 普通读取的指纹不含用途项；换行设置探测端口另加`purpose`，见`git_read_windows._purpose`。
    return _digest(
        {
            "native_binding": fixture.native.fingerprint,
            "capability": fixture.capability.digest,
            "executable": os.path.normcase(str(fixture.executable)),
            "state": os.path.normcase(str(fixture.state)),
        }
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX绑定构建；不启动真实Git")
def test_posix_profile_keeps_exact_binding_environment_arguments_and_limits(
    tmp_path: Path,
) -> None:
    executable = Path(sys.executable).resolve(strict=True)
    reader = git_reader.GitReadRuntime(tmp_path, executable)
    process = reader._runtime()
    fingerprint = _posix_fingerprint(tmp_path, executable)
    assert process.binding_fingerprint == fingerprint
    assert process._environment == _POSIX_ENVIRONMENT
    assert process._limits.model_dump(mode="json") == _LIMITS
    assert reader._global_arguments == _POSIX_ARGUMENTS
    assert reader.contract() == {
        **_PUBLIC_CONTRACT,
        "implementation": "git-read/v1",
        "binding": fingerprint,
        "line_endings": "user-core-autocrlf-eol/v1",
    }
    assert git_reader._ENVIRONMENT == _POSIX_ENVIRONMENT


@pytest.mark.skipif(os.name != "posix", reason="POSIX捕获协议；不启动真实Git")
async def test_stream_guard_stops_at_exact_combined_budget_without_enlarging_prefixes(
    tmp_path: Path,
    bound_python: Path,
) -> None:
    process = git_reader._build_git_process(tmp_path, bound_python, None, None)
    stops, closed = [], []
    capture = CaptureProtocol(process._limits, stops.append)
    pipes = {fd: Mock(close=lambda fd=fd: closed.append(fd)) for fd in (1, 2)}
    capture.transport = SimpleNamespace(get_pipe_transport=pipes.get)
    stdout, stderr = b"a" * (4 * _MIB), b"b" * (4 * _MIB - 1)
    capture.pipe_data_received(1, stdout)
    capture.pipe_data_received(2, stderr)
    assert stops == [] and closed == []
    assert sum(stream.observed for stream in capture.streams.values()) == 8 * _MIB - 1
    capture.pipe_data_received(2, b"b")
    stderr += b"b"
    assert stops == ["output_limit"] and closed == [1, 2]
    for fd, body, prefix_limit in ((1, stdout, _MIB), (2, stderr, 16 * 1024)):
        stream = capture.streams[fd].result()
        assert stream.data() == body[:prefix_limit]
        assert stream.captured_bytes == prefix_limit
        assert stream.observed_bytes == len(body)
        assert stream.observed_sha256 == hashlib.sha256(body).hexdigest()
        assert stream.truncated is True and stream.eof is False
        capture.pipe_data_received(fd, b"must-not-be-observed")
        assert capture.streams[fd].result() == stream


def test_windows_fingerprint_and_environment_are_purpose_bound_offline(
    simulated_windows: SimpleNamespace,
) -> None:
    fixture = simulated_windows
    driver = windows_reader.WindowsGitReadProcess(
        fixture.root, fixture.executable, fixture.state, fixture.redaction
    )
    assert driver.binding_fingerprint == _windows_fingerprint(fixture)
    assert driver._configuration == windows_reader._GitReadConfiguration(
        fixture.root,
        fixture.executable,
        fixture.state,
        fixture.capability,
        driver.binding_fingerprint,
        fixture.redaction,
    )
    assert windows_reader._environment(fixture.executable) == _windows_environment(
        fixture.executable
    )
    # 换行设置探测端口按用途独立绑定，与普通读取的指纹不同。
    probe = windows_reader.WindowsGitReadProcess(
        fixture.root, fixture.executable, fixture.state, user_config=True
    )
    assert probe.binding_fingerprint != driver.binding_fingerprint
    assert windows_reader.WINDOWS_GIT_ARGUMENTS == _WINDOWS_ARGUMENTS


def test_windows_runtime_forwards_profile_and_private_state_offline(
    simulated_windows: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = simulated_windows
    # 不修改全局os.name，不把宿主Path或Win32实现伪装成真实Windows。
    monkeypatch.setattr(git_reader, "os", SimpleNamespace(name="nt", devnull="NUL"))
    reader = git_reader.GitReadRuntime(
        fixture.root,
        fixture.executable,
        state_directory=fixture.state,
        output_redaction=fixture.redaction,
    )
    process = reader._runtime()
    assert isinstance(process, windows_reader.WindowsGitReadProcess)
    assert process._configuration.user_config is False
    assert process._configuration.state == fixture.state
    assert process._configuration.output_redaction is fixture.redaction
    assert reader._global_arguments == _WINDOWS_ARGUMENTS
    assert reader.contract() == {
        **_PUBLIC_CONTRACT,
        "implementation": "git-read/windows-job-v1",
        "binding": _windows_fingerprint(fixture),
        "line_endings": "user-core-autocrlf-eol/v1",
    }


def _result(body: bytes) -> ProcessResult:
    def stream(data: bytes) -> ProcessStream:
        return ProcessStream(
            data_base64=base64.b64encode(data).decode("ascii"),
            captured_bytes=len(data),
            observed_bytes=len(data),
            observed_sha256=hashlib.sha256(data).hexdigest(),
            truncated=False,
            eof=True,
        )

    return ProcessResult(
        pid=12345,
        returncode=0,
        stop_reason="exited",
        termination="none",
        stdout=stream(body),
        stderr=stream(b""),
        elapsed_seconds=0.0,
    )


def _observation(body: bytes) -> ProcessOutputObservation:
    """一路输出完整落盘、读到结尾时Lease里的观察。"""
    digest = hashlib.sha256(body).hexdigest()
    return ProcessOutputObservation(
        observed_bytes=len(body),
        persisted_bytes=len(body),
        sha256=digest,
        persisted_sha256=digest,
        truncated=False,
        eof=True,
    )


def _exited_handle(bodies: dict[str, bytes], **lease_changes: object) -> SimpleNamespace:
    """模拟Owner句柄：`wait`返回正常退出的终态Lease（可按参数改写），`output`返回落盘正文。"""
    lease = {
        "state": "exited",
        "stop_reason": "exited",
        "returncode": 0,
        "pid": 12345,
        "stdout": _observation(bodies["stdout"]),
        "stderr": _observation(bodies["stderr"]),
        **lease_changes,
    }
    return SimpleNamespace(
        wait=AsyncMock(return_value=SimpleNamespace(**lease)),
        output=AsyncMock(side_effect=lambda name: bodies[name]),
    )


def _install_owner(monkeypatch, handles):
    supervisor = AsyncMock()
    supervisor.__aenter__.return_value = supervisor
    supervisor.start.side_effect = handles
    factory = Mock(return_value=supervisor)
    monkeypatch.setattr(windows_reader, "WindowsProcessSupervisor", factory)
    plans = MagicMock()
    plans.__enter__.return_value = plans
    store = Mock(return_value=plans)
    monkeypatch.setattr(windows_reader, "SQLiteExecutionPlanStore", store)
    return factory, supervisor, plans, store


def _offline_query_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> tuple[git_reader.GitReadRuntime, bytes]:
    """只模拟命令生成端口；NT输入必须是带盘符的真实Windows路径形状。"""
    monkeypatch.setattr(
        git_reader,
        "os",
        SimpleNamespace(name=platform, devnull="NUL" if platform == "nt" else "/dev/null"),
    )
    monkeypatch.setattr(
        git_reader,
        "_build_git_process",
        lambda *_args, **_kwargs: SimpleNamespace(binding_fingerprint="3" * 64),
    )
    if platform == "nt":
        expected = PureWindowsPath("C:/workspace/工程")
        root = Mock(spec=Path)
        root.absolute.return_value = expected
        root_line = (expected.as_posix() + "\r\n").encode()
    else:
        root = tmp_path
        root_line = (str(tmp_path) + "\n").encode()
    reader = git_reader.GitReadRuntime(root, tmp_path / "unused-git")
    return reader, root_line


@pytest.mark.parametrize("platform", ["posix", "nt"])
@pytest.mark.parametrize("operation", ["status", "worktree", "staged"])
async def test_generated_queries_keep_all_fixed_guards_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    operation: str,
) -> None:
    reader, root_line = _offline_query_runtime(tmp_path, monkeypatch, platform)
    run = AsyncMock(side_effect=[_result(root_line), _result(b""), _result(b"")])
    monkeypatch.setattr(reader, "_run", run)
    # 换行设置探测另有专门测试；这里固定它的结果，检查参数只加在状态与差异查询上。
    probe = AsyncMock(return_value=("-c", "core.autocrlf=true"))
    monkeypatch.setattr(line_endings_module, "probe_line_endings", probe)
    cancel = CancelToken()
    args = _arguments(platform)
    if operation == "status":
        request = GitStatusInput()
        command = (
            "status",
            "--porcelain=v2",
            "--branch",
            "--untracked-files=all",
            "--ignore-submodules=all",
            "-z",
        )
    else:
        request = GitDiffInput(target=operation, context_lines=0)
        command = (
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--full-index",
            "--ignore-submodules=all",
            "--unified=0",
            *(("--cached",) if operation == "staged" else ()),
            "--",
        )
    await reader.execute(request, cancel)
    checks = [
        call((*args, "rev-parse", "--show-toplevel"), cancel, repository_check=True),
        call((*args, "config", "--no-includes", "--null", "--name-only", "--list"), cancel),
    ]
    line_endings = ("-c", "core.autocrlf=true")
    assert run.await_args_list == [*checks, call((*args, *line_endings, *command), cancel)]
    probe.assert_awaited_once()


@pytest.mark.parametrize(
    "observed",
    [
        "/workspace/工程\n".encode(),
        "D:/workspace/工程\n".encode(),
        "C:/workspace/工程/child\n".encode(),
        "C:workspace/工程\n".encode(),
        b"C:/workspace\n",
        "C:/workspace/工程\n\r\n".encode(),
    ],
    ids=["drive-less", "other-drive", "child", "drive-relative", "parent", "extra-line"],
)
async def test_simulated_windows_queries_still_deny_wrong_root_before_configuration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    observed: bytes,
) -> None:
    """正确模拟路径不能豁免仓库根校验；拒绝后不运行配置或状态查询。"""
    reader, _ = _offline_query_runtime(tmp_path, monkeypatch, "nt")
    run = AsyncMock(return_value=_result(observed))
    monkeypatch.setattr(reader, "_run", run)
    cancel = CancelToken()
    with pytest.raises(git_reader.ReadToolError) as error:
        await reader.execute(GitStatusInput(), cancel)
    assert error.value.code == "path_denied"
    run.assert_awaited_once_with(
        (*_arguments("nt"), "rev-parse", "--show-toplevel"),
        cancel,
        repository_check=True,
    )


@pytest.mark.parametrize("with_redaction", [False, True], ids=["raw", "redacted"])
async def test_windows_execution_keeps_capture_limits_and_profile_spec_offline(
    simulated_windows: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    with_redaction: bool,
) -> None:
    fixture = simulated_windows
    source = fixture.redaction if with_redaction else None
    driver = windows_reader.WindowsGitReadProcess(
        fixture.root, fixture.executable, fixture.state, source
    )
    bodies = {"stdout": b"a" * (_MIB + 7), "stderr": b"b" * (16 * 1024 + 7)}
    handle = _exited_handle(bodies)
    supervisor_factory, supervisor, plans, store_factory = _install_owner(monkeypatch, [handle])
    request = ProcessRequest(
        program="git", arguments=(*_arguments("nt"), "status"), timeout_seconds=5.0
    )
    cancel = CancelToken()
    async with driver:
        result = await driver.run(request, cancel)
    assert driver._configuration.output_redaction is source
    supervisor_factory.assert_called_once_with(
        fixture.state / "process-owner", output_redaction=source
    )
    store_factory.assert_called_once_with(fixture.state / "execution-plans.db")
    plan, spec, capability = supervisor.start.await_args.args
    assert capability == fixture.capability
    assert spec.invocation == "argv" and spec.argv == (str(fixture.executable), *request.arguments)
    assert spec.timeout_seconds == 5.0 and spec.output_bytes == 8 * _MIB
    assert spec.terminal == "pipe" and spec.stdin == "closed" and spec.input_bytes == 0
    assert spec.lifecycle == "foreground" and spec.shell_source is None
    assert supervisor.start.await_args.kwargs == {
        "workspace": fixture.root,
        "environment": _windows_environment(fixture.executable),
    }
    assert plan.intent.tool_fingerprint == _windows_fingerprint(fixture)
    assert plan.sandbox.profile_digest == plan.intent.tool_fingerprint
    assert plan.intent.source == "builtin" and plan.intent.effect_class.value == "read_only"
    assert (
        plan.policy.version == "git-read/windows-v1" and plan.policy.policy_id == "git.read.fixed"
    )
    assert plan.policy.decision.value == "allow"
    plans.save_plan.assert_called_once_with(plan)
    handle.wait.assert_awaited_once()
    handle.output.assert_has_awaits([call("stdout"), call("stderr")])
    fixture.native.verify.assert_called_once_with()
    for name, limit in (("stdout", _MIB), ("stderr", 16 * 1024)):
        stream = getattr(result, name)
        assert stream.data() == bodies[name][:limit] and stream.captured_bytes == limit
        assert stream.observed_bytes == len(bodies[name])
        assert stream.observed_sha256 == hashlib.sha256(bodies[name]).hexdigest()
        assert stream.eof is True and stream.truncated is True


@pytest.mark.parametrize(
    "failure", ["cancelled", "timeout", "output_limit", "unknown", "rc", "stdout", "stderr"]
)
async def test_windows_failed_or_incomplete_exit_is_a_read_error_offline(
    simulated_windows, monkeypatch, failure
):
    fixture = simulated_windows
    bodies = {"stdout": b"safe", "stderr": b""}
    changes: dict[str, object] = {}
    if failure == "unknown":
        changes.update(state="unknown", stop_reason="unknown")
    elif failure == "rc":
        changes["returncode"] = 1
    elif failure in {"stdout", "stderr"}:
        changes[failure] = _observation(bodies[failure]).model_copy(update={"eof": False})
    else:
        changes["stop_reason"] = failure
    _install_owner(monkeypatch, [_exited_handle(bodies, **changes)])
    driver = windows_reader.WindowsGitReadProcess(
        fixture.root, fixture.executable, fixture.state, fixture.redaction
    )
    error_type = TurnCancelled if failure == "cancelled" else git_reader.ReadToolError
    with pytest.raises(error_type) as denied:
        await driver.run(ProcessRequest(program="git", timeout_seconds=5.0), CancelToken())
    if failure != "cancelled":
        assert denied.value.code == (
            "timeout" if failure == "timeout" else "not_found" if failure == "rc" else "io_failed"
        )


async def test_concurrent_windows_reads_keep_each_result_offline(simulated_windows, monkeypatch):
    fixture = simulated_windows
    first_bodies = {"stdout": b"safe-one", "stderr": b""}
    second_bodies = {"stdout": b"safe-two-is-longer", "stderr": b""}
    first, second = _exited_handle(first_bodies), _exited_handle(second_bodies)
    entered, release = asyncio.Event(), asyncio.Event()
    first_lease = first.wait.return_value

    async def delayed_wait(_cancel):
        entered.set()
        await release.wait()
        return first_lease

    first.wait = delayed_wait
    _install_owner(monkeypatch, [first, second])
    driver = windows_reader.WindowsGitReadProcess(
        fixture.root, fixture.executable, fixture.state, fixture.redaction
    )
    request = ProcessRequest(program="git", timeout_seconds=5.0)
    pending = asyncio.create_task(driver.run(request, CancelToken()))
    await asyncio.wait_for(entered.wait(), 2)
    observed_second = await driver.run(request, CancelToken())
    release.set()
    observed_first = await pending
    for observed, bodies in ((observed_first, first_bodies), (observed_second, second_bodies)):
        assert observed.stdout.data() == bodies["stdout"]
        assert observed.stdout.observed_sha256 == hashlib.sha256(bodies["stdout"]).hexdigest()


@pytest.mark.parametrize("failure", ["token", "task"])
async def test_windows_shared_drive_cancels_and_drains_before_returning_offline(
    simulated_windows, monkeypatch, failure
):
    fixture = simulated_windows
    entered, drained = asyncio.Event(), asyncio.Event()

    async def blocked(_config, _request, operation):
        entered.set()
        await operation._event.wait()
        drained.set()
        raise TurnCancelled

    monkeypatch.setattr(windows_reader, "_execute_git", blocked)
    driver = windows_reader.WindowsGitReadProcess(
        fixture.root, fixture.executable, fixture.state, fixture.redaction
    )
    cancel = CancelToken()
    pending = asyncio.create_task(
        driver.run(ProcessRequest(program="git", timeout_seconds=5.0), cancel)
    )
    await asyncio.wait_for(entered.wait(), 2)
    if failure == "token":
        cancel.cancel()
    else:
        pending.cancel()
    with pytest.raises(TurnCancelled if failure == "token" else asyncio.CancelledError):
        await pending
    assert drained.is_set() and pending.done()


@pytest.mark.parametrize("drift", ["purpose", "native_binding"])
async def test_windows_revalidates_purpose_and_native_binding_before_owner_offline(
    simulated_windows: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    drift: str,
) -> None:
    fixture = simulated_windows
    driver = windows_reader.WindowsGitReadProcess(fixture.root, fixture.executable, fixture.state)
    config = driver._configuration
    if drift == "purpose":
        config = replace(config, user_config=True)
    else:
        fixture.native.fingerprint = "4" * 64
    supervisor_factory = Mock(side_effect=AssertionError("绑定漂移不得进入Owner"))
    monkeypatch.setattr(windows_reader, "WindowsProcessSupervisor", supervisor_factory)
    with pytest.raises(KernelError) as changed:
        await windows_reader._execute_git(
            config, ProcessRequest(program="git", timeout_seconds=5.0), CancelToken()
        )
    assert changed.value.code == "process_binding_changed"
    supervisor_factory.assert_not_called()


@pytest.mark.parametrize("state_case", ["missing", "relative", "child", "parent"])
def test_windows_reader_requires_private_state_outside_the_workspace_offline(
    simulated_windows: SimpleNamespace,
    state_case: str,
) -> None:
    fixture = simulated_windows
    states = {
        "missing": None,
        "relative": Path("relative-state"),
        "child": fixture.root / "state",
        "parent": fixture.root.parent,
    }
    with pytest.raises(KernelError) as denied:
        windows_reader.WindowsGitReadProcess(fixture.root, fixture.executable, states[state_case])
    assert denied.value.code == (
        "product_git_state_required"
        if state_case in {"missing", "relative"}
        else "product_state_overlap"
    )
