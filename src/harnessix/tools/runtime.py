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
import os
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
# read_artifact 失败时写给模型的说明（英文），键是 Artifact 存储抛出的 `KernelError` 错误码：
# `artifact_not_found`（本会话没有这个编号）、`artifact_expired`（已过期）、
# `artifact_invalid_cursor`（偏移越界）。说明给出下一步，不回显编号或偏移值。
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
    """read_file调用是否像是想读命令输出存档：带了read_artifact的参数名，或path形如存档编号。

    Args:
        binding: 本次调用的工具绑定；只有输入模型是 `ReadFileInput`（含其子类）时才可能为真。
        arguments: 模型给出的参数（修复前或修复后均可）。

    Returns:
        read_file 调用带有 `artifact_id`、`offset`、`limit` 中任一参数名，或 `path` 匹配存档编号
        格式（`argument_repair.ARTIFACT_ID`）时为 True；其他工具与其他情况为 False。
    """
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
    """严格核验并序列化绑定输出；超限不发布。

    先把输出序列化为 JSON 再按绑定的输出模型重新解析，确认实现交出的对象符合公布的输出合同
    （防止实现缺陷把不合合同的数据写进 Session）；再检查最终 JSON 的 UTF-8 字节数。

    Args:
        binding: 本次调用的工具绑定，提供输出模型。
        output: 读取实现返回的输出对象。

    Returns:
        可写入 `ToolResultContent.output` 的 JSON 对象；序列化后超过 `MAX_RESULT_BYTES`
        （60000 字节）时返回 None，由调用方报 `tool_limit_exceeded`。

    Raises:
        KernelError: `tool_output_invalid`，输出不符合绑定的输出模型（实现缺陷，不作为模型可纠正
            的失败结果）。
    """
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
    """取消已发生后仍回收资源任务；其错误不覆盖原始取消信号。

    调用方已经被取消、准备重新抛出取消时调用：本函数一直等到 `task` 结束，期间再次到来的取消
    被吸收；`task` 自身抛出的异常被取出并丢弃（避免“异常从未取回”的警告），不会替换调用方要
    抛出的取消。`processes.git_read_windows` 复用这个函数。

    Args:
        task: 必须完成的资源回收任务，例如关闭工作区句柄的任务。
    """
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
    """生成 `tool_invalid_arguments` 失败的错误码与说明。

    只投影正式字段和白名单规则，不回显参数值或第三方校验异常；说明的生成规则见
    `argument_feedback.invalid_argument_message`。

    Args:
        input_model: 工具的正式输入模型，其 JSON Schema 是字段反馈的唯一依据。
        arguments: 模型给出的参数（已经过路径换算与参数修复）。
        constraint_codes: 校验错误的类型码，用于挑选白名单内的跨字段规则说明。
        validation_errors: pydantic 校验错误明细（不含输入值与链接），用于报告出错位置。

    Returns:
        `("tool_invalid_arguments", 说明)`。
    """
    return "tool_invalid_arguments", invalid_argument_message(
        input_model.model_json_schema(),
        arguments,
        constraint_codes=constraint_codes,
        validation_errors=validation_errors,
    )


def _workspace_relative(
    arguments: dict[str, JsonValue], container_paths: tuple[str, ...]
) -> dict[str, JsonValue]:
    """容器挂载点前缀换算为相对路径；之后仍走原有相对路径校验，不扩大可读范围。

    模型在命令工具里看到的是容器内绝对路径（如 `/workspace/src/app.py`），读工具只接受相对
    工作区根的路径；这里只做前缀替换，`..` 等越界写法换算后仍由相对路径校验拒绝。

    Args:
        arguments: 模型给出的参数；只处理字符串类型的 `path`。
        container_paths: 可换算的绝对前缀（规范绝对路径），按顺序尝试，第一个匹配的生效。

    Returns:
        `path` 等于某个前缀（允许末尾多个“/”）时换成 `.`；以“前缀/”开头时换成其后的相对部分
        （去掉开头多余的“/”，为空时为 `.`）；其余情况原样返回同一个字典。换算时返回新字典，
        不修改传入的参数。
    """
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
    """按错误码选写给模型的失败说明；glob超限与误把存档当文件读各有专门提示。

    Args:
        binding: 本次调用的工具绑定。
        code: 不带 `tool_` 前缀的读取错误码（`ReadErrorCode` 的取值）。
        call: 本次调用；用其原始参数判断是否误把存档当文件读。

    Returns:
        glob 的 `limit_exceeded` 返回 `GLOB_LIMIT_HINT`；`not_found` 或 `path_denied` 且像是在读
        存档时，返回存档提示加原说明；其余返回 `READ_ERROR_MESSAGES` 中的说明，表外错误码返回
        `READ_ERROR_FALLBACK`。
    """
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

    流程：
    1. 从校验错误生成一般的 `tool_invalid_arguments` 说明；
    2. read_file 调用像是在读存档时，在说明前加存档提示后返回；
    3. 只有 list_files 才继续判断；其他工具返回一般说明；
    4. `offset` 是大于 0 的整数、没有给 `expected_revision`，且补上一个格式合法的占位修订号后
       输入就能通过校验时，改报 `tool_expected_revision_required`；任一条件不满足返回一般说明。
    专用错误码只在这个窄条件下出现，避免把其他参数错误误报成“缺修订号”。

    Args:
        binding: 本次调用的工具绑定。
        arguments: 经路径换算与参数修复后、校验失败的参数。
        error: 输入模型抛出的校验错误。

    Returns:
        `(错误码, 说明)`；错误码为 `tool_invalid_arguments` 或 `tool_expected_revision_required`。
    """
    details = error.errors(include_url=False, include_input=False, include_context=False)
    codes = tuple(detail["type"] for detail in details)
    invalid = _invalid_arguments(binding.input_model, arguments, codes, details)
    if _misrouted_artifact_read(binding, arguments):
        return invalid[0], f"{_ARTIFACT_READ_HINT}. {invalid[1]}"
    # `position` 是请求的分页位置，`first_position` 是第一页的位置；只有后续页需要修订号。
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
    """提案修复与错误说明的观察与模型读取同边界、同并发上限；任何失败只表示“无法补全”，不成为结果。

    Args:
        tools: 提供读取名额、关闭标志与读取时限的运行时。
        observe: 在工作线程中执行的观察函数，接收本次的 `ReadOperation`。

    Returns:
        `observe` 的返回值；运行时已关闭，或观察抛出 `ReadToolError`、`OSError`、`ValueError` 时
        返回 None。

    Raises:
        asyncio.CancelledError: 调用方取消；此时工作线程已经结束。
    """
    async with tools._lock:
        if tools._closed:
            return None
        try:
            return await run_read_operation(observe, timeout_seconds=tools._read_timeout_seconds)
        except (ReadToolError, OSError, ValueError):
            return None


async def _workspace_mismatch(
    tools: CodingToolRuntime, subject: str, workspace: str
) -> KernelError:
    """Thread 的工作区与已绑定工作区逐字不等时的错误；错误码固定为 `tool_workspace_mismatch`。

    逐字比较是 ADR 0025 的安全边界，同一目录的另一种写法也拒绝。旧入口不做这项比较，原按
    未解析路径（符号链接、macOS 临时目录的 `/var/...`）建 Thread 的宿主改走直接层后会在这里
    失败（ADR 0207），所以失败时再用一次受读取时限约束的观察判断两者是否同一目录，是则把改法
    写进说明。

    Args:
        tools: 提供已绑定工作区、读取名额与读取时限的运行时。
        subject: 说明的主语，如“执行作用域”。
        workspace: Thread 记录的工作区路径。

    Returns:
        要抛出的错误；不是同一目录，或观察失败、超时、运行时已关闭时，说明与此前相同。
    """
    root = tools.workspace_root
    message = f"{subject}与已绑定工作区不匹配"
    if await _observe_for_repair(tools, lambda _: os.path.samefile(workspace, root)):
        message += (
            f"：Thread 工作区 {workspace} 与已绑定工作区 {root} 是同一目录的不同写法"
            "（如符号链接），请用工具运行时的 workspace_root 建 Thread"
        )
    return KernelError("tool_workspace_mismatch", message)


def _read_semaphore(limit: int) -> asyncio.BoundedSemaphore:
    """建立读取并发名额。

    Args:
        limit: 同时进行的读取数，必须是 1～16 的整数（`bool` 等子类型不接受）。

    Returns:
        容量为 `limit` 的有界信号量；文件、搜索、Git、存档读取与提案修复的观察共用它。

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

    并发：`_lock` 是容量为 `max_concurrent_reads` 的有界信号量，每次读取在工作线程运行期间占用
    一个名额；它只约束本运行时，不是跨进程锁，也不阻止外部进程修改工作区。持久结果仍由 Kernel
    按 Provider 调用顺序提交。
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

        流程：
        1. 校验读取时限与容器挂载点，失败时尚未打开任何句柄；
        2. 选定读工具绑定，建立读取名额；
        3. 构造读取后端：先构造 Git 端口（若给出），再打开唯一的工作区根；
        4. 用工作区范围、实现标识与各项配置生成一次 Tool 定义，此后不再变化。

        Args:
            root: 工作区根目录。
            denied_paths: 额外拒绝读取的相对路径前缀，按完整路径段匹配。
            require_approval: 生成的Tool定义是否要求审批。
            artifacts: 给出时glob与grep的完整结果另存为Artifact，并提供read_artifact；
                此时这些工具只能经`execute_scoped`调用。存储由宿主拥有，本运行时不关闭它。
            git_executable: 给出时提供git_status、git_diff与git_review；必须是宿主解析好的
                受信可执行文件。None 表示不提供 Git 工具。
            git_state_directory: Git读取端口的宿主私有状态目录；None 表示不提供。
            git_output_redaction: Git输出的脱敏来源；None 表示不做脱敏。
            max_concurrent_reads: 同时进行的读取数，1到16。
            enable_regex_search: 为True时glob与grep换成正则搜索版本的合同（产品默认开启）。
            read_timeout_seconds: 每次读取的时限，1到60秒的整数；非默认值进入 Tool 定义的规则与
                版本。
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
        """返回本运行时提供的全部Tool定义的副本；调用方修改它们不影响运行时。

        Returns:
            Tool 定义的深拷贝，顺序与生成时相同。
        """
        return tuple(d.model_copy(deep=True) for d in self._definitions.values())

    def _absolute_workspace_paths(self) -> tuple[str, ...]:
        """可换算为相对路径的绝对前缀：命令容器挂载点与POSIX工作区根本身（命令工具里的绝对路径）。

        Returns:
            Windows 后端只返回容器挂载点；POSIX 后端在挂载点之后追加工作区根的字符串形式。
        """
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
        """完整读取一个不超过扫描上限的工作区文件，供提案修复核对；不可读时返回None。

        Agent 的提案修复（`agent.call_repair.fill_patch_preconditions`）据此确认编辑锚点唯一并补上
        当前 SHA-256。路径策略、链接拒绝与 2 MiB 扫描上限与 read_file 相同。

        Args:
            path: 相对工作区根的文件路径。

        Returns:
            文件的完整原始字节；运行时已关闭、路径被拒绝、文件不存在、超过上限或读取失败时为 None。
        """
        return await _observe_for_repair(self, partial(self._read_complete_bytes, path))

    async def workspace_file_mode(self, path: str) -> int | None:
        """返回工作区普通文件的权限位，供提案修复沿用现有权限；不存在或不可读时返回None。

        Args:
            path: 相对工作区根的文件路径。

        Returns:
            POSIX 上为文件的真实权限位，Windows 上对已有普通文件固定为 0o644；运行时已关闭、
            路径被拒绝、不存在或不是普通文件时为 None。
        """
        return await _observe_for_repair(self, partial(self._file_mode, path))

    async def artifact_workspace_scope(self, workspace: str, cancel: CancelToken) -> str:
        """确认`workspace`就是已绑定的工作区且仍可访问，返回其`scope`；Artifact发布与读取据此限定范围。

        实现`artifacts.ports.ArtifactAccessScope`。会实际打开一次工作区根，占用一个读取名额。

        Args:
            workspace: Thread 记录的工作区路径（字符串），必须与 `workspace_root` 逐字相等。
            cancel: 本次访问的取消令牌。

        Returns:
            当前工作区读取能力的 `scope` 摘要。

        Raises:
            KernelError: `tool_workspace_mismatch`（不是已绑定的工作区）、`tool_runtime_closed`，
                或以读取错误码为`code`的错误（如`workspace_changed`、`timeout`）。
            TurnCancelled: 调用方经 `cancel` 取消。
        """
        if workspace != str(self.workspace_root):
            raise await _workspace_mismatch(self, "Artifact访问", workspace)

        def inspect(operation: ReadOperation) -> str:
            """在工作线程中打开一次工作区根，确认它仍可访问且未被替换。

            Args:
                operation: 本次读取的取消与时限。

            Returns:
                工作区读取能力的 `scope` 摘要。
            """
            if self._workspace is not None:
                with self._workspace.open(".", operation, directory=True):
                    return self.workspace_scope
            assert self._windows is not None
            return self._windows.inspect(operation)

        async def locked() -> str:
            """占一个读取名额执行 `inspect`；运行时已关闭时报 `tool_runtime_closed`。

            Returns:
                `inspect` 的结果。
            """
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

        流程：
        1. 检查取消；核对作用域就是这次调用（call_id 与执行指纹），且作用域的工作区就是已绑定的
           工作区，两项都在任何读取之前完成；
        2. 运行时已关闭时失败；未绑定 Artifact 存储时交给 `execute`；
        3. read_artifact：核对定义，校验参数，用作用域里可信的 Thread 与当前工作区范围读取一页；
           参数错误与存档错误（不存在、过期、偏移越界等）转成失败结果；
        4. glob 与 grep：新建捕获，执行后成功时连同完整记录返回 `ArtifactToolResult`；
        5. 其他工具：直接返回执行结果。

        Args:
            call: Kernel 已持久化、待执行的工具调用。
            scope: Kernel 为这次调用构造的可信执行作用域，含 Thread、Turn、调用与工作区归属。
            cancel: 本次调用的取消令牌。

        Returns:
            glob 或 grep 成功且绑定了 Artifact 存储时为 `ArtifactToolResult`（模型可见结果加完整
            记录，由 Agent 在同一事务中发布）；其余为 `ToolResultContent`（成功或失败）。

        Raises:
            KernelError: `tool_scope_mismatch`（作用域与调用不符）、`tool_workspace_mismatch`、
                `tool_runtime_closed`、`tool_contract_changed`（调用与当前Tool定义不一致）、
                `tool_output_invalid`。
            TurnCancelled: 调用方经`cancel`取消。
        """
        cancel.checkpoint()
        scope.validate_call(call)
        if scope.workspace != str(self.workspace_root):
            raise await _workspace_mismatch(self, "执行作用域", scope.workspace)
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
        """在读取名额内读取本会话、本工作区的一页存档；存档错误以`KernelError`上抛。

        Thread 取自可信作用域、工作区范围取自本运行时，模型不能在参数里指定归属。

        Args:
            scope: 本次调用的可信执行作用域。
            args: 已校验的 read_artifact 输入：存档编号、偏移与条数（1～200）。

        Returns:
            存档的一页记录。

        Raises:
            KernelError: `tool_runtime_closed`，以及存储抛出的错误码（如 `artifact_not_found`、
                `artifact_expired`、`artifact_invalid_cursor`）。
        """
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

        Args:
            call: 待执行的工具调用。
            cancel: 本次调用的取消令牌。

        Returns:
            成功或失败的工具结果。

        Raises:
            KernelError: `artifact_scope_required`（绑定了Artifact存储时调用glob、grep或
                read_artifact）、`tool_contract_changed`、`tool_runtime_closed`、`tool_output_invalid`。
            TurnCancelled: 调用方经`cancel`取消。
        """
        if self._artifacts is not None and call.tool in {"glob", "grep", "read_artifact"}:
            raise KernelError("artifact_scope_required", "Artifact 工具需要 Scoped 入口")
        return await self._execute_call(call, cancel)

    def _validate_definition(self, call: ToolCallContent) -> None:
        """调用记录的版本、指纹、效果类别与审批要求必须与当前定义一致，否则报`tool_contract_changed`。

        调用在规划时复制了当时的定义；工作区根被替换、策略或 Git 绑定变化都会改变版本，旧调用
        （包括已获批准的调用）因此不能在新能力上继续执行。

        Args:
            call: 待执行的工具调用；调用方保证 `call.tool` 是已注册的工具。

        Raises:
            KernelError: `tool_contract_changed`，四项中任一项不一致。
        """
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

        流程：
        1. 检查取消；工具未注册时返回失败结果 `unknown_tool`；核对调用与定义一致；
        2. 把容器内或工作区根的绝对路径换算为相对路径，再修复模型的常见参数写法；
        3. 按正式输入模型严格校验，失败时返回 `tool_invalid_arguments` 或
           `tool_expected_revision_required`，不触碰工作区；
        4. 执行 Git 读取或文件读取；`RegexSearchError` 以其自身错误码、`ReadToolError` 以
           `tool_<错误码>`、`OSError` 按 errno 映射（`ENOENT`→`not_found`，`EACCES`、`EPERM`→
           `path_denied`，`ENOTDIR`→`wrong_file_type`，其余→`io_failed`）转成失败结果；
        5. 再检查取消；输出经合同复核，超过 60000 字节时返回 `tool_limit_exceeded`。

        Args:
            call: 待执行的工具调用。
            cancel: 本次调用的取消令牌；读取在 `cancel.run` 内执行，取消时等工作线程结束后才传播。
            capture: glob 或 grep 的 Artifact 捕获；None 表示不另存。

        Returns:
            成功或失败的工具结果。

        Raises:
            KernelError: `tool_contract_changed`、`tool_runtime_closed`、`tool_output_invalid`。
            TurnCancelled: 调用方经 `cancel` 取消。
        """
        cancel.checkpoint()
        definition = self._definitions.get(call.tool)
        if definition is None:
            return self._failure(call, "unknown_tool", "工具未注册")
        self._validate_definition(call)
        # 定义存在时绑定一定存在：Git 绑定只在绑定了 Git 时参与查找。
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
        """占一个读取名额，在工作线程中执行文件读取；POSIX上本次操作固定工作区根。

        POSIX 读取在 `pinned_root` 内执行：本次操作只在开始与结束时各按路径核对一次工作区根
        （ADR 0160），根在期间被替换时报 `workspace_changed`。名额在工作线程结束之前不释放，
        取消时也一样（见 `run_read_operation`），所以 `aclose` 占满名额即证明没有读取在进行。

        Args:
            args: 已校验的文件或搜索输入。
            capture: glob 或 grep 的 Artifact 捕获；None 表示不另存。

        Returns:
            对应工具的输出合同；read_file 返回带完整摘要的快照输出。

        Raises:
            KernelError: `tool_runtime_closed`。
            ReadToolError: 读取实现抛出的错误码。
            RegexSearchError: 正则搜索的错误码。
            OSError: 读取时的操作系统错误（由调用方按 errno 映射）。
            asyncio.CancelledError: 调用方取消；此时工作线程已经结束。
        """
        async with self._lock:
            if self._closed:
                raise KernelError("tool_runtime_closed", "工具运行时已关闭")

            def read(operation: ReadOperation) -> ReadContract:
                """在工作线程中按平台执行一次读取。

                Args:
                    operation: 本次读取的取消与时限。

                Returns:
                    对应工具的输出合同。
                """
                if self._windows is not None:
                    return self._windows.execute(args, operation, capture=capture)
                assert self._workspace is not None
                with pinned_root(self._workspace, operation):
                    return _read_posix(self._workspace, args, operation, capture)

            return await run_read_operation(read, timeout_seconds=self._read_timeout_seconds)

    async def _execute_git(
        self, args: GitStatusInput | GitDiffInput | GitReviewInput, cancel: CancelToken
    ) -> ReadContract:
        """占一个读取名额执行Git读取；未绑定Git时报`tool_contract_changed`。

        Args:
            args: 已校验的 Git 工具输入。
            cancel: 本次调用的取消令牌，传给 Git 进程端口。

        Returns:
            对应 Git 工具的输出合同。

        Raises:
            KernelError: `tool_runtime_closed`、`tool_contract_changed`，以及 Git 端口的
                `process_binding_changed`、`tool_output_invalid`。
            ReadToolError: Git 读取的错误码。
            TurnCancelled: 调用方取消。
        """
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

        Args:
            cancel: 本次观察的取消令牌。
            paths: 只报告这些路径（相对仓库根，按字面匹配）；空元组表示全部。路径只来自宿主先前
                的状态观察，不接受模型输入。

        Returns:
            状态结果（至多 200 条，超出时 `truncated` 为 True）；未绑定 Git 时为 None。

        Raises:
            ReadToolError: `not_found`（不是仓库）、`path_denied`（工作区不是仓库根）、
                `limit_exceeded`（状态输出超过 1 MiB），以及 Git 读取的其他错误码。
            KernelError: `tool_runtime_closed`。
            TurnCancelled: 调用方取消。
        """
        if self._git is None:
            return None
        async with self._lock:
            if self._closed:
                raise KernelError("tool_runtime_closed", "工具运行时已关闭")
            return await cancel.run(self._git.workspace_changes(cancel, paths=paths))

    @staticmethod
    def _failure(call: ToolCallContent, code: str, message: str) -> ToolResultContent:
        """构造一条失败的工具结果。

        Args:
            call: 失败的调用，提供 `call_id`。
            code: 公开的稳定错误码（如 `tool_not_found`）。
            message: 写给模型的说明，不含参数值、路径或底层异常正文。

        Returns:
            `outcome` 为 `failed` 的工具结果。
        """
        return ToolResultContent(
            call_id=call.call_id, outcome="failed", error=AgentFailure(code=code, message=message)
        )

    async def aclose(self) -> None:
        """关闭运行时：等进行中的读取全部结束后释放工作区句柄；可重复调用。

        先标记关闭，使新的调用立即失败；再占满全部读取名额，确保没有读取仍在使用句柄。关闭过程
        不受取消打断：调用方被取消时仍等关闭完成，再重新抛出取消。

        Raises:
            asyncio.CancelledError: 调用方在关闭期间取消；此时关闭已经完成。
        """
        self._closed = True

        async def close_scope() -> None:
            """占满全部读取名额后关闭工作区句柄，最后归还已占的名额。"""
            # 已占到的名额数；无论成功与否都在 finally 中如数归还。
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

        # 关闭放在独立任务里并用 shield 等待：调用方被取消时任务继续运行，`_drain` 等它结束。
        closing = asyncio.create_task(close_scope())
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            await _drain(closing)
            raise

    async def __aenter__(self) -> Self:
        """进入上下文；运行时已关闭时报 `tool_runtime_closed`。"""
        if self._closed:
            raise KernelError("tool_runtime_closed", "工具运行时已关闭")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """退出上下文时关闭运行时，见 `aclose`；不吞掉上下文内的异常。"""
        await self.aclose()


def _read_posix(
    workspace: Workspace,
    args: ListFilesInput | ReadFileInput | GlobInput | GrepInput,
    operation: ReadOperation,
    capture: search.SearchCapture | None,
) -> ReadContract:
    """按输入类型分派到POSIX读取实现；read_file一律走带完整摘要的快照读取。

    Args:
        workspace: POSIX 工作区能力；调用方已在 `pinned_root` 内。
        args: 已校验的文件或搜索输入。
        operation: 本次读取的取消与时限。
        capture: glob 或 grep 的 Artifact 捕获；None 表示不另存，其他工具忽略它。

    Returns:
        list_files、glob、grep 或 read_file（快照）的输出合同。
    """
    if isinstance(args, ListFilesInput):
        return files.list_files(workspace, args, operation)
    if isinstance(args, GlobInput):
        return search.glob(workspace, args, operation, capture=capture)
    if isinstance(args, GrepInput):
        return search.grep(workspace, args, operation, capture=capture)
    return files.read_file_snapshot(workspace, args, operation)
