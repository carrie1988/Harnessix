"""动态Context来源：每个模型步骤观测项目指令、Workspace概览、Git状态与准入的环境事实。

每个来源在宿主绑定的Workspace内只读观测，返回带修订摘要的有界文档；观测前后核对Workspace绑定与
目录修订，期间发生变化即以可重试的错误失败。`SourcedContextEngine`观测全部来源，多来源时再观测
一遍并要求修订不变，然后交给`ContextEngine`规划。

不负责：静态指令的组合与预算（`context.engine`）、路径安全与受控读取（`context.read_workspace`、
`tools.workspace`）。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

from harnessix.context.contracts import (
    ContextBuildInput,
    ContextConsistencySnapshot,
    ContextFragment,
    ContextFragmentKind,
    ContextSourceDocument,
    ContextSourceDocumentSnapshot,
    ContextSourceObservation,
    ContextSourceSnapshot,
    PreparedContext,
)
from harnessix.context.engine import ContextEngine
from harnessix.context.read_workspace import ContextReadWorkspace
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.digests import digest
from harnessix.domain.errors import KernelError
from harnessix.tools.contracts import (
    ListFilesInput,
    ListFilesOutput,
    ReadFileInput,
    ReadToolError,
)
from harnessix.tools.git import GitReadRuntime
from harnessix.tools.git_contracts import GitStatusInput, GitStatusOutput
from harnessix.tools.workspace import ReadOperation, run_read_operation

# 来源ID形如`namespace/name`，与ContextSourceSnapshot.source_id的模式相同。
_SOURCE_ID = re.compile(r"^[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._/-]*$")
# 动态来源只能声明这些种类，不能冒充运行时或用户指令。
_DYNAMIC_KINDS = frozenset(
    {
        ContextFragmentKind.PROJECT_INSTRUCTION,
        ContextFragmentKind.WORKSPACE,
        ContextFragmentKind.GIT,
        ContextFragmentKind.ENVIRONMENT,
    }
)
_PROJECT_SOURCE_ID = "project/instructions"
_WORKSPACE_SOURCE_ID = "workspace/layout"
_GIT_SOURCE_ID = "git/status"
_ENVIRONMENT_SOURCE_ID = "environment/runtime"
# 每层目录按此顺序查找项目指令，取第一个存在的文件。
_PROJECT_CANDIDATES = ("AGENTS.override.md", "AGENTS.md")
_ENVIRONMENT_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
# 名称像凭据的环境变量不能进入allowlist（匹配即拒绝），不把Secret放进模型Context。
_SECRET_ENVIRONMENT_NAME = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|COOKIE|AUTH|PRIVATE|JWT|SESSION|"
    r"(?:^|_)KEY(?:_|$)|KEY$"
)
# 各来源正文的默认上限（UTF-8字节）；构造参数可以在各自的允许范围内调整。单个环境变量值另有上限。
MAX_PROJECT_INSTRUCTION_BYTES = 64 * 1024
MAX_WORKSPACE_CONTEXT_BYTES = 12 * 1024
MAX_GIT_CONTEXT_BYTES = 16 * 1024
MAX_ENVIRONMENT_CONTEXT_BYTES = 4 * 1024
MAX_ENVIRONMENT_VALUE_BYTES = 1024


class ContextSourceError(Exception):
    """Context Source采集失败的稳定错误。

    Attributes:
        code: 稳定错误码，如`context_source_unavailable`、`context_source_too_large`。
        message: 可展示的说明。
        retryable: 来源暂时不可用（例如观测期间Workspace变化、超时），重试可能成功。
    """

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class ContextSource(Protocol):
    """一个可刷新的Context来源及其最新快照。"""

    @property
    def source_id(self) -> str:
        """来源ID，形如`namespace/name`，在同一规划器内唯一。"""
        ...

    @property
    def kind(self) -> ContextFragmentKind:
        """来源产生的片段种类；只能是项目指令、Workspace、Git或环境。"""
        ...

    async def observe(
        self, request: ContextBuildInput, cancel: CancelToken
    ) -> ContextSourceObservation:
        """在请求的Workspace内观测一次来源，返回有界文档与修订摘要。

        Raises:
            ContextSourceError: 观测失败；`retryable`表示重试可能成功。
        """
        ...


class SourcedContextEngine:
    """先刷新宿主准入的动态来源，再委托纯 Context Engine 规划模型视图。"""

    def __init__(self, engine: ContextEngine, sources: Sequence[ContextSource]) -> None:
        """绑定规划器与动态来源；来源按给定顺序观测。

        Raises:
            ValueError: 来源不是1到16个、ID重复或不合模式，或声明了运行时、用户种类。
        """
        copied = tuple(sources)
        if not copied or len(copied) > 16:
            raise ValueError("动态 Context Source 数量必须为 1 到 16")
        identities = [source.source_id for source in copied]
        if len(set(identities)) != len(identities):
            raise ValueError("Context Source 身份重复")
        if any(
            len(identity) > 128 or _SOURCE_ID.fullmatch(identity) is None for identity in identities
        ):
            raise ValueError("Context Source 身份不符合命名空间契约")
        if any(source.kind not in _DYNAMIC_KINDS for source in copied):
            raise ValueError("动态 Context Source 不得声明 Runtime 或 User 信任级别")
        self._engine = engine
        self._sources = copied

    async def prepare(self, request: ContextBuildInput, cancel: CancelToken) -> PreparedContext:
        """观测全部动态来源后规划Context；正文全是空白的文档不生成片段。

        多个来源时观测两遍，Workspace范围、修订与正文都不变才使用，并附上一致性快照。

        Raises:
            ContextSourceError: `context_sources_changed`（可重试），两遍观测之间来源变化；
                `context_source_workspace_mismatch`，各来源的Workspace范围不同；
                `context_source_invalid`，来源返回无效合同或组合结果不符合规划合同；以及各来源
                `observe`的错误。
            ContextPreparationError: `context_budget_exceeded`。
        """
        observations = await self._observe_all(request, cancel)
        consistency = None
        if len(self._sources) > 1:
            workspace_scope = self._common_workspace_scope(observations)
            verified = await self._observe_all(request, cancel)
            if self._common_workspace_scope(verified) != workspace_scope:
                raise ContextSourceError(
                    "context_sources_changed",
                    "Context Source在组合观测期间发生变化",
                    retryable=True,
                )
            for previous, current in zip(observations, verified, strict=True):
                if previous.source_revision != current.source_revision:
                    raise ContextSourceError(
                        "context_sources_changed",
                        "Context Source在组合观测期间发生变化",
                        retryable=True,
                    )
                if previous != current:
                    raise ContextSourceError(
                        "context_source_invalid", "Context Source revision与观测正文不一致"
                    )
            observations = verified
            consistency = ContextConsistencySnapshot(
                source_count=len(self._sources), workspace_scope=workspace_scope
            )

        fragments: list[ContextFragment] = []
        snapshots: list[ContextSourceSnapshot] = []
        for source, observed in zip(self._sources, observations, strict=True):
            document_snapshots: list[ContextSourceDocumentSnapshot] = []
            source_fragments: list[ContextFragment] = []
            for document in observed.documents:
                fragment = None
                if document.content.strip():
                    fragment = ContextFragment(
                        kind=source.kind,
                        source=document.source,
                        content=document.content,
                    )
                    fragments.append(fragment)
                    source_fragments.append(fragment)
                document_snapshots.append(
                    ContextSourceDocumentSnapshot(
                        source=document.source,
                        revision=document.revision,
                        utf8_bytes=len(document.content.encode()),
                        fragment_id=fragment.fragment_id if fragment is not None else None,
                    )
                )
            snapshots.append(
                ContextSourceSnapshot(
                    source_id=source.source_id,
                    kind=source.kind,
                    status="available" if source_fragments else "empty",
                    workspace_scope=observed.workspace_scope,
                    source_revision=observed.source_revision,
                    documents=tuple(document_snapshots),
                )
            )
        cancel.checkpoint()
        try:
            return self._engine.prepare_sourced(request, fragments, snapshots, consistency)
        except ValueError:
            raise ContextSourceError(
                "context_source_invalid", "Context Source 组合结果不符合规划契约"
            ) from None

    async def _observe_all(
        self, request: ContextBuildInput, cancel: CancelToken
    ) -> tuple[ContextSourceObservation, ...]:
        """按顺序观测每个来源；来源返回的不是ContextSourceObservation时以`context_source_invalid`失败。"""
        observations: list[ContextSourceObservation] = []
        for source in self._sources:
            cancel.checkpoint()
            observed = await source.observe(request, cancel)
            if not isinstance(observed, ContextSourceObservation):
                raise ContextSourceError("context_source_invalid", "Context Source 返回无效契约")
            observations.append(observed)
        return tuple(observations)

    @staticmethod
    def _common_workspace_scope(observations: Sequence[ContextSourceObservation]) -> str:
        scopes = {observation.workspace_scope for observation in observations}
        if len(scopes) != 1:
            raise ContextSourceError(
                "context_source_workspace_mismatch", "Context Source Workspace scope不一致"
            )
        return next(iter(scopes))


class ProjectInstructionSource:
    """在宿主绑定工作区内按根到工作目录顺序发现项目指令。"""

    source_id = _PROJECT_SOURCE_ID
    kind = ContextFragmentKind.PROJECT_INSTRUCTION

    def __init__(
        self,
        root: Path,
        *,
        working_directory: str = ".",
        denied_paths: tuple[str, ...] = (),
        max_total_bytes: int = MAX_PROJECT_INSTRUCTION_BYTES,
    ) -> None:
        """绑定Workspace根与工作目录。

        Args:
            root: 宿主绑定的Workspace根，必须存在。
            working_directory: 相对根的工作目录；从根到它的每层目录都查找项目指令。
            denied_paths: 不允许读取的路径。
            max_total_bytes: 全部项目指令的总字节上限，1到131072。

        Raises:
            ValueError: 上限越界。
            OSError: 根不存在。
        """
        if type(max_total_bytes) is not int or not 1 <= max_total_bytes <= 131_072:
            raise ValueError("项目指令总量上限必须为 1 到 131072 字节")
        self._root = root.resolve(strict=True)
        self._working_directory = working_directory
        self._denied_paths = denied_paths
        self._max_total_bytes = max_total_bytes

    async def observe(
        self, request: ContextBuildInput, cancel: CancelToken
    ) -> ContextSourceObservation:
        """从根到工作目录逐层读取第一个存在的项目指令文件；观测前后各层目录的修订必须相同。

        Raises:
            ContextSourceError: `context_source_workspace_mismatch`，请求的Workspace不是绑定的根；
                `context_source_too_large`，超过总量上限；`context_source_unavailable`，读取超时、
                目录变化或I/O失败（权限错误不可重试）；`context_source_invalid`，文件不符合安全读取
                合同。
        """
        try:
            return await cancel.run(
                run_read_operation(
                    lambda operation: self._observe_sync(operation, request.workspace)
                )
            )
        except ReadToolError as error:
            if error.code in {"limit_exceeded", "offset_out_of_range"}:
                raise ContextSourceError(
                    "context_source_too_large", "项目指令超过受控读取上限"
                ) from None
            if error.code in {"timeout", "workspace_changed", "page_changed", "io_failed"}:
                raise ContextSourceError(
                    "context_source_unavailable",
                    "项目指令来源暂时不可用",
                    retryable=True,
                ) from None
            raise ContextSourceError(
                "context_source_invalid", "项目指令文件不符合安全读取契约"
            ) from None
        except OSError as error:
            retryable = (error.errno or 0) not in {errno.EACCES, errno.EPERM}
            raise ContextSourceError(
                "context_source_unavailable",
                "项目指令来源暂时不可用",
                retryable=retryable,
            ) from None

    def _observe_sync(
        self, operation: ReadOperation, requested_workspace: str
    ) -> ContextSourceObservation:
        """在读取线程里观测项目指令：逐层取第一个候选文件，前后两次目录修订不同即判定工作区已变化。

        流程：
        1. 请求的Workspace必须就是本来源绑定的根，否则以`context_source_workspace_mismatch`拒绝。
        2. 从根到工作目录逐层列出目录，记录每层目录的修订。
        3. 每层按`_PROJECT_CANDIDATES`的顺序读取第一个存在的候选文件（`_read_first_candidates`）。
        4. 再次记录各层目录修订；与第2步不同时以`workspace_changed`失败。

        Args:
            operation: 读取操作，提供取消检查与读取期限。
            requested_workspace: Thread绑定的Workspace路径。

        Returns:
            项目指令的观测：Workspace范围、来源修订与读到的文档。

        Raises:
            ContextSourceError: `context_source_workspace_mismatch`，Workspace不匹配。
            ReadToolError: 读取超限、目录在观测期间变化或不符合安全读取合同。
        """
        operation.checkpoint()
        try:
            requested_root = Path(requested_workspace).resolve(strict=True)
        except (OSError, ValueError):
            requested_root = None
        if requested_root != self._root:
            raise ContextSourceError(
                "context_source_workspace_mismatch", "Context Source 与 Thread 工作区不匹配"
            )
        operation.checkpoint()
        with ContextReadWorkspace(self._root, denied_paths=self._denied_paths) as workspace:
            parts = workspace.parts(self._working_directory)
            directories = tuple(
                "." if index == 0 else "/".join(parts[:index]) for index in range(len(parts) + 1)
            )
            before = tuple(
                (directory, self._directory_revision(workspace, directory, operation))
                for directory in directories
            )
            documents = self._read_first_candidates(workspace, directories, operation)
            after = tuple(
                (directory, self._directory_revision(workspace, directory, operation))
                for directory in directories
            )
            if before != after:
                raise ReadToolError("workspace_changed")
            return ContextSourceObservation(
                workspace_scope=workspace.scope,
                source_revision=digest(
                    {
                        "contract": "project-instructions/v1",
                        "working_directory": self._working_directory,
                        "candidates": _PROJECT_CANDIDATES,
                        "directories": after,
                        "documents": [
                            (document.source, document.revision) for document in documents
                        ],
                    }
                ),
                documents=tuple(documents),
            )

    def _read_first_candidates(
        self,
        workspace: ContextReadWorkspace,
        directories: tuple[str, ...],
        operation: ReadOperation,
    ) -> list[ContextSourceDocument]:
        """在每层目录里按`_PROJECT_CANDIDATES`的顺序读取第一个存在的候选文件。

        所有文档正文的UTF-8字节数合计不能超过`_max_total_bytes`；每个文件读取时的上限是剩余额度。

        Args:
            workspace: 已打开的只读Workspace。
            directories: 从根（`.`）到工作目录的各层目录，相对Workspace根。
            operation: 读取操作，提供取消检查与读取期限。

        Returns:
            按目录顺序排列的文档；某层没有候选文件时跳过该层。

        Raises:
            ReadToolError: 合计超过上限，或单个文件读取失败。
        """
        documents: list[ContextSourceDocument] = []
        total = 0
        for directory in directories:
            for filename in _PROJECT_CANDIDATES:
                path = filename if directory == "." else f"{directory}/{filename}"
                try:
                    document = self._read_document(
                        workspace, path, operation, self._max_total_bytes - total
                    )
                except FileNotFoundError:
                    continue
                total += len(document.content.encode())
                if total > self._max_total_bytes:
                    raise ReadToolError("limit_exceeded")
                documents.append(document)
                break
        return documents

    @staticmethod
    def _directory_revision(
        workspace: ContextReadWorkspace, path: str, operation: ReadOperation
    ) -> str:
        return workspace.directory_revision(path, operation)

    @staticmethod
    def _read_document(
        workspace: ContextReadWorkspace, path: str, operation: ReadOperation, remaining_bytes: int
    ) -> ContextSourceDocument:
        """分页读取整个文件，后续页绑定首页的revision，累计超过remaining_bytes即失败。

        Raises:
            FileNotFoundError: 文件不存在（调用方据此尝试下一个候选）。
            ReadToolError: 超限、文件在读取期间变化或不符合安全读取合同。
        """
        chunks: list[str] = []
        total = 0
        start_line = 1
        expected_revision = None
        while True:
            page = workspace.read_file(
                ReadFileInput(
                    path=path,
                    start_line=start_line,
                    max_lines=2000,
                    expected_revision=expected_revision,
                ),
                operation,
            )
            chunks.append(page.text)
            total += page.utf8_bytes
            if total > remaining_bytes:
                raise ReadToolError("limit_exceeded")
            expected_revision = page.revision
            if not page.truncated:
                return ContextSourceDocument(
                    source=path,
                    content="".join(chunks),
                    revision=page.revision,
                )
            assert page.next_line is not None
            start_line = page.next_line


class WorkspaceContextSource:
    """提供受控Workspace根与工作目录的有界一级概览。"""

    source_id = _WORKSPACE_SOURCE_ID
    kind = ContextFragmentKind.WORKSPACE

    def __init__(
        self,
        root: Path,
        *,
        working_directory: str = ".",
        denied_paths: tuple[str, ...] = (),
        max_entries_per_directory: int = 64,
        max_content_bytes: int = MAX_WORKSPACE_CONTEXT_BYTES,
    ) -> None:
        """绑定Workspace根与工作目录。

        Args:
            root: 宿主绑定的Workspace根，必须存在。
            working_directory: 相对根的工作目录；概览列出根与它的一级条目。
            denied_paths: 不允许列出的路径。
            max_entries_per_directory: 每个目录最多列出的条目数，1到200。
            max_content_bytes: 概览正文上限，512到32768字节。

        Raises:
            ValueError: 参数越界。
            OSError: 根不存在。
        """
        if type(max_entries_per_directory) is not int or not 1 <= max_entries_per_directory <= 200:
            raise ValueError("Workspace Context每目录条目上限必须为1到200")
        if type(max_content_bytes) is not int or not 512 <= max_content_bytes <= 32_768:
            raise ValueError("Workspace Context正文上限必须为512到32768字节")
        self._root = root.resolve(strict=True)
        self._working_directory = working_directory
        self._denied_paths = denied_paths
        self._max_entries = max_entries_per_directory
        self._max_content_bytes = max_content_bytes

    async def observe(
        self, request: ContextBuildInput, cancel: CancelToken
    ) -> ContextSourceObservation:
        """列出根与工作目录的一级条目，复核目录修订不变后渲染为一份JSON文档。

        正文超过上限时从后往前逐条删减并标记truncated。

        Raises:
            ContextSourceError: `context_source_workspace_mismatch`、`context_source_too_large`、
                `context_source_unavailable`或`context_source_invalid`，含义同项目指令来源。
        """
        try:
            return await cancel.run(
                run_read_operation(
                    lambda operation: self._observe_sync(operation, request.workspace)
                )
            )
        except ReadToolError as error:
            raise _mapped_read_error(error, "Workspace Context") from None
        except OSError as error:
            raise _mapped_os_error(error, "Workspace Context") from None

    def _observe_sync(
        self, operation: ReadOperation, requested_workspace: str
    ) -> ContextSourceObservation:
        """在读取线程里列出根与工作目录；第二遍列出时绑定第一遍的revision，目录变化即失败。"""
        _require_bound_root(self._root, requested_workspace)
        with ContextReadWorkspace(self._root, denied_paths=self._denied_paths) as workspace:
            parts = workspace.parts(self._working_directory)
            working_directory = "." if not parts else "/".join(parts)
            paths = tuple(dict.fromkeys((".", working_directory)))
            first = tuple(
                workspace.list_files(
                    ListFilesInput(path=path, limit=self._max_entries),
                    operation,
                )
                for path in paths
            )
            verified = tuple(
                workspace.list_files(
                    ListFilesInput(
                        path=page.path,
                        limit=self._max_entries,
                        expected_revision=page.revision,
                    ),
                    operation,
                )
                for page in first
            )
            content = _workspace_content(working_directory, verified, self._max_content_bytes)
            revision = _content_revision(content)
            return ContextSourceObservation(
                workspace_scope=workspace.scope,
                source_revision=digest(
                    {
                        "contract": "workspace-context/v1",
                        "working_directory": working_directory,
                        "max_entries": self._max_entries,
                        "max_content_bytes": self._max_content_bytes,
                        "directories": [(page.path, page.revision) for page in verified],
                        "document_revision": revision,
                    }
                ),
                documents=(
                    ContextSourceDocument(
                        source="workspace/layout.json", content=content, revision=revision
                    ),
                ),
            )


class GitContextSource:
    """通过既有固定Git只读运行时提供每模型步骤刷新状态。"""

    source_id = _GIT_SOURCE_ID
    kind = ContextFragmentKind.GIT

    def __init__(
        self,
        root: Path,
        executable: Path,
        *,
        working_directory: str = ".",
        denied_paths: tuple[str, ...] = (),
        status_limit: int = 100,
        max_content_bytes: int = MAX_GIT_CONTEXT_BYTES,
        git_state_directory: Path | None = None,
    ) -> None:
        """绑定Workspace根与Git只读运行时。

        Args:
            root: 宿主绑定的Workspace根，必须存在。
            executable: 固定的Git可执行文件。
            working_directory: 相对根的工作目录；观测前后核对它的修订。
            denied_paths: 被拒绝的路径，其下的状态条目不进入正文。
            status_limit: 最多读取的状态条目数，1到200。
            max_content_bytes: 正文上限，1024到32768字节。
            git_state_directory: Git只读运行时的状态目录；None时由运行时决定。

        Raises:
            ValueError: 参数越界。
            OSError: 根不存在。
        """
        if type(status_limit) is not int or not 1 <= status_limit <= 200:
            raise ValueError("Git Context状态条目上限必须为1到200")
        if type(max_content_bytes) is not int or not 1024 <= max_content_bytes <= 32_768:
            raise ValueError("Git Context正文上限必须为1024到32768字节")
        self._root = root.resolve(strict=True)
        self._working_directory = working_directory
        self._denied_paths = denied_paths
        self._status_limit, self._max_content_bytes = status_limit, max_content_bytes
        self._runtime = GitReadRuntime(self._root, executable, state_directory=git_state_directory)

    async def observe(
        self, request: ContextBuildInput, cancel: CancelToken
    ) -> ContextSourceObservation:
        """读取一次Git状态，去掉被拒绝路径的条目后渲染为JSON文档；不是Git仓库时记repository=false。

        观测前后工作目录的绑定与修订必须相同；正文超过上限时从末尾删减条目。

        Raises:
            ContextSourceError: `context_source_unavailable`（可重试），观测期间Workspace变化，或Git
                超时、启动失败、绑定变化；`context_source_invalid`，Git运行时绑定无效或返回无效合同；
                以及读取错误映射出的其他错误。
        """
        try:
            before = await _workspace_binding(
                self._root,
                request.workspace,
                self._working_directory,
                self._denied_paths,
                cancel,
            )
            try:
                observed = await self._runtime.execute(
                    GitStatusInput(limit=self._status_limit), cancel
                )
            except ReadToolError as error:
                if error.code != "not_found":
                    raise
                observed = None
            after = await _workspace_binding(
                self._root,
                request.workspace,
                self._working_directory,
                self._denied_paths,
                cancel,
            )
            if before != after:
                raise ContextSourceError(
                    "context_source_unavailable",
                    "Git Context工作区在观测期间发生变化",
                    retryable=True,
                )
            workspace_scope, working_directory_revision = after
            if observed is not None and not isinstance(observed, GitStatusOutput):
                raise ContextSourceError("context_source_invalid", "Git Context运行时返回无效契约")
            if observed is not None:
                observed = await cancel.run(
                    run_read_operation(
                        lambda operation: _visible_git_status(
                            self._root, self._denied_paths, observed, operation
                        )
                    )
                )
            content = _git_content(observed, self._max_content_bytes)
            revision = _content_revision(content)
            return ContextSourceObservation(
                workspace_scope=workspace_scope,
                source_revision=digest(
                    {
                        "contract": "git-context/v1",
                        "runtime": self._runtime.contract(),
                        "working_directory": self._working_directory,
                        "working_directory_revision": working_directory_revision,
                        "status_revision": observed.revision if observed is not None else None,
                        "document_revision": revision,
                    }
                ),
                documents=(
                    ContextSourceDocument(
                        source="git/status.json", content=content, revision=revision
                    ),
                ),
            )
        except ReadToolError as error:
            raise _mapped_read_error(error, "Git Context") from None
        except KernelError as error:
            retryable = error.code in {
                "process_timeout",
                "process_launch_failed",
                "process_binding_changed",
            }
            raise ContextSourceError(
                "context_source_unavailable" if retryable else "context_source_invalid",
                "Git Context运行时不可用" if retryable else "Git Context运行时绑定无效",
                retryable=retryable,
            ) from None
        except OSError as error:
            raise _mapped_os_error(error, "Git Context") from None


# 环境变量allowlist最多允许的名称个数。
_MAX_ENVIRONMENT_ALLOWLIST_COUNT = 32


def _validated_allowlist(allowlist: Sequence[str]) -> tuple[str, ...]:
    """校验环境变量allowlist并转成元组。

    要求：是名称序列而不是单个字符串；至多`_MAX_ENVIRONMENT_ALLOWLIST_COUNT`个且互不相同；每个名称
    都是字符串，符合`_ENVIRONMENT_NAME`，且不像凭据（不匹配`_SECRET_ENVIRONMENT_NAME`）。

    Args:
        allowlist: 宿主给出的允许投影的变量名。

    Returns:
        保持原顺序的名称元组。

    Raises:
        ValueError: 任一项不满足。
    """
    if isinstance(allowlist, str):
        raise ValueError("环境allowlist必须是名称序列")
    names = tuple(allowlist)
    if len(names) > _MAX_ENVIRONMENT_ALLOWLIST_COUNT or len(set(names)) != len(names):
        raise ValueError("环境allowlist必须唯一且不超过32项")
    if any(
        type(name) is not str
        or _ENVIRONMENT_NAME.fullmatch(name) is None
        or _SECRET_ENVIRONMENT_NAME.search(name) is not None
        for name in names
    ):
        raise ValueError("环境allowlist包含非法或Secret类名称")
    return names


class EnvironmentContextSource:
    """只投影宿主显式准入的非Secret环境事实。"""

    source_id = _ENVIRONMENT_SOURCE_ID
    kind = ContextFragmentKind.ENVIRONMENT

    def __init__(
        self,
        root: Path,
        *,
        values: Mapping[str, str] | None = None,
        allowlist: Sequence[str] = (),
        working_directory: str = ".",
        denied_paths: tuple[str, ...] = (),
        max_content_bytes: int = MAX_ENVIRONMENT_CONTEXT_BYTES,
    ) -> None:
        """绑定Workspace根与准入的环境变量。

        Args:
            root: 宿主绑定的Workspace根，必须存在。
            values: 名称到值的映射，只读取allowlist里的名称；None表示没有任何变量（产品默认不传入
                进程环境）。
            allowlist: 允许投影的变量名，至多32个且互不相同，不能是像凭据的名称。
            working_directory: 相对根的工作目录，写入正文并在观测前后核对修订。
            denied_paths: 被拒绝的路径。
            max_content_bytes: 正文上限，512到4096字节。

        Raises:
            ValueError: 参数不合规。
            OSError: 根不存在。
        """
        if values is not None and not isinstance(values, Mapping):
            raise ValueError("环境values必须是名称到文本的映射")
        names = _validated_allowlist(allowlist)
        if type(max_content_bytes) is not int or not 512 <= max_content_bytes <= 4096:
            raise ValueError("环境Context正文上限必须为512到4096字节")
        self._root = root.resolve(strict=True)
        self._values = values if values is not None else {}
        self._allowlist = tuple(sorted(names))
        self._working_directory = working_directory
        self._denied_paths = denied_paths
        self._max_content_bytes = max_content_bytes

    async def observe(
        self, request: ContextBuildInput, cancel: CancelToken
    ) -> ContextSourceObservation:
        """投影操作系统、平台、工作目录与allowlist中存在的环境变量值，渲染为JSON文档。

        Raises:
            ContextSourceError: `context_source_invalid`，值不是不含控制字符的UTF-8文本；
                `context_source_too_large`，单值超过1024字节或正文超过上限；以及读取错误映射出的
                其他错误。
        """
        try:
            return await cancel.run(
                run_read_operation(
                    lambda operation: self._observe_sync(operation, request.workspace)
                )
            )
        except ReadToolError as error:
            raise _mapped_read_error(error, "环境Context") from None
        except OSError as error:
            raise _mapped_os_error(error, "环境Context") from None

    def _observe_sync(
        self, operation: ReadOperation, requested_workspace: str
    ) -> ContextSourceObservation:
        """在读取线程里投影allowlist中存在的环境值；前后两次工作目录绑定不同即判定工作区已变化。"""
        before = _workspace_binding_sync(
            self._root,
            requested_workspace,
            self._working_directory,
            self._denied_paths,
            operation,
        )
        variables: dict[str, str] = {}
        for name in self._allowlist:
            operation.checkpoint()
            try:
                value = self._values[name]
            except KeyError:
                continue
            except Exception:
                raise ContextSourceError(
                    "context_source_invalid", "环境Context映射读取失败"
                ) from None
            variables[name] = _validated_environment_value(value)
        after = _workspace_binding_sync(
            self._root,
            requested_workspace,
            self._working_directory,
            self._denied_paths,
            operation,
        )
        if before != after:
            raise ReadToolError("workspace_changed")
        workspace_scope, working_directory_revision = after
        content = _canonical_json(
            {
                "schema": "harnessix.environment-context/v1",
                "os": os.name,
                "platform": sys.platform,
                "working_directory": self._working_directory,
                "variables": variables,
            }
        )
        if len(content.encode()) > self._max_content_bytes:
            raise ReadToolError("limit_exceeded")
        revision = _content_revision(content)
        return ContextSourceObservation(
            workspace_scope=workspace_scope,
            source_revision=digest(
                {
                    "contract": "environment-context/v1",
                    "allowlist": self._allowlist,
                    "working_directory_revision": working_directory_revision,
                    "document_revision": revision,
                }
            ),
            documents=(
                ContextSourceDocument(
                    source="environment/runtime.json", content=content, revision=revision
                ),
            ),
        )


def _canonical_json(value: object) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _content_revision(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def _require_bound_root(root: Path, requested_workspace: str) -> None:
    """请求的Workspace解析后必须就是来源绑定的根，否则以`context_source_workspace_mismatch`失败。"""
    try:
        requested_root = Path(requested_workspace).resolve(strict=True)
    except (OSError, ValueError):
        requested_root = None
    if requested_root != root:
        raise ContextSourceError(
            "context_source_workspace_mismatch", "Context Source与Thread工作区不匹配"
        )


async def _workspace_binding(
    root: Path,
    requested_workspace: str,
    working_directory: str,
    denied_paths: tuple[str, ...],
    cancel: CancelToken,
) -> tuple[str, str]:
    return await cancel.run(
        run_read_operation(
            lambda operation: _workspace_binding_sync(
                root,
                requested_workspace,
                working_directory,
                denied_paths,
                operation,
            )
        )
    )


def _workspace_binding_sync(
    root: Path,
    requested_workspace: str,
    working_directory: str,
    denied_paths: tuple[str, ...],
    operation: ReadOperation,
) -> tuple[str, str]:
    """返回（Workspace范围, 工作目录修订）；来源在观测前后各取一次，比较两者判断期间是否变化。"""
    _require_bound_root(root, requested_workspace)
    with ContextReadWorkspace(root, denied_paths=denied_paths) as workspace:
        parts = workspace.parts(working_directory)
        normalized = "." if not parts else "/".join(parts)
        revision = workspace.directory_revision(normalized, operation)
        return workspace.scope, revision


def _workspace_content(
    working_directory: str,
    pages: Sequence[ListFilesOutput],
    max_content_bytes: int,
) -> str:
    """渲染Workspace概览。

    超过上限时从最后一个仍有条目的目录末尾逐条删减并标记truncated；删光仍超限即失败。
    """
    entries = [[entry.model_dump(mode="json") for entry in page.entries] for page in pages]
    truncated = [page.truncated for page in pages]
    while True:
        content = _canonical_json(
            {
                "schema": "harnessix.workspace-context/v1",
                "working_directory": working_directory,
                "directories": [
                    {
                        "path": page.path,
                        "entries": visible,
                        "truncated": truncated[index],
                    }
                    for index, (page, visible) in enumerate(zip(pages, entries, strict=True))
                ],
            }
        )
        if len(content.encode()) <= max_content_bytes:
            return content
        for index in range(len(entries) - 1, -1, -1):
            if entries[index]:
                entries[index].pop()
                truncated[index] = True
                break
        else:
            raise ReadToolError("limit_exceeded")


def _git_content(status: GitStatusOutput | None, max_content_bytes: int) -> str:
    """渲染Git状态正文；超过上限时从末尾删减条目并标记truncated，删光仍超限即失败。"""
    if status is None:
        content = _canonical_json({"schema": "harnessix.git-context/v1", "repository": False})
        if len(content.encode()) > max_content_bytes:
            raise ReadToolError("limit_exceeded")
        return content
    entries = [entry.model_dump(mode="json") for entry in status.entries]
    while True:
        content = _canonical_json(
            {
                "schema": "harnessix.git-context/v1",
                "repository": True,
                "branch": status.branch,
                "head_oid": status.head_oid,
                "upstream": status.upstream,
                "ahead": status.ahead,
                "behind": status.behind,
                "entries": entries,
                "total_entries": status.total_entries,
                "truncated": status.truncated or len(entries) < len(status.entries),
            }
        )
        if len(content.encode()) <= max_content_bytes:
            return content
        if not entries:
            raise ReadToolError("limit_exceeded")
        entries.pop()


def _visible_git_status(
    root: Path,
    denied_paths: tuple[str, ...],
    status: GitStatusOutput,
    operation: ReadOperation,
) -> GitStatusOutput:
    """去掉路径（或改名前路径）不可读的状态条目；去掉任何条目都标记truncated。"""
    visible = []
    with ContextReadWorkspace(root, denied_paths=denied_paths) as workspace:
        for entry in status.entries:
            operation.checkpoint()
            try:
                workspace.parts(entry.path)
                if entry.original_path is not None:
                    workspace.parts(entry.original_path)
            except ReadToolError:
                continue
            visible.append(entry)
    return status.model_copy(
        update={
            "entries": tuple(visible),
            "truncated": status.truncated or len(visible) < len(status.entries),
        }
    )


def _validated_environment_value(value: object) -> str:
    """环境值必须是不含控制字符的UTF-8文本，且不超过MAX_ENVIRONMENT_VALUE_BYTES。"""
    if (
        type(value) is not str
        or "\x00" in value
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ContextSourceError("context_source_invalid", "环境Context值不符合文本契约")
    try:
        encoded = value.encode()
    except UnicodeEncodeError:
        raise ContextSourceError("context_source_invalid", "环境Context值不是有效UTF-8") from None
    if len(encoded) > MAX_ENVIRONMENT_VALUE_BYTES:
        raise ContextSourceError("context_source_too_large", "环境Context单值超过读取上限")
    return value


def _mapped_read_error(error: ReadToolError, label: str) -> ContextSourceError:
    """把受控读取错误映射为来源错误：超限、暂时不可用（可重试）或不符合安全读取合同。"""
    if error.code in {"limit_exceeded", "offset_out_of_range"}:
        return ContextSourceError("context_source_too_large", f"{label}超过受控读取上限")
    if error.code in {"timeout", "workspace_changed", "page_changed", "io_failed"}:
        return ContextSourceError(
            "context_source_unavailable", f"{label}暂时不可用", retryable=True
        )
    return ContextSourceError("context_source_invalid", f"{label}不符合安全读取契约")


def _mapped_os_error(error: OSError, label: str) -> ContextSourceError:
    """把操作系统错误映射为暂时不可用；权限错误（EACCES、EPERM）不可重试。"""
    retryable = (error.errno or 0) not in {errno.EACCES, errno.EPERM}
    return ContextSourceError(
        "context_source_unavailable",
        f"{label}暂时不可用",
        retryable=retryable,
    )
