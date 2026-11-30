"""Session事件存储：定义依赖倒置端口，不提供具体基础设施实现。"""

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from typing import Protocol
from uuid import UUID

from harnessix.session.append_signal import AppendSignal
from harnessix.thread.models import AgentEvent, EventDraft, Thread


class SessionStore(Protocol):
    """按Thread保存只追加的事件日志及其聚合投影（`Thread`）的存储端口。

    Kernel与各读取方只依赖本端口；SQLite实现见`session/sqlite.py`。实现必须保证：

    - 事件只追加、不修改；每个Thread的序号从1起连续。
    - 追加以调用方给出的期望序号做CAS，事件与投影在同一事务内提交，写方法返回即已持久。
    - 读方法只交付与事件日志核对一致的投影；不一致时抛出`KernelError`，不返回部分结果。

    Attributes:
        appends: 追加提交后的进程内提示，订阅者据此尽快重读；不是事实来源。
    """

    appends: AppendSignal

    async def initialize(self) -> None:
        """建立或升级存储结构并核对它确属本存储；可重复调用，其余方法须在它成功之后使用。

        Raises:
            KernelError: 存储属于其他应用、结构版本高于本程序、已应用的迁移被改动、
                存储损坏或不可用时的错误码（SQLite实现见`SQLiteSessionStore.initialize`）。
        """
        ...

    def runtime_owner(self) -> AbstractAsyncContextManager[None]:
        """返回“本存储唯一Runtime宿主”的占有上下文。

        进入时取得宿主身份，退出时释放；已有其他宿主时进入即以`KernelError`（`runtime_busy`）失败。
        它防止两个宿主同时恢复和推进同一批活跃Turn，不限制普通读写连接。

        Returns:
            异步上下文管理器；只在上下文期间持有宿主身份。
        """
        ...

    async def get_thread(self, thread_id: UUID) -> Thread:
        """返回Thread当前已提交的投影。

        Args:
            thread_id: 要读取的Thread。

        Returns:
            与事件日志核对一致的投影。

        Raises:
            KernelError: `thread_not_found`；投影或事件日志损坏、不一致时为相应的存储错误码。
        """
        ...

    async def committed_sequence(self, thread_id: UUID) -> int:
        """返回Thread已提交的最新序号，只作追加的期望序号；追加自身仍完整校验Thread并比对序号。

        Args:
            thread_id: 要读取的Thread。

        Returns:
            最新序号；实现可以不核对投影直接读出记录的序号。

        Raises:
            KernelError: `thread_not_found`及存储错误码。
        """
        ...

    async def thread_ids(self) -> list[UUID]:
        """返回存储中有事件或投影的全部Thread身份，按身份升序。

        Returns:
            全部Thread身份；存储为空时为空列表。
        """
        ...

    async def recovery_threads(self) -> tuple[Thread, ...]:
        """在一次读取中校验全部Thread，返回仍有活跃Turn、需要宿主启动时恢复的那些。

        Returns:
            有活跃Turn的Thread投影；任何一个Thread校验失败时整体抛出`KernelError`，不返回部分结果。
        """
        ...

    async def list_thread_page(
        self, *, after: UUID | None, archived: bool | None, limit: int
    ) -> tuple[tuple[Thread, ...], bool]:
        """按Thread标识升序返回一页投影。

        Args:
            after: 上一页最后一个Thread的标识；`None`从头开始。
            archived: `True`只要已归档的，`False`只要未归档的，`None`不筛选。
            limit: 本页最多返回的Thread数。

        Returns:
            本页的Thread，以及其后是否还有更多。
        """
        ...

    async def append(
        self,
        thread_id: UUID,
        drafts: Sequence[EventDraft],
        *,
        expected_sequence: int,
    ) -> Thread:
        """把一批事件原子地追加到Thread末尾，返回追加后的投影。

        整批要么全部提交、要么全不提交；返回时事件与投影已经持久。以相同的事件ID和内容重复提交同一批
        是幂等的：不再写入，返回当前投影。创建Fork的事件必须走`fork`。

        Args:
            thread_id: 目标Thread；序号为0时这批事件创建它。
            drafts: 待追加的事件，至少一个，事件ID互不相同。
            expected_sequence: 调用方读到的最新序号；与存储不符即拒绝，由调用方重读后重试。

        Returns:
            追加后的投影；幂等重放时是当前投影。

        Raises:
            KernelError: `sequence_conflict`（Thread已被他人推进）、
                `event_conflict`（事件ID已绑定其他内容，或只有部分事件已存在）、`invalid_batch`，
                以及归约拒绝该事件时的错误码。
        """
        ...

    async def fork(
        self,
        source_thread_id: UUID,
        destination_thread_id: UUID,
        draft: EventDraft,
        *,
        expected_source_sequence: int,
    ) -> Thread:
        """以来源Thread在期望序号处的状态创建新Thread，返回新Thread的投影。

        校验来源与写入新Thread的首个事件在同一事务内完成，因此Fork快照不会建立在已经变化的来源之上。
        以同一创建事件重复调用是幂等的。

        Args:
            source_thread_id: 被Fork的Thread。
            destination_thread_id: 新Thread的身份，不得与来源相同。
            draft: 新Thread的创建事件，载荷为`ThreadForked`且不属于任何Turn。
            expected_source_sequence: 生成Fork快照时读到的来源序号。

        Returns:
            新Thread的投影。

        Raises:
            KernelError: `thread_fork_invalid`、`thread_not_found`（来源不存在）、
                `sequence_conflict`（来源已更新）、`event_conflict`。
        """
        ...

    async def events(self, thread_id: UUID, *, after: int = 0) -> list[AgentEvent]:
        """返回Thread中序号大于`after`的事件，按序号升序。

        Args:
            thread_id: 要读取的Thread。
            after: 只返回序号大于它的事件，不能为负；0表示全部。

        Returns:
            事件列表；Thread不存在时为空列表。

        Raises:
            KernelError: `invalid_cursor`（`after`为负）及事件损坏、认证不成立时的错误码。
        """
        ...

    async def rebuild(self, thread_id: UUID) -> Thread:
        """从事件日志重放出Thread并覆盖写回它的投影，返回重建结果；用于修复缺失或损坏的投影。

        Args:
            thread_id: 要重建投影的Thread。

        Returns:
            重放得到并已写回的投影。

        Raises:
            KernelError: 事件损坏、Fork来源链无效或重放失败时的错误码。
        """
        ...
