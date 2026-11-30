"""停机完整产品备份与只读验真；根外本机回执授权原备份，不接收自签包替代原来源。"""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import Literal, cast
from uuid import uuid4

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.file_lock import acquire_exclusive_file_lock
from harnessix.product_config.state_backup.contracts import (
    DATABASES,
    MAX_BACKUP_MANIFEST_BYTES,
    MAX_STATE_BYTES,
    MAX_STATE_FILE_BYTES,
    PROCESS_DATABASE,
    ProductStateBackupManifest,
    ProductStateBackupReceipt,
    ProductStateFile,
    ephemeral_state_file,
    state_directory_allowed,
    state_file_kind,
)
from harnessix.product_config.state_backup.files import (
    PrivateStateTree,
    absolute_address,
    copy_file,
    create_private_tree,
    file_digest,
    file_revisions,
    publish_tree,
    read_small,
    write_new,
)
from harnessix.product_config.state_backup.validation import (
    original_key,
    require_backup_outside_workspaces,
    validate_product_state,
)
from harnessix.product_config.state_owner.owner import (
    ProductStateOwner,
    product_state_owner,
    state_owner_anchor,
)
from harnessix.session.maintenance_io import MaintenanceIOControl, run_maintenance_io


@contextmanager
def _backup_errors() -> Iterator[None]:
    """把未归类的IO、SQLite与校验异常收敛为`product_backup_invalid`；`KernelError`原样通过。"""
    try:
        yield
    except KernelError:
        raise
    except (OSError, sqlite3.Error, ValidationError, ValueError, RuntimeError):
        raise KernelError(
            "product_backup_invalid", "产品备份操作失败，未获得完整可信备份"
        ) from None


def _paths(source: PrivateStateTree, control: MaintenanceIOControl) -> tuple[str, ...]:
    """列出状态树里要备份的受管文件（WAL、锁等临时文件除外），并核对容量与必备数据库。

    树里出现不属于受管集合的文件时失败，不会被悄悄跳过。
    """
    managed = []
    total = 0
    for path in source.files(
        control, directories=state_directory_allowed, transient=ephemeral_state_file
    ):
        if ephemeral_state_file(path):
            continue
        state_file_kind(path)
        with source.open_file(path) as descriptor:
            size = os.fstat(descriptor).st_size
        total += size
        if size > MAX_STATE_FILE_BYTES or total > MAX_STATE_BYTES:
            raise KernelError("product_backup_limit", "产品备份超过容量上限")
        managed.append(path)
    if not set(DATABASES) <= set(managed):
        raise KernelError("product_backup_layout_invalid", "产品备份缺少完整受管数据库")
    return tuple(managed)


@contextmanager
def _quiet_databases(
    tree: PrivateStateTree,
    paths: tuple[str, ...],
    control: MaintenanceIOControl,
    *,
    tolerate_corrupt: bool = False,
) -> Iterator[None]:
    """同时持有所有库的保留写锁；不提交业务变更、不推进Fence或清理UNKNOWN。"""
    with ExitStack() as resources:
        for lock in ("sessions.db.runtime.lock", "action-audit.db.runtime.lock"):
            if not os.path.lexists(tree.path / lock):
                write_new(tree, lock, b"\0")
            descriptor = resources.enter_context(tree.open_file(lock, writable=True))
            os.lseek(descriptor, 0, os.SEEK_SET)
            acquire_exclusive_file_lock(descriptor)
        for path in paths:
            if path not in (*DATABASES, PROCESS_DATABASE):
                continue
            control.checkpoint()
            database = resources.enter_context(
                closing(
                    sqlite3.connect(
                        (tree.path / path).as_uri() + "?mode=rw",
                        uri=True,
                        timeout=0.1,
                    )
                )
            )
            database.set_progress_handler(control.interrupt, 1000)
            try:
                database.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if getattr(error, "sqlite_errorcode", 0) & 0xFF in {
                    sqlite3.SQLITE_BUSY,
                    sqlite3.SQLITE_LOCKED,
                }:
                    raise KernelError(
                        "product_backup_not_quiet", "产品数据库仍有活跃写入者"
                    ) from None
                raise
            except sqlite3.DatabaseError as error:
                if tolerate_corrupt and getattr(error, "sqlite_errorcode", 0) & 0xFF in {
                    sqlite3.SQLITE_CORRUPT,
                    sqlite3.SQLITE_NOTADB,
                }:
                    continue
                raise
        yield
        control.checkpoint()


def _copy_database(
    source: PrivateStateTree,
    target: PrivateStateTree,
    path: str,
    control: MaintenanceIOControl,
) -> None:
    """用SQLite Backup把一个数据库复制成目标树里的新文件。

    副本切到DELETE日志模式后落盘，因此是不带WAL的单个文件；页数折算的大小超过单文件上限
    时以`product_backup_limit`中止。
    """
    with source.open_file(path):
        with target.open_file(path, create=True) as descriptor:
            os.fsync(descriptor)
        with (
            closing(
                sqlite3.connect((source.path / path).as_uri() + "?mode=ro", uri=True, timeout=0.1)
            ) as reader,
            closing(sqlite3.connect(target.path / path, timeout=0.1)) as writer,
        ):
            page_size = reader.execute("PRAGMA page_size").fetchone()[0]

            def progress(status: int, remaining: int, total: int) -> None:
                control.checkpoint()
                if total * page_size > MAX_STATE_FILE_BYTES:
                    raise KernelError("product_backup_limit", "产品备份数据库超过容量上限")

            reader.backup(writer, pages=128, progress=progress, sleep=0.01)
            writer.execute("PRAGMA journal_mode=DELETE")
            writer.commit()
        # Windows的FlushFileBuffers需要可写Handle；只读CRT FD上的fsync会返回EBADF。
        # SQLite读写连接已关闭，再独占原私有文件，不扩大读端口写权限。
        with target.open_file(path, writable=os.name == "nt") as descriptor:
            os.fsync(descriptor)


def _manifest(
    target: PrivateStateTree,
    paths: tuple[str, ...],
    control: MaintenanceIOControl,
) -> ProductStateBackupManifest:
    """先在副本上做完整的只读核验，再逐个文件计算大小与摘要，生成带新`backup_id`的清单。"""
    store_id, key_id = validate_product_state(target, paths, control)
    entries = []
    for path in paths:
        size, digest = file_digest(target, path, control)
        entries.append(
            ProductStateFile(path=path, kind=state_file_kind(path), size_bytes=size, sha256=digest)
        )
    return ProductStateBackupManifest(
        backup_id=uuid4(),
        created_at=utc_now(),
        platform=cast(Literal["posix", "nt"], os.name),
        store_id=store_id,
        key_id=key_id,
        files=tuple(entries),
    )


def _destination(owner: ProductStateOwner, destination: Path) -> Path:
    """规范备份目标的地址，并要求它尚不存在、与状态目录和锚点互不包含。"""
    target = absolute_address(destination)
    root, anchor = owner.state_root, state_owner_anchor(owner.state_root)
    if any(target.is_relative_to(path) or path.is_relative_to(target) for path in (root, anchor)):
        raise KernelError("product_backup_overlap", "备份目录不能与产品状态或信任锚点重叠")
    if os.path.lexists(target):
        raise KernelError("product_backup_exists", "备份目标已经存在，禁止覆盖")
    return target


def _backup(
    owner: ProductStateOwner,
    destination: Path,
    control: MaintenanceIOControl,
    fault: Callable[[str], None],
) -> ProductStateBackupManifest:
    """`backup_product_state`的同步主体，在维护IO线程里运行。

    副本先建在目标同级的临时目录里；只有核验通过、回执落盘之后才改名为目标。

    步骤：
    1. 在目标同级新建私有临时目录，其下建`state`；
    2. 列出状态树的文件清单，在数据库静默期间核对目标不在任何工作区内、记下每个文件的修订，
       触发故障点`backup.after_quiet`；
    3. 逐个复制文件（数据库按数据库方式复制），每个文件之后触发`backup.after_copy:<路径>`；
    4. 确认复制期间状态清单与原文件都没有变化（`_require_unchanged_state`），生成清单并写入
       `manifest.json`；
    5. 把回执写入状态Owner锚点目录，触发`backup.after_receipt`；
    6. 把临时目录不可覆盖地改名为目标，触发`backup.after_publish`。
    第 6 步完成之前失败时，只要临时目录仍在原位置（目录身份不变），就删除它和已写的回执；临时目录
    已不在原位置时（改名可能已经提交）什么都不删，回执留作只读验真。
    """
    owner.require(owner.state_root)
    target = _destination(owner, destination)
    temporary = target.with_name(f".{target.name}.backup-{uuid4()}")
    create_private_tree(temporary)
    temporary_identity = temporary.stat().st_dev, temporary.stat().st_ino
    receipt_name: str | None = None
    published = False
    try:
        with PrivateStateTree(temporary) as bundle, PrivateStateTree(owner.state_root) as source:
            bundle.directory("state")
            with PrivateStateTree(temporary / "state") as copied:
                copied.directory("workspace-transactions/blobs")
                paths = _paths(source, control)
                with _quiet_databases(source, paths, control):
                    require_backup_outside_workspaces(source, target, control)
                    revisions = file_revisions(source, paths, control)
                    fault("backup.after_quiet")
                    _copy_state_files(owner, source, copied, paths, control, fault)
                    _require_unchanged_state(source, copied, paths, revisions, control)
                    manifest = _manifest(copied, paths, control)
                body = manifest.model_dump_json(warnings="error").encode()
                if len(body) > MAX_BACKUP_MANIFEST_BYTES:
                    raise KernelError("product_backup_limit", "产品备份清单超过容量上限")
                write_new(bundle, "manifest.json", body)
        control.checkpoint()
        owner.require(owner.state_root)
        receipt = _backup_receipt(manifest, body)
        with PrivateStateTree(state_owner_anchor(owner.state_root)) as anchor:
            name = f"backup-{manifest.backup_id}.json"
            write_new(anchor, name, receipt.model_dump_json(warnings="error").encode())
            receipt_name = name
        # 已完整验真的本机回执先耐久，再不可覆盖发布目录；这段提交不再中途取消。
        fault("backup.after_receipt")
        publish_tree(temporary, target)
        published = True
        fault("backup.after_publish")
        return manifest
    finally:
        if not published:
            _cleanup_unpublished_candidate(owner, temporary, temporary_identity, receipt_name)


def _copy_state_files(
    owner: ProductStateOwner,
    source: PrivateStateTree,
    copied: PrivateStateTree,
    paths: tuple[str, ...],
    control: MaintenanceIOControl,
    fault: Callable[[str], None],
) -> None:
    """按清单顺序逐个复制文件；每个文件前检查取消并复核状态Owner，之后触发故障点。

    数据库文件按数据库方式复制（`_copy_database`），其余文件按字节复制（`copy_file`）。
    """
    for path in paths:
        control.checkpoint()
        owner.require(owner.state_root)
        if state_file_kind(path) == "database":
            _copy_database(source, copied, path, control)
        else:
            copy_file(source, copied, path, control)
        fault("backup.after_copy:" + path)


def _require_unchanged_state(
    source: PrivateStateTree,
    copied: PrivateStateTree,
    paths: tuple[str, ...],
    revisions: dict[str, tuple[int, ...]],
    control: MaintenanceIOControl,
) -> None:
    """要求复制期间状态没有变化：原状态树与副本的文件清单都还是`paths`，原文件的修订也没变。

    Raises:
        KernelError: `product_backup_changed`，清单或某个原文件在备份期间发生了变化。
    """
    if paths != _paths(source, control) or paths != copied.files(
        control, directories=state_directory_allowed
    ):
        raise KernelError("product_backup_changed", "产品状态清单在备份期间发生变化")
    if revisions != file_revisions(source, paths, control):
        raise KernelError("product_backup_changed", "产品原文件在备份期间发生变化")


def _backup_receipt(manifest: ProductStateBackupManifest, body: bytes) -> ProductStateBackupReceipt:
    """构造备份回执：备份标识、清单正文`body`的SHA-256、Store与密钥标识。"""
    return ProductStateBackupReceipt(
        backup_id=manifest.backup_id,
        manifest_sha256=hashlib.sha256(body).hexdigest(),
        store_id=manifest.store_id,
        key_id=manifest.key_id,
    )


def _cleanup_unpublished_candidate(
    owner: ProductStateOwner,
    temporary: Path,
    identity: tuple[int, int],
    receipt_name: str | None,
) -> None:
    """只有原候选仍在原地址时才能清理；发布确认丢失不得反向撤销原可信回执。"""
    try:
        info = temporary.lstat()
    except FileNotFoundError:
        # Rename可能已提交但fsync或确认返回失败，保留回执供完整只读验真。
        return
    if (info.st_dev, info.st_ino) != identity:
        return
    if receipt_name is not None:
        (state_owner_anchor(owner.state_root) / receipt_name).unlink(missing_ok=True)
    shutil.rmtree(temporary)


def _verify_current_key(owner: ProductStateOwner, candidate: PrivateStateTree) -> None:
    """当前状态目录存在时，要求候选树里的密钥与它的密钥完全相同（身份与密钥字节）。

    状态目录已不存在时不比较。两份密钥用完即清零。
    """
    if not owner.state_root.exists():
        return
    with PrivateStateTree(owner.state_root) as current:
        with ExitStack() as resources:
            first = original_key(current)
            resources.callback(first.close)
            second = original_key(candidate)
            resources.callback(second.close)
            if (
                first.store_id != second.store_id
                or first.key_id != second.key_id
                or not hmac.compare_digest(first.key, second.key)
            ):
                raise KernelError("product_backup_key_mismatch", "备份不属于当前产品原Key身份")


def _require_budget(budget_seconds: float) -> None:
    """期限必须是大于0且不超过300秒的有限数，否则以`product_backup_budget_invalid`拒绝。"""
    if not math.isfinite(budget_seconds) or not 0 < budget_seconds <= 300:
        raise KernelError("product_backup_budget_invalid", "产品备份期限必须在零至300秒之间")


def trusted_backup_manifest(owner: ProductStateOwner, body: bytes) -> ProductStateBackupManifest:
    """原Manifest字节必须匹配根外回执；Journal不能用重新序列化或自带Key冒充来源。

    Args:
        owner: 当前状态目录的Owner；回执从它的锚点目录读取。
        body: 清单文件的原字节；摘要按原字节计算，不能先解析再重新序列化。

    Returns:
        解析后的清单。

    Raises:
        KernelError: `product_backup_platform_mismatch`，备份来自另一种平台；
            `product_backup_untrusted`，锚点里的回执与清单不符。
        pydantic.ValidationError: 清单或回执不是合法合同。
        OSError: 回执文件不存在或无法读取。
    """
    manifest = ProductStateBackupManifest.model_validate_json(body)
    if manifest.platform != os.name:
        raise KernelError("product_backup_platform_mismatch", "备份仅支持原平台同机同用户验真")
    with PrivateStateTree(state_owner_anchor(owner.state_root)) as anchor:
        receipt = ProductStateBackupReceipt.model_validate_json(
            read_small(anchor, f"backup-{manifest.backup_id}.json", 4096)
        )
    if receipt != ProductStateBackupReceipt(
        backup_id=manifest.backup_id,
        manifest_sha256=hashlib.sha256(body).hexdigest(),
        store_id=manifest.store_id,
        key_id=manifest.key_id,
    ):
        raise KernelError("product_backup_untrusted", "备份缺少原状态根外的匹配本机回执")
    return manifest


def verify_state_snapshot(
    state: PrivateStateTree, manifest: ProductStateBackupManifest, control: MaintenanceIOControl
) -> None:
    """备份与恢复共用原Schema/MAC/引用核验；副本必须保持原文件集合及版本。

    核对一棵状态树与清单完全一致：文件集合相同，每个文件的大小与摘要相符，全部Store通过
    只读核验且密钥身份等于清单记录的身份，核验期间没有文件被改动。

    Raises:
        KernelError: `product_backup_layout_invalid`，文件集合不同；`product_backup_changed`，
            文件内容与清单不符或在核验期间变化；`product_backup_key_mismatch`，密钥身份
            不符；以及只读核验自身的错误（`product_backup_state_invalid`等）。
    """
    paths = tuple(entry.path for entry in manifest.files)
    if _paths(state, control) != paths:
        raise KernelError("product_backup_layout_invalid", "产品状态与备份清单不匹配")
    revisions = file_revisions(state, paths, control)
    for entry in manifest.files:
        control.checkpoint()
        if file_digest(state, entry.path, control) != (entry.size_bytes, entry.sha256):
            raise KernelError("product_backup_changed", "产品备份原文件与可信清单不匹配")
    if validate_product_state(state, paths, control) != (manifest.store_id, manifest.key_id):
        raise KernelError("product_backup_key_mismatch", "备份Key与原Store身份不匹配")
    if revisions != file_revisions(state, paths, control):
        raise KernelError("product_backup_changed", "状态在只读验真期间发生变化")


def _verify(
    owner: ProductStateOwner,
    destination: Path,
    control: MaintenanceIOControl,
) -> ProductStateBackupManifest:
    """`verify_product_backup`的同步主体；恢复准备也用它确认备份可信。"""
    owner.require(owner.state_root)
    target = absolute_address(destination)
    with PrivateStateTree(target) as bundle:
        manifest = trusted_backup_manifest(
            owner, read_small(bundle, "manifest.json", MAX_BACKUP_MANIFEST_BYTES)
        )
        expected = ("manifest.json", *("state/" + entry.path for entry in manifest.files))
        actual = bundle.files(
            control,
            directories=lambda path: (
                path == "state" or (path.startswith("state/") and state_directory_allowed(path[6:]))
            ),
        )
        if actual != tuple(sorted(expected)):
            raise KernelError("product_backup_layout_invalid", "备份目录与受管清单不匹配")
        with PrivateStateTree(target / "state") as state:
            verify_state_snapshot(state, manifest, control)
            _verify_current_key(owner, state)
    owner.require(owner.state_root)
    control.checkpoint()
    return manifest


async def backup_product_state(
    state_root: Path,
    destination: Path,
    *,
    budget_seconds: float = 120.0,
    fault: Callable[[str], None] | None = None,
) -> ProductStateBackupManifest:
    """停机捕获完整产品事实；只有原工作线程结算后才能释放根外Owner。

    流程：取得状态目录的独占锁 → 给全部数据库加写锁，确认没有活动写入者 → 把受管文件逐个
    复制到目标同级的临时目录（数据库用SQLite Backup，其余按字节复制）→ 在副本上做完整的
    只读核验 → 写清单 → 在锚点目录写回执 → 把临时目录不可覆盖地改名为`destination`。
    失败时清理临时目录与回执；只有改名可能已经提交而无法确认时才保留回执，供之后验真。

    Args:
        state_root: 产品状态目录。
        destination: 备份目录；必须尚不存在，且不能与状态目录、锚点或受管Workspace重叠。
        budget_seconds: 整个操作的期限（秒），大于0且不超过300。
        fault: 故障注入钩子，仅测试使用。

    Returns:
        已发布备份的清单。

    Raises:
        KernelError: 常见错误码——`product_state_busy`（另一个产品进程正在使用状态目录）、
            `product_state_restore_pending`、`product_backup_not_quiet`（仍有活动写入者或
            未过期的租约）、`product_backup_exists`、`product_backup_overlap`、
            `product_backup_workspace_overlap`、`product_backup_limit`、
            `product_backup_layout_invalid`、`product_backup_changed`、
            `product_backup_state_invalid`、`product_backup_budget_invalid`、
            `maintenance_io_timeout`；未归类的IO或校验失败是`product_backup_invalid`。
    """
    _require_budget(budget_seconds)
    with _backup_errors(), product_state_owner(state_root) as owner:
        owner.require_ready(owner.state_root)
        return await run_maintenance_io(
            lambda control: _controlled(
                lambda: _backup(owner, destination, control, fault or (lambda _: None)), control
            ),
            budget_seconds=budget_seconds,
        )


async def verify_product_backup(
    state_root: Path,
    destination: Path,
    *,
    budget_seconds: float = 120.0,
) -> ProductStateBackupManifest:
    """原根丢失时仍从独立本机回执验真；不修改备份、当前状态或原证明。

    确认`destination`是`state_root`在本机做出的一份完整备份：清单原字节与锚点里的回执
    相符，目录内容与清单逐项一致，全部Store通过只读核验；当前状态目录还在时，两边的
    Session密钥必须相同。

    Args:
        state_root: 备份所属的产品状态目录（可以已经不存在，但其锚点必须还在）。
        destination: 备份目录。
        budget_seconds: 整个操作的期限（秒），大于0且不超过300。

    Returns:
        通过验真的清单。

    Raises:
        KernelError: 常见错误码——`product_state_busy`、`product_state_restore_pending`、
            `product_backup_untrusted`、`product_backup_platform_mismatch`、
            `product_backup_layout_invalid`、`product_backup_changed`、
            `product_backup_key_mismatch`、`product_backup_state_invalid`、
            `product_backup_budget_invalid`、`maintenance_io_timeout`；未归类的IO或校验
            失败（包括回执文件不存在）是`product_backup_invalid`。
    """
    _require_budget(budget_seconds)
    with _backup_errors(), product_state_owner(state_root) as owner:
        owner.require_ready(owner.state_root)
        return await run_maintenance_io(
            lambda control: _controlled(lambda: _verify(owner, destination, control), control),
            budget_seconds=budget_seconds,
        )


def _controlled[T](operation: Callable[[], T], control: MaintenanceIOControl) -> T:
    """SQLite进度回调只能返回中断码；退出时恢复原取消或期限原因。"""
    try:
        return operation()
    except sqlite3.Error:
        control.checkpoint()
        raise
