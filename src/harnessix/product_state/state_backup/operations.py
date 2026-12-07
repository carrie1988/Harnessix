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
from harnessix.product_state.state_backup.contracts import (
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
from harnessix.product_state.state_backup.files import (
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
from harnessix.product_state.state_backup.validation import (
    original_key,
    require_backup_outside_workspaces,
    validate_product_state,
)
from harnessix.product_state.state_owner.owner import (
    ProductStateOwner,
    product_state_owner,
    state_owner_anchor,
)
from harnessix.session.maintenance_io import MaintenanceIOControl, run_maintenance_io

# 未归类的备份失败（IO、SQLite、校验异常）给用户看的说明，错误码是`product_backup_invalid`。
_BACKUP_FAILED_MESSAGE = "产品备份操作失败，未获得完整可信备份"


@contextmanager
def _backup_errors() -> Iterator[None]:
    """把未归类的IO、SQLite与校验异常收敛为`product_backup_invalid`；`KernelError`原样通过。

    Yields:
        None；上下文内的代码照常执行。

    Raises:
        KernelError: 上下文内抛出的`KernelError`原样抛出；`OSError`、`sqlite3.Error`、
            `ValidationError`、`ValueError`、`RuntimeError`改为`product_backup_invalid`。
    """
    try:
        yield
    except KernelError:
        raise
    except (OSError, sqlite3.Error, ValidationError, ValueError, RuntimeError):
        raise KernelError("product_backup_invalid", _BACKUP_FAILED_MESSAGE) from None


def _paths(source: PrivateStateTree, control: MaintenanceIOControl) -> tuple[str, ...]:
    """列出状态树里要备份的受管文件（WAL、锁等临时文件除外），并核对容量与必备数据库。

    树里出现不属于受管集合的文件时失败，不会被悄悄跳过。

    Args:
        source: 状态树。
        control: 期限与取消的检查点。

    Returns:
        受管文件的树内相对路径，按字符串升序排列。

    Raises:
        KernelError: `product_backup_limit`，单个文件超过`MAX_STATE_FILE_BYTES`或合计超过
            `MAX_STATE_BYTES`；`product_backup_layout_invalid`，缺少`DATABASES`里的某个数据库；
            以及`PrivateStateTree.files`的错误。
        ValueError: 出现不属于受管集合的文件（由`state_file_kind`抛出）。
    """
    managed = []
    total = 0  # 已列入的受管文件合计字节数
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
    """同时持有所有库的保留写锁；不提交业务变更、不推进Fence或清理UNKNOWN。

    流程：
    1. 取得`sessions.db.runtime.lock`与`action-audit.db.runtime.lock`两个运行时锁文件的独占锁
       （文件不存在时先创建），挡住正在启动的产品进程；
    2. 对清单里的每个数据库（含进程租约库）以读写方式连接，执行`BEGIN IMMEDIATE`取得保留写锁；
       数据库忙（`SQLITE_BUSY`/`SQLITE_LOCKED`）说明仍有写入者，以`product_backup_not_quiet`失败；
    3. 交出控制权；退出时回滚并关闭全部连接、释放锁。

    Args:
        tree: 状态树。
        paths: 状态树的受管文件清单。
        control: 期限与取消的检查点；SQLite进度回调经它中断长时间的操作。
        tolerate_corrupt: 为真时跳过已损坏（`SQLITE_CORRUPT`/`SQLITE_NOTADB`）的数据库，
            不加锁也不报错。

    Yields:
        None；在上下文内全部数据库保持静默。

    Raises:
        KernelError: `product_backup_not_quiet`，某个数据库仍有活动写入者。
        sqlite3.Error: 其他SQLite错误。
    """
    with ExitStack() as resources:
        # 1. 取得两个运行时锁文件的独占锁，挡住正在启动的产品进程。
        for lock in ("sessions.db.runtime.lock", "action-audit.db.runtime.lock"):
            if not os.path.lexists(tree.path / lock):
                write_new(tree, lock, b"\0")
            descriptor = resources.enter_context(tree.open_file(lock, writable=True))
            os.lseek(descriptor, 0, os.SEEK_SET)
            acquire_exclusive_file_lock(descriptor)
        # 2. 对每个数据库取得保留写锁；忙即说明仍有写入者。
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
        # 3. 全部锁都在时交出控制权；退出时ExitStack回滚、关闭连接并释放锁。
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

    流程：先经私有文件端口新建空目标文件（保证它是本树里的私有新文件），再用只读连接按每批
    128 页做SQLite Backup，最后经端口重新打开目标文件落盘。

    Args:
        source: 状态树。
        target: 副本树。
        path: 数据库的树内相对路径。
        control: 期限与取消的检查点，每批页复制后调用。

    Raises:
        KernelError: `product_backup_limit`，数据库超过`MAX_STATE_FILE_BYTES`；以及私有文件端口
            的错误。
        sqlite3.Error: 复制失败。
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
                """SQLite Backup的进度回调：检查取消与期限，并按总页数检查容量上限。

                Args:
                    status: SQLite本批的状态码（不使用）。
                    remaining: 尚未复制的页数（不使用）。
                    total: 源数据库的总页数。

                Raises:
                    KernelError: `product_backup_limit`，总页数 × 页大小超过单文件上限。
                """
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
    """先在副本上做完整的只读核验，再逐个文件计算大小与摘要，生成带新`backup_id`的清单。

    Args:
        target: 副本树。
        paths: 副本的受管文件清单。
        control: 期限与取消的检查点。

    Returns:
        新清单：随机`backup_id`、当前UTC时间、当前平台、密钥文件记录的Store与密钥标识。

    Raises:
        KernelError: 只读核验失败（见`validate_product_state`）或文件摘要计算失败。
    """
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
    """规范备份目标的地址，并要求它尚不存在、与状态目录和锚点互不包含。

    Args:
        owner: 当前状态目录的Owner。
        destination: 用户给出的备份目录。

    Returns:
        规范化后的绝对路径（见`absolute_address`）。

    Raises:
        KernelError: `product_backup_overlap`，目标与状态目录或锚点互相包含；
            `product_backup_exists`，目标已存在（包括悬空的符号链接）。
    """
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
    已不在原位置时（改名可能已经提交）什么都不删，回执留作只读验真。临时目录删不掉时仍报原来的
    失败原因，并写明要手动删除的目录（`_cleanup_after_failure`）。

    Args:
        owner: 已取得的状态目录Owner。
        destination: 备份目录。
        control: 期限与取消的检查点。
        fault: 故障注入钩子，参数是故障点名称。

    Returns:
        已发布备份的清单。

    Raises:
        KernelError: 各步骤的错误，错误码见`backup_product_state`。
    """
    owner.require(owner.state_root)
    target = _destination(owner, destination)
    temporary = target.with_name(f".{target.name}.backup-{uuid4()}")
    create_private_tree(temporary)
    # 临时目录的（设备号，inode），清理前确认它仍是本次创建的那个目录。
    temporary_identity = temporary.stat().st_dev, temporary.stat().st_ino
    receipt_name: str | None = None  # 已写入锚点的回执文件名；None表示还没写
    published = False  # 改名已成功返回；为真后不再清理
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
    except BaseException as error:
        if not published:
            _cleanup_after_failure(owner, temporary, temporary_identity, receipt_name, error)
        raise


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

    Args:
        owner: 状态目录Owner；每个文件前确认它仍持有状态目录。
        source: 状态树。
        copied: 副本树。
        paths: 要复制的受管文件清单。
        control: 期限与取消的检查点。
        fault: 故障注入钩子，每个文件之后以`backup.after_copy:<路径>`调用。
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

    Args:
        source: 状态树。
        copied: 副本树。
        paths: 复制开始前列出的受管文件清单。
        revisions: 复制开始前记下的原文件修订（`file_revisions`）。
        control: 期限与取消的检查点。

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
    """构造备份回执：备份标识、清单正文`body`的SHA-256、Store与密钥标识。

    Args:
        manifest: 新生成的清单。
        body: 写入`manifest.json`的清单原字节。

    Returns:
        与清单对应的回执。
    """
    return ProductStateBackupReceipt(
        backup_id=manifest.backup_id,
        manifest_sha256=hashlib.sha256(body).hexdigest(),
        store_id=manifest.store_id,
        key_id=manifest.key_id,
    )


def _cleanup_after_failure(
    owner: ProductStateOwner,
    temporary: Path,
    identity: tuple[int, int],
    receipt_name: str | None,
    error: BaseException,
) -> None:
    """备份失败后清理临时目录与回执；清理本身失败时不让它盖掉原来的失败原因。

    临时目录里是一份完整的产品状态（包括会话认证数据）。删不掉时（例如Windows上文件正被其他程序
    占用）必须让用户知道它在哪里，而不是悄悄留下。

    Args:
        owner: 状态目录Owner，提供锚点目录。
        temporary: 临时目录的路径。
        identity: 创建临时目录时记下的（设备号，inode）。
        receipt_name: 已写入锚点的回执文件名；None表示还没写回执。
        error: 导致备份失败的原错误。

    Raises:
        KernelError: 清理失败时抛出。错误码与是否可重试沿用原错误（原错误不是`KernelError`时
            为`product_backup_invalid`），消息在原来的说明之后写明临时目录的路径，请用户手动删除。
    """
    try:
        _cleanup_unpublished_candidate(owner, temporary, identity, receipt_name)
    except OSError:
        if isinstance(error, KernelError):
            code, message, retryable = error.code, error.message, error.retryable
        else:
            code, message, retryable = "product_backup_invalid", _BACKUP_FAILED_MESSAGE, False
        raise KernelError(
            code,
            f"{message}；临时目录 {temporary} 没能删除，里面是一份完整的产品状态"
            "（包括会话认证数据），请手动删除",
            retryable=retryable,
        ) from None


def _cleanup_unpublished_candidate(
    owner: ProductStateOwner,
    temporary: Path,
    identity: tuple[int, int],
    receipt_name: str | None,
) -> None:
    """清理没有发布成功的临时目录与回执；只有原候选仍在原地址时才能清理。

    临时目录已不存在时，改名可能已经提交而只是确认丢失，此时不删回执，以免撤销一份可信回执；
    同名位置换成了别的目录时也什么都不做。

    Args:
        owner: 状态目录Owner，提供锚点目录。
        temporary: 临时目录的路径。
        identity: 创建临时目录时记下的（设备号，inode）。
        receipt_name: 已写入锚点的回执文件名；None表示还没写回执。
    """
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

    Args:
        owner: 当前状态目录的Owner。
        candidate: 备份里的状态树。

    Raises:
        KernelError: `product_backup_key_mismatch`，两份密钥的Store标识、密钥标识或密钥字节
            不同；以及读取密钥文件的错误（`publication_key_unavailable`等）。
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
    """要求期限是大于 0 且不超过 300 秒的有限数。

    Args:
        budget_seconds: 整个维护操作的期限，单位是秒。

    Raises:
        KernelError: `product_backup_budget_invalid`，期限不是有限数或不在 (0, 300] 内。
    """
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

    Args:
        state: 要核对的状态树（备份里的`state`目录或恢复候选）。
        manifest: 已确认可信的清单。
        control: 期限与取消的检查点。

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
    """`verify_product_backup`的同步主体；恢复准备也用它确认备份可信。

    流程：
    1. 读取`manifest.json`原字节，经锚点回执确认可信（`trusted_backup_manifest`）；
    2. 要求备份目录里恰好是`manifest.json`加清单列出的`state/`下各文件，子目录只能是允许的那些；
    3. 对`state`做与清单的逐项核对（`verify_state_snapshot`），并与当前状态目录比对密钥；
    4. 再次确认仍持有状态目录，检查取消与期限。

    Args:
        owner: 已取得的状态目录Owner。
        destination: 备份目录。
        control: 期限与取消的检查点。

    Returns:
        通过验真的清单。

    Raises:
        KernelError: 各步骤的错误，错误码见`verify_product_backup`。
    """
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
    """运行一个维护操作，把SQLite中断错误还原成真正的取消或期限错误。

    SQLite进度回调只能返回中断码，被中断的操作抛出的是`sqlite3.Error`；这里先调用一次
    `control.checkpoint()`，若确实是取消或超时就抛出对应的错误，否则原样抛出SQLite错误。

    Args:
        operation: 要运行的同步操作。
        control: 期限与取消的检查点。

    Returns:
        `operation`的返回值。

    Raises:
        KernelError: `maintenance_io_cancelled`或`maintenance_io_timeout`，SQLite错误是由取消或
            超时中断引起的；以及`operation`自己抛出的`KernelError`。
        sqlite3.Error: 不是由取消或超时引起的SQLite错误。
    """
    try:
        return operation()
    except sqlite3.Error:
        control.checkpoint()
        raise
