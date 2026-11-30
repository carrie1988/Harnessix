"""Action审计库：以SQLite保存不可变的Route计划、Route当前投影和只增的哈希链审计事件。

三张表：`action_route_plans`保存规划时冻结的计划，写入后不再修改；`action_route_snapshots`是每份
计划的当前状态、序号与最后一条事件的摘要；`action_audit_events`是每次状态迁移追加的一条事件，
相邻事件以摘要相连。状态迁移、Operation账本与宿主所有权分别由`transition_store.py`、
`operation_store.py`、`ownership_store.py`里的Mixin提供，`SQLiteActionAuditStore`把它们组合在
同一个连接上。

读取不信任单张表：`load`核对计划、投影与最后一条事件一致，`events`核对整条哈希链；
不一致即报`action_audit_store_corrupt`，不尝试修复。

本库不保存输出正文（只有摘要），不持有执行器或Secret，也不保存批准检查点（在Execution Plan库）。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from uuid import UUID

from pydantic import Field, TypeAdapter, ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.sqlite_database import (
    ensure_schema_version,
    open_private_database,
    prepare_private_parent,
    readonly_database,
)
from harnessix.trusted_actions.contracts import (
    ActionAuditEvent,
    ActionRoutePlan,
    ActionRouteSnapshot,
    ActionRouteState,
    build_audit_event,
)
from harnessix.trusted_actions.operation_store import (
    ActionOperationStoreMixin,
    initialize_action_operation_schema,
)
from harnessix.trusted_actions.ownership_store import (
    ActionOwnershipStoreMixin,
    initialize_action_owner_schema,
)
from harnessix.trusted_actions.transition_store import ActionTransitionStoreMixin
from harnessix.trusted_actions.versioned_contracts import ActionRoutePlanV2, ActionRouteSnapshotV2
from harnessix.workspace.blob_read_control import read_workspace_blob
from harnessix.workspace.native_observation_io import UpstreamCheckpointError
from harnessix.workspace.parent_closure_codec import read_workspace_parent_closure
from harnessix.workspace.snapshot_ports import (
    WorkspacePureProgressFactory,
    observed_workspace_pure_progress,
    protected_workspace_pure_progress,
)
from harnessix.workspace.terminal_read_control import (
    run_store_read_checkpoint,
    terminal_parent_reader,
)

# 存储版本。新库写入"2"；版本"1"的库打开时补齐Owner代次与Operation表后升到"2"。
# 库里第一次保存第2版计划（带完整父目录历史）时升到"3"：只认识旧版本的程序打开这样的库时，
# 会因版本不被接受而拒绝，不会把读不懂的计划当成损坏。
_SCHEMA_VERSION = "2"
# 库里保存过第2版计划之后的存储版本，见上一条注释。
_PARENT_CLOSURE_SCHEMA_VERSION = "3"
# 本库能保存与读出的Route计划：第1版或第2版（带完整父目录历史）。
ActionRoutePlanAny = ActionRoutePlan | ActionRoutePlanV2
# 与`ActionRoutePlanAny`对应的Route投影：第1版计划配第1版投影，第2版计划配第2版投影。
ActionRouteSnapshotAny = ActionRouteSnapshot | ActionRouteSnapshotV2
# 按`spec_version`区分两版计划的严格解码器；只用于带`spec_version`键的计划JSON。
_PLAN_ADAPTER: TypeAdapter[ActionRoutePlanAny] = TypeAdapter(
    Annotated[ActionRoutePlanAny, Field(discriminator="spec_version")]
)


def _check_read_checkpoint(checkpoint: Callable[[], None] | None) -> None:
    """在一次读取开始前调用调用方给出的取消与期限检查；未给出时不做任何事。

    Args:
        checkpoint: 取消与期限检查；抛出的异常原样向上传播，读取随之中止。None表示不检查，
            与不带该参数的旧调用行为相同。
    """
    if checkpoint is not None:
        checkpoint()


def _decode_plan(payload: str) -> ActionRoutePlanAny:
    """把计划行里的JSON严格解码为第1版或第2版Route计划。

    没有`spec_version`键的JSON只按第1版解码（第1版模型给该键提供默认值）；带键的按键值选择版本。
    因此没有版本标签的JSON不会被当作第2版接受。

    Args:
        payload: 计划行`payload`列的JSON文本。

    Returns:
        解码并通过全部合同校验的计划。

    Raises:
        ValidationError: JSON不符合合同，包括摘要与指纹不一致。
        ValueError: `payload`不是合法JSON（`json.JSONDecodeError`是它的子类）。
    """
    value = json.loads(payload)
    if isinstance(value, dict) and "spec_version" not in value:
        # 原Route1默认值只在旧模型内生效，不修改正文或接纳无标签Route2。
        return ActionRoutePlan.model_validate_json(payload, strict=True)
    return _PLAN_ADAPTER.validate_json(payload, strict=True)


def _validate_plan(plan: ActionRoutePlanAny) -> ActionRoutePlanAny:
    """把调用方给出的计划经JSON往返重新校验，得到可以写库的计划。

    往返校验防止调用方用`model_construct`等方式绕过合同校验的对象直接进入持久化。

    Args:
        plan: 待保存的Route计划。

    Returns:
        由JSON重新解码、通过全部合同校验的计划对象。

    Raises:
        KernelError: `action_route_plan_invalid`，计划无法序列化或不符合合同。
    """
    try:
        return _decode_plan(plan.model_dump_json(warnings="error"))
    except (ValidationError, ValueError, TypeError, RecursionError):
        raise KernelError("action_route_plan_invalid", "Action Route Plan不符合契约") from None


def _is_event_bound_to_plan(
    event: ActionAuditEvent, plan_id: UUID, plan: ActionRoutePlanAny
) -> bool:
    """判断审计事件是否绑定这份计划：计划ID、计划指纹、资源摘要、策略ID与策略版本都相同。

    Args:
        event: 从事件表解码出的审计事件。
        plan_id: 正在读取的计划ID。
        plan: 从计划表解码出的计划。

    Returns:
        五项全部相同时为True；任一项不同时为False，调用方据此报`action_audit_store_corrupt`。
    """
    return (
        event.plan_id == plan_id
        and event.plan_fingerprint == plan.fingerprint
        and event.resource_sha256 == plan.resources_sha256
        and event.policy_id == plan.execution.policy.policy_id
        and event.policy_version == plan.execution.policy.version
    )


def _is_event_linked(
    event: ActionAuditEvent,
    sequence: int,
    previous_digest: str | None,
    previous_state: str | None,
) -> bool:
    """判断事件是否以序号`sequence`接在前一条事件之后。

    接上的条件：事件序号等于`sequence`，`previous_digest`等于前一条事件的摘要，`from_state`等于
    前一条事件的目标状态。第1条事件没有前一条，两者都应为None。

    Args:
        event: 待核对的审计事件。
        sequence: 这条事件应有的序号，从1起。
        previous_digest: 前一条事件的`digest`；核对第1条时为None。
        previous_state: 前一条事件的`to_state`；核对第1条时为None。

    Returns:
        三项条件全部成立时为True，否则为False。
    """
    return (
        event.sequence == sequence
        and event.previous_digest == previous_digest
        and event.from_state == previous_state
    )


def _is_projection_tail(
    event: ActionAuditEvent, snapshot: ActionRouteSnapshotAny, *, stored_digest: object
) -> bool:
    """判断事件是否正是投影记录的最后一条事件。

    条件全部成立才是：事件序号与目标状态等于投影的序号与状态，事件摘要等于投影记录的最后事件
    摘要，也等于事件行摘要列的值`stored_digest`。

    Args:
        event: 按投影序号从事件表读出并解码的事件。
        snapshot: 由投影行构造的Route投影。
        stored_digest: 事件行`digest`列的原始值，未经类型转换。

    Returns:
        全部条件成立时为True，否则为False。
    """
    return (
        event.sequence == snapshot.sequence
        and event.to_state == snapshot.state
        and event.digest == snapshot.last_event_digest
        and event.digest == stored_digest
    )


def _build_route_snapshot(
    plan: ActionRoutePlanAny, snapshot_row: tuple[Any, ...]
) -> ActionRouteSnapshotAny:
    """由计划与投影行构造Route投影；第2版计划构造第2版投影。

    Args:
        plan: 已解码的Route计划。
        snapshot_row: 投影表的一行：(状态, 序号, 最后事件摘要, ISO 8601格式的更新时间)。

    Returns:
        第1版计划对应`ActionRouteSnapshot`，第2版计划对应`ActionRouteSnapshotV2`。

    Raises:
        ValidationError: 投影行的字段不合合同。
        ValueError: 更新时间不是ISO 8601格式。
        TypeError: 更新时间不是字符串。
    """
    state, sequence, last_event_digest, updated_at = snapshot_row
    if isinstance(plan, ActionRoutePlanV2):
        return ActionRouteSnapshotV2(
            plan=plan,
            state=state,
            sequence=sequence,
            last_event_digest=last_event_digest,
            updated_at=datetime.fromisoformat(updated_at),
        )
    return ActionRouteSnapshot(
        plan=plan,
        state=state,
        sequence=sequence,
        last_event_digest=last_event_digest,
        updated_at=datetime.fromisoformat(updated_at),
    )


class _ActionAuditSchema:
    """建表、核对与升级审计库的存储版本；由`SQLiteActionAuditStore`在打开库时调用。

    存储版本："1"是没有Owner代次与Operation表的旧库，打开时补齐后升为"2"；"2"是当前新库；
    "3"表示库里保存过第2版计划，只认识"1"与"2"的旧程序会拒绝打开。
    """

    # 审计库的SQLite连接，由组合类在`__init__`里打开。
    _db: sqlite3.Connection

    def _initialize(self) -> None:
        """以读写方式建立或升级审计库的表结构。

        流程：
        1. `ensure_schema_version`建立元数据表并核对版本：新库写入"2"，已有库只接受"1"、"2"、"3"；
        2. 建立计划、投影与事件三张表（已存在则跳过）；
        3. 补齐Owner代次元数据与Operation表（`initialize_action_owner_schema`、
           `initialize_action_operation_schema`，都可重复执行）；
        4. 原版本为"1"时把版本改为"2"；原版本为"3"时保持"3"。

        Raises:
            KernelError: `action_audit_store_version`，库里的版本不在可接受的集合里。
            sqlite3.Error: 建表或写元数据失败。
        """
        previous_version = ensure_schema_version(
            self._db,
            metadata_table="action_audit_metadata",
            current=_SCHEMA_VERSION,
            accepted={"1", _PARENT_CLOSURE_SCHEMA_VERSION},
            mismatch=KernelError("action_audit_store_version", "Action审计存储版本不受支持"),
        )
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS action_route_plans (
                plan_id TEXT PRIMARY KEY,
                invocation_id TEXT NOT NULL UNIQUE,
                fingerprint TEXT NOT NULL,
                payload TEXT NOT NULL
            ) STRICT;
            CREATE TABLE IF NOT EXISTS action_route_snapshots (
                plan_id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                last_event_digest TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(plan_id) REFERENCES action_route_plans(plan_id)
            ) STRICT;
            CREATE TABLE IF NOT EXISTS action_audit_events (
                plan_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                digest TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY(plan_id, sequence),
                UNIQUE(digest),
                FOREIGN KEY(plan_id) REFERENCES action_route_plans(plan_id)
            ) STRICT;
            """
        )
        initialize_action_owner_schema(self._db)
        initialize_action_operation_schema(self._db)
        if previous_version == "1":
            self._db.execute(
                "UPDATE action_audit_metadata SET value = ? WHERE key = 'schema_version'",
                (_SCHEMA_VERSION,),
            )

    def _check_schema(self) -> None:
        """只读打开时核对库里的存储版本，不建表、不升级。

        Raises:
            KernelError: `action_audit_store_version`，没有版本记录，或版本不是"1"、"2"、"3"之一。
            sqlite3.Error: 元数据表不存在或无法读取。
        """
        row = self._db.execute(
            "SELECT value FROM action_audit_metadata WHERE key = 'schema_version'"
        ).fetchone()
        if row is None or row[0] not in {"1", _SCHEMA_VERSION, _PARENT_CLOSURE_SCHEMA_VERSION}:
            raise KernelError("action_audit_store_version", "Action审计存储版本不受支持")


class _ActionRouteClosureReader:
    """完整读出第2版计划的父目录历史，区分历史损坏与上游控制异常（取消、期限、读端口错误）。"""

    # 按摘要读取父目录历史Blob的端口；None表示本Store没有该端口，遇到第2版计划时报错。
    _read_blob: Callable[[str], bytes] | None
    # 构造Store时给出的取消与期限检查；未给出时是不做任何事的函数。
    _checkpoint: Callable[[], None]

    def _validate_parent_closure(
        self,
        plan: ActionRoutePlanAny,
        *,
        error_code: str,
        checkpoint: Callable[[], None] | None = None,
        pure_progress: WorkspacePureProgressFactory | None = None,
    ) -> None:
        """第2版计划必须能完整读出其快照的父目录历史；第1版计划直接通过。

        两类失败不能混淆：历史本身损坏时报`error_code`；读取期间由取消、期限检查点或读端口抛出的
        异常原样向上传播。后者先包进`UpstreamCheckpointError`穿过解码层，在出口处解包，
        否则一次用户取消会被误报成审计库损坏。

        流程：
        1. 第1版计划直接返回；
        2. 选读端口：处于同步末端读取作用域时用作用域的读端口，否则用构造Store时给出的端口；
           两者都没有时以`error_code`失败；
        3. 用`read_workspace_parent_closure`逐个读出并核对父目录历史，期间每一步都运行检查点；
        4. 出口处把本函数包装过的上游异常解包后原样抛出，把`workspace_closure_corrupt`
           改报为`error_code`，其余`KernelError`原样抛出。

        Args:
            plan: 要核对的Route计划；只有第2版计划带父目录历史。
            error_code: 历史损坏或缺少读端口时使用的错误码；保存时是
                `action_route_plan_invalid`，读取时是`action_audit_store_corrupt`。
            checkpoint: 本次读取额外的取消与期限检查，与Store自带的检查一起运行；None表示没有。
            pure_progress: 解码时纯计算阶段的进度检查点工厂；None表示不在纯计算阶段插入检查。

        Raises:
            KernelError: 以`error_code`为码，历史损坏（含读端口报Blob损坏或无效）或缺少读端口；
                解码层的其他`KernelError`原样抛出。
            BaseException: 检查点或读端口抛出的取消、期限与其他异常，原样抛出。
        """
        if not isinstance(plan, ActionRoutePlanV2):
            return
        read_blob = terminal_parent_reader(self) or self._read_blob
        if read_blob is None:
            raise KernelError(error_code, "Action Route Plan缺少完整父目录历史读取端口")
        # 本函数自己包装过的上游异常；出口处只解包这些对象，别处包装的同类异常照常传播。
        owned_errors: list[UpstreamCheckpointError] = []

        def mark(error: BaseException) -> UpstreamCheckpointError:
            """把上游异常包装为`UpstreamCheckpointError`并登记为本函数所有。

            Args:
                error: 检查点或读端口抛出的原异常。

            Returns:
                包装后的异常，调用方负责抛出。
            """
            marked = UpstreamCheckpointError(error)
            owned_errors.append(marked)
            return marked

        def read(digest: str) -> bytes:
            """按摘要读出一个父目录历史Blob；读端口的非损坏异常一律包装为上游异常。

            Args:
                digest: Blob的SHA-256摘要。

            Returns:
                Blob的原始字节。

            Raises:
                KernelError: `delivery_blob_corrupt`或`delivery_blob_invalid`，Blob内容损坏。
                UpstreamCheckpointError: 读端口抛出的其他异常，已登记为本函数所有。
            """
            assert read_blob is not None
            try:
                return read_workspace_blob(read_blob, digest, mark)
            except KernelError as error:
                if error.code in {"delivery_blob_corrupt", "delivery_blob_invalid"}:
                    raise
                raise mark(error) from None
            except BaseException as error:
                if any(error is marked for marked in owned_errors):
                    raise
                raise mark(error) from None

        def check() -> None:
            """依次运行Store的检查点与本次读取的`checkpoint`，抛出的异常一律包装为上游异常。

            Raises:
                UpstreamCheckpointError: 任一检查点抛出异常，已登记为本函数所有。
            """
            try:
                run_store_read_checkpoint(self, self._checkpoint)
                if checkpoint is not None:
                    checkpoint()
            except BaseException as error:
                # 上游控制不能因错误码恰与历史损坏相同而被重分类。
                raise mark(error) from None

        # 读出并核对完整父目录历史；出口处把上游异常与历史损坏分开处理。
        try:
            if pure_progress is None:
                read_workspace_parent_closure(plan.execution.workspace, read, checkpoint=check)
            else:
                read_workspace_parent_closure(
                    plan.execution.workspace,
                    read,
                    checkpoint=check,
                    pure_progress=protected_workspace_pure_progress(
                        observed_workspace_pure_progress(
                            pure_progress, lambda: run_store_read_checkpoint(self, self._checkpoint)
                        ),
                        mark_error=mark,
                    ),
                )
        except UpstreamCheckpointError as error:
            if not any(error is marked for marked in owned_errors):
                raise
            raise error.error from None
        except KernelError as error:
            if error.code != "workspace_closure_corrupt":
                raise
            raise KernelError(error_code, "Action Route Plan父目录历史损坏") from None


class _ActionAuditHistoryReader:
    """读出一份计划的全部审计事件，并核对它们绑定当前计划、连成完整的哈希链。"""

    # 审计库的SQLite连接，由组合类在`__init__`里打开。
    _db: sqlite3.Connection

    if TYPE_CHECKING:

        def load(self, plan_id: UUID) -> ActionRouteSnapshotAny: ...

    def events(self, plan_id: UUID) -> tuple[ActionAuditEvent, ...]:
        """按序返回计划的全部审计事件，并核对整条哈希链。

        逐条核对：序号连续，行摘要与事件摘要相同，事件绑定当前计划（指纹、资源摘要、策略ID与
        版本），`previous_digest`和`from_state`与前一条衔接；链尾必须等于当前投影的序号、
        摘要与状态。

        Args:
            plan_id: 计划ID。

        Returns:
            按序号从1起排列的全部审计事件，条数等于投影的`sequence`。

        Raises:
            KernelError: `action_route_not_found`；`action_audit_store_corrupt`事件无法解码、
                链断裂或与当前投影不一致。
        """
        # 先读投影：投影本身也要通过`load`的一致性核对，链尾随后与它比较。
        snapshot = self.load(plan_id)
        rows = self._db.execute(
            "SELECT sequence, digest, payload FROM action_audit_events "
            "WHERE plan_id = ? ORDER BY sequence",
            (str(plan_id),),
        ).fetchall()
        try:
            events = tuple(ActionAuditEvent.model_validate_json(row[2]) for row in rows)
        except (ValidationError, ValueError, TypeError):
            raise KernelError("action_audit_store_corrupt", "Action审计事件损坏") from None
        # 逐条前进时记住前一条的摘要与目标状态；第1条事件的前驱两项都是None。
        previous_digest: str | None = None
        previous_state: str | None = None
        for index, (row, event) in enumerate(zip(rows, events, strict=True), start=1):
            # 行的序号列与摘要列必须就是这条事件自己的序号与摘要，不一致即视为审计库损坏。
            is_stored_in_place = row[0] == index and row[1] == event.digest
            if not (
                is_stored_in_place
                and _is_event_bound_to_plan(event, plan_id, snapshot.plan)
                and _is_event_linked(event, index, previous_digest, previous_state)
            ):
                raise KernelError("action_audit_store_corrupt", "Action审计事件链损坏")
            previous_digest = event.digest
            previous_state = event.to_state
        # 链尾必须正好是当前投影：事件条数等于投影序号，最后一条的摘要与目标状态等于投影记录的值。
        if (
            len(events) != snapshot.sequence
            or previous_digest != snapshot.last_event_digest
            or previous_state != snapshot.state
        ):
            raise KernelError("action_audit_store_corrupt", "Action审计事件链不完整")
        return events


class SQLiteActionAuditStore(
    _ActionAuditSchema,
    _ActionRouteClosureReader,
    _ActionAuditHistoryReader,
    ActionTransitionStoreMixin,
    ActionOperationStoreMixin,
    ActionOwnershipStoreMixin,
):
    """Action审计库：不可变Route Plan、当前投影和append-only审计事件。

    一个实例持有一个SQLite连接，由创建者关闭（支持`with`），只能在创建它的线程里使用。
    多个进程可以同时打开同一个库：写入由`BEGIN IMMEDIATE`串行化，状态迁移以CAS防止互相覆盖。
    产品宿主还须先经`runtime_owner()`取得所有权，更替后旧宿主的写入被代次栅栏拒绝。
    """

    def __init__(
        self,
        path: str | Path,
        *,
        require_runtime_owner: bool = False,
        read_only: bool = False,
        read_blob: Callable[[str], bytes] | None = None,
        checkpoint: Callable[[], None] | None = None,
    ) -> None:
        """打开（必要时创建）审计库并核对存储版本。

        流程：
        1. 记下配置；此时不持有宿主所有权（`_runtime_fence`为None）；
        2. 只读模式：只读打开已有的库并核对版本，失败时关闭连接后抛出；
        3. 读写模式：创建并收紧父目录，打开库，建表或升级（`_initialize`），失败时关闭连接后抛出。

        Args:
            path: 数据库文件路径；读写模式下父目录会被创建并收紧权限。
            require_runtime_owner: 为True时任何写入都要求当前持有`runtime_owner()`。
            read_only: 只读打开已有的库，不创建、不迁移。
            read_blob: 按摘要读取父目录历史Blob的端口；保存或读取第2版计划时需要。
            checkpoint: 读取父目录历史期间调用的取消与期限检查。

        Raises:
            KernelError: `action_audit_store_version`，存储版本不受支持。
            sqlite3.Error: 数据库无法打开。
        """
        self._path = Path(path)
        # 连接是否已关闭；`close`据此保证只关闭一次。
        self._closed = False
        self._require_runtime_owner = require_runtime_owner
        # 当前持有的宿主所有权；只在`runtime_owner()`的`with`块内不为None。
        self._runtime_fence = None
        self._read_blob = read_blob
        self._checkpoint = checkpoint if checkpoint is not None else lambda: None
        if read_only:
            self._db = readonly_database(self._path)
            try:
                self._check_schema()
            except BaseException:
                self.close()
                raise
            return
        prepare_private_parent(self._path)
        self._db = open_private_database(self._path)
        try:
            self._initialize()
        except BaseException:
            self._db.close()
            self._closed = True
            raise

    def save_plan(
        self, plan: ActionRoutePlanAny, *, initial_state: ActionRouteState
    ) -> ActionRouteSnapshotAny:
        """保存一份新规划的计划及其第1条审计事件，返回Route投影。

        计划、初始投影与首条事件在一个事务里写入；同一计划以相同内容重复保存不写入任何东西。
        保存第2版计划时把存储版本升到"3"。

        流程：
        1. 校验初始状态，经JSON往返重新校验计划，第2版计划先完整读出父目录历史；
        2. 在事务外构造第1条审计事件；初始状态为`denied`时错误码取策略决定的`reason_code`；
        3. `BEGIN IMMEDIATE`后核对宿主所有权，按计划ID查已有计划行：没有则写入计划、投影与
           首条事件；有且内容相同则不写；内容不同则失败；
        4. 第2版计划把存储版本从"2"升到"3"，然后提交；任一步失败都回滚，库里不留部分记录；
        5. 提交后经`load`读回投影。

        Args:
            plan: 规划得到的Route计划。
            initial_state: 策略决定对应的初始状态：`denied`、`pending_approval`或`ready`。

        Returns:
            读回并核对过的Route投影；重复保存时是已有的投影，状态可能已不是`initial_state`。

        Raises:
            KernelError: `action_route_state_invalid`初始状态不合法；
                `action_route_plan_invalid`计划不符合合同，或第2版计划的父目录历史读不出；
                `action_invocation_conflict`该调用ID已绑定另一个计划ID；
                `action_route_plan_conflict`该计划ID已保存了不同的内容；
                宿主所有权失效时见`runtime_owner`。
        """
        if initial_state not in {"denied", "pending_approval", "ready"}:
            raise KernelError("action_route_state_invalid", "Action初始状态无效")
        checked = _validate_plan(plan)
        self._validate_parent_closure(checked, error_code="action_route_plan_invalid")
        payload = checked.model_dump_json(warnings="error")
        now = utc_now()
        event = build_audit_event(
            checked,
            sequence=1,
            from_state=None,
            to_state=initial_state,
            previous_digest=None,
            error_code=(
                checked.execution.policy.reason_code if initial_state == "denied" else None
            ),
            occurred_at=now,
        )
        # 写事务：`BEGIN IMMEDIATE`立即取得写锁，同一计划的并发保存在这里串行。
        try:
            self._db.execute("BEGIN IMMEDIATE")
            self._assert_runtime_owner()
            row = self._db.execute(
                "SELECT invocation_id, fingerprint, payload FROM action_route_plans "
                "WHERE plan_id = ?",
                (str(checked.execution.plan_id),),
            ).fetchone()
            expected = (str(checked.invocation.invocation_id), checked.fingerprint, payload)
            if row is None:
                self._insert_new_plan(checked, expected, initial_state, event, now)
            elif row != expected:
                raise KernelError("action_route_plan_conflict", "Action Route Plan内容冲突")
            if isinstance(checked, ActionRoutePlanV2):
                self._db.execute(
                    "UPDATE action_audit_metadata SET value = ? "
                    "WHERE key = 'schema_version' AND value = '2'",
                    (_PARENT_CLOSURE_SCHEMA_VERSION,),
                )
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        return self.load(checked.execution.plan_id)

    def _insert_new_plan(
        self,
        plan: ActionRoutePlanAny,
        plan_row: tuple[str, str, str],
        initial_state: ActionRouteState,
        first_event: ActionAuditEvent,
        now: datetime,
    ) -> None:
        """在调用方已开启的事务里写入一份新计划：计划行、初始投影与第1条审计事件，按这个顺序。

        `plan_row`是(调用ID, 计划指纹, 计划JSON)。写入前确认调用ID没有绑定别的计划ID；
        事务的提交与回滚由调用方（`save_plan`）负责。

        Args:
            plan: 已校验的Route计划。
            plan_row: 计划行除计划ID外的三列：(调用ID, 计划指纹, 计划JSON)。
            initial_state: 投影的初始状态。
            first_event: 序号为1的审计事件。
            now: 写入投影`updated_at`的时间（带时区的UTC时间）。

        Raises:
            KernelError: `action_invocation_conflict`，该调用ID已绑定另一个计划ID。
        """
        collision = self._db.execute(
            "SELECT plan_id FROM action_route_plans WHERE invocation_id = ?",
            (str(plan.invocation.invocation_id),),
        ).fetchone()
        if collision is not None:
            raise KernelError("action_invocation_conflict", "Action调用标识已经绑定其他计划")
        self._db.execute(
            "INSERT INTO action_route_plans VALUES (?, ?, ?, ?)",
            (str(plan.execution.plan_id), *plan_row),
        )
        self._db.execute(
            "INSERT INTO action_route_snapshots VALUES (?, ?, ?, ?, ?)",
            (
                str(plan.execution.plan_id),
                initial_state,
                1,
                first_event.digest,
                now.isoformat(),
            ),
        )
        self._db.execute(
            "INSERT INTO action_audit_events VALUES (?, ?, ?, ?)",
            (
                str(plan.execution.plan_id),
                first_event.sequence,
                first_event.digest,
                first_event.model_dump_json(warnings="error"),
            ),
        )

    def load(
        self,
        plan_id: UUID,
        *,
        checkpoint: Callable[[], None] | None = None,
        pure_progress: WorkspacePureProgressFactory | None = None,
    ) -> ActionRouteSnapshotAny:
        """读取计划的当前Route投影，并核对计划、索引、投影与最后一条审计事件彼此一致。

        流程：
        1. 运行`checkpoint`，读出计划行与投影行；
        2. 解码计划，第2版计划完整读出父目录历史；
        3. 按投影序号读出最后一条事件并解码，由投影行构造投影；
        4. 核对计划正文与索引列一致、事件绑定计划、事件正是投影记录的链尾。
        任一步不成立都以`action_audit_store_corrupt`失败；本方法不修复任何记录。

        Args:
            plan_id: 计划ID。
            checkpoint: 读取期间调用的取消与期限检查；None表示不额外检查。
            pure_progress: 解码父目录历史时纯计算阶段使用的进度检查点工厂；None表示不插入检查。

        Returns:
            通过全部核对的Route投影；第2版计划返回第2版投影。

        Raises:
            KernelError: `action_route_not_found`计划不存在；`action_audit_store_corrupt`记录无法
                解码、彼此不一致，或第2版计划的父目录历史损坏。
            BaseException: `checkpoint`或读父目录历史时抛出的取消与期限异常，原样抛出。
        """
        _check_read_checkpoint(checkpoint)
        plan_row, snapshot_row = self._read_route_rows(plan_id)
        try:
            plan = _decode_plan(plan_row[2])
        except (ValidationError, ValueError, TypeError, RecursionError):
            raise KernelError("action_audit_store_corrupt", "Action审计记录损坏") from None
        self._validate_parent_closure(
            plan,
            error_code="action_audit_store_corrupt",
            checkpoint=checkpoint,
            pure_progress=pure_progress,
        )
        try:
            event_row = self._db.execute(
                "SELECT digest, payload FROM action_audit_events "
                "WHERE plan_id = ? AND sequence = ?",
                (str(plan_id), snapshot_row[1]),
            ).fetchone()
            if event_row is None:
                raise ValueError
            event = ActionAuditEvent.model_validate_json(event_row[1])
            snapshot = _build_route_snapshot(plan, snapshot_row)
        except (ValidationError, ValueError, TypeError):
            raise KernelError("action_audit_store_corrupt", "Action审计记录损坏") from None
        try:
            indexed_invocation_id = UUID(plan_row[0])
        except (TypeError, ValueError):
            raise KernelError("action_audit_store_corrupt", "Action审计索引损坏") from None
        # 计划正文与它的索引行一致：计划ID、调用ID与指纹都相同。
        is_indexed_consistently = (
            plan.execution.plan_id == plan_id
            and plan.invocation.invocation_id == indexed_invocation_id
            and plan.fingerprint == plan_row[1]
        )
        if not (
            is_indexed_consistently
            and _is_event_bound_to_plan(event, plan_id, plan)
            and _is_projection_tail(event, snapshot, stored_digest=event_row[0])
        ):
            raise KernelError("action_audit_store_corrupt", "Action审计索引与事件不一致")
        return snapshot

    def _read_route_rows(self, plan_id: UUID) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
        """读出计划行(调用ID, 指纹, 计划JSON)与投影行(状态, 序号, 最后事件摘要, 更新时间)。

        两行都只读出、不解码；先读计划行，再读投影行。

        Args:
            plan_id: 计划ID。

        Returns:
            (计划行, 投影行)，两者都是SQLite返回的原始元组。

        Raises:
            KernelError: `action_route_not_found`，任一行不存在。
        """
        plan_row = self._db.execute(
            "SELECT invocation_id, fingerprint, payload FROM action_route_plans WHERE plan_id = ?",
            (str(plan_id),),
        ).fetchone()
        snapshot_row = self._db.execute(
            "SELECT state, sequence, last_event_digest, updated_at "
            "FROM action_route_snapshots WHERE plan_id = ?",
            (str(plan_id),),
        ).fetchone()
        if plan_row is None or snapshot_row is None:
            raise KernelError("action_route_not_found", "Action Route Plan不存在")
        return plan_row, snapshot_row

    def active(self) -> tuple[ActionRouteSnapshotAny, ...]:
        """返回尚未到终态的全部Route（待审批、就绪、执行中、未知、对账中），按计划ID排序。

        Returns:
            每条Route经`load`核对后的投影；没有未到终态的Route时为空元组。

        Raises:
            KernelError: 任一Route的记录损坏时为`action_audit_store_corrupt`，不返回部分结果。
        """
        rows = self._db.execute(
            "SELECT plan_id FROM action_route_snapshots "
            "WHERE state IN ('pending_approval', 'ready', 'running', 'unknown', 'reconciling') "
            "ORDER BY plan_id"
        ).fetchall()
        return tuple(self.load(UUID(row[0])) for row in rows)

    def close(self) -> None:
        """关闭数据库连接；可重复调用。"""
        if not self._closed:
            self._db.close()
            self._closed = True

    def __enter__(self) -> SQLiteActionAuditStore:
        """进入`with`块，返回本Store本身。"""
        return self

    def __exit__(self, *_: object) -> None:
        """退出`with`块时关闭数据库连接；不吞掉块内抛出的异常。"""
        self.close()
