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
# 四个内置来源的固定来源ID，写入`ContextSourceSnapshot.source_id`并参与Inspection；同一
# `SourcedContextEngine`内不得重复。改动这些值会改变已持久化快照里的来源身份。
_PROJECT_SOURCE_ID = "project/instructions"  # 项目指令来源（`ProjectInstructionSource`）。
_WORKSPACE_SOURCE_ID = "workspace/layout"  # Workspace一级概览来源（`WorkspaceContextSource`）。
_GIT_SOURCE_ID = "git/status"  # Git状态来源（`GitContextSource`）。
_ENVIRONMENT_SOURCE_ID = "environment/runtime"  # 准入环境事实来源（`EnvironmentContextSource`）。
# 每层目录按此顺序查找项目指令，取第一个存在的文件。
_PROJECT_CANDIDATES = ("AGENTS.override.md", "AGENTS.md")
# 准入的环境变量名：大写字母或下划线开头，只含大写字母、数字与下划线，总长1到64个字符。
_ENVIRONMENT_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
# 名称像凭据的环境变量不能进入allowlist（匹配即拒绝），不把Secret放进模型Context。
_SECRET_ENVIRONMENT_NAME = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|COOKIE|AUTH|PRIVATE|JWT|SESSION|"
    r"(?:^|_)KEY(?:_|$)|KEY$"
)
# 各来源正文的默认上限（UTF-8字节）；构造参数可以在各自的允许范围内调整。单个环境变量值另有上限。
MAX_PROJECT_INSTRUCTION_BYTES = 64 * 1024  # 全部层级项目指令合计的默认上限，64 KiB。
MAX_WORKSPACE_CONTEXT_BYTES = 12 * 1024  # Workspace概览JSON正文的默认上限，12 KiB。
MAX_GIT_CONTEXT_BYTES = 16 * 1024  # Git状态JSON正文的默认上限，16 KiB。
MAX_ENVIRONMENT_CONTEXT_BYTES = 4 * 1024  # 环境事实JSON正文的默认上限，4 KiB。
MAX_ENVIRONMENT_VALUE_BYTES = 1024  # 单个准入环境变量值的固定上限，1 KiB，不可配置。


class ContextSourceError(Exception):
    """Context Source采集失败的稳定错误。

    由本模块的各来源与`SourcedContextEngine.prepare`抛出；Agent Runtime在模型请求之前收到它，
    本步不调用Provider，也不写入Inspection。

    Attributes:
        code: 稳定错误码，取值为`context_source_unavailable`（暂时不可用）、
            `context_source_too_large`（超过上限）、`context_source_invalid`（不符合合同）、
            `context_source_workspace_mismatch`（Workspace不是绑定的根或各来源范围不同）、
            `context_sources_changed`（两遍观测之间变化）。
        message: 可展示的中文说明，不含路径或环境变量值。
        retryable: 为真表示来源暂时不可用（例如观测期间Workspace变化、超时），重试可能成功；
            为假表示重试不会改变结果（权限错误、不合同、超限）。
    """

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        """保存错误码、说明与是否可重试，并把说明作为异常文本。

        Args:
            code: 稳定错误码，取值见类文档的`code`。
            message: 可展示的中文说明。
            retryable: 重试是否可能成功；默认为假。
        """
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class ContextSource(Protocol):
    """一个可在每个模型步骤重新观测的动态Context来源。

    向`SourcedContextEngine`提供三项能力：稳定的来源ID、固定的片段种类，以及一次只读观测。
    实现方是本模块的四个来源与`TurnStableContextSource`包装；宿主在组合根里创建并注入。
    """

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

        Args:
            request: 本模型步骤的Context规划输入；来源使用其中的`workspace`（以及包装来源使用的
                `thread_id`、`turn_id`）。
            cancel: 本Turn的取消令牌；实现必须在等待读取时响应取消。

        Returns:
            本次观测：Workspace范围摘要、来源修订摘要与至多64份文档（正文合计不超过128 KiB）。

        Raises:
            ContextSourceError: 观测失败；`retryable`表示重试可能成功。
        """
        ...


class SourcedContextEngine:
    """先刷新宿主准入的动态来源，再委托纯 Context Engine 规划模型视图。

    实现`AsyncContextPlanner`端口，由宿主组合根创建并交给Agent Runtime，每个模型步骤调用一次
    `prepare`。构造后不再改变来源列表；每次`prepare`都重新观测，不跨步骤缓存观测结果
    （同一Turn内的复用由`TurnStableContextSource`包装单个来源实现）。
    """

    def __init__(self, engine: ContextEngine, sources: Sequence[ContextSource]) -> None:
        """绑定规划器与动态来源；来源按给定顺序观测。

        Args:
            engine: 纯规划器，负责固定指令、预算与渲染。
            sources: 1到16个动态来源；来源ID互不相同、长度不超过128个字符并符合`namespace/name`
                模式，种类只能是项目指令、Workspace、Git或环境。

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

        流程：
        1. 按注册顺序观测每个来源一遍；
        2. 只有多个来源时：要求各来源的Workspace范围相同，再完整观测第二遍，要求范围、每个来源的
           修订与观测正文都与第一遍相同，然后生成一致性快照；单个来源只观测一遍、没有一致性快照；
        3. 每份文档生成无正文快照；正文不全是空白的文档再生成一个片段，种类取来源声明的种类；
           来源下没有任何片段时快照状态记为`empty`，否则记为`available`；
        4. 检查取消后交给`ContextEngine.prepare_sourced`组合预算与Inspection。
        任何一步失败都不产生部分结果，本步不调用Provider。

        Args:
            request: 本模型步骤的规划输入（历史、工具定义、固定指令与Workspace）。
            cancel: 本Turn的取消令牌；每个来源观测前与组合前各检查一次。

        Returns:
            规划好的Context：渲染后的指令与Inspection（单来源为v2，多来源为v3）。

        Raises:
            ContextSourceError: `context_sources_changed`（可重试），两遍观测之间来源变化；
                `context_source_workspace_mismatch`，各来源的Workspace范围不同；
                `context_source_invalid`，来源返回无效合同或组合结果不符合规划合同；以及各来源
                `observe`的错误。
            ContextPreparationError: `context_budget_exceeded`。
            TurnCancelled: 取消令牌在观测或组合前已触发。
        """
        # 1. 第一遍观测；consistency只在多来源时生成，单来源保持None（Inspection v2）。
        observations = await self._observe_all(request, cancel)
        consistency = None
        # 2. 多来源时完整观测第二遍，范围、修订与正文都不变才继续使用第二遍的结果。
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
                # 修订不同说明来源在两遍之间真的变了，重试可能成功；修订相同而正文不同说明来源
                # 实现的修订摘要没有覆盖正文，属于来源缺陷，不可重试。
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

        # 3. 文档转成片段与无正文快照；空白文档只留快照，用`empty`状态区分“读到空”与“没读”。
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
        # 4. 交给纯规划器；片段或快照不合规划合同（如片段重复、超过128个）统一报来源无效。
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
        """按注册顺序串行观测每个来源一遍。

        Args:
            request: 本模型步骤的规划输入，原样交给每个来源。
            cancel: 取消令牌；每个来源观测前检查一次。

        Returns:
            与`self._sources`顺序一一对应的观测结果。

        Raises:
            ContextSourceError: `context_source_invalid`，来源返回的不是`ContextSourceObservation`；
                以及来源`observe`抛出的错误（原样上抛，后续来源不再观测）。
            TurnCancelled: 取消令牌已触发。
        """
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
        """取全部观测共同的Workspace范围摘要。

        Args:
            observations: 一遍观测的结果，至少一项。

        Returns:
            全部观测相同的`workspace_scope`。

        Raises:
            ContextSourceError: `context_source_workspace_mismatch`，各观测的范围不完全相同。
        """
        scopes = {observation.workspace_scope for observation in observations}
        if len(scopes) != 1:
            raise ContextSourceError(
                "context_source_workspace_mismatch", "Context Source Workspace scope不一致"
            )
        return next(iter(scopes))


class ProjectInstructionSource:
    """在宿主绑定工作区内按根到工作目录顺序发现项目指令。

    每层目录取第一个存在的`AGENTS.override.md`或`AGENTS.md`，每个找到的文件成为一份文档，
    文档按从根到工作目录的顺序排列。由宿主组合根创建，构造后配置不变；每次`observe`都重新读取。
    """

    # 来源ID，固定为`project/instructions`。
    source_id = _PROJECT_SOURCE_ID
    # 片段种类：项目指令，信任级别`project`，可选片段。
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
            root: 宿主绑定的Workspace根，必须存在；构造时解析为真实路径。
            working_directory: 相对根的工作目录，默认`.`即根本身；从根到它的每层目录都查找项目指令。
                观测时按`WorkspaceReadPolicy`校验，越界或命中敏感名称时观测失败。
            denied_paths: 不允许读取的相对路径，交给受控读取策略。
            max_total_bytes: 全部项目指令合计的UTF-8字节上限，1到131072，默认64 KiB。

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

        读取在线程中进行（`run_read_operation`），受读取时限约束；取消时等读取线程退出后再抛出。
        受控读取错误按错误码映射：`limit_exceeded`、`offset_out_of_range`映射为超限；`timeout`、
        `workspace_changed`、`page_changed`、`io_failed`映射为可重试的暂时不可用；其余映射为无效。

        Args:
            request: 本步规划输入；只使用`workspace`，它必须解析为构造时绑定的根。
            cancel: 取消令牌。

        Returns:
            一次观测：每个找到的指令文件一份文档（来源为相对路径），没有任何指令文件时文档为空；
            修订摘要覆盖工作目录、候选文件名、各层目录修订与各文档修订。

        Raises:
            ContextSourceError: `context_source_workspace_mismatch`，请求的Workspace不是绑定的根；
                `context_source_too_large`，超过总量上限；`context_source_unavailable`，读取超时、
                目录变化或I/O失败（权限错误不可重试）；`context_source_invalid`，文件不符合安全读取
                合同。
            TurnCancelled: 调用方取消。
        """
        try:
            return await cancel.run(
                run_read_operation(
                    lambda operation: self._observe_sync(operation, request.workspace)
                )
            )
        # 受控读取错误映射：超限、暂时不可用（可重试）、其余视为不符合安全读取合同。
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
        # 操作系统错误：权限错误不可重试，其余可重试。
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
        1. 请求的Workspace必须解析为绑定的根，否则抛`context_source_workspace_mismatch`；
        2. 列出从根到工作目录的每层目录，记下每层的目录修订；
        3. 每层按`_PROJECT_CANDIDATES`顺序读取第一个存在的文件，本层没有候选文件就跳过；读取时把
           剩余额度传下去，累计超过`self._max_total_bytes`即抛`limit_exceeded`；
        4. 再取一次每层目录修订，与第2步不同即抛`workspace_changed`；
        5. 生成修订摘要与文档列表。

        Args:
            operation: 本次读取的取消与时限状态，由`run_read_operation`创建。
            requested_workspace: 请求中的Workspace路径。

        Returns:
            项目指令观测，内容见`observe`。

        Raises:
            ContextSourceError: `context_source_workspace_mismatch`，请求的Workspace不是绑定的根。
            ReadToolError: 路径被拒绝、超限、目录变化、超时或读取失败，由`observe`映射。
            OSError: 打开目录或文件时的操作系统错误，由`observe`映射。
        """
        operation.checkpoint()
        # 1. 请求的Workspace解析失败（不存在、含NUL）也按不匹配处理。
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
            # 2. directories从根`.`开始逐层加深到工作目录，例如`a/b`得到(`.`, `a`, `a/b`)。
            parts = workspace.parts(self._working_directory)
            directories = tuple(
                "." if index == 0 else "/".join(parts[:index]) for index in range(len(parts) + 1)
            )
            before = tuple(
                (directory, self._directory_revision(workspace, directory, operation))
                for directory in directories
            )
            # 3. 逐层读取；total是已读文档正文的累计UTF-8字节数。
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
            # 4. 目录修订复核：读取期间新增、删除或替换了候选文件时，目录修订会变化。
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

    @staticmethod
    def _directory_revision(
        workspace: ContextReadWorkspace, path: str, operation: ReadOperation
    ) -> str:
        """取一个目录的修订摘要，见`ContextReadWorkspace.directory_revision`。

        Args:
            workspace: 已打开的受控读取门面。
            path: 相对Workspace根的目录，`.`表示根。
            operation: 本次读取的取消与时限状态。

        Returns:
            目录修订摘要；目录内容或元数据变化时摘要随之变化。

        Raises:
            ReadToolError: 路径被拒绝、超时或读取失败。
            OSError: 打开目录时的操作系统错误。
        """
        return workspace.directory_revision(path, operation)

    @staticmethod
    def _read_document(
        workspace: ContextReadWorkspace, path: str, operation: ReadOperation, remaining_bytes: int
    ) -> ContextSourceDocument:
        """分页读取整个文件，后续页绑定首页的revision，累计超过remaining_bytes即失败。

        流程：每页至多2000行，读到`truncated`为假的一页为止；第二页起把上一页的修订作为
        `expected_revision`，文件在两页之间被改动时受控读取抛`page_changed`。

        Args:
            workspace: 已打开的受控读取门面。
            path: 相对Workspace根的文件路径。
            operation: 本次读取的取消与时限状态。
            remaining_bytes: 本文件允许的最大UTF-8字节数，即总上限减去已读的字节数。

        Returns:
            整个文件的文档：来源为`path`，正文为各页拼接，修订为最后一页的修订。

        Raises:
            FileNotFoundError: 文件不存在（调用方据此尝试下一个候选）。
            ReadToolError: 超限、文件在读取期间变化或不符合安全读取合同。
        """
        chunks: list[str] = []
        # total：已读页的累计UTF-8字节数；start_line：下一页的起始行号（从1开始）。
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
    """提供受控Workspace根与工作目录的有界一级概览。

    概览是一份`harnessix.workspace-context/v1` JSON文档，列出根与工作目录各自的一级条目（不递归）。
    由宿主组合根创建；产品装配用`TurnStableContextSource`包装它，使同一Turn内只观测一次
    （ADR 0153）。
    """

    # 来源ID，固定为`workspace/layout`。
    source_id = _WORKSPACE_SOURCE_ID
    # 片段种类：Workspace，信任级别`external`，可选片段。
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
            root: 宿主绑定的Workspace根，必须存在；构造时解析为真实路径。
            working_directory: 相对根的工作目录，默认`.`；概览列出根与它的一级条目，二者相同时
                只列一次。
            denied_paths: 不允许列出的相对路径，交给受控读取策略。
            max_entries_per_directory: 每个目录最多列出的条目数，1到200，默认64。
            max_content_bytes: 概览正文的UTF-8字节上限，512到32768，默认12 KiB。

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

        正文超过上限时从后往前逐条删减并标记truncated。读取错误按`_mapped_read_error`、
        操作系统错误按`_mapped_os_error`映射。

        Args:
            request: 本步规划输入；只使用`workspace`，它必须解析为构造时绑定的根。
            cancel: 取消令牌。

        Returns:
            一次观测，只含一份来源为`workspace/layout.json`的文档；修订摘要覆盖工作目录、两项上限、
            各目录修订与文档摘要。

        Raises:
            ContextSourceError: `context_source_workspace_mismatch`、`context_source_too_large`、
                `context_source_unavailable`或`context_source_invalid`，含义同项目指令来源。
            TurnCancelled: 调用方取消。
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
        """在读取线程里列出根与工作目录；第二遍列出时绑定第一遍的revision，目录变化即失败。

        流程：
        1. 请求的Workspace必须是绑定的根；
        2. 规范化工作目录，与根去重后得到要列出的目录（一个或两个）；
        3. 第一遍列出每个目录，第二遍带上第一遍的修订再列一次，两遍之间目录变化时受控读取抛
           `page_changed`；
        4. 用第二遍的结果渲染有界正文，再计算文档摘要与来源修订。

        Args:
            operation: 本次读取的取消与时限状态。
            requested_workspace: 请求中的Workspace路径。

        Returns:
            Workspace概览观测，内容见`observe`。

        Raises:
            ContextSourceError: `context_source_workspace_mismatch`，请求的Workspace不是绑定的根。
            ReadToolError: 路径被拒绝、目录变化、超时、读取失败，或删光条目后正文仍超限
                （`limit_exceeded`）。
            OSError: 打开目录时的操作系统错误。
        """
        _require_bound_root(self._root, requested_workspace)
        with ContextReadWorkspace(self._root, denied_paths=self._denied_paths) as workspace:
            parts = workspace.parts(self._working_directory)
            working_directory = "." if not parts else "/".join(parts)
            # 工作目录就是根时只列一次；dict.fromkeys去重并保持“根在前”的顺序。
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
            # 4. revision是正文的SHA-256；来源修订再把配置与目录修订绑定进去。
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
    """通过既有固定Git只读运行时提供每模型步骤刷新状态。

    状态渲染为一份`harnessix.git-context/v1` JSON文档（分支、HEAD、上游、领先落后数与状态条目），
    被拒绝路径下的条目不进入正文。默认产品装配不接入本来源，由宿主显式创建；构造后配置不变。
    """

    # 来源ID，固定为`git/status`。
    source_id = _GIT_SOURCE_ID
    # 片段种类：Git，信任级别`external`，可选片段。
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
            root: 宿主绑定的Workspace根，必须存在；构造时解析为真实路径，也是Git仓库根。
            executable: 宿主固定的Git可执行文件，交给`GitReadRuntime`。
            working_directory: 相对根的工作目录，默认`.`；观测前后核对它的修订。
            denied_paths: 被拒绝的相对路径，其下的状态条目（含改名前路径）不进入正文。
            status_limit: 最多读取的状态条目数，1到200，默认100。
            max_content_bytes: 正文的UTF-8字节上限，1024到32768，默认16 KiB。
            git_state_directory: Git只读运行时的状态目录（Windows宿主可显式提供）；None时由
                运行时决定。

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

        流程：
        1. 取一次工作目录绑定（Workspace范围与工作目录修订）；
        2. 执行一次`git status`只读调用；运行时报`not_found`（不是Git仓库）时记为没有状态；
        3. 再取一次绑定，与第1步不同即抛可重试的`context_source_unavailable`；
        4. 有状态时在读取线程里去掉被拒绝路径的条目；
        5. 渲染有界正文并计算修订摘要。
        读取错误按`_mapped_read_error`映射；`KernelError`中`process_timeout`、`process_launch_failed`、
        `process_binding_changed`映射为可重试的不可用，其余映射为`context_source_invalid`；
        操作系统错误按`_mapped_os_error`映射。

        Args:
            request: 本步规划输入；只使用`workspace`，它必须解析为构造时绑定的根。
            cancel: 取消令牌。

        Returns:
            一次观测，只含一份来源为`git/status.json`的文档；修订摘要覆盖运行时合同、工作目录及其修订、
            Git状态修订（非仓库时为None）与文档摘要。

        Raises:
            ContextSourceError: `context_source_unavailable`（可重试），观测期间Workspace变化，或Git
                超时、启动失败、绑定变化；`context_source_invalid`，Git运行时绑定无效或返回无效合同；
                以及读取错误映射出的其他错误。
            TurnCancelled: 调用方取消。
        """
        try:
            # 1. 观测前的绑定：before是（Workspace范围摘要, 工作目录修订）。
            before = await _workspace_binding(
                self._root,
                request.workspace,
                self._working_directory,
                self._denied_paths,
                cancel,
            )
            # 2. observed为None表示不是Git仓库，正文写repository=false而不是失败。
            try:
                observed = await self._runtime.execute(
                    GitStatusInput(limit=self._status_limit), cancel
                )
            except ReadToolError as error:
                if error.code != "not_found":
                    raise
                observed = None
            # 3. 观测后的绑定，与观测前比较。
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
            # 4. 过滤被拒绝路径，避免正文泄露被拒绝文件的存在与状态。
            if observed is not None:
                observed = await cancel.run(
                    run_read_operation(
                        lambda operation: _visible_git_status(
                            self._root, self._denied_paths, observed, operation
                        )
                    )
                )
            # 5. 渲染有界正文。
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
            # 进程超时、启动失败或绑定变化是暂时性的，重试可能成功；其余（如输出无效）不可重试。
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


class EnvironmentContextSource:
    """只投影宿主显式准入的非Secret环境事实。

    正文是一份`harnessix.environment-context/v1` JSON文档：`os.name`、`sys.platform`、工作目录与
    allowlist中存在的变量值。本来源只按allowlist逐个查找传入的映射，从不枚举映射或进程环境。
    由宿主组合根创建，构造后配置不变。
    """

    # 来源ID，固定为`environment/runtime`。
    source_id = _ENVIRONMENT_SOURCE_ID
    # 片段种类：环境，信任级别`external`，优先级最低的可选片段。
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
            root: 宿主绑定的Workspace根，必须存在；构造时解析为真实路径。
            values: 名称到值的映射，只读取allowlist里的名称；None表示没有任何变量（产品默认不传入
                进程环境）。映射按引用保存，观测时才读取。
            allowlist: 允许投影的变量名，至多32个且互不相同，每个名字须符合`_ENVIRONMENT_NAME`且
                不匹配`_SECRET_ENVIRONMENT_NAME`；不能传入单个字符串。保存时按名字排序。
            working_directory: 相对根的工作目录，默认`.`；原样写入正文，并在观测前后核对它的修订。
            denied_paths: 被拒绝的相对路径，交给受控读取策略。
            max_content_bytes: 正文的UTF-8字节上限，512到4096，默认4 KiB。

        Raises:
            ValueError: `values`不是映射、`allowlist`是字符串、名字重复或超过32个、名字不合规或
                像凭据、正文上限越界。
            OSError: 根不存在。
        """
        # 校验映射与allowlist：拒绝单个字符串（`tuple()`会把它拆成单个字符）、重复名、
        # 超过32个、不合规或像凭据的名字。
        if values is not None and not isinstance(values, Mapping):
            raise ValueError("环境values必须是名称到文本的映射")
        if isinstance(allowlist, str):
            raise ValueError("环境allowlist必须是名称序列")
        names = tuple(allowlist)
        if len(names) > 32 or len(set(names)) != len(names):
            raise ValueError("环境allowlist必须唯一且不超过32项")
        if any(
            type(name) is not str
            or _ENVIRONMENT_NAME.fullmatch(name) is None
            or _SECRET_ENVIRONMENT_NAME.search(name) is not None
            for name in names
        ):
            raise ValueError("环境allowlist包含非法或Secret类名称")
        # 校验正文上限；`type(...) is not int`同时拒绝布尔值。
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

        Args:
            request: 本步规划输入；只使用`workspace`，它必须解析为构造时绑定的根。
            cancel: 取消令牌。

        Returns:
            一次观测，只含一份来源为`environment/runtime.json`的文档；修订摘要覆盖allowlist、工作目录
            修订与文档摘要。

        Raises:
            ContextSourceError: `context_source_invalid`，值不是不含控制字符的UTF-8文本；
                `context_source_too_large`，单值超过1024字节或正文超过上限；以及读取错误映射出的
                其他错误。
            TurnCancelled: 调用方取消。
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
        """在读取线程里投影allowlist中存在的环境值；前后两次工作目录绑定不同即判定工作区已变化。

        流程：
        1. 取一次工作目录绑定；
        2. 按排好序的allowlist逐个查找映射：不存在的名字跳过，查找抛出其他异常时报
           `context_source_invalid`，找到的值逐个校验；
        3. 再取一次绑定，与第1步不同即抛`workspace_changed`；
        4. 渲染规范JSON，超过`self._max_content_bytes`即抛`limit_exceeded`。

        Args:
            operation: 本次读取的取消与时限状态。
            requested_workspace: 请求中的Workspace路径。

        Returns:
            环境事实观测，内容见`observe`。

        Raises:
            ContextSourceError: Workspace不是绑定的根、映射读取失败或值不合规。
            ReadToolError: `workspace_changed`、`limit_exceeded`，以及取绑定时的读取错误。
            OSError: 打开工作目录时的操作系统错误。
        """
        before = _workspace_binding_sync(
            self._root,
            requested_workspace,
            self._working_directory,
            self._denied_paths,
            operation,
        )
        # 2. 只按名字逐个下标访问，从不迭代映射，宿主传入完整进程环境也不会被枚举。
        variables: dict[str, str] = {}
        for name in self._allowlist:
            operation.checkpoint()
            try:
                value = self._values[name]
            except KeyError:
                continue
            # 宿主映射的`__getitem__`抛出`KeyError`以外的异常时统一报无效，不把异常原文带出。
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
        # 4. 渲染并检查正文上限；单个值已在第2步限制为不超过1 KiB。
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
    """把来源正文序列化为规范JSON：键排序、无多余空白、保留非ASCII字符、拒绝NaN与无穷大。

    相同的值总是得到逐字节相同的文本，因而得到相同的文档修订。

    Args:
        value: 由字典、列表、字符串、整数、布尔与None组成的JSON值。

    Returns:
        规范JSON文本。

    Raises:
        ValueError: 值里含NaN或无穷大。
        TypeError: 值里含不能序列化为JSON的对象。
    """
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _content_revision(content: str) -> str:
    """计算文档正文的修订：正文UTF-8编码的SHA-256十六进制摘要（64个字符）。

    Args:
        content: 文档正文。

    Returns:
        64个小写十六进制字符的摘要。
    """
    return hashlib.sha256(content.encode()).hexdigest()


def _require_bound_root(root: Path, requested_workspace: str) -> None:
    """请求的Workspace解析后必须就是来源绑定的根，否则以`context_source_workspace_mismatch`失败。

    Args:
        root: 来源构造时解析好的真实根路径。
        requested_workspace: 请求中的Workspace路径；解析失败（不存在、含NUL）也视为不匹配。

    Raises:
        ContextSourceError: `context_source_workspace_mismatch`，两者解析后的真实路径不同。
    """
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
    """在读取线程里取一次工作目录绑定，见`_workspace_binding_sync`；供异步的Git来源使用。

    Args:
        root: 来源绑定的真实根路径。
        requested_workspace: 请求中的Workspace路径。
        working_directory: 相对根的工作目录。
        denied_paths: 被拒绝的相对路径。
        cancel: 取消令牌；取消时等读取线程退出后抛`TurnCancelled`。

    Returns:
        （Workspace范围摘要, 工作目录修订）。

    Raises:
        ContextSourceError: `context_source_workspace_mismatch`。
        ReadToolError: 工作目录被拒绝、超时或读取失败。
        OSError: 打开工作目录时的操作系统错误。
        TurnCancelled: 调用方取消。
    """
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
    """返回（Workspace范围, 工作目录修订）；来源在观测前后各取一次，比较两者判断期间是否变化。

    Args:
        root: 来源绑定的真实根路径。
        requested_workspace: 请求中的Workspace路径，必须解析为`root`。
        working_directory: 相对根的工作目录；按受控读取策略校验并规范化，指向根本身时规范化为`.`。
        denied_paths: 被拒绝的相对路径。
        operation: 本次读取的取消与时限状态。

    Returns:
        （Workspace范围摘要, 工作目录修订摘要）。

    Raises:
        ContextSourceError: `context_source_workspace_mismatch`，请求的Workspace不是绑定的根。
        ReadToolError: 工作目录被拒绝、超时或读取失败。
        OSError: 打开工作目录时的操作系统错误。
    """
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
    先删工作目录（排在根之后）的条目，删光后才删根的条目，因此根的概览保留得最完整。

    Args:
        working_directory: 规范化后的工作目录，`.`表示根。
        pages: 根与工作目录的目录页，根在前。
        max_content_bytes: 正文的UTF-8字节上限。

    Returns:
        不超过上限的`harnessix.workspace-context/v1`规范JSON正文。

    Raises:
        ReadToolError: `limit_exceeded`，所有目录的条目都删光后正文仍超过上限。
    """
    # entries是每个目录仍保留的条目；truncated记录每个目录是否被列出上限或本函数删减过。
    entries = [[entry.model_dump(mode="json") for entry in page.entries] for page in pages]
    truncated = [page.truncated for page in pages]
    # 每轮渲染一次；超限就删掉一个条目再渲染，直到放得下或无条目可删。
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
        # 从最后一个目录（工作目录）向前找第一个仍有条目的目录，删掉它的最后一个条目。
        for index in range(len(entries) - 1, -1, -1):
            if entries[index]:
                entries[index].pop()
                truncated[index] = True
                break
        else:
            raise ReadToolError("limit_exceeded")


def _git_content(status: GitStatusOutput | None, max_content_bytes: int) -> str:
    """渲染Git状态正文；超过上限时从末尾删减条目并标记truncated，删光仍超限即失败。

    Args:
        status: 过滤后的Git状态；None表示不是Git仓库，正文只有`repository: false`。
        max_content_bytes: 正文的UTF-8字节上限。

    Returns:
        不超过上限的`harnessix.git-context/v1`规范JSON正文；`total_entries`保留Git报告的总条目数，
        `truncated`在Git已截断或本函数删减过条目时为真。

    Raises:
        ReadToolError: `limit_exceeded`，非仓库正文或删光条目后的正文仍超过上限。
    """
    # 不是Git仓库：固定的短正文。
    if status is None:
        content = _canonical_json({"schema": "harnessix.git-context/v1", "repository": False})
        if len(content.encode()) > max_content_bytes:
            raise ReadToolError("limit_exceeded")
        return content
    # 是仓库：每轮渲染一次，超限就删掉最后一个条目再渲染；`truncated`在删减过时为真。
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
    """去掉路径（或改名前路径）不可读的状态条目；去掉任何条目都标记truncated。

    “不可读”按Context受控读取策略判断（`ContextReadWorkspace.parts`抛`ReadToolError`），包括被拒绝
    路径、敏感名称与越界路径；只校验路径文本，不打开文件。

    Args:
        root: 来源绑定的真实根路径。
        denied_paths: 被拒绝的相对路径。
        status: Git运行时返回的原始状态。
        operation: 本次读取的取消与时限状态；每个条目前检查一次。

    Returns:
        `status`的副本：只保留可读条目，`truncated`在原状态已截断或去掉过条目时为真，其余字段不变。

    Raises:
        ReadToolError: `timeout`，已到读取截止时间。
        TurnCancelled: 调用方已取消本次读取。
    """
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
    """环境值必须是不含控制字符的UTF-8文本，且不超过MAX_ENVIRONMENT_VALUE_BYTES。

    控制字符指码位小于32（含换行与制表符）或等于127的字符。

    Args:
        value: 从宿主映射取出的值，可以是任意对象。

    Returns:
        原样返回通过校验的字符串。

    Raises:
        ContextSourceError: `context_source_invalid`，值不是`str`、含控制字符或不能编码为UTF-8
            （如孤立代理码位）；`context_source_too_large`，UTF-8编码超过1024字节。
    """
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
    """把受控读取错误映射为来源错误：超限、暂时不可用（可重试）或不符合安全读取合同。

    Args:
        error: 受控读取抛出的错误。
        label: 来源的显示名称，拼进错误说明，例如`Workspace Context`、`环境Context`。

    Returns:
        `limit_exceeded`、`offset_out_of_range`映射为`context_source_too_large`；`timeout`、
        `workspace_changed`、`page_changed`、`io_failed`映射为可重试的`context_source_unavailable`；
        其余错误码（如`path_denied`、`invalid_utf8`）映射为`context_source_invalid`。
    """
    if error.code in {"limit_exceeded", "offset_out_of_range"}:
        return ContextSourceError("context_source_too_large", f"{label}超过受控读取上限")
    if error.code in {"timeout", "workspace_changed", "page_changed", "io_failed"}:
        return ContextSourceError(
            "context_source_unavailable", f"{label}暂时不可用", retryable=True
        )
    return ContextSourceError("context_source_invalid", f"{label}不符合安全读取契约")


def _mapped_os_error(error: OSError, label: str) -> ContextSourceError:
    """把操作系统错误映射为暂时不可用；权限错误（EACCES、EPERM）不可重试。

    Args:
        error: 打开目录或文件时的操作系统错误。
        label: 来源的显示名称，拼进错误说明。

    Returns:
        `context_source_unavailable`错误；`errno`为`EACCES`或`EPERM`时不可重试，其余（含没有
        `errno`的错误）可重试。
    """
    retryable = (error.errno or 0) not in {errno.EACCES, errno.EPERM}
    return ContextSourceError(
        "context_source_unavailable",
        f"{label}暂时不可用",
        retryable=retryable,
    )
