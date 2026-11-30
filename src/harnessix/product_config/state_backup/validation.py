"""只读核验原Schema、Session/Event/Artifact来源；不注册、迁移、重签或执行效果。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import UUID

import aiosqlite
from pydantic import JsonValue

from harnessix.artifacts.persistence import ARTIFACT_READ_SELECT
from harnessix.artifacts.publication import ArtifactPublicationGuard
from harnessix.artifacts.reference import validate_artifact_reference
from harnessix.artifacts.sqlite import records
from harnessix.domain.errors import KernelError
from harnessix.product_config.session_key.codec import (
    MAX_KEY_FILE_BYTES,
    POSIX_MAGIC,
    OwnedSessionKey,
    decode_payload,
)
from harnessix.product_config.state_backup.contracts import (
    DATABASES,
    KEY_FILE,
    MAX_STATE_PAYLOAD_BYTES,
    MAX_STATE_ROWS,
    PROCESS_DATABASE,
)
from harnessix.product_config.state_backup.files import PrivateStateTree, read_small
from harnessix.product_config.state_backup.records import validate_state_records
from harnessix.product_config.state_format.inspection import (
    OldStateFormat,
    find_old_state_format,
    old_backup_error,
)
from harnessix.product_config.state_format.session_store import (
    OLD_EVENT_REASON,
    OLD_PROJECTION_REASON,
)
from harnessix.session.capacity import _protocol_capacity, load_thread_facts
from harnessix.session.maintenance_io import MaintenanceIOControl
from harnessix.session.migration_catalog import (
    CURRENT_EVENT_SCHEMA_VERSION,
    CURRENT_PROJECTION_VERSION,
)
from harnessix.session.sqlite_publication import authenticated_events
from harnessix.session.store_publication import SessionPublicationBinding
from harnessix.sqlite_database import readonly_database
from harnessix.thread.models import Thread

# 冻结当前格式的完整迁移集合（32 个，ADR 0200），不用运行时读到的迁移资源替代，资源被改动也能发现。
# 第`n`项（从 1 计）是`sessions.db`第`n`个迁移的校验和；库里`agent_migrations`的记录必须恰好
# 等于整个元组。只有其中一个前缀的库由旧版本写入，在核对Schema之前已按旧数据拒绝。
_SESSION_MIGRATION_CHECKSUMS = (
    "f511dc6c2c86db4995b8a68b7812d8e6072aa82a1f19b0a559e0975a9e7d2c95",
    "043a8da8a557c8eaf18562d0e1679eb7fb56d1203b54cf866fb4d6684e6a0a33",
    "3c9b395782a2fc000382dd6cdfb2f215c9b04b96b7d0b2a0ab06657af9813b04",
    "301f45039593a6a75237ee1c5e7a0185a71d3603cac589b7b815af1410bfc04d",
    "1ef506e410816cb889d50957c7860a0907635d473d790ebcc632a959d4fd8a85",
    "b9189c639e65e67c93b0bfc5e8158ef4acf9b3392da2435d781aa36f97b431a0",
    "251f0b9b7c87413cab9488cd751541eead40d3a5d76279e9095ebd61fd57b847",
    "a6b6733ad430adf1bc2a41b69492d6376b551278ff75b2ac6c1dc95c2443c6ca",
    "67f19391a613b5525a5404732cc2a2429337fb8a8c5ae10f035c4ee98c5227a7",
    "fbcda6a8f05001fb1834aae2c75ed8e96d052632c8627777b62dabd5edb5b3fa",
    "12295e83c718c367ae0da730ea39395663728752d33cc24b620d3ee5c70104e2",
    "bb8961f08bc15171001340df72140984aec2889b279243c08be34ef4ae04f918",
    "e1e5af67ccd809c8587b24ae962c22bf9eb18b2eb81ae13617fc1f74395c8b09",
    "42d2530f4bc718c3cfea3ede22c220d04e7aafb0990e2404039cde87ed8a6157",
    "304f1bf9e5c0170a9a3703c11d655ef8aae98438884ab80d2e4f098b6db22835",
    "5a1babc80cc700c9f372d61ecdcb4457ed6b9552267bcc24fe61b1cddd1f9fbb",
    "d6bdd00f06924d02580129a96e785e000e75e748d0195b64345cefb317b19b02",
    "4cbe8c146e4ed71f021e9be45b63da3b5b691115307412dd61e4ffcb277a2f9c",
    "926e3bbb1ee98971815166b9737032b8bc63ace9d6fb84bc887380606d654c7a",
    "a431bc67ae1ee6d41e615f338af94c17021042e335c147ef520757ec289c6a1b",
    "2f9b2447235b7aa22cf5860a1d1765f84a437de6037392f663fd56ee4687bf82",
    "63e4fa0983de87e2d6bc5c8e4a5bbc126c6de6351c0abec99aacacacc808a0b1",
    "e84af4b8debbe614e134822e3c2c59d3809c5e80e257dc1baae1c6a8a6fd8a42",
    "e27386cbfd7e1d4d9fd0f20eb01e893b4d11be0ed398e859a0a4017e97618a46",
    "29c9b787d35c9cf9c339b99195e3c751f652c18af12ac748d13f84b2b43fbdfa",
    "1ebdbb4cdc20d69c9ea4be5ce8073ae0d64776f36ae6f6ee5b197a743ffa4b35",
    "893108bb74049829535e5b31629a826c23966d0b34558a75b016e5ff8ee0eefb",
    "d5dc14568d8ba6dfdcc94a060a17fc5b9c6929d12cba33a562a8ccd5d25d0098",
    "4aab60066b1bde339ac5964f51b21a5bfa56469f57d2fff99dadf665b193fe2e",
    "49cfb3045930284211e88d1f3210ecf6a54d686d8bae43e822c8d7375d5075eb",
    "0c4203f385ceb42ceb191e0f847cd5fa3525e7ac5c33eb99870fd3defd72d380",
    "9712cb65d1a1e3c0fce3c601b3ca8e12cd50d6e38eca286bab49266624239846",
)


def invalid_state() -> KernelError:
    """构造状态核验的统一错误（`product_backup_state_invalid`），不说明是哪一项不符。

    Returns:
        错误码为`product_backup_state_invalid`的`KernelError`，由调用方抛出。
    """
    return KernelError("product_backup_state_invalid", "产品备份Schema、原来源或跨Store事实不完整")


class _VerificationOnlyScope:
    """仅满足原MAC Reader构造合同，拒绝新输出保护；调用方不得调用签发接口。"""

    def publication_context(self) -> dict[str, object]:
        """给出一个固定的空上下文，只为满足Binding的构造要求。

        Returns:
            `scope_id`为全零UUID、`bindings`为空列表的上下文。
        """
        return {"scope_id": str(UUID(int=0)), "bindings": []}

    def assert_public_json(self, value: JsonValue, *, checkpoint: Callable[[], None]) -> None:
        """总是拒绝：只验真的作用域不能为新内容放行。

        Args:
            value: 待放行的JSON内容（不检查）。
            checkpoint: 取消检查点（不调用）。

        Raises:
            KernelError: 总是抛出`product_backup_state_invalid`。
        """
        raise invalid_state()

    def assert_public_jsonl(self, body: bytes, *, checkpoint: Callable[[], None]) -> None:
        """总是拒绝：只验真的作用域不能为新内容放行。

        Args:
            body: 待放行的JSON Lines正文（不检查）。
            checkpoint: 取消检查点（不调用）。

        Raises:
            KernelError: 总是抛出`product_backup_state_invalid`。
        """
        raise invalid_state()


def original_key(tree: PrivateStateTree) -> OwnedSessionKey:
    """不调用初始化Loader，因而缺Key或未完成Key发布均不会在候选中创建替代身份。

    直接读取树里的密钥文件并解析。返回的密钥归调用方所有，用完必须`close()`清零。
    POSIX上文件以`POSIX_MAGIC`开头、后接载荷原文；Windows上先用DPAPI解开。

    Args:
        tree: 状态树，密钥文件位于`KEY_FILE`。

    Returns:
        密钥文件里的Store标识、密钥标识与密钥字节。

    Raises:
        KernelError: `product_backup_state_invalid`，POSIX文件魔数不符或平台不受支持；
            `publication_key_unavailable`，载荷格式错误或解密失败；以及读取文件的错误
            （`product_backup_files_invalid`）。
    """
    body = read_small(tree, KEY_FILE, MAX_KEY_FILE_BYTES)
    if os.name == "posix":
        if not body.startswith(POSIX_MAGIC):
            raise invalid_state()
        return decode_payload(body[len(POSIX_MAGIC) :])
    if os.name == "nt":
        from harnessix.product_config.session_key.windows import _decode

        return decode_payload(_decode(body))
    raise invalid_state()


@contextmanager
def verification_publication_binding(
    tree: PrivateStateTree,
) -> Iterator[SessionPublicationBinding]:
    """从候选原Key创建只验真Binding，并按创建逆序关闭Binding、清零Key。

    Binding使用`_VerificationOnlyScope`：只能核验已有的MAC与发布证明，不能为新内容签发。

    Args:
        tree: 状态树，提供密钥文件。

    Yields:
        用原密钥构造的Session发布Binding，退出上下文后失效。

    Raises:
        KernelError: 读取或解析密钥失败（见`original_key`）。
    """
    material = original_key(tree)
    binding: SessionPublicationBinding | None = None
    try:
        binding = SessionPublicationBinding(
            material.store_id,
            material.key_id,
            bytes(material.key),
            _VerificationOnlyScope(),
        )
        yield binding
    finally:
        if binding is not None:
            binding.close()
        material.close()


def _bounded_tables(database: sqlite3.Connection, control: MaintenanceIOControl) -> None:
    """对一个只读连接做完整性检查并限制规模。

    `quick_check`与外键检查必须通过；表不超过64张；每张表的行数、每个载荷列的总字节数
    不超过上限。载荷列指`payload`、`snapshot_json`、`event_json`、`outcome_json`四个列名。

    Args:
        database: 以只读方式打开的数据库连接。
        control: 期限与取消的检查点。

    Raises:
        KernelError: `product_backup_state_invalid`，任一项检查不通过。
    """
    database.set_progress_handler(control.interrupt, 1000)
    if (
        database.execute("PRAGMA quick_check").fetchall() != [("ok",)]
        or database.execute("PRAGMA foreign_key_check").fetchone() is not None
    ):
        raise invalid_state()
    names = database.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall()
    if len(names) > 64:
        raise invalid_state()
    for (name,) in names:
        control.checkpoint()
        quoted = '"' + name.replace('"', '""') + '"'
        if database.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0] > MAX_STATE_ROWS:
            raise invalid_state()
        columns = {row[1] for row in database.execute(f"PRAGMA table_info({quoted})")}
        for column in ("payload", "snapshot_json", "event_json", "outcome_json"):
            if column in columns:
                size = database.execute(
                    f"SELECT COALESCE(SUM(length(CAST({column} AS BLOB))),0) FROM {quoted}"
                ).fetchone()[0]
                if size > MAX_STATE_PAYLOAD_BYTES:
                    raise invalid_state()


def _session_schema(database: sqlite3.Connection) -> None:
    """核对`sessions.db`是本产品的库，迁移记录与当前格式的迁移集合逐项一致，全部记录都是当前版本。

    流程：
    1. `application_id`必须是`0x4858534B`（本产品的Session库标识）；
    2. 迁移记录必须恰好是`_SESSION_MIGRATION_CHECKSUMS`的全部 32 项：条数相同、版本与校验和类型
       正确、版本不重复、校验和逐项相同；
    3. 逐行核对Thread投影版本与事件`schema_version`（见`_require_current_record_versions`）。

    Args:
        database: 以只读方式打开的`sessions.db`连接。

    Raises:
        KernelError: `product_backup_state_invalid`，第1、2步不通过，或有记录的版本高于当前版本；
            `product_backup_state_version_unsupported`，有记录的版本低于当前版本（旧版本写入）。
    """
    # 1. 库标识必须是本产品的Session库。
    if database.execute("PRAGMA application_id").fetchone() != (0x4858534B,):
        raise invalid_state()
    # 2. 迁移记录必须恰好是当前格式的完整集合，逐项比对校验和。
    rows = database.execute("SELECT version,checksum FROM agent_migrations").fetchall()
    if len(rows) != len(_SESSION_MIGRATION_CHECKSUMS) or any(
        type(version) is not int or type(checksum) is not str for version, checksum in rows
    ):
        raise invalid_state()
    applied = dict(rows)
    if len(applied) != len(rows) or applied != dict(enumerate(_SESSION_MIGRATION_CHECKSUMS, 1)):
        raise invalid_state()
    # 3. 投影与事件逐行都必须是当前版本。
    _require_current_record_versions(database)


def _require_current_record_versions(database: sqlite3.Connection) -> None:
    """逐行核对全部Thread投影版本与全部事件的`schema_version`都等于当前版本 22。

    启动预检只抽查每个Thread的首个事件；备份不在乎耗时，这里读遍每一行，Thread中间夹着的旧事件
    也会被发现。低于当前版本的记录由旧版本写入，给出旧数据的专门错误；高于当前版本的记录由更新的
    程序写入，按Schema不一致拒绝。

    Args:
        database: 以只读方式打开的`sessions.db`连接。

    Raises:
        KernelError: `product_backup_state_version_unsupported`，有低于当前版本的记录；
            `product_backup_state_invalid`，有高于当前版本的记录。
    """
    checks = (
        (
            "SELECT MIN(projection_version), MAX(projection_version) FROM agent_threads",
            CURRENT_PROJECTION_VERSION,
            OLD_PROJECTION_REASON,
        ),
        (
            "SELECT MIN(version), MAX(version) FROM "
            "(SELECT json_extract(event_json,'$.schema_version') AS version FROM agent_events)",
            CURRENT_EVENT_SCHEMA_VERSION,
            OLD_EVENT_REASON,
        ),
    )
    for query, current, old_reason in checks:
        lowest, highest = database.execute(query).fetchone()
        if lowest is not None and lowest < current:
            raise old_backup_error(OldStateFormat("sessions.db", old_reason))
        if highest is not None and highest > current:
            raise invalid_state()


def _schemas(root: Path, process: bool, control: MaintenanceIOControl) -> None:
    """逐个只读打开受管数据库：检查完整性与规模，并要求各自的存储版本是当前格式。

    `sessions.db`按迁移集合与记录版本核对（`_session_schema`）；其余数据库读取各自元数据表里的
    `schema_version`，必须属于下面`metadata`表中列出的版本。旧版本的存储版本在调用本函数之前已由
    `_require_current_formats`按旧数据拒绝，这里遇到的其他版本按Schema不一致处理。

    Args:
        root: 状态树根目录。
        process: 是否同时核对进程租约库（清单里有它时为真）。
        control: 期限与取消的检查点。

    Raises:
        KernelError: `product_backup_state_invalid`，任一数据库检查不通过；
            `product_backup_state_version_unsupported`，`sessions.db`里有旧版本写下的记录。
        sqlite3.Error: 打开或查询数据库失败。
    """
    # 各库当前版本会写入的存储版本（只接受当前格式，ADR 0200）：审计库"2"、保存过第2版Route后
    # 的"3"；执行计划库"1"、保存过v3计划后的"2"；事务库"2"、"3"、"4"（见各Store的说明）。
    metadata = {
        "action-audit.db": ("action_audit_metadata", ("2", "3")),
        "execution-plans.db": ("execution_store_metadata", ("1", "2")),
        "product-config.db": ("product_config_metadata", ("1",)),
        "workspace-transactions/transactions.db": ("delivery_metadata", ("2", "3", "4")),
        PROCESS_DATABASE: ("process_store_metadata", ("2",)),
    }
    for path in (*DATABASES, *((PROCESS_DATABASE,) if process else ())):
        with closing(readonly_database(root / path)) as database:
            _bounded_tables(database, control)
            if path == "sessions.db":
                _session_schema(database)
            elif path in metadata:
                table, versions = metadata[path]
                row = database.execute(
                    f"SELECT value FROM {table} WHERE key='schema_version'"
                ).fetchone()
                if row is None or row[0] not in versions:
                    raise invalid_state()


def _require_current_formats(root: Path, control: MaintenanceIOControl) -> None:
    """用启动预检的同一组规则只读检查状态树，有Store由旧版本写入时以旧数据的专门错误拒绝。

    在完整性与Schema核对之前运行，使旧版本的存储版本、迁移集合与Session记录版本得到“旧版本写入”的
    明确说明，而不是笼统的`product_backup_state_invalid`。Workspace事务记录的形状暂不检查（原因见
    `find_old_state_format`的`transaction_records`参数）。检查受备份期限与取消约束：SQLite查询被
    `control.interrupt`中断时规则不下结论，随后的`control.checkpoint`给出确切的超时或取消错误。

    Args:
        root: 状态树根目录（与产品状态目录同样的布局）。
        control: 期限与取消的检查点。

    Raises:
        KernelError: `product_backup_state_version_unsupported`，消息写明哪个Store与判定依据；
            `maintenance_io_timeout`或`maintenance_io_cancelled`，检查期间超过期限或被取消。
    """
    # 事务记录形状暂不在备份里检查，原因见`find_old_state_format`的`transaction_records`参数。
    finding = find_old_state_format(root, interrupt=control.interrupt, transaction_records=False)
    control.checkpoint()
    if finding is not None:
        raise old_backup_error(finding)


async def _session_facts(
    root: Path,
    binding: SessionPublicationBinding,
    control: MaintenanceIOControl,
) -> tuple[Thread, ...]:
    """只读加载并验证全部Thread投影、每个Thread事件的来源认证，以及全部Artifact。

    已发布的Artifact必须有发布证明，正文的摘要与记录数与引用相符；其余只能是已过期且
    正文已清除的记录。返回全部Thread，供跨库核对使用。

    流程：在只读事务里加载全部Thread投影；逐个Thread认证它的全部事件；核对协议容量；
    按`artifact_id`顺序逐条核对Artifact（所属Thread存在、引用合法、按状态检查证明与正文）。

    Args:
        root: 状态树根目录。
        binding: 只验真的Session发布Binding。
        control: 期限与取消的检查点。

    Returns:
        全部Thread。

    Raises:
        KernelError: `product_backup_state_invalid`，Artifact不属于已知Thread、摘要或记录数不符、
            状态与正文不相容；以及投影加载、事件认证与发布证明校验抛出的错误。
    """
    database = await aiosqlite.connect((root / "sessions.db").as_uri() + "?mode=ro", uri=True)
    try:
        database.row_factory = aiosqlite.Row
        await database.set_progress_handler(control.interrupt, 1000)
        await database.execute("PRAGMA query_only=ON")
        await database.execute("BEGIN")
        # 加载并认证全部Thread投影，再逐个Thread认证事件。
        facts = await load_thread_facts(database, binding)
        threads = {str(fact.thread.thread_id): fact.thread for fact in facts}
        for fact in facts:
            control.checkpoint()
            await authenticated_events(database, binding, fact.thread.thread_id, 0)
        await _protocol_capacity(database)
        # 逐条核对Artifact：所属Thread、引用、发布证明与正文。
        guard = ArtifactPublicationGuard(_VerificationOnlyScope(), binding)
        cursor = await database.execute(ARTIFACT_READ_SELECT + " ORDER BY artifact_id")
        async for row in cursor:
            control.checkpoint()
            thread = threads.get(row["thread_id"])
            if thread is None:
                raise invalid_state()
            reference = validate_artifact_reference(row, thread)
            if row["state"] == "published":
                guard.require_proof(row)
                if (
                    reference.sha256 != hashlib.sha256(row["body"]).hexdigest()
                    or len(records(row["body"])) != reference.records
                ):
                    raise invalid_state()
            elif row["state"] != "expired" or row["body"] is not None:
                raise invalid_state()
        return tuple(threads.values())
    finally:
        await database.close()


def validate_product_state(
    tree: PrivateStateTree,
    paths: tuple[str, ...],
    control: MaintenanceIOControl,
) -> tuple[UUID, UUID]:
    """复制完成后核验所有原事实；成功不授予公开读取或高风险效果重放权限。

    Args:
        tree: 要核验的状态树。
        paths: 树里的受管文件清单。
        control: 期限与取消的检查点。

    Returns:
        密钥文件记录的`(store_id, key_id)`。

    Raises:
        KernelError: `product_backup_state_version_unsupported`，有Store由旧版本写入；
            `product_backup_state_invalid`，Schema、来源认证或跨库引用不一致；
            `product_backup_not_quiet`，仍有未过期的租约或运行中的进程；以及各Store的
            只读Reader抛出的错误。
    """
    process = PROCESS_DATABASE in paths
    _require_current_formats(tree.path, control)
    _schemas(tree.path, process, control)
    with verification_publication_binding(tree) as binding:
        threads = asyncio.run(_session_facts(tree.path, binding, control))
        validate_state_records(tree, threads, paths, control)
        control.checkpoint()
        return binding.artifact.identity()


async def _workspaces(
    tree: PrivateStateTree, binding: SessionPublicationBinding, control: MaintenanceIOControl
) -> tuple[str, ...]:
    """在只读事务里加载全部Thread投影，返回它们记录的Workspace路径。

    Args:
        tree: 状态树。
        binding: 只验真的Session发布Binding，用来认证投影。
        control: 期限与取消的检查点。

    Returns:
        每个Thread的Workspace路径，顺序与投影加载顺序相同，可能重复。
    """
    database = await aiosqlite.connect((tree.path / "sessions.db").as_uri() + "?mode=ro", uri=True)
    try:
        database.row_factory = aiosqlite.Row
        await database.set_progress_handler(control.interrupt, 1000)
        await database.execute("PRAGMA query_only=ON")
        await database.execute("BEGIN")
        facts = await load_thread_facts(database, binding)
        return tuple(fact.thread.workspace for fact in facts)
    finally:
        await database.close()


def require_backup_outside_workspaces(
    tree: PrivateStateTree, destination: Path, control: MaintenanceIOControl
) -> None:
    """复制Key之前，从原认证投影核对目标，避免把私有备份写入用户Git工作区。

    备份里含Session密钥；若备份目录位于某个Workspace之内，密钥会进入用户的Git仓库或被工具读取。
    读取投影之前先按旧数据规则检查状态树（`_require_current_formats`）：当前版本只能读取当前格式的
    投影，旧版本写下的状态必须得到“旧版本写入”的明确说明，而不是读取投影时的来源无法证明。

    Args:
        tree: 状态树。
        destination: 规范化后的备份目录。
        control: 期限与取消的检查点。

    Raises:
        KernelError: `product_backup_state_version_unsupported`，状态树里有旧版本写下的数据；
            `product_backup_workspace_overlap`，备份目录与某个Thread的Workspace互相包含；
            以及读取密钥、认证投影的错误。
    """
    _require_current_formats(tree.path, control)
    with verification_publication_binding(tree) as binding:
        for workspace in asyncio.run(_workspaces(tree, binding, control)):
            control.checkpoint()
            root = Path(workspace).resolve(strict=False)
            if destination.is_relative_to(root) or root.is_relative_to(destination):
                raise KernelError(
                    "product_backup_workspace_overlap", "备份目录不能与受管Workspace重叠"
                )
