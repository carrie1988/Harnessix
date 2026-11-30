"""客户端恢复元数据的单写者存储与领域变更。

`ClientStateStore`持有状态目录的排他锁，每次读取都重读磁盘并完整校验，每次变更都是“读出、
修改、原子写回”。文件安全与原子写入在`state_file`，状态合同与摘要在`contracts`。
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from harnessix.product_ui.contracts import (
    MAX_CLIENT_THREAD_CURSORS,
    MAX_SAFE_JSON_INTEGER,
    ClientCommandAllocation,
    ClientStateV1,
    ClientThreadCursor,
    command_request_id,
    evolve_client_state,
    new_client_state,
    workspace_identity_fingerprint,
)
from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.state_file import (
    open_state_lock,
    prepare_private_directory,
    read_state_file,
    write_state_file,
)


def _allocate_command(state: ClientStateV1) -> tuple[ClientStateV1, ClientCommandAllocation]:
    """取出下一个命令序号并把状态里的序号加一；返回新状态与这次分配的结果。

    Args:
        state: 刚从磁盘读出的状态。

    Returns:
        （新状态，分配结果）；分配结果的`state_revision`是新状态的Revision。

    Raises:
        ProductUIError: `client_command_exhausted`——序号已到`MAX_SAFE_JSON_INTEGER`。
        ValueError: 状态Revision已耗尽（`_mutate`把它转为`client_state_invalid`）。
    """
    if state.next_command_sequence >= MAX_SAFE_JSON_INTEGER:
        raise ProductUIError("client_command_exhausted", "客户端命令序列已耗尽")
    sequence = state.next_command_sequence
    updated = evolve_client_state(state, next_command_sequence=sequence + 1)
    return updated, ClientCommandAllocation(
        request_id=command_request_id(state.client_instance_id, sequence),
        sequence=sequence,
        state_revision=updated.state_revision,
    )


def _advance_cursor(state: ClientStateV1, thread_id: UUID, cursor: int) -> ClientStateV1:
    """把某个Thread的游标推进到`cursor`；不大于已有值时状态不变。游标条数超过上限时报错。

    Args:
        state: 刚从磁盘读出的状态。
        thread_id: 要推进游标的Thread。
        cursor: 新的已确认游标。

    Returns:
        游标按Thread ID文本排序的新状态；`cursor`不大于已记录的值时原样返回`state`。

    Raises:
        ProductUIError: `client_state_limit`——要新增一个Thread而记录数已达
            `MAX_CLIENT_THREAD_CURSORS`；不自动驱逐旧记录。
    """
    if cursor <= state.cursor_for(thread_id):
        return state
    by_thread = {item.thread_id: item.cursor for item in state.thread_cursors}
    if thread_id not in by_thread and len(by_thread) >= MAX_CLIENT_THREAD_CURSORS:
        raise ProductUIError("client_state_limit", "Thread Cursor数量超过上限")
    by_thread[thread_id] = cursor
    cursors = tuple(
        ClientThreadCursor(thread_id=identity, cursor=value)
        for identity, value in sorted(by_thread.items(), key=lambda item: str(item[0]))
    )
    return evolve_client_state(state, thread_cursors=cursors)


class ClientStateStore:
    """持有状态目录排他锁，并在每次变更前重读磁盘事实。

    生命周期：构造时准备私有目录、取得排他锁，并读取已有状态或写入初始状态；`close()`（或退出
    `with`块）释放锁。同一状态目录同一时刻只能有一个实例，第二个以`client_state_busy`失败。

    持久化：内存里不缓存状态。每次读取都重新读盘并完整校验，每次变更是“读出、修改、原子写回”，
    写盘成功之后才返回。实例内的操作由一把可重入锁串行，可以从多个线程调用。
    """

    def __init__(self, state_directory: str | Path, *, workspace_identity: str) -> None:
        """打开（必要时创建）一个工作区的客户端状态。

        流程：
        1. 计算工作区身份指纹；
        2. 准备私有状态目录（缺失的各级按0700创建，已有的必须是当前用户的0700目录）；
        3. 以非阻塞方式取得`.client-state.lock`的排他锁，直到`close`才释放；
        4. 状态文件已存在（含符号链接）时读出并校验；不存在时原子写入初始状态。
        第2～4步任何失败都先释放已取得的锁、把实例记为已关闭，再把异常抛出。

        Args:
            state_directory: 状态目录。
            workspace_identity: 工作区身份（规范化后的路径文本）；已有的状态必须属于它。

        Raises:
            ProductUIError: `client_state_workspace_invalid`——身份不合法；`client_state_busy`——
                另一个实例正在使用这个目录；以及读取已有状态时的错误（见`read_state_file`）。
                失败时不留下已取得的锁。
        """
        # 1. 工作区身份指纹。
        try:
            fingerprint = workspace_identity_fingerprint(workspace_identity)
        except (TypeError, UnicodeError, ValueError):
            raise ProductUIError("client_state_workspace_invalid", "Workspace身份无效") from None
        self._root = Path(state_directory).absolute()
        self._state_path = self._root / "client-state.json"
        # 排他锁文件的描述符；持有期间其他进程打不开同一状态目录。None表示没有持有。
        self._lock_descriptor: int | None = None
        self._workspace_fingerprint = fingerprint
        # 为真表示已关闭：此后的读写以`client_state_closed`失败。
        self._closed = False
        # 串行同一实例内（可能来自多个线程）的读写；可重入。
        self._mutex = threading.RLock()
        # 2～4. 目录、锁与初始状态；失败时不留下锁。
        try:
            prepare_private_directory(self._root)
            self._lock_descriptor = open_state_lock(self._root / ".client-state.lock")
            if self._state_path.exists() or self._state_path.is_symlink():
                self._read()
            else:
                write_state_file(self._root, self._state_path, new_client_state(fingerprint))
        except BaseException:
            self._release_lock()
            self._closed = True
            raise

    def _read(self) -> ClientStateV1:
        """从磁盘读出并完整校验状态文件，确认它属于本工作区。

        Returns:
            校验通过的状态。

        Raises:
            ProductUIError: 见`state_file.read_state_file`（如`client_state_corrupt`、
                `client_state_workspace_mismatch`）。
        """
        return read_state_file(self._state_path, self._workspace_fingerprint)

    def _require_open(self) -> None:
        """确认实例还没有关闭。

        Raises:
            ProductUIError: `client_state_closed`——已经关闭。
        """
        if self._closed:
            raise ProductUIError("client_state_closed", "客户端状态存储已关闭")

    def state(self) -> ClientStateV1:
        """从磁盘重新读取并校验当前状态。

        Returns:
            当前状态；不使用内存缓存，外部改动会被发现。

        Raises:
            ProductUIError: `client_state_closed`，以及读取校验的错误。
        """
        with self._mutex:
            self._require_open()
            return self._read()

    def _mutate(self, operation: Callable[[ClientStateV1], ClientStateV1]) -> ClientStateV1:
        """读出磁盘上的状态、应用变更，有变化才原子写回；返回变更后的状态。

        Args:
            operation: 纯函数，从当前状态算出新状态；返回同一状态表示没有变化（不写盘、
                Revision不增加）。

        Returns:
            变更后的状态（没有变化时就是读出的状态）。

        Raises:
            ProductUIError: `client_state_closed`；`operation`抛出的`ProductUIError`原样上抛；
                `operation`抛出`TypeError`或`ValueError`时为`client_state_invalid`；以及读写
                状态文件的错误（如`client_state_write_failed`）。
        """
        with self._mutex:
            self._require_open()
            current = self._read()
            try:
                updated = operation(current)
            except ProductUIError:
                raise
            except (TypeError, ValueError):
                raise ProductUIError("client_state_invalid", "客户端状态变更不符合合同") from None
            if updated != current:
                write_state_file(self._root, self._state_path, updated)
            return updated

    def allocate_command_id(self) -> ClientCommandAllocation:
        """分配下一个命令身份。

        序号加一并写盘之后才返回，所以同一个request_id不会发给两条命令，进程中途退出也不会重复使用。

        Returns:
            这次分配的Request ID、序号与写盘后的Revision。

        Raises:
            ProductUIError: `client_command_exhausted`——命令序号用尽；以及读写状态的错误。
        """
        allocation: ClientCommandAllocation | None = None

        def allocate(state: ClientStateV1) -> ClientStateV1:
            """在读出的状态上分配序号，并把分配结果留在外层变量里。

            Args:
                state: 刚从磁盘读出的状态。

            Returns:
                序号加一后的新状态。
            """
            nonlocal allocation
            updated, allocation = _allocate_command(state)
            return updated

        self._mutate(allocate)
        assert allocation is not None
        return allocation

    def select_thread(self, thread_id: UUID | None) -> ClientStateV1:
        """记下当前选中的Thread，传`None`清除；没有变化时不写盘。

        Args:
            thread_id: 选中的Thread；None表示清除选择。

        Returns:
            变更后的状态。

        Raises:
            ProductUIError: `client_state_invalid`——`thread_id`既不是UUID也不是None；以及读写
                状态的错误。
        """
        if thread_id is not None and not isinstance(thread_id, UUID):
            raise ProductUIError("client_state_invalid", "Thread ID无效")
        return self._mutate(
            lambda state: (
                state
                if state.selected_thread_id == thread_id
                else evolve_client_state(state, selected_thread_id=thread_id)
            )
        )

    def advance_cursor(self, thread_id: UUID, cursor: int) -> ClientStateV1:
        """把Thread的已确认游标推进到`cursor`；游标只进不退，不大于已记录的值时不写盘。

        Args:
            thread_id: 要推进游标的Thread。
            cursor: 新的已确认游标，不小于0的整数（不接受布尔值）。

        Returns:
            变更后的状态。

        Raises:
            ProductUIError: `client_state_invalid`——参数不合法；`client_state_limit`——记录的Thread数
                超过`MAX_CLIENT_THREAD_CURSORS`。
        """
        if not isinstance(thread_id, UUID) or type(cursor) is not int or cursor < 0:
            raise ProductUIError("client_state_invalid", "Thread Cursor无效")
        return self._mutate(lambda state: _advance_cursor(state, thread_id, cursor))

    def forget_thread_cursor(self, thread_id: UUID) -> ClientStateV1:
        """删除某个Thread的游标记录；本来就没有时不写盘。

        调用方必须先确认这个Thread已经归档；本方法不判断归档资格。

        Args:
            thread_id: 要删除记录的Thread。

        Returns:
            变更后的状态。

        Raises:
            ProductUIError: `client_state_invalid`——`thread_id`不是UUID；以及读写状态的错误。
        """
        if not isinstance(thread_id, UUID):
            raise ProductUIError("client_state_invalid", "Thread ID无效")

        def forget(state: ClientStateV1) -> ClientStateV1:
            """从读出的状态里去掉这个Thread的游标。

            Args:
                state: 刚从磁盘读出的状态。

            Returns:
                新状态；本来就没有记录时原样返回`state`。
            """
            cursors = tuple(item for item in state.thread_cursors if item.thread_id != thread_id)
            return (
                state
                if cursors == state.thread_cursors
                else evolve_client_state(state, thread_cursors=cursors)
            )

        return self._mutate(forget)

    def set_clean_shutdown(self, clean: bool) -> ClientStateV1:
        """记录是否正常关闭；没有变化时不写盘。

        Session建立连接时写False、正常关闭时写True；它只用于诊断，不用来推断领域命令的结果。

        Args:
            clean: 是否正常关闭；必须是严格的布尔值。

        Returns:
            变更后的状态。

        Raises:
            ProductUIError: `client_state_invalid`——`clean`不是布尔值；以及读写状态的错误。
        """
        if type(clean) is not bool:
            raise ProductUIError("client_state_invalid", "安全关闭标志无效")
        return self._mutate(
            lambda state: (
                state
                if state.clean_shutdown == clean
                else evolve_client_state(state, clean_shutdown=clean)
            )
        )

    def _release_lock(self) -> None:
        """关闭排他锁的描述符（即释放锁）；没有持有时什么也不做。关闭失败时描述符同样记为已释放。"""
        if self._lock_descriptor is not None:
            try:
                os.close(self._lock_descriptor)
            finally:
                self._lock_descriptor = None

    def close(self) -> None:
        """释放状态目录的排他锁；之后的读写都以`client_state_closed`失败。可以重复调用。"""
        with self._mutex:
            if not self._closed:
                self._release_lock()
                self._closed = True

    def __enter__(self) -> ClientStateStore:
        """进入`with`块：返回存储本身；已关闭时抛出`client_state_closed`。"""
        self._require_open()
        return self

    def __exit__(self, *_: object) -> None:
        """离开`with`块时关闭存储并释放锁；不吞掉块内的异常。"""
        self.close()
