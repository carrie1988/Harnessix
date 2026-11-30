"""Headless Agent Protocol服务：把内部Artifact投影为公共协议分页结果。"""

from __future__ import annotations

from typing import Protocol
from uuid import UUID

from harnessix.artifacts.contracts import ArtifactPage
from harnessix.artifacts.ports import ArtifactAccessScope
from harnessix.domain.cancellation import CancelToken
from harnessix.protocol.contracts import ArtifactPageResult, PublicArtifactRef
from harnessix.session.ports import SessionStore


class ArtifactPageStore(Protocol):
    """`ScopedProtocolArtifactReader`对Artifact存储的要求。

    存储要说得出自己绑定的Session，并能按（Thread、访问作用域、Artifact）读取一页记录。
    """

    @property
    def session(self) -> SessionStore:
        """这个存储所绑定的Session；Reader据此确认两者是同一个。"""
        ...

    async def read(
        self,
        thread_id: UUID,
        workspace_scope: str,
        artifact_id: UUID,
        *,
        offset: int = 0,
        limit: int = 100,
    ) -> ArtifactPage:
        """读取一页Artifact记录。

        Args:
            thread_id: Artifact所属的Thread。
            workspace_scope: 当前Workspace的访问作用域；与存档时的作用域不符的Artifact不可读。
            artifact_id: 要读取的Artifact。
            offset: 起始记录序号，从0开始。
            limit: 本页最多返回的记录数。

        Returns:
            一页记录、记录所属Artifact的引用与下一页起点。
        """
        ...


class ScopedProtocolArtifactReader:
    """`artifact/read`的读取端口：客户端只给Thread与Artifact身份，访问作用域由服务端自己确定。

    每次读取先从Session取得Thread的Workspace，再向`ArtifactAccessScope`换取当前的作用域，
    最后按（Thread、作用域、Artifact）读取；客户端不能提交作用域，也接触不到存储。

    Args:
        session: App Server使用的Session。
        artifacts: Artifact存储，必须绑定同一个Session。
        access: 把Workspace换成访问作用域的端口。

    Raises:
        ValueError: `artifacts`绑定的不是`session`。
    """

    def __init__(
        self,
        session: SessionStore,
        artifacts: ArtifactPageStore,
        access: ArtifactAccessScope,
    ) -> None:
        """绑定Session、Artifact存储与作用域端口，并确认存储绑定的是同一个Session。

        Args:
            session: App Server使用的Session。
            artifacts: Artifact存储，必须绑定同一个Session。
            access: 把Workspace换成访问作用域的端口。

        Raises:
            ValueError: `artifacts`绑定的不是`session`。
        """
        if artifacts.session is not session:
            raise ValueError("Artifact Reader必须绑定App Server的同一Session")
        self.session = session
        self.artifacts = artifacts
        self.access = access

    async def read(
        self,
        thread_id: UUID,
        artifact_id: UUID,
        *,
        offset: int,
        limit: int,
    ) -> ArtifactPageResult:
        """读取一页并投影成公开结果。

        流程：
        1. 从Session读取Thread，取得它的Workspace；
        2. 向`access`换取该Workspace当前的访问作用域（使用一个新的、不会被取消的取消令牌）；
        3. 按（Thread、作用域、Artifact）读取一页；
        4. 把内部Artifact引用与页面投影成`ArtifactPageResult`。

        Args:
            thread_id: 客户端给出的Thread。
            artifact_id: 客户端给出的Artifact。
            offset: 本页第一条记录的序号，从0开始。
            limit: 本页最多返回的记录数。

        Returns:
            公开的Artifact分页结果。

        Raises:
            KernelError: Thread不存在（`thread_not_found`）；确定作用域或读取Artifact失败时，
                由相应端口抛出。
        """
        thread = await self.session.get_thread(thread_id)
        cancel = CancelToken()
        workspace_scope = await self.access.artifact_workspace_scope(thread.workspace, cancel)
        page = await self.artifacts.read(
            thread_id,
            workspace_scope,
            artifact_id,
            offset=offset,
            limit=limit,
        )
        return ArtifactPageResult(
            artifact=PublicArtifactRef.model_validate(page.artifact.model_dump()),
            offset=page.offset,
            text=page.text,
            next_offset=page.next_offset,
        )
