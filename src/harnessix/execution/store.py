"""以SQLite不可变保存Execution Plan与Approval Checkpoint，并校验重复写一致性。

写入的每条记录先按合同重新校验，读出时再校验一次；库里的内容与合同不符时按损坏处理，
不尝试修复。本模块不构建计划，不判断批准是否有效（见`contracts.execution_is_approved`），
也不保存进程租约或沙箱配置。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Annotated
from uuid import UUID

from pydantic import Field, TypeAdapter, ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import PolicyDecisionKind
from harnessix.execution.contracts import (
    ExecutionApprovalCheckpoint,
    ExecutionPlan,
    ExecutionPlanV2,
)
from harnessix.execution.versioned_contracts import ExecutionPlanV3
from harnessix.sqlite_database import (
    ensure_schema_version,
    open_private_database,
    prepare_private_parent,
    readonly_database,
)
from harnessix.workspace.blob_read_control import workspace_blob_read_boundary
from harnessix.workspace.parent_closure_codec import read_workspace_parent_closure

# 存储版本。新库写入"1"；第一次保存v3计划时在同一事务内升为"2"。本程序两个版本都能打开，
# 其余版本一律拒绝。
_SCHEMA_VERSION = "1"
# 库里保存过v3计划（引用完整父目录历史）之后的存储版本；版本为"2"的库表结构与"1"相同，只表示
# 其中可能有v3计划。只接受版本"1"的程序按`ensure_schema_version`的规则会拒绝打开它。
_PARENT_CLOSURE_SCHEMA_VERSION = "2"
# 本库能保存与读出的全部计划代际。
ExecutionPlanAny = ExecutionPlan | ExecutionPlanV2 | ExecutionPlanV3
# 解析没有`spec_version`键的旧记录：只在v1与v2之间按字段形状选择，不会解析成v3。
_LEGACY_PLAN_ADAPTER: TypeAdapter[ExecutionPlan | ExecutionPlanV2] = TypeAdapter(
    ExecutionPlan | ExecutionPlanV2
)
# 解析带`spec_version`的记录：按该字段的值精确选择代际。
_PLAN_ADAPTER: TypeAdapter[ExecutionPlanAny] = TypeAdapter(
    Annotated[ExecutionPlanAny, Field(discriminator="spec_version")]
)


class _ExecutionStoreSchema:
    """仅初始化和读取执行存储代际，不在只读打开时迁移。

    `SQLiteExecutionPlanStore`的混入类，提供建表与版本核对两步。
    """

    # 由`SQLiteExecutionPlanStore.__init__`打开的连接。
    _db: sqlite3.Connection

    def _initialize(self) -> None:
        """读写打开时建立元数据表、核对存储版本，并创建计划表、索引与审批表。

        表结构：`execution_plans`按`plan_id`保存指纹、Workspace标识与修订号、计划JSON正文，
        并按Workspace建索引；`execution_approvals`按`plan_id`保存计划指纹与检查点JSON正文，
        外键指向计划表。全部用`IF NOT EXISTS`，重复打开不改变已有数据。

        Raises:
            KernelError: `execution_store_version`，已有库的版本不是"1"或"2"。
            sqlite3.Error: 建表失败。
        """
        ensure_schema_version(
            self._db,
            metadata_table="execution_store_metadata",
            current=_SCHEMA_VERSION,
            accepted={_PARENT_CLOSURE_SCHEMA_VERSION},
            mismatch=KernelError("execution_store_version", "Execution Plan存储版本不受支持"),
        )
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS execution_plans (
                plan_id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                workspace_revision TEXT NOT NULL,
                payload TEXT NOT NULL
            ) STRICT;
            CREATE INDEX IF NOT EXISTS execution_plans_workspace
                ON execution_plans(workspace_id, workspace_revision);
            CREATE TABLE IF NOT EXISTS execution_approvals (
                plan_id TEXT PRIMARY KEY,
                plan_fingerprint TEXT NOT NULL,
                payload TEXT NOT NULL,
                FOREIGN KEY(plan_id) REFERENCES execution_plans(plan_id)
            ) STRICT;
            """
        )

    def _check_schema(self) -> None:
        """只读打开时核对存储版本，不建表、不升版本。

        Raises:
            KernelError: `execution_store_version`，库里没有版本记录，或版本不是"1"或"2"。
            sqlite3.Error: 元数据表不存在或读取失败。
        """
        row = self._db.execute(
            "SELECT value FROM execution_store_metadata WHERE key = 'schema_version'"
        ).fetchone()
        if row is None or row[0] not in {_SCHEMA_VERSION, _PARENT_CLOSURE_SCHEMA_VERSION}:
            raise KernelError("execution_store_version", "Execution Plan存储版本不受支持")


class _ExecutionPlanValidation:
    """严格分派领域代际，并在完整父历史验真后返回计划。

    `SQLiteExecutionPlanStore`的混入类；写入前与读出后都经这里校验。
    """

    # 按SHA-256读取Workspace对象的端口；`None`表示没有端口，v3计划无法保存或读取。
    _read_blob: Callable[[str], bytes] | None
    # 验真父目录历史时反复调用的检查点，可在其中抛出取消或超时。
    _checkpoint: Callable[[], None]

    def _validate_plan(self, plan: ExecutionPlanAny) -> ExecutionPlanAny:
        """写入前把计划序列化成JSON再按持久化合同解析一次，返回解析得到的新对象。

        经JSON往返，`model_construct`等绕过校验构造的对象也必须符合合同；v3计划还要验真
        父目录历史（见`_decode_plan`）。

        Args:
            plan: 调用方要保存的计划。

        Returns:
            由序列化结果重新解析出的计划，与`plan`同代际、同内容。

        Raises:
            KernelError: `execution_plan_invalid`，序列化失败、解析失败或v3父目录历史缺失、损坏；
                以及读取端口与检查点抛出的其他错误。
        """
        try:
            payload = plan.model_dump_json(warnings="error")
        except (ValidationError, ValueError, TypeError):
            raise KernelError("execution_plan_invalid", "Execution Plan不符合持久化契约") from None
        return self._decode_plan(payload, error_code="execution_plan_invalid")

    def _decode_plan(self, payload: str, *, error_code: str) -> ExecutionPlanAny:
        """把一条计划的JSON按`spec_version`严格解析成对应代际，并核对v3计划引用的父目录历史。

        没有`spec_version`键的旧记录只按v1/v2解析，不会被当成v3。v3计划必须能通过`read_blob`读回并验
        真完整父目录历史：没有读取端口或历史损坏时以`error_code`失败；读取端口和`checkpoint`抛出的其
        他错误（取消、超时等）原样传播，不改写成损坏。

        Args:
            payload: 一条计划的JSON正文。
            error_code: 失败时使用的错误码：写入前校验用`execution_plan_invalid`，读出时用
                `execution_store_corrupt`。

        Returns:
            按严格模式解析出的计划（v1、v2或v3）。

        Raises:
            KernelError: `error_code`，JSON无效、不符合任一代际合同、v3没有读取端口或父目录历史
                损坏（`workspace_closure_corrupt`）；读取父目录历史时的其他`KernelError`原样传出。
        """
        try:
            value = json.loads(payload)
            if isinstance(value, dict) and "spec_version" not in value:
                # 缺省标签仅沿原旧代际Reader解析，不补签或降级新历史。
                plan: ExecutionPlanAny = _LEGACY_PLAN_ADAPTER.validate_json(payload, strict=True)
            else:
                plan = _PLAN_ADAPTER.validate_json(payload, strict=True)
        except (ValidationError, ValueError, TypeError, RecursionError):
            raise KernelError(error_code, "Execution Plan不符合持久化契约") from None
        if isinstance(plan, ExecutionPlanV3):
            if self._read_blob is None:
                raise KernelError(error_code, "Execution Plan缺少完整父目录历史读取端口")
            with workspace_blob_read_boundary(self._read_blob) as read:
                try:
                    read_workspace_parent_closure(plan.workspace, read, checkpoint=self._checkpoint)
                except KernelError as error:
                    if error.code != "workspace_closure_corrupt":
                        raise
                    raise KernelError(error_code, "Execution Plan父目录历史损坏") from None
        return plan

    @staticmethod
    def _validate_approval(
        checkpoint: ExecutionApprovalCheckpoint,
    ) -> ExecutionApprovalCheckpoint:
        """写入前把审批检查点经JSON往返重新校验。

        Args:
            checkpoint: 调用方要记录的检查点。

        Returns:
            重新解析出的检查点。

        Raises:
            KernelError: `approval_invalid`，检查点不符合合同。
        """
        try:
            return ExecutionApprovalCheckpoint.model_validate_json(
                checkpoint.model_dump_json(warnings="error")
            )
        except (ValidationError, ValueError, TypeError):
            raise KernelError("approval_invalid", "Execution审批不符合持久化契约") from None


class SQLiteExecutionPlanStore(_ExecutionStoreSchema, _ExecutionPlanValidation):
    """持久化不可变ExecutionPlan和一次性审批检查点。

    一个计划标识只能绑定一份内容，一份计划只能有一个审批决定；用相同内容重复写入是幂等的，
    内容不同则报冲突。记录写入后不会被更新或删除。

    每个实例独占一个SQLite连接，由创建者调用`close()`或用`with`关闭。写入都在`BEGIN IMMEDIATE`事务内
    完成，失败即回滚；多个进程各自打开同一个库时由SQLite的写锁串行化。
    """

    def __init__(
        self,
        path: str | Path,
        *,
        read_only: bool = False,
        read_blob: Callable[[str], bytes] | None = None,
        checkpoint: Callable[[], None] | None = None,
    ) -> None:
        """打开计划库；读写方式下必要时创建库文件、父目录和表结构。

        Args:
            path: 数据库文件路径。读写方式会创建父目录并把权限收为0700（POSIX）。
            read_only: 为真时以只读方式打开已有的库，不创建、不迁移，只核对存储版本。
            read_blob: 按SHA-256读取Workspace对象的端口，用来验真v3计划的完整父目录历史；
                不提供时v3计划无法保存或读取。
            checkpoint: 验真父目录历史的过程中被反复调用的检查点，可在其中抛出取消或超时；
                省略时不检查。

        Raises:
            KernelError: `execution_store_version`，库的存储版本不受支持。
            sqlite3.Error: 库无法打开，或只读方式下库不存在。
            任一失败时连接已关闭。
        """
        self._path = Path(path)
        # 连接已关闭；`close`据此保证只关闭一次。
        self._closed = False
        self._read_blob = read_blob
        self._checkpoint = checkpoint if checkpoint is not None else lambda: None
        # 只读方式：打开已有库并核对版本，失败时关闭连接再抛出。
        if read_only:
            self._db = readonly_database(self._path)
            try:
                self._check_schema()
            except BaseException:
                self.close()
                raise
            return
        # 读写方式：准备私有父目录、打开库并建表。
        prepare_private_parent(self._path)
        self._db = open_private_database(self._path)
        try:
            self._initialize()
        except BaseException:
            self._db.close()
            self._closed = True
            raise

    def save_plan(self, plan: ExecutionPlanAny) -> None:
        """保存一份计划；同一标识下重复保存字节相同的计划是幂等的。

        计划先按持久化合同重新校验（v3还要验真父目录历史）。第一次保存v3计划会在同一事务内把存
        储版本升为"2"。

        流程：
        1. 事务外校验计划并序列化正文；
        2. `BEGIN IMMEDIATE`取得写锁，读出该标识已有的记录；
        3. 没有记录时插入；有记录时指纹与正文必须与本次完全相同，否则报冲突；
        4. 本次是v3计划时，把存储版本从"1"升为"2"（已是"2"时不变）；
        5. 提交。第2～5步任一失败（含`BaseException`）都回滚事务后原样抛出，库不变。

        Args:
            plan: 要保存的计划（v1、v2或v3）。

        Raises:
            KernelError: `execution_plan_invalid`，计划不符合持久化合同，或v3计划的父目录历史缺失、
                损坏、没有读取端口；`execution_plan_conflict`，该标识已经保存了不同内容。
            sqlite3.Error: 写入失败；事务已回滚。
        """
        # 1. 校验与序列化在取写锁之前完成，读父目录历史不占用写锁。
        checked = self._validate_plan(plan)
        payload = checked.model_dump_json(warnings="error")
        try:
            # 2～3. 写锁内比对已有记录，保证并发写入同一标识时只有一份内容。
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT fingerprint, payload FROM execution_plans WHERE plan_id = ?",
                (str(checked.plan_id),),
            ).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO execution_plans VALUES (?, ?, ?, ?, ?)",
                    (
                        str(checked.plan_id),
                        checked.fingerprint,
                        checked.workspace.workspace_id,
                        checked.workspace.revision,
                        payload,
                    ),
                )
            elif row != (checked.fingerprint, payload):
                raise KernelError("execution_plan_conflict", "Execution Plan标识已经绑定其他内容")
            # 4. 库里有了v3计划，版本升为"2"（条件更新，已是"2"时不变）。
            if isinstance(checked, ExecutionPlanV3):
                self._db.execute(
                    "UPDATE execution_store_metadata SET value = ? "
                    "WHERE key = 'schema_version' AND value = '1'",
                    (_PARENT_CLOSURE_SCHEMA_VERSION,),
                )
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def load_plan(self, plan_id: UUID) -> ExecutionPlanAny:
        """读出指定标识的计划，并按合同重新校验后返回。

        Args:
            plan_id: 计划标识。

        Returns:
            按记录里的`spec_version`解析出的计划（v1、v2或v3）。

        Raises:
            KernelError: `execution_plan_not_found`，没有这个标识；`execution_store_corrupt`，
                库里的记录不符合合同，或v3计划的父目录历史无法验真；读取父目录历史时的其他
                `KernelError`（例如检查点抛出的取消）原样传出。
        """
        row = self._db.execute(
            "SELECT payload FROM execution_plans WHERE plan_id = ?", (str(plan_id),)
        ).fetchone()
        if row is None:
            raise KernelError("execution_plan_not_found", "Execution Plan不存在")
        return self._decode_plan(row[0], error_code="execution_store_corrupt")

    def record_approval(self, checkpoint: ExecutionApprovalCheckpoint) -> None:
        """为一份需要审批的计划记录审批决定；重复记录完全相同的决定是幂等的。

        只接受策略为“需要审批”的计划，并且检查点绑定的指纹必须等于库中计划的指纹。批准与拒绝都记录在
        这里，是否放行由调用方用`execution_is_approved`判断。

        流程：
        1. 事务外校验检查点并序列化正文；
        2. `BEGIN IMMEDIATE`取得写锁，读出并解析库中的计划（v3在写锁内验真父目录历史）；
        3. 计划指纹必须等于检查点绑定的指纹，计划策略必须是`require_approval`；
        4. 没有审批记录时插入；已有时必须与本次完全相同，否则报冲突；
        5. 提交。第2～5步任一失败都回滚事务后原样抛出，库不变。

        Args:
            checkpoint: 要记录的审批检查点（批准或拒绝）。

        Raises:
            KernelError: `approval_invalid`，检查点不符合合同；`execution_plan_not_found`，
                计划不存在；`execution_store_corrupt`，库中的计划已损坏；`approval_plan_mismatch`，
                指纹不符或计划不需要审批；`approval_conflict`，该计划已经记录了不同的决定。
            sqlite3.Error: 写入失败；事务已回滚。
        """
        # 1. 校验与序列化。
        checked = self._validate_approval(checkpoint)
        payload = checked.model_dump_json(warnings="error")
        try:
            # 2. 写锁内读出计划，保证核对与插入之间计划不会被并发写入改变。
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT payload FROM execution_plans WHERE plan_id = ?",
                (str(checked.plan_id),),
            ).fetchone()
            if row is None:
                raise KernelError("execution_plan_not_found", "审批对应的Execution Plan不存在")
            plan = self._decode_plan(row[0], error_code="execution_store_corrupt")
            # 3. 只有策略要求审批、且指纹相同的计划才接受审批记录。
            if (
                plan.fingerprint != checked.plan_fingerprint
                or plan.policy.decision is not PolicyDecisionKind.REQUIRE_APPROVAL
            ):
                raise KernelError("approval_plan_mismatch", "审批没有绑定待批准Execution Plan")
            # 4. 一个计划只有一个决定：相同决定幂等，不同决定冲突。
            existing = self._db.execute(
                "SELECT plan_fingerprint, payload FROM execution_approvals WHERE plan_id = ?",
                (str(checked.plan_id),),
            ).fetchone()
            if existing is None:
                self._db.execute(
                    "INSERT INTO execution_approvals VALUES (?, ?, ?)",
                    (str(checked.plan_id), checked.plan_fingerprint, payload),
                )
            elif existing != (checked.plan_fingerprint, payload):
                raise KernelError("approval_conflict", "Execution Plan已经记录其他审批决定")
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def load_approval(self, plan_id: UUID) -> ExecutionApprovalCheckpoint | None:
        """读出指定计划的审批检查点，并核对它仍然绑定库中的那份计划。

        两次读取（审批记录、计划）不在同一事务里；记录写入后不会更新或删除，所以两次读到的仍是
        同一对内容。

        Args:
            plan_id: 计划标识。

        Returns:
            检查点；该计划还没有审批记录时为`None`。

        Raises:
            KernelError: `execution_store_corrupt`，审批记录或对应的计划不符合合同，或两者的标识、
                指纹、策略互相不一致；以及`load_plan`传出的错误（`execution_plan_not_found`等）。
        """
        row = self._db.execute(
            "SELECT payload FROM execution_approvals WHERE plan_id = ?", (str(plan_id),)
        ).fetchone()
        if row is None:
            return None
        plan = self.load_plan(plan_id)
        try:
            checkpoint = ExecutionApprovalCheckpoint.model_validate_json(row[0], strict=True)
            if (
                checkpoint.plan_id != plan_id
                or checkpoint.plan_fingerprint != plan.fingerprint
                or plan.policy.decision is not PolicyDecisionKind.REQUIRE_APPROVAL
            ):
                raise ValueError
            return checkpoint
        except (ValidationError, ValueError, TypeError):
            raise KernelError("execution_store_corrupt", "Execution审批存储记录损坏") from None

    def close(self) -> None:
        """关闭数据库连接；可以重复调用。"""
        if not self._closed:
            self._db.close()
            self._closed = True

    def __enter__(self) -> SQLiteExecutionPlanStore:
        """返回存储本身；构造函数已打开连接。"""
        return self

    def __exit__(self, *_: object) -> None:
        """退出`with`时关闭连接；不吞掉异常。"""
        self.close()
