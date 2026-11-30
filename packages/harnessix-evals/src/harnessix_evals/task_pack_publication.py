"""Task Pack 的单 Run 认证宿主：复用产品 Owner、原 Key 和公开保护 Scope。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Never
from uuid import UUID

from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.product_config.contracts import SecretReference
from harnessix.product_config.session_key.binding import (
    KEY_LOAD_TIMEOUT_SECONDS,
    open_product_session_binding,
)
from harnessix.product_config.session_key.codec import OwnedSessionKey
from harnessix.product_config.state_backup.files import PrivateStateTree
from harnessix.product_config.state_backup.validation import original_key
from harnessix.product_config.state_owner.owner import ProductStateOwner, product_state_owner
from harnessix.secrets.publication import SecretPublicationScope
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.session.sqlite_history import AuthenticatedThreadHistory
from harnessix.session.store_publication import SessionPublicationBinding
from harnessix.thread.models import Thread
from harnessix_evals.execution_fs import path_present

# 评测 Provider 凭据的 Secret 引用（名称`eval.provider`，版本`1`）。本仓库内没有任何代码使用它。
PROVIDER_SECRET = SecretReference(name="eval.provider", version="1")
# Run 目录下的 Session 数据库文件名；Session 与 Artifact 都存在其中。
SESSION_FILE = "session.sqlite"
# 一次只读认证阶段的绝对期限，单位为秒：从`TaskPackHistoryReadControl.begin`起算，阶段内全部历史
# 读取共用，不随读取进度刷新；超过时以`publication_history_timeout`失败。
HISTORY_READ_TIMEOUT_SECONDS = 120.0
# Run 目录里表示 Session 状态已经开始初始化的路径：数据库及其 WAL、SHM 文件，运行状态、单次报告与
# Session 认证密钥目录。其中任一存在时只加载原密钥，绝不生成替代密钥。
_EXISTING_STATE = (
    SESSION_FILE,
    SESSION_FILE + "-wal",
    SESSION_FILE + "-shm",
    "run-state.json",
    "report.json",
    "session-auth",
)


class _FixtureSecrets:
    """无凭据的低层录制评测不能解析材料；真实 Suite 不使用此空 Scope。"""

    def resolve(self, name: str) -> Never:
        """拒绝解析任何 Secret。

        Args:
            name: 被请求的 Secret 名称。

        Raises:
            KernelError: 总是抛出，错误码`eval_publication_secret_denied`。
        """
        raise KernelError("eval_publication_secret_denied", "离线评测没有可解析的凭据")


def _existing_material(root: Path) -> OwnedSessionKey:
    """从 Run 目录读取原 Session 密钥材料（同步执行，在工作线程里调用）。

    Args:
        root: Run 目录。

    Returns:
        原 Session 密钥材料；调用方负责关闭，关闭时清零密钥。

    Raises:
        KernelError: 目录不可用、密钥缺失或校验失败时抛出，错误码`publication_key_unavailable`；
            已读出的部分材料会先被关闭。其他异常在关闭材料后原样传出。
    """
    material: OwnedSessionKey | None = None
    try:
        with PrivateStateTree(root) as tree:
            material = original_key(tree)
    except (KernelError, OSError):
        if material is not None:
            material.close()
        raise KernelError("publication_key_unavailable", "评测原 Session 密钥不可用") from None
    except BaseException:
        if material is not None:
            material.close()
        raise
    return material


async def _load_existing_material(root: Path) -> OwnedSessionKey:
    """在工作线程里读取原 Session 密钥材料，并保证取消时不泄漏迟到的材料。

    读取在`asyncio.shield`里进行：外层被取消时，工作线程无法被强行终止，所以继续等待这个唯一的任务
    结束；任务成功返回的材料立即关闭（清零），然后再把取消向上传出。

    Args:
        root: Run 目录。

    Returns:
        原 Session 密钥材料；调用方负责关闭。

    Raises:
        KernelError: 读取失败时抛出，错误码`publication_key_unavailable`。
        asyncio.CancelledError: 外层取消时在工作线程结束后传出。
    """
    task = asyncio.create_task(asyncio.to_thread(_existing_material, root))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # 原受托线程不能强杀；结算唯一任务并清零迟到材料，再传播父取消。
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled() and task.exception() is None:
            task.result().close()
        raise


@asynccontextmanager
async def _existing_binding(
    root: Path, scope: SecretPublicationScope
) -> AsyncIterator[SessionPublicationBinding]:
    """加载 Run 目录里的原 Session 密钥，构造并借出 Session 发布绑定；不生成新密钥。

    Args:
        root: Run 目录。
        scope: 公开输出保护 Scope，交给绑定使用。

    Yields:
        由原存储 ID、密钥 ID 与密钥构造的 Session 发布绑定；退出时关闭绑定并清零密钥材料。

    Raises:
        KernelError: 加载超过`KEY_LOAD_TIMEOUT_SECONDS`（5 秒）时为`publication_key_timeout`；
            密钥缺失或校验失败时为`publication_key_unavailable`。
    """
    try:
        async with asyncio.timeout(KEY_LOAD_TIMEOUT_SECONDS):
            material = await _load_existing_material(root)
    except TimeoutError:
        raise KernelError("publication_key_timeout", "评测原 Session 密钥加载超时") from None
    binding: SessionPublicationBinding | None = None
    try:
        binding = SessionPublicationBinding(material.store_id, material.key_id, material.key, scope)
        yield binding
    finally:
        if binding is not None:
            binding.close()
        material.close()


@dataclass(frozen=True, slots=True)
class TaskPackHistoryReadControl:
    """一次只读认证阶段的原取消和绝对期限，不延长任何 Turn 执行预算。

    由`begin`创建；同一阶段的全部 Session 历史读取共用它，读取前后都调用`checkpoint`。实例不可变。

    Attributes:
        cancel: 原取消令牌。
        deadline: 阶段的绝对期限，`time.monotonic()`的秒数。
    """

    cancel: CancelToken
    deadline: float

    @classmethod
    def begin(cls, cancel: CancelToken) -> TaskPackHistoryReadControl:
        """开始一个只读认证阶段，期限为当前单调时钟加 120 秒。

        Args:
            cancel: 原取消令牌，阶段内的检查点会响应它。

        Returns:
            新的阶段控制。
        """
        return cls(cancel, monotonic() + HISTORY_READ_TIMEOUT_SECONDS)

    def checkpoint(self, owner: TaskPackPublicationOwner) -> None:
        """在只读认证阶段的一个检查点核对取消、期限与 Owner 状态。

        Args:
            owner: 当前 Run 的 Owner。

        Raises:
            TurnCancelled: 取消令牌已触发时由令牌抛出。
            KernelError: 已到期限时为`publication_history_timeout`；Owner 的地址、锁或目录身份变化时
                错误码见`TaskPackPublicationOwner.require_ready`。
        """
        self.cancel.checkpoint()
        if monotonic() >= self.deadline:
            raise KernelError("publication_history_timeout", "Session历史认证超时")
        owner.require_ready(owner.run_root)


@dataclass(frozen=True, slots=True)
class TaskPackPublicationOwner:
    """一个 Run 的认证宿主：持有 Run 目录的 Owner 锁、原 Session 密钥绑定与打开的存储。

    仅借用于 Run 上下文，三条执行／恢复路径共用原 Store、Binding 与 Scope。由
    `open_task_pack_publication`创建并只在其`async with`块内有效；块结束后锁、绑定与连接都被释放，
    不能再使用。

    Attributes:
        run_root: Run 目录的固定地址。
        root_owner: 产品状态 Owner，持有 Run 目录外的锁。
        binding: 用原 Session 密钥构造的发布绑定，用于认证 Session 历史。
        scope: 公开输出保护 Scope。
        sessions: Run 目录里`session.sqlite`的 Session 存储。
        artifacts: 与 Session 存储共用数据库的 Artifact 存储。
        private_tree: Run 目录的私有目录句柄，用来核对目录身份（inode）与权限未被替换。
    """

    run_root: Path
    root_owner: ProductStateOwner = field(repr=False)
    binding: SessionPublicationBinding = field(repr=False)
    scope: SecretPublicationScope = field(repr=False)
    sessions: SQLiteSessionStore = field(repr=False)
    artifacts: SQLiteArtifactStore = field(repr=False)
    private_tree: PrivateStateTree = field(repr=False)

    def require_ready(self, run_root: Path) -> None:
        """借用前复核原 Run 地址、根外锁及原 Root inode／权限，不只检查锁存在。

        Args:
            run_root: 调用方要借用的 Run 目录，必须等于`self.run_root`。

        Raises:
            KernelError: 地址不同时为`product_state_owner_invalid`；锁或目录身份、权限变化时错误码由
                产品的`ProductStateOwner.require_ready`与`PrivateStateTree.checkpoint`给出。
        """
        if run_root != self.run_root:
            raise KernelError("product_state_owner_invalid", "评测 Run Owner 归属不匹配")
        self.root_owner.require_ready(run_root)
        self.private_tree.checkpoint()

    async def authenticated_thread_ids(self, control: TaskPackHistoryReadControl) -> list[UUID]:
        """列出 Session 里的全部 Thread ID。

        身份发现也沿原取消与阶段剩余时间结算，不能在扫描期间刷新 TTL：读取前后各做一次检查点，读取
        本身限时为阶段剩余时间。

        Args:
            control: 当前只读认证阶段。

        Returns:
            Session 里的全部 Thread ID。

        Raises:
            KernelError: 超过阶段期限时为`publication_history_timeout`；其余见`checkpoint`。
            TurnCancelled: 取消令牌已触发时抛出。
        """
        control.checkpoint(self)
        try:
            async with asyncio.timeout(max(0.0, control.deadline - monotonic())):
                thread_ids = await control.cancel.run(self.sessions.thread_ids())
        except TimeoutError:
            raise KernelError("publication_history_timeout", "Session历史认证超时") from None
        control.checkpoint(self)
        return thread_ids

    async def authenticated_thread_history(
        self, thread_id: UUID, control: TaskPackHistoryReadControl
    ) -> AuthenticatedThreadHistory:
        """读取并认证一个 Thread 的完整历史。

        原 Owner 贯穿同读验真；只消费正式 carrier，不另拼投影与事件：由 Session 存储按原密钥核对，
        读取期间以阶段的取消、绝对期限与 Owner 复核作为检查点。

        Args:
            thread_id: 要读取的 Thread ID。
            control: 当前只读认证阶段。

        Returns:
            已认证的 Thread 历史。

        Raises:
            KernelError: 超过阶段期限时为`publication_history_timeout`；
                认证失败的错误码由产品 Session 存储给出；Owner 复核失败见`require_ready`。
            TurnCancelled: 取消令牌已触发时抛出。
        """
        control.checkpoint(self)
        history = await self.sessions.authenticated_thread_history(
            thread_id,
            cancel=control.cancel,
            deadline=control.deadline,
            checkpoint=lambda: self.require_ready(self.run_root),
        )
        control.checkpoint(self)
        return history

    async def authenticated_single_thread(
        self, control: TaskPackHistoryReadControl
    ) -> Thread | None:
        """识别 Run 唯一 Thread，并在交付恢复逻辑前完整认证其同读历史。

        Args:
            control: 当前只读认证阶段。

        Returns:
            Session 里没有 Thread 时返回`None`；只有一个时返回认证后的 Thread。

        Raises:
            KernelError: Session 里有多个 Thread 时为`eval_run_projection_invalid`；其余错误码见
                `authenticated_thread_ids`与`authenticated_thread_history`。
        """
        control.checkpoint(self)
        thread_ids = await self.authenticated_thread_ids(control)
        if len(thread_ids) > 1:
            raise KernelError("eval_run_projection_invalid", "Task Pack Session包含多个Thread")
        control.checkpoint(self)
        if not thread_ids:
            return None
        return (await self.authenticated_thread_history(thread_ids[0], control)).thread


def _retain_session_file(files: ExitStack, tree: PrivateStateTree) -> None:
    """经私有目录句柄打开`session.sqlite`并在`files`的生命周期内持有它。

    持有原文件句柄使链接或替换数据库文件可被发现（Windows 上只取元数据句柄）。仅转换取得原叶句柄的
    系统错误，不把下游业务 OSError 误报为认证失败。

    Args:
        files: 持有句柄的`ExitStack`，退出时关闭句柄。
        tree: Run 目录的私有目录句柄。

    Raises:
        KernelError: 打开失败时抛出，错误码`eval_publication_session_invalid`。
    """
    try:
        files.enter_context(tree.open_file(SESSION_FILE, metadata_only=os.name == "nt"))
    except OSError:
        raise KernelError("eval_publication_session_invalid", "评测原 Session 文件无效") from None


@asynccontextmanager
async def open_task_pack_publication(
    run_root: Path,
    publication_scope: SecretPublicationScope | None = None,
    *,
    existing_only: bool = False,
    root_owner: ProductStateOwner | None = None,
    history_read: TaskPackHistoryReadControl | None = None,
) -> AsyncIterator[TaskPackPublicationOwner]:
    """为一个 Run 打开认证宿主：取得 Owner、绑定原 Session 密钥并打开存储。

    恢复只读原 Key；缺材料、旧 MAC 缺失或验证失败均不得退回初始化。

    流程：
    1. 未提供 Scope 时使用不含任何密钥的空 Scope；未提供 Owner 时取得 Run 目录的产品状态 Owner；
       固定 Run 目录的私有目录句柄；
    2. `existing_only`为真且没有`session.sqlite`时拒绝；
    3. `existing_only`为真或已有任一 Session 状态（见`_EXISTING_STATE`）时只加载原密钥，否则创建新的
       Session 绑定；
    4. 数据库存在时持有其原文件句柄，并以不写入的正式读取方式认证 Thread ID 列表；数据库不存在而
       WAL、SHM、运行状态或报告存在时拒绝；
    5. 数据库不存在时初始化新存储并持有其文件句柄；
    6. 复核 Owner 后借出；块结束时再复核一次。

    Args:
        run_root: Run 目录。
        publication_scope: 公开输出保护 Scope；为`None`时使用不含任何密钥的空 Scope。
        existing_only: 为真时只允许打开已有的 Session（重新装载已完成的 Run）。
        root_owner: 调用方已取得的产品状态 Owner；为`None`时在这里取得并在退出时释放。
        history_read: 只读认证阶段；为`None`时第 4 步不限期限地读取 Thread ID 列表。

    Yields:
        Run 的认证宿主，只在`async with`块内有效。

    Raises:
        KernelError: 目录已有活跃宿主时为`product_state_busy`；缺少 Session 或 Session 不完整时为
            `eval_publication_session_missing`；数据库文件无效时
            为`eval_publication_session_invalid`；原密钥不可用或加载超时时
            为`publication_key_unavailable`或`publication_key_timeout`；
            认证超时时为`publication_history_timeout`；Owner 复核失败时
            为`product_state_owner_invalid`或产品状态相关错误码。
    """
    with ExitStack() as resources:
        scope = publication_scope
        if scope is None:
            scope = resources.enter_context(SecretPublicationScope((), _FixtureSecrets()))
        if root_owner is None:
            root_owner = resources.enter_context(product_state_owner(run_root))
        root_owner.require_ready(run_root)
        private_tree = resources.enter_context(PrivateStateTree(run_root))
        if existing_only and not path_present(run_root / SESSION_FILE):
            raise KernelError("eval_publication_session_missing", "评测原 Session 不存在")
        # 认证目录本身也表示已开始初始化；不能因 key.v1 丢失而生成替代身份。
        existing = existing_only or any(path_present(run_root / name) for name in _EXISTING_STATE)
        binding_context = (
            _existing_binding(run_root, scope)
            if existing
            else open_product_session_binding(run_root, scope)
        )
        async with binding_context as binding:
            private_tree.checkpoint()
            with ExitStack() as files:
                present = path_present(run_root / SESSION_FILE)
                if present:
                    # 固定原叶 FD／Handle，拒绝链接及文件替换；退出时再次验证原对象。
                    _retain_session_file(files, private_tree)
                sessions = SQLiteSessionStore(run_root / SESSION_FILE, publication=binding)
                artifacts = SQLiteArtifactStore(sessions, public_output_protection=scope)
                owner = TaskPackPublicationOwner(
                    run_root, root_owner, binding, scope, sessions, artifacts, private_tree
                )
                if present:
                    # 恢复先走 enroll=False 的正式 Reader；空旧库也不能补签 Header。
                    if history_read is None:
                        await sessions.thread_ids()
                    else:
                        await owner.authenticated_thread_ids(history_read)
                elif any(path_present(run_root / name) for name in _EXISTING_STATE[1:5]):
                    raise KernelError("eval_publication_session_missing", "评测原 Session 不完整")
                private_tree.checkpoint()
                if not present:
                    # 已有库只读认证，不为完成恢复执行迁移、写 Header 或切换 WAL。
                    await sessions.initialize()
                    _retain_session_file(files, private_tree)
                private_tree.checkpoint()
                owner.require_ready(run_root)
                yield owner
                owner.require_ready(run_root)
