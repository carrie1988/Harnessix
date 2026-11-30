"""注册Workspace只读Tool并协调有界并发、取消和Artifact发布，不提供写入能力。

`CodingToolRuntime`是Kernel调用内置只读工具（list_files、read_file、glob、grep、可选的Git读取与
read_artifact）的唯一入口：核对调用与已发布的Tool定义一致，校验并修复参数，在工作线程里执行读取，
把预期失败转成写给模型的失败结果，把超限结果拒绝掉。

本模块不负责：Tool定义的组装（见`tools.read_catalog`）、平台读取实现（见`tools.files`、
`tools.search`、`tools.windows_read`）、审批与调度（Kernel负责），也不持久化任何状态。
"""

from __future__ import annotations

import asyncio
import errno
import json
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self

from pydantic import JsonValue, ValidationError

from harnessix.artifacts.contracts import ArtifactPage, ArtifactToolResult, ReadArtifactInput
from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import AgentFailure, KernelError
from harnessix.domain.models import ContractModel, ToolDescriptor
from harnessix.sandbox.contracts import container_workspace_path_problem
from harnessix.thread.approvals import tool_fingerprint
from harnessix.thread.execution_scope import ToolExecutionScope
from harnessix.thread.models import ToolCallContent, ToolResultContent
from harnessix.tools import files, search
from harnessix.tools.argument_feedback import invalid_argument_message
from harnessix.tools.argument_repair import ARTIFACT_ID, repair_read_arguments
from harnessix.tools.contracts import (
    MAX_RESULT_BYTES,
    READ_TIMEOUT_SECONDS,
    ListFilesInput,
    ReadContract,
    ReadFileInput,
    ReadToolError,
)
from harnessix.tools.git_contracts import (
    GitDiffInput,
    GitReviewInput,
    GitStatusInput,
    GitStatusOutput,
)
from harnessix.tools.grep_matcher import RegexSearchError
from harnessix.tools.read_backend import build_read_backend
from harnessix.tools.read_catalog import (
    _GIT_BINDINGS,
    _build_definitions,
    _read_bindings,
    _ReadBinding,
)
from harnessix.tools.read_error_messages import (
    GLOB_LIMIT_HINT,
    READ_ERROR_FALLBACK,
    READ_ERROR_MESSAGES,
)
from harnessix.tools.search_contracts import (
    GlobInput,
    GrepInput,
)
from harnessix.tools.workspace import ReadOperation, Workspace, pinned_root, run_read_operation

if TYPE_CHECKING:
    from harnessix.processes.owner_protocol import OutputRedactionSource


# 模型常把命令输出存档编号当作read_file路径，或沿用read_artifact的分页参数；识别到这种误用时，
# 把这句提示加在原失败说明之前。
_ARTIFACT_READ_HINT = (
    "read_file reads workspace files only and pages by start_line and max_lines; for stored "
    "command output use read_artifact(artifact_id, offset, limit)"
)
_ARTIFACT_ERROR_MESSAGES = {
    "artifact_not_found": (
        "No stored output has this artifact_id in this session. Copy the id from the artifact "
        "field of a tool result of this session, or rerun the command"
    ),
    "artifact_expired": "This stored output has expired. Rerun the command that produced it",
    "artifact_invalid_cursor": (
        "offset is past the end of the stored output. Use next_offset from the previous page, "
        "or start at offset 0"
    ),
}
# 存档损坏、发布器不匹配等不是模型能改正的调用错误：保持原说明（界面照旧显示）。
_ARTIFACT_ERROR_FALLBACK = "Artifact 读取未完成"


def _misrouted_artifact_read(binding: _ReadBinding, arguments: Mapping[str, Any]) -> bool:
    """read_file调用是否像是想读命令输出存档：带了read_artifact的参数名，或path形如存档编号。"""
    if not issubclass(binding.input_model, ReadFileInput):
        return False
    path = arguments.get("path")
    return bool({"artifact_id", "offset", "limit"} & arguments.keys()) or (
        isinstance(path, str) and ARTIFACT_ID.match(path) is not None
    )


# 结果超过`MAX_RESULT_BYTES`时写给模型的说明：结果不返回，提示缩小范围而不是原样重试。
_OUTPUT_LIMIT_MESSAGE = (
    "The result exceeds the output limit and was not returned. Do not retry unchanged: narrow "
    "path, lower context_lines or max_results, or page a file with start_line and max_lines"
)


def _read_output_payload(
    binding: _ReadBinding, output: ReadContract
) -> dict[str, JsonValue] | None:
    """严格核验并序列化绑定输出；超限不发布。"""
    try:
        checked = binding.output_model.model_validate_json(output.model_dump_json())
    except (ValueError, TypeError, AttributeError):
        raise KernelError("tool_output_invalid", "只读工具输出不符合绑定契约") from None
    if len(checked.model_dump_json().encode()) > MAX_RESULT_BYTES:
        return None
    payload: JsonValue = checked.model_dump(mode="json")
    assert isinstance(payload, dict)
    return payload


async def _drain[T](task: asyncio.Task[T]) -> None:
    """取消已发生后仍回收资源任务；其错误不覆盖原始取消信号。"""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    if not task.cancelled():
        task.exception()


def _invalid_arguments(
    input_model: type[ContractModel],
    arguments: dict[str, JsonValue],
    constraint_codes: tuple[str, ...] = (),
    validation_errors: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, str]:
    """只投影正式字段和白名单规则，不回显参数值或第三方校验异常。"""
    return "tool_invalid_arguments", invalid_argument_message(
        input_model.model_json_schema(),
        arguments,
        constraint_codes=constraint_codes,
        validation_errors=validation_errors,
    )


def _workspace_relative(
    arguments: dict[str, JsonValue], container_paths: tuple[str, ...]
) -> dict[str, JsonValue]:
    """容器挂载点前缀换算为相对路径；之后仍走原有相对路径校验，不扩大可读范围。"""
    path = arguments.get("path")
    if not isinstance(path, str):
        return arguments
    for mount in container_paths:
        if path.rstrip("/") == mount:
            return {**arguments, "path": "."}
        if path.startswith(mount + "/"):
            return {**arguments, "path": path[len(mount) + 1 :].lstrip("/") or "."}
    return arguments


def _read_error_message(binding: _ReadBinding, code: str, call: ToolCallContent) -> str:
    """按错误码选写给模型的失败说明；glob超限与误把存档当文件读各有专门提示。"""
    if code == "limit_exceeded" and binding.name == "glob":
        return GLOB_LIMIT_HINT
    message = READ_ERROR_MESSAGES.get(code, READ_ERROR_FALLBACK)
    if code in {"not_found", "path_denied"} and _misrouted_artifact_read(binding, call.arguments):
        return f"{_ARTIFACT_READ_HINT}. {message}"
    return message


def _argument_failure(
    binding: _ReadBinding, arguments: dict[str, JsonValue], error: ValidationError
) -> tuple[str, str]:
    """把参数校验失败转成`(错误码, 说明)`。

    一般情况是`tool_invalid_arguments`；list_files的后续页只缺expected_revision、补上就合法时，
    改报`tool_expected_revision_required`并说明该填什么。
    """
    details = error.errors(include_url=False, include_input=False, include_context=False)
    codes = tuple(detail["type"] for detail in details)
    invalid = _invalid_arguments(binding.input_model, arguments, codes, details)
    if _misrouted_artifact_read(binding, arguments):
        return invalid[0], f"{_ARTIFACT_READ_HINT}. {invalid[1]}"
    if binding.input_model is ListFilesInput:
        position = arguments.get("offset", 0)
        first_position = 0
    else:
        return invalid
    if (
        type(position) is not int
        or position <= first_position
        or arguments.get("expected_revision") is not None
    ):
        return invalid
    try:
        binding.input_model.model_validate({**arguments, "expected_revision": "0" * 64})
    except ValidationError:
        return invalid
    return (
        "tool_expected_revision_required",
        f"Later pages of {binding.name} need expected_revision set to the revision of the "
        "previous successful page",
    )


async def _observe_for_repair[T](
    tools: CodingToolRuntime, observe: Callable[[ReadOperation], T]
) -> T | None:
    """提案修复的观察与模型读取同边界、同并发上限；任何失败只表示“无法补全”，不成为结果。"""
    async with tools._lock:
        if tools._closed:
            return None
        try:
            return await run_read_operation(observe, timeout_seconds=tools._read_timeout_seconds)
        except (ReadToolError, OSError, ValueError):
            return None


def _read_semaphore(limit: int) -> asyncio.BoundedSemaphore:
    """建立读取并发名额。

    Raises:
        KernelError: `tool_concurrency_invalid`，上限不是1到16之间的整数。
    """
    if type(limit) is not int or not 1 <= limit <= 16:
        raise KernelError("tool_concurrency_invalid", "只读工具并发上限必须在1到16之间")
    return asyncio.BoundedSemaphore(limit)


class CodingToolRuntime:
    """固定只读绑定；宿主拥有能力选择，Kernel 拥有审批与调度。

    构造时选定平台读取后端、打开工作区根，并据此生成一次Tool定义；之后定义不再变化，调用若与
    定义不一致即拒绝。文件读取、Git读取、存档读取和提案修复的观察共用同一组并发名额。
    Artifact存储由宿主拥有，这里只读取和交给结果发布，不负责关闭。

    生命周期：作为异步上下文管理器使用，或在用完后调用`aclose()`；关闭后所有入口报
    `tool_runtime_closed`。
    """

    def __init__(
        self,
        root: Path,
        *,
        denied_paths: tuple[str, ...] = (),
        require_approval: bool = False,
        artifacts: SQLiteArtifactStore | None = None,
        git_executable: Path | None = None,
        git_state_directory: Path | None = None,
        git_output_redaction: OutputRedactionSource | None = None,
        max_concurrent_reads: int = 4,
        enable_regex_search: bool = False,
        read_timeout_seconds: int = READ_TIMEOUT_SECONDS,
        container_workspace_paths: tuple[str, ...] = (),
    ) -> None:
        """选定读取后端、打开工作区根并生成Tool定义。

        Args:
            root: 工作区根目录。
            denied_paths: 额外拒绝读取的相对路径前缀。
            require_approval: 生成的Tool定义是否要求审批。
            artifacts: 给出时glob与grep的完整结果另存为Artifact，并提供read_artifact；
                此时这些工具只能经`execute_scoped`调用。
            git_executable: 给出时提供git_status、git_diff与git_review。
            git_state_directory: Git读取端口的宿主私有状态目录。
            git_output_redaction: Git输出的脱敏来源。
            max_concurrent_reads: 同时进行的读取数，1到16。
            enable_regex_search: 为True时glob与grep换成正则搜索版本的合同。
            read_timeout_seconds: 每次读取的时限，1到60秒的整数。
            container_workspace_paths: 命令容器内的工作区挂载点（规范绝对路径）；模型给出以它开头的
                绝对路径时换算为相对工作区根的路径。

        Raises:
            KernelError: `tool_timeout_invalid`、`tool_path_alias_invalid`、
                `tool_concurrency_invalid`、`tool_regex_policy_invalid`、
                `product_tools_platform_unsupported`，以及Git端口构造失败的错误码。
            OSError: 工作区根无法打开。
        """
        if type(read_timeout_seconds) is not int or not 1 <= read_timeout_seconds <= 60:
            raise KernelError("tool_timeout_invalid", "读工具时限必须是1到60秒的整数")
        if any(container_workspace_path_problem(path) for path in container_workspace_paths):
            raise KernelError("tool_path_alias_invalid", "容器工作区路径必须是规范绝对路径")
        self._read_timeout_seconds = read_timeout_seconds
        # 命令容器内的工作区挂载点；读工具把以它开头的绝对路径换算为相对工作区根的路径。
        self._container_workspace_paths = container_workspace_paths
        self._read_bindings = _read_bindings(enable_regex_search)
        self._lock = _read_semaphore(max_concurrent_reads)
        backend = build_read_backend(
            root, denied_paths, git_executable, git_state_directory, git_output_redaction
        )
        self._workspace = backend.workspace
        self._windows = backend.windows
        self._read_complete_bytes = backend.read_complete_bytes
        self._file_mode = backend.file_mode
        self._max_concurrent_reads = max_concurrent_reads
        self._closed = False
        self._artifacts = artifacts
        self._git = backend.git_runtime
        self._definitions = _build_definitions(
            scope=self.workspace_scope,
            implementation=backend.implementation,
            max_concurrent_reads=max_concurrent_reads,
            require_approval=require_approval,
            artifacts=artifacts,
            git_runtime=self._git,
            read_bindings=self._read_bindings,
            read_timeout_seconds=read_timeout_seconds,
        )

    def definitions(self) -> tuple[ToolDescriptor, ...]:
        """返回本运行时提供的全部Tool定义的副本；调用方修改它们不影响运行时。"""
        return tuple(d.model_copy(deep=True) for d in self._definitions.values())

    def _absolute_workspace_paths(self) -> tuple[str, ...]:
        """可换算为相对路径的绝对前缀：命令容器挂载点与POSIX工作区根本身（命令工具里的绝对路径）。"""
        if self._workspace is None:
            return self._container_workspace_paths
        return (*self._container_workspace_paths, str(self._workspace.root))

    @property
    def workspace_root(self) -> Path:
        """宿主创建 Thread 时使用的规范根；访问能力仍由 Workspace 持有。"""
        if self._workspace is not None:
            return self._workspace.root
        assert self._windows is not None
        return self._windows.root

    @property
    def workspace_scope(self) -> str:
        """工作区读取能力的`scope`摘要，进入Tool定义与每个读结果的`revision`。"""
        if self._workspace is not None:
            return self._workspace.scope
        assert self._windows is not None
        return self._windows.scope

    async def read_workspace_file(self, path: str) -> bytes | None:
        """完整读取一个不超过扫描上限的工作区文件，供提案修复核对；不可读时返回None。"""
        return await _observe_for_repair(self, partial(self._read_complete_bytes, path))

    async def workspace_file_mode(self, path: str) -> int | None:
        """返回工作区普通文件的权限位，供提案修复沿用现有权限；不存在或不可读时返回None。"""
        return await _observe_for_repair(self, partial(self._file_mode, path))

    async def artifact_workspace_scope(self, workspace: str, cancel: CancelToken) -> str:
        """确认`workspace`就是已绑定的工作区且仍可访问，返回其`scope`；Artifact发布与读取据此限定范围。

        实现`artifacts.ports.ArtifactAccessScope`。会实际打开一次工作区根，占用一个读取名额。

        Raises:
            KernelError: `tool_workspace_mismatch`（不是已绑定的工作区）、`tool_runtime_closed`，
                或以读取错误码为`code`的错误（如`workspace_changed`、`timeout`）。
        """
        if workspace != str(self.workspace_root):
            raise KernelError("tool_workspace_mismatch", "Artifact访问与已绑定工作区不匹配")

        def inspect(operation: ReadOperation) -> str:
            if self._workspace is not None:
                with self._workspace.open(".", operation, directory=True):
                    return self.workspace_scope
            assert self._windows is not None
            return self._windows.inspect(operation)

        async def locked() -> str:
            async with self._lock:
                if self._closed:
                    raise KernelError("tool_runtime_closed", "工具运行时已关闭")
                return await run_read_operation(inspect, timeout_seconds=self._read_timeout_seconds)

        try:
            return await cancel.run(locked())
        except ReadToolError as error:
            raise KernelError(error.code, "Artifact工作区访问能力失效") from None

    async def execute_scoped(
        self, call: ToolCallContent, scope: ToolExecutionScope, cancel: CancelToken
    ) -> ToolResultContent | ArtifactToolResult:
        """在已核准的执行作用域内执行一个只读调用。

        未绑定Artifact存储时等同于`execute`。绑定时由这里处理read_artifact，并把glob与grep的完整
        结果连同模型可见结果一起返回为`ArtifactToolResult`，由调用方发布。工具自身的失败（参数不合法、
        读取失败、结果超限）以失败结果返回，不抛出。

        Raises:
            KernelError: `tool_scope_mismatch`（作用域与调用不符）、`tool_workspace_mismatch`、
                `tool_runtime_closed`、`tool_contract_changed`（调用与当前Tool定义不一致）、
                `tool_output_invalid`。
            TurnCancelled: 调用方经`cancel`取消。
        """
        cancel.checkpoint()
        scope.validate_call(call)
        if scope.workspace != str(self.workspace_root):
            raise KernelError("tool_workspace_mismatch", "执行作用域与已绑定工作区不匹配")
        if self._closed:
            raise KernelError("tool_runtime_closed", "工具运行时已关闭")
        if self._artifacts is None:
            return await self.execute(call, cancel)
        if call.tool == "read_artifact":
            self._validate_definition(call)
            try:
                args = ReadArtifactInput.model_validate_json(json.dumps(call.arguments))
                page = await cancel.run(self._read_artifact(scope, args))
            except ValidationError as error:
                details = error.errors(include_url=False, include_input=False)
                return self._failure(
                    call, *_invalid_arguments(ReadArtifactInput, call.arguments, (), details)
                )
            except KernelError as error:
                message = _ARTIFACT_ERROR_MESSAGES.get(error.code, _ARTIFACT_ERROR_FALLBACK)
                return self._failure(call, error.code, message)
            return ToolResultContent(
                call_id=call.call_id, outcome="succeeded", output=page.model_dump(mode="json")
            )
        capture = search.SearchCapture() if call.tool in {"glob", "grep"} else None
        result = await self._execute_call(call, cancel, capture=capture)
        if capture is not None and result.outcome == "succeeded":
            return ArtifactToolResult(
                result, bytes(capture.body), self.workspace_scope, capture.complete, self._artifacts
            )
        return result

    async def _read_artifact(
        self, scope: ToolExecutionScope, args: ReadArtifactInput
    ) -> ArtifactPage:
        """在读取名额内读取本会话、本工作区的一页存档；存档错误以`KernelError`上抛。"""
        async with self._lock:
            if self._closed:
                raise KernelError("tool_runtime_closed", "工具运行时已关闭")
            assert self._artifacts is not None
            return await self._artifacts.read(
                scope.thread_id,
                self.workspace_scope,
                args.artifact_id,
                offset=args.offset,
                limit=args.limit,
            )

    async def execute(self, call: ToolCallContent, cancel: CancelToken) -> ToolResultContent:
        """不带执行作用域地执行一个只读调用；工具自身的失败以失败结果返回。

        Raises:
            KernelError: `artifact_scope_required`（绑定了Artifact存储时调用glob、grep或
                read_artifact）、`tool_contract_changed`、`tool_runtime_closed`、`tool_output_invalid`。
            TurnCancelled: 调用方经`cancel`取消。
        """
        if self._artifacts is not None and call.tool in {"glob", "grep", "read_artifact"}:
            raise KernelError("artifact_scope_required", "Artifact 工具需要 Scoped 入口")
        return await self._execute_call(call, cancel)

    def _validate_definition(self, call: ToolCallContent) -> None:
        """调用记录的版本、指纹、效果类别与审批要求必须与当前定义一致，否则报`tool_contract_changed`。"""
        definition = self._definitions[call.tool]
        if (
            call.tool_version != definition.version
            or call.tool_fingerprint != tool_fingerprint(definition)
            or call.effect_class != definition.effect_class
            or call.requires_approval != definition.requires_approval
        ):
            raise KernelError("tool_contract_changed", "工具或工作区能力已变化")

    async def _execute_call(
        self,
        call: ToolCallContent,
        cancel: CancelToken,
        *,
        capture: search.SearchCapture | None = None,
    ) -> ToolResultContent:
        """执行文件或Git读取的公共流程：核对定义、换算并修复参数、校验、读取、映射错误、限制大小。

        `ReadToolError`与`OSError`按错误码转成带“tool_”前缀的失败结果；`KernelError`照常上抛。
        """
        cancel.checkpoint()
        definition = self._definitions.get(call.tool)
        if definition is None:
            return self._failure(call, "unknown_tool", "工具未注册")
        self._validate_definition(call)
        binding = next(
            b
            for b in (*self._read_bindings, *(_GIT_BINDINGS if self._git is not None else ()))
            if b.name == call.tool
        )
        arguments = repair_read_arguments(
            binding.name,
            _workspace_relative(call.arguments, self._absolute_workspace_paths()),
            binding.input_model,
        )
        try:
            args = binding.input_model.model_validate(arguments)
        except ValidationError as error:
            code, message = _argument_failure(binding, arguments, error)
            return self._failure(call, code, message)
        try:
            if isinstance(args, GitStatusInput | GitDiffInput | GitReviewInput):
                output = await cancel.run(self._execute_git(args, cancel))
            else:
                output = await cancel.run(self._execute_read(args, capture=capture))
        except RegexSearchError as error:
            return self._failure(call, error.code, error.message)
        except ReadToolError as error:
            return self._failure(
                call, f"tool_{error.code}", _read_error_message(binding, error.code, call)
            )
        except OSError as error:
            code = {
                errno.ENOENT: "not_found",
                errno.EACCES: "path_denied",
                errno.EPERM: "path_denied",
                errno.ENOTDIR: "wrong_file_type",
            }.get(error.errno or 0, "io_failed")
            return self._failure(call, f"tool_{code}", _read_error_message(binding, code, call))
        cancel.checkpoint()
        payload = _read_output_payload(binding, output)
        if payload is None:
            return self._failure(call, "tool_limit_exceeded", _OUTPUT_LIMIT_MESSAGE)
        return ToolResultContent(call_id=call.call_id, outcome="succeeded", output=payload)

    async def _execute_read(
        self,
        args: ListFilesInput | ReadFileInput | GlobInput | GrepInput,
        *,
        capture: search.SearchCapture | None = None,
    ) -> ReadContract:
        """占一个读取名额，在工作线程中执行文件读取；POSIX上本次操作固定工作区根。"""
        async with self._lock:
            if self._closed:
                raise KernelError("tool_runtime_closed", "工具运行时已关闭")

            def read(operation: ReadOperation) -> ReadContract:
                if self._windows is not None:
                    return self._windows.execute(args, operation, capture=capture)
                assert self._workspace is not None
                with pinned_root(self._workspace, operation):
                    return _read_posix(self._workspace, args, operation, capture)

            return await run_read_operation(read, timeout_seconds=self._read_timeout_seconds)

    async def _execute_git(
        self, args: GitStatusInput | GitDiffInput | GitReviewInput, cancel: CancelToken
    ) -> ReadContract:
        """占一个读取名额执行Git读取；未绑定Git时报`tool_contract_changed`。"""
        async with self._lock:
            if self._closed:
                raise KernelError("tool_runtime_closed", "工具运行时已关闭")
            if self._git is None:
                raise KernelError("tool_contract_changed", "Git只读能力未绑定")
            return await self._git.execute(args, cancel)

    async def workspace_changes(
        self, cancel: CancelToken, *, paths: tuple[str, ...] = ()
    ) -> GitStatusOutput | None:
        """会话基线端口：经git_status所用的同一Git只读端口观察未提交改动；未绑定Git时为None。

        paths非空时只看这些路径。读取失败沿用读工具的错误上抛，是否忽略由调用方决定。
        """
        if self._git is None:
            return None
        async with self._lock:
            if self._closed:
                raise KernelError("tool_runtime_closed", "工具运行时已关闭")
            return await cancel.run(self._git.workspace_changes(cancel, paths=paths))

    @staticmethod
    def _failure(call: ToolCallContent, code: str, message: str) -> ToolResultContent:
        return ToolResultContent(
            call_id=call.call_id, outcome="failed", error=AgentFailure(code=code, message=message)
        )

    async def aclose(self) -> None:
        """关闭运行时：等进行中的读取全部结束后释放工作区句柄；可重复调用。

        先标记关闭，使新的调用立即失败；再占满全部读取名额，确保没有读取仍在使用句柄。关闭过程
        不受取消打断：调用方被取消时仍等关闭完成，再重新抛出取消。
        """
        self._closed = True

        async def close_scope() -> None:
            acquired = 0
            try:
                for _ in range(self._max_concurrent_reads):
                    await self._lock.acquire()
                    acquired += 1
                if self._workspace is not None:
                    self._workspace.close()
                if self._windows is not None:
                    self._windows.close()
            finally:
                for _ in range(acquired):
                    self._lock.release()

        closing = asyncio.create_task(close_scope())
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            await _drain(closing)
            raise

    async def __aenter__(self) -> Self:
        if self._closed:
            raise KernelError("tool_runtime_closed", "工具运行时已关闭")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()


def _read_posix(
    workspace: Workspace,
    args: ListFilesInput | ReadFileInput | GlobInput | GrepInput,
    operation: ReadOperation,
    capture: search.SearchCapture | None,
) -> ReadContract:
    """按输入类型分派到POSIX读取实现；read_file一律走带完整摘要的快照读取。"""
    if isinstance(args, ListFilesInput):
        return files.list_files(workspace, args, operation)
    if isinstance(args, GlobInput):
        return search.glob(workspace, args, operation, capture=capture)
    if isinstance(args, GrepInput):
        return search.grep(workspace, args, operation, capture=capture)
    return files.read_file_snapshot(workspace, args, operation)
