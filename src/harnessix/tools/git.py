"""固定Git只读命令；不接受模型命令、路径或配置注入。

`GitReadRuntime`为一个仓库根提供git_status、git_diff、git_review三个工具的执行，以及宿主内部的
未提交改动观察。命令行全部在这里写死，模型只能选择上下文行数、条目上限等有界参数。每次读取前
先确认仓库顶层就是工作区根，并拒绝配置了include或可执行过滤器的仓库；Git在隔离的环境里运行
（不读系统级与用户级配置，只额外取用户的换行设置，见`tools.git_line_endings`），禁用分页器、
Hook、fsmonitor、外部diff和textconv。

失败以`ReadToolError`的错误码表达：`path_denied`（仓库根不符或配置了帮助器）、`not_found`
（不是仓库）、`limit_exceeded`、`invalid_utf8`、`io_failed`、`timeout`。

本模块不负责：进程的启动、隔离与输出捕获（见`processes.runtime`与`processes.git_read_windows`），
也不提供任何写入Git的能力。
"""

from __future__ import annotations

import hashlib
import ntpath
import os
import re
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.processes.contracts import (
    MAX_CAPTURE_BYTES,
    ProcessLimits,
    ProcessRequest,
    ProcessResult,
)
from harnessix.processes.git_observation import (
    GitBaselineReadResult,
    git_reader_binding,
    validate_git_result,
)
from harnessix.tools.contracts import MAX_RESULT_BYTES, ReadContract, ReadToolError
from harnessix.tools.git_contracts import (
    MAX_GIT_DIFF_TEXT_BYTES,
    MAX_GIT_STATUS_ENTRIES,
    GitDiffInput,
    GitDiffOutput,
    GitReviewInput,
    GitReviewOutput,
    GitStatusEntry,
    GitStatusInput,
    GitStatusOutput,
)
from harnessix.tools.git_line_endings import UserLineEndings, probe_environment

if TYPE_CHECKING:
    from harnessix.processes.git_read_windows import WindowsGitReadProcess
    from harnessix.processes.owner_protocol import OutputRedactionSource
    from harnessix.processes.runtime import HostProcessRuntime

# 每条Git命令的时限（秒）。
_TIMEOUT_SECONDS: Final = 5.0
# stderr的捕获上限；stdout的上限沿用进程层的`MAX_CAPTURE_BYTES`。
_STDERR_BYTES: Final = 16 * 1024
# Git进程的完整环境：不读全局与系统配置、pathspec按字面解释、不取可选锁、不分页、不提示输入凭据、
# 固定C locale与最小PATH。
_ENVIRONMENT: Final = {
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
# POSIX上每条命令前的全局参数：关闭颜色与fsmonitor，把Hook目录指向空设备（Windows见
# `_git_arguments`）。
_GLOBAL_ARGUMENTS: Final = (
    "--no-pager",
    "--no-optional-locks",
    "-c",
    "color.ui=false",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
)
# 状态查询：porcelain v2格式、含分支信息、列出全部未跟踪文件、不查询子模块、以NUL分隔记录。
_STATUS_ARGUMENTS: Final = (
    "status",
    "--porcelain=v2",
    "--branch",
    "--untracked-files=all",
    "--ignore-submodules=all",
    "-z",
)

# 读取端口对外声明的固定观察策略；实现、绑定与换行设置随端口用途另行给出。
_PUBLIC_CONTRACT: Final = {
    "timeout_seconds": _TIMEOUT_SECONDS,
    "max_capture_bytes": MAX_CAPTURE_BYTES,
    "max_diff_text_bytes": MAX_GIT_DIFF_TEXT_BYTES,
    "max_result_bytes": MAX_RESULT_BYTES,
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


def _git_arguments(*, for_delivery: bool) -> tuple[str, ...]:
    """按原生平台冻结参数；交付基准目的不改变原默认读取合同。"""
    arguments: tuple[str, ...] = _GLOBAL_ARGUMENTS
    if os.name == "nt":
        from harnessix.processes.git_read_windows import WINDOWS_GIT_ARGUMENTS

        arguments = WINDOWS_GIT_ARGUMENTS
    if for_delivery:
        arguments += (
            "--no-replace-objects",
            "-c",
            "core.fsmonitor=",
            "-c",
            "core.attributesFile=" + os.devnull,
            "-c",
            "submodule.recurse=false",
        )
    return arguments


class GitReadRuntime:
    """对一个明确仓库根和一个受信Git可执行文件提供两项只读能力。

    两项能力是状态与差异；git_review按顺序组合二者。每次读取都新建一个进程端口，并核对其绑定
    指纹与构造时一致，宿主绑定变化时报`process_binding_changed`。换行设置在首次成功探测后缓存。

    `for_delivery=True`构造交付基准读取端口：不追加用户换行设置，另外禁用替换对象、属性文件、
    子模块递归、懒取与一切传输协议；只有这种端口能经`_run_baseline`取得原始输出统计。
    """

    def __init__(
        self,
        root: Path,
        executable: Path,
        *,
        state_directory: Path | None = None,
        output_redaction: OutputRedactionSource | None = None,
        for_delivery: bool = False,
    ) -> None:
        """固定仓库根与Git可执行文件，并构造一次进程端口取得绑定指纹。

        Args:
            root: 仓库根；POSIX上解析符号链接，Windows上只取绝对路径。
            executable: 受信的Git可执行文件。
            state_directory: 进程端口的宿主私有状态目录。
            output_redaction: 进程输出的脱敏来源。
            for_delivery: 是否构造交付基准读取端口。

        Raises:
            KernelError: `git_workspace_denied`（根路径含控制字符），或进程端口构造失败的错误码。
            OSError: POSIX上根目录不存在。
        """
        self._root = root.absolute() if os.name == "nt" else root.resolve(strict=True)
        if any(ord(character) < 32 or ord(character) == 127 for character in str(self._root)):
            raise KernelError("git_workspace_denied", "Git工作区路径包含控制字符")
        self._executable = executable
        self._state_directory = state_directory
        self._output_redaction = output_redaction
        self._for_delivery = for_delivery
        self._global_arguments = _git_arguments(for_delivery=for_delivery)
        self._line_endings = None if for_delivery else _user_line_endings(self)
        sample = self._runtime()
        self._process_fingerprint = sample.binding_fingerprint
        self._binding_fingerprint = git_reader_binding(self._process_fingerprint, for_delivery)

    def contract(self) -> dict[str, object]:
        """对外声明的观察合同：实现标识、绑定指纹、固定观察策略与换行处理方式；进入Tool版本摘要。"""
        return {
            "implementation": (
                "git-baseline-read/v1"
                if self._for_delivery
                else "git-read/windows-job-v1"
                if os.name == "nt"
                else "git-read/v1"
            ),
            "binding": self._binding_fingerprint,
            **_PUBLIC_CONTRACT,
            "line_endings": "raw" if self._for_delivery else "user-core-autocrlf-eol/v1",
        }

    def _runtime(self) -> HostProcessRuntime | WindowsGitReadProcess:
        """新建一个本端口的进程端口；每条命令各用一个。"""
        return _build_git_process(
            self._root,
            self._executable,
            self._state_directory,
            self._output_redaction,
            for_delivery=self._for_delivery,
        )

    async def execute(
        self, args: GitStatusInput | GitDiffInput | GitReviewInput, cancel: CancelToken
    ) -> ReadContract:
        """执行一个Git只读工具调用并返回其输出合同。

        Raises:
            ReadToolError: 见模块说明中的错误码。
            KernelError: `process_binding_changed`、`tool_output_invalid`。
            TurnCancelled: 调用方取消。
        """
        return await _execute_git_read(self, args, cancel)

    async def workspace_changes(
        self, cancel: CancelToken, *, paths: tuple[str, ...] = ()
    ) -> GitStatusOutput:
        """宿主内部观察未提交改动：守卫、命令与解析同git_status；paths非空时只报告这些字面路径。"""
        await self._require_repository_root(cancel)
        await _reject_git_helpers(self, cancel)
        return await _read_status(self, cancel, MAX_GIT_STATUS_ENTRIES, paths)

    async def _require_repository_root(self, cancel: CancelToken) -> None:
        await _require_git_repository_root(self, cancel)

    async def _run(
        self,
        arguments: tuple[str, ...],
        cancel: CancelToken,
        *,
        repository_check: bool = False,
    ) -> ProcessResult:
        """在新进程端口里执行一条Git命令，返回捕获的结果，见`_run_git_process`。"""
        result = await _run_git_process(
            self._runtime(), self._process_fingerprint, arguments, cancel, repository_check
        )
        assert isinstance(result, ProcessResult)
        return result

    async def _run_baseline(
        self,
        arguments: tuple[str, ...],
        cancel: CancelToken,
        *,
        repository_check: bool = False,
    ) -> GitBaselineReadResult:
        """执行一条Git命令并返回带原始输出统计的结果；只有交付基准端口可用，否则报
        `git_baseline_reader_required`。"""
        if not self._for_delivery:
            raise KernelError("git_baseline_reader_required", "Git基准需要固定交付读取端口")
        return await _run_git_baseline(
            self._runtime(), self._process_fingerprint, arguments, cancel, repository_check
        )


def _user_line_endings(runtime: GitReadRuntime) -> UserLineEndings:
    """状态与差异按用户实际生效的core.autocrlf/core.eol比较工作区；探测用独立的进程端口。"""
    return UserLineEndings(
        partial(
            _build_git_process,
            runtime._root,
            runtime._executable,
            runtime._state_directory,
            runtime._output_redaction,
            user_config=True,
        ),
        runtime._global_arguments,
        _TIMEOUT_SECONDS,
    )


async def _line_ending_arguments(runtime: GitReadRuntime, cancel: CancelToken) -> tuple[str, ...]:
    """交付基准按原始字节比较，不追加；其余读取追加探测得到的`-c`参数。"""
    endings = runtime._line_endings
    return () if endings is None else await endings.arguments(cancel)


async def _execute_git_read(
    runtime: GitReadRuntime,
    args: GitStatusInput | GitDiffInput | GitReviewInput,
    cancel: CancelToken,
) -> ReadContract:
    """普通工具沿原根/配置守卫执行固定只读查询，仍仅返回安全结果。"""
    if isinstance(args, GitReviewInput):
        return await _review(runtime, args, cancel)
    await runtime._require_repository_root(cancel)
    await _reject_git_helpers(runtime, cancel)
    if isinstance(args, GitStatusInput):
        return await _read_status(runtime, cancel, args.limit)
    diff_args = [
        *runtime._global_arguments,
        *await _line_ending_arguments(runtime, cancel),
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        # 完整观察摘要须跨副本比较，不依赖仓库对象名的自动缩写宽度。
        "--full-index",
        "--ignore-submodules=all",
        f"--unified={args.context_lines}",
    ]
    if args.target == "staged":
        diff_args.append("--cached")
    diff_args.append("--")
    result = await runtime._run(tuple(diff_args), cancel)
    return _diff(result, args.target)


async def _read_status(
    runtime: GitReadRuntime, cancel: CancelToken, limit: int, paths: tuple[str, ...] = ()
) -> GitStatusOutput:
    """状态查询的唯一命令行；路径只来自宿主先前的状态观察，经字面pathspec传入，不接受模型输入。"""
    pathspec = ("--", *paths) if paths else ()
    line_endings = await _line_ending_arguments(runtime, cancel)
    result = await runtime._run(
        (*runtime._global_arguments, *line_endings, *_STATUS_ARGUMENTS, *pathspec), cancel
    )
    return _parse_status_result(result, limit)


async def _review(
    runtime: GitReadRuntime, args: GitReviewInput, cancel: CancelToken
) -> GitReviewOutput:
    """复用两个原读取路径；顺序观察不宣称跨命令原子性。"""
    cancel.checkpoint()
    status = await _execute_git_read(runtime, GitStatusInput(limit=args.limit), cancel)
    if not isinstance(status, GitStatusOutput):
        raise KernelError("tool_output_invalid", "Git状态输出不符合聚合契约")
    try:
        checked_status = GitStatusOutput.model_validate_json(status.model_dump_json())
    except (ValueError, TypeError, AttributeError):
        raise KernelError("tool_output_invalid", "Git状态输出不符合聚合契约") from None

    cancel.checkpoint()
    diff = await _execute_git_read(
        runtime,
        GitDiffInput(target="worktree", context_lines=args.context_lines),
        cancel,
    )
    if not isinstance(diff, GitDiffOutput):
        raise KernelError("tool_output_invalid", "Git差异输出不符合聚合契约")
    try:
        checked_diff = GitDiffOutput.model_validate_json(diff.model_dump_json())
    except (ValueError, TypeError, AttributeError):
        raise KernelError("tool_output_invalid", "Git差异输出不符合聚合契约") from None

    cancel.checkpoint()
    output = GitReviewOutput(status=checked_status, diff=checked_diff)
    if len(output.model_dump_json().encode()) > MAX_RESULT_BYTES:
        raise ReadToolError("limit_exceeded")
    return output


async def _require_git_repository_root(runtime: GitReadRuntime, cancel: CancelToken) -> None:
    """确认`git rev-parse --show-toplevel`就是工作区根：子目录或父仓库都报`path_denied`。

    不在仓库里时Git以非零退出，经`repository_check`报`not_found`。
    """
    arguments = (*runtime._global_arguments, "rev-parse", "--show-toplevel")
    if runtime._for_delivery:
        observed = await runtime._run_baseline(arguments, cancel, repository_check=True)
        body = observed.full_stdout()
    else:
        result = await runtime._run(arguments, cancel, repository_check=True)
        if result.stdout.truncated:
            raise ReadToolError("limit_exceeded")
        body = result.stdout.data()
    try:
        root = body.decode("utf-8", errors="strict")
    except UnicodeError:
        raise ReadToolError("invalid_utf8") from None
    if not repository_root_matches(root, str(runtime._root), windows=os.name == "nt"):
        raise ReadToolError("path_denied")


async def _run_git_baseline(
    process: HostProcessRuntime | WindowsGitReadProcess,
    fingerprint: str,
    arguments: tuple[str, ...],
    cancel: CancelToken,
    repository_check: bool,
) -> GitBaselineReadResult:
    """`_run_git_process`的交付基准版本：结果带stdout与stderr的原始字节统计。"""
    result = await _run_git_process(
        process, fingerprint, arguments, cancel, repository_check, baseline=True
    )
    assert isinstance(result, GitBaselineReadResult)
    return result


async def _run_git_process(
    process: HostProcessRuntime | WindowsGitReadProcess,
    fingerprint: str,
    arguments: tuple[str, ...],
    cancel: CancelToken,
    repository_check: bool,
    *,
    baseline: bool = False,
) -> ProcessResult | GitBaselineReadResult:
    """在新进程端口里执行一条Git命令，并要求它正常退出、输出完整。

    端口绑定与构造时不同报`process_binding_changed`。Git以非零退出时，仓库根检查报`not_found`，
    其他命令报`io_failed`。
    """
    from harnessix.processes.git_read_windows import WindowsGitReadProcess

    async with process as runtime:
        if runtime.binding_fingerprint != fingerprint:
            raise KernelError("process_binding_changed", "Git只读宿主绑定已变化")
        try:
            request = ProcessRequest(
                program="git", arguments=arguments, timeout_seconds=_TIMEOUT_SECONDS
            )
            result: ProcessResult | GitBaselineReadResult
            if baseline and isinstance(runtime, WindowsGitReadProcess):
                result = await runtime.run_baseline(request, cancel)
            else:
                captured = await runtime.run(request, cancel)
                validate_git_result(captured, repository_check=repository_check)
                result = (
                    GitBaselineReadResult.from_posix_capture(captured) if baseline else captured
                )
        except ReadToolError as error:
            if error.code == "not_found" and not repository_check:
                raise ReadToolError("io_failed") from None
            raise
    safe_result = result.result if isinstance(result, GitBaselineReadResult) else result
    validate_git_result(safe_result, repository_check=repository_check)
    return result


async def _reject_git_helpers(runtime: GitReadRuntime, cancel: CancelToken) -> None:
    """仓库配置了include或可执行的clean/smudge/process过滤器时报`path_denied`。"""
    # 只读取配置键名，避免把HTTP Header等配置值持久写入Process输出。
    arguments = (
        *runtime._global_arguments,
        "config",
        "--no-includes",
        "--null",
        "--name-only",
        "--list",
    )
    if runtime._for_delivery:  # noqa: SLF001 - 固定查询是同一Git端口的前置条件
        observed = await runtime._run_baseline(arguments, cancel)  # noqa: SLF001
        body = observed.full_stdout()
    else:
        result = await runtime._run(arguments, cancel)  # noqa: SLF001
        if result.stdout.truncated:
            raise ReadToolError("limit_exceeded")
        body = result.stdout.data()
    if any(_git_helper_key(key) for key in body.split(b"\0")):
        raise ReadToolError("path_denied")


def _git_helper_key(key: bytes) -> bool:
    """配置只读取键名；首检与交付双观察共用同一帮助器拒绝规则。"""
    return (
        re.match(rb"^(?:include(?:if)?\.|filter\..*\.(?:clean|smudge|process)$)", key.lower())
        is not None
    )


def _build_git_process(
    root: Path,
    executable: Path,
    state_directory: Path | None,
    output_redaction: OutputRedactionSource | None,
    *,
    for_delivery: bool = False,
    user_config: bool = False,
) -> HostProcessRuntime | WindowsGitReadProcess:
    """按平台构造Git进程端口；`user_config`为True时用于换行设置探测，能看到系统级与用户级配置。"""
    if os.name == "nt":
        from harnessix.processes.git_read_windows import WindowsGitReadProcess

        return WindowsGitReadProcess(
            root,
            executable,
            state_directory,
            output_redaction,
            for_delivery=for_delivery,
            user_config=user_config,
        )
    # 延迟导入避免processes.runtime复用tools.runtime._drain时形成初始化环。
    from harnessix.processes.runtime import HostProcessRuntime

    isolated = probe_environment(_ENVIRONMENT, windows=False) if user_config else _ENVIRONMENT
    return HostProcessRuntime(
        root,
        {"git": executable},
        environment={
            **isolated,
            **(
                {
                    "GIT_NO_REPLACE_OBJECTS": "1",
                    "GIT_NO_LAZY_FETCH": "1",
                    "GIT_ALLOW_PROTOCOL": "",
                }
                if for_delivery
                else {}
            ),
        },
        limits=ProcessLimits(
            max_timeout_seconds=_TIMEOUT_SECONDS,
            stdout_bytes=MAX_CAPTURE_BYTES,
            stderr_bytes=_STDERR_BYTES,
            stop_output_bytes=(9 if for_delivery else 8) * MAX_CAPTURE_BYTES,
        ),
    )


def repository_root_matches(observed: str, expected: str, *, windows: bool) -> bool:
    """只移除一个行结束符；Windows容纳Git正斜杠和大小写，不接受父仓库。"""
    value = observed[:-2] if windows and observed.endswith("\r\n") else observed.removesuffix("\n")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        return False
    if windows:
        return ntpath.isabs(value) and ntpath.normcase(ntpath.normpath(value)) == ntpath.normcase(
            ntpath.normpath(expected)
        )
    return value == expected


def _decode(data: bytes) -> str:
    """严格按UTF-8解码一条Git记录；不合法时报`invalid_utf8`。"""
    try:
        return data.decode("utf-8", errors="strict")
    except UnicodeError:
        raise ReadToolError("invalid_utf8") from None


def _parse_status_result(result: ProcessResult, limit: int) -> GitStatusOutput:
    """把`git status --porcelain=v2 -z`的输出解析为一页状态结果。

    步骤：
    1. 输出被进程运行时截断时抛出`limit_exceeded`，不解析半截输出；
    2. 按NUL切分记录并解析出分支头与全部变更条目（见`_parse_status_records`）；
    3. 从第一条开始逐条加入结果页，至多`limit`条；加入下一条后结果页序列化超过
       `MAX_RESULT_BYTES`字节时停止，已加入的条目保留，`truncated`标记为True。

    `revision`是完整原始输出的SHA-256，与分页无关；被忽略的文件（`!`记录）不列出。

    Raises:
        ReadToolError: `limit_exceeded`（输出被截断，或单条记录超出合同上限）；`io_failed`
            （记录格式不符）；`invalid_utf8`（记录不是合法的UTF-8）。
    """
    raw = result.stdout.data()
    if result.stdout.truncated:
        raise ReadToolError("limit_exceeded")
    headers, entries = _parse_status_records(raw.split(b"\0"))
    revision = hashlib.sha256(raw).hexdigest()
    # 每加入一条前先构造一次候选结果并序列化：只有候选结果不超过`MAX_RESULT_BYTES`字节时，
    # 才把这一条加入结果页；第一次超过时停止，后面的条目都不再尝试。
    selected: list[GitStatusEntry] = []
    for entry in entries[:limit]:
        candidate = _build_status_output(headers, (*selected, entry), len(entries), revision)
        if len(candidate.model_dump_json().encode()) > MAX_RESULT_BYTES:
            break
        selected.append(entry)
    return _build_status_output(headers, tuple(selected), len(entries), revision)


@dataclass(slots=True)
class _BranchHeaders:
    """porcelain v2输出里`# branch.*`头记录的解析结果。

    `head_oid`为None表示还没有提交（`(initial)`），`branch`为None表示HEAD处于分离状态
    （`(detached)`）；输出里没有对应头记录的字段也保持None。`ahead`与`behind`总是同时被赋值。
    """

    branch: str | None = None
    head_oid: str | None = None
    upstream: str | None = None
    ahead: int | None = None
    behind: int | None = None


def _build_status_output(
    headers: _BranchHeaders, shown: tuple[GitStatusEntry, ...], total: int, revision: str
) -> GitStatusOutput:
    """用分支头和要列出的条目构造状态结果。

    `total`是解析出的全部条目数；列出的条目少于`total`时`truncated`为True，否则为False。
    """
    return GitStatusOutput(
        branch=headers.branch,
        head_oid=headers.head_oid,
        upstream=headers.upstream,
        ahead=headers.ahead,
        behind=headers.behind,
        entries=shown,
        total_entries=total,
        truncated=total > len(shown),
        revision=revision,
    )


def _parse_status_records(
    records: list[bytes],
) -> tuple[_BranchHeaders, list[GitStatusEntry]]:
    """按顺序解析porcelain v2的NUL分隔记录，返回分支头与全部变更条目。

    记录按出现顺序处理：空记录跳过；`# branch.*`头记录写入分支头，同一种头记录出现多次时以最后
    一次为准；改名记录（`2`）占两条记录，第二条是原路径；普通（`1`）、未合并（`u`）与未跟踪
    （`?`）记录各占一条；被忽略的文件（`!`）跳过；其余记录都视为格式错误。

    Raises:
        ReadToolError: `io_failed`（记录格式不符或种类未知）；`invalid_utf8`。
    """
    headers = _BranchHeaders()
    entries: list[GitStatusEntry] = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        text = _decode(record)
        if _apply_branch_header(headers, text):
            continue
        if text.startswith("2 "):
            original = records[index] if index < len(records) else None
            index += 1
            entries.append(_parse_renamed_entry(text, original))
            continue
        entry = _parse_single_record_entry(text)
        if entry is not None:
            entries.append(entry)
        elif not text.startswith("! "):  # `!`记录是被忽略的文件，不列出。
            raise ReadToolError("io_failed")
    return headers, entries


def _apply_branch_header(headers: _BranchHeaders, text: str) -> bool:
    """若`text`是四种`# branch.*`头记录之一，则把它的值写进`headers`并返回True。

    四种头记录是`# branch.oid`、`# branch.head`、`# branch.upstream`与`# branch.ab`；`text`不是
    其中任何一种（包括`# stash`等其他`#`记录）时返回False，`headers`不变，由调用方按普通记录处理。

    Raises:
        ReadToolError: `io_failed`，`# branch.ab`的值格式不符（见`_parse_ahead_behind`）。
    """
    if text.startswith("# branch.oid "):
        value = text.removeprefix("# branch.oid ")
        headers.head_oid = None if value == "(initial)" else value
    elif text.startswith("# branch.head "):
        value = text.removeprefix("# branch.head ")
        headers.branch = None if value == "(detached)" else value
    elif text.startswith("# branch.upstream "):
        headers.upstream = text.removeprefix("# branch.upstream ")
    elif text.startswith("# branch.ab "):
        headers.ahead, headers.behind = _parse_ahead_behind(text.removeprefix("# branch.ab "))
    else:
        return False
    return True


def _parse_ahead_behind(value: str) -> tuple[int, int]:
    """解析`# branch.ab`的值`+<领先提交数> -<落后提交数>`，返回`(领先数, 落后数)`。

    Raises:
        ReadToolError: `io_failed`，值不是以一个空格分隔的两段、第一段不以`+`开头、第二段不以`-`
            开头，或去掉符号后`int`无法解析。
    """
    values = value.split(" ")
    if len(values) != 2 or not values[0].startswith("+") or not values[1].startswith("-"):
        raise ReadToolError("io_failed")
    try:
        return int(values[0][1:]), int(values[1][1:])
    except ValueError:
        raise ReadToolError("io_failed") from None


def _parse_renamed_entry(text: str, original: bytes | None) -> GitStatusEntry:
    """解析改名或复制记录（`2`）：按空格最多切成 10 个字段，新路径是最后一个字段。

    `original`是紧随其后的原路径记录；输出已经结束、没有下一条记录时为None。先检查字段数再解码
    原路径，所以字段数不符时总是报`io_failed`，不会因原路径解码失败而报`invalid_utf8`。

    Raises:
        ReadToolError: `io_failed`（字段数不是 10，或没有原路径记录）；`invalid_utf8`（原路径不是
            合法的UTF-8）。
    """
    fields = text.split(" ", 9)
    if len(fields) != 10 or original is None:
        raise ReadToolError("io_failed")
    return _build_status_entry(fields[9], "renamed", fields[1], fields[2], _decode(original))


def _parse_single_record_entry(text: str) -> GitStatusEntry | None:
    """解析只占一条记录的变更：普通（`1`，9 个字段）、未合并（`u`，11 个字段）与未跟踪（`?`）。

    `1`与`u`记录按空格最多切分到规定的字段数，路径是最后一个字段（路径里的空格因此保留）；
    `?`记录的路径是前缀之后的全部文本。`text`不是这三种记录时返回None。

    Raises:
        ReadToolError: `io_failed`，`1`或`u`记录的字段数不符。
    """
    if text.startswith("1 "):
        fields = text.split(" ", 8)
        if len(fields) != 9:
            raise ReadToolError("io_failed")
        return _build_status_entry(fields[8], "ordinary", fields[1], fields[2])
    if text.startswith("u "):
        fields = text.split(" ", 10)
        if len(fields) != 11:
            raise ReadToolError("io_failed")
        return _build_status_entry(fields[10], "unmerged", fields[1], fields[2])
    if text.startswith("? "):
        return _build_status_entry(text[2:], "untracked", "??", None)
    return None


def _build_status_entry(
    path: str,
    kind: Literal["ordinary", "renamed", "unmerged", "untracked"],
    xy: str,
    submodule: str | None,
    original_path: str | None = None,
) -> GitStatusEntry:
    """构造一条状态记录；`xy`是索引与工作区两个状态字符。"""
    if len(xy) != 2:
        raise ReadToolError("io_failed")
    try:
        return GitStatusEntry(
            path=path,
            original_path=original_path,
            kind=kind,
            index_status=xy[0],
            worktree_status=xy[1],
            submodule=submodule,
        )
    except ValueError:
        raise ReadToolError("limit_exceeded") from None


def _diff(result: ProcessResult, target: Literal["worktree", "staged"]) -> GitDiffOutput:
    """取差异输出的前`MAX_GIT_DIFF_TEXT_BYTES`字节作为文本，切在完整的UTF-8字符边界上。

    只容许末尾被切断的不完整字符；其余不合法的UTF-8报`invalid_utf8`。`observed_bytes`与
    `observed_sha256`描述完整输出，据此判断是否截断。
    """
    data = result.stdout.data()
    prefix = data[:MAX_GIT_DIFF_TEXT_BYTES]
    while True:
        try:
            text = prefix.decode("utf-8", errors="strict")
            break
        except UnicodeDecodeError as error:
            if error.reason != "unexpected end of data" or error.start < len(prefix) - 4:
                raise ReadToolError("invalid_utf8") from None
            prefix = prefix[: error.start]
    return GitDiffOutput(
        target=target,
        text=text,
        utf8_bytes=len(prefix),
        observed_bytes=result.stdout.observed_bytes,
        observed_sha256=result.stdout.observed_sha256,
        truncated=result.stdout.observed_bytes > len(prefix),
    )
