"""Session事件存储：定义依赖倒置端口，不提供具体基础设施实现。"""

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from typing import Protocol
from uuid import UUID

from harnessix.session.append_signal import AppendSignal
from harnessix.thread.models import AgentEvent, EventDraft, Thread


class SessionStore(Protocol):
    appends: AppendSignal

    async def initialize(self) -> None: ...

    def runtime_owner(self) -> AbstractAsyncContextManager[None]: ...

    async def get_thread(self, thread_id: UUID) -> Thread: ...

    async def committed_sequence(self, thread_id: UUID) -> int:
        """已提交的最新序号，只作追加的期望序号；追加自身仍完整校验Thread并比对序号。"""
        ...

    async def thread_ids(self) -> list[UUID]: ...

    async def recovery_threads(self) -> tuple[Thread, ...]: ...

    async def list_thread_page(
        self, *, after: UUID | None, archived: bool | None, limit: int
    ) -> tuple[tuple[Thread, ...], bool]: ...

    async def append(
        self,
        thread_id: UUID,
        drafts: Sequence[EventDraft],
        *,
        expected_sequence: int,
    ) -> Thread: ...

    async def fork(
        self,
        source_thread_id: UUID,
        destination_thread_id: UUID,
        draft: EventDraft,
        *,
        expected_source_sequence: int,
    ) -> Thread: ...

    async def events(self, thread_id: UUID, *, after: int = 0) -> list[AgentEvent]: ...

    async def rebuild(self, thread_id: UUID) -> Thread: ...
