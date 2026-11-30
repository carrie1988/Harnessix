"""Workspace事务的数据合同：文件版本、单个文件的修改、事务计划、事务记录与审阅Diff。

一笔事务的一生：规划把目标内容与磁盘现状冻结为`WorkspaceTransactionPlan`（每个文件的前后版本、
来源快照、指纹）；Store用`WorkspaceTransactionRecord`记录它的进度。`prepared`尚未写入任何文件；
`publishing`正在逐个成员写入，`cursor`是已确认写入的成员数；`interrupted`是中断后核对出的
“前cursor个已写、其余未写”；`published`全部写完。`diverged`表示磁盘与计划的前后版本对不上，
`unknown`表示某个成员的效果无法证明，两者都不再自动推进。

合同都是冻结的严格模型，指纹与摘要在校验器里复核。保留真实文件权限的代际见
`preserved_mode_contracts.py`，带完整父目录历史的代际见`workspace_v2_contracts.py`。
"""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, model_validator

from harnessix.domain.models import ContractModel
from harnessix.execution.contracts import canonical_digest
from harnessix.tools.contracts import Revision
from harnessix.workspace.contracts import WorkspaceSnapshot
from harnessix.workspace.paths import normalize_workspace_path, path_comparison_key

# 一笔事务最多修改的文件数。
MAX_TRANSACTION_FILES = 256
# 单个文件版本（前像或后像）的字节上限；CAS里的单个Blob也以它为限。
MAX_TRANSACTION_FILE_BYTES = 8 * 1024 * 1024
# 一笔事务全部前像与后像的字节总和上限。
MAX_TRANSACTION_IMAGE_BYTES = 32 * 1024 * 1024
# 审阅Diff正文的UTF-8字节上限。
MAX_WORKSPACE_DIFF_BYTES = 64 * 1024 * 1024
# 事务不能写入的路径组件，按casefold比较；此外任何以.env开头的组件也拒绝。
PROTECTED_COMPONENTS = frozenset(
    {".agents", ".codex", ".git", ".gitattributes", ".gitmodules", ".harnessix", ".lfsconfig"}
)

# 文件在某一时刻的存在性：不存在，或是普通文件。
FilePresence = Literal["absent", "file"]
# 原代际合同能表示的两种权限：0644（十进制420）与0755（十进制493）。
FileMode = Literal[420, 493]
# 事务记录的状态，含义见模块说明。
TransactionState = Literal[
    "prepared",
    "publishing",
    "interrupted",
    "published",
    "diverged",
    "unknown",
]
# 审阅Diff里一个文件的变化种类：新增、修改、删除，或由“同版本的一删一增”推断出的重命名。
DiffKind = Literal["added", "modified", "deleted", "renamed"]


# 本包合同的公共基类：禁止多余字段、冻结、严格类型，拒绝NaN与无穷。
class DeliveryContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


# 一个文件在某一时刻的版本：不存在，或内容摘要、大小与权限都确定的普通文件。
# 规划时由磁盘观察与目标内容各生成一份，作为一项修改的前像与后像；发布与核对时拿磁盘观察同它比较。
# 校验器保证：不存在的文件不带摘要与权限、大小为0；普通文件带齐摘要与权限。
class WorkspaceFileVersion(DeliveryContract):
    # 存在性：`absent`不存在，`file`普通文件。
    presence: FilePresence
    # 完整正文的SHA-256（64位小写十六进制）；不存在时为`None`。
    sha256: Revision | None = None
    # 正文字节数，0～8 MiB；不存在时为0。
    size: int = Field(ge=0, le=MAX_TRANSACTION_FILE_BYTES)
    # 权限：420（0644）或493（0755）；不存在时为`None`。其他权限只能用保留权限代际表示。
    mode: FileMode | None = None

    @model_validator(mode="after")
    def complete_version(self) -> Self:
        """校验不存在的文件不带内容与权限，普通文件带齐摘要与权限。"""
        if self.presence == "absent":
            if self.sha256 is not None or self.size != 0 or self.mode is not None:
                raise ValueError("缺失文件不能携带内容或模式")
        elif self.sha256 is None or self.mode is None:
            raise ValueError("普通文件必须携带内容摘要和模式")
        return self


# 事务对一个文件的修改：路径加前像与后像。前像是发布该成员之前磁盘必须处于的版本，后像是发布
# 之后必须观察到的版本；两者的正文以摘要引用Store里的Blob。
# 校验器保证：前后像属于本代际的文件版本类型，且确有变化。
class WorkspaceMutation(DeliveryContract):
    # 代际与成员类型严格对应：保留权限代际的文件版本不能夹带进原合同（ADR 0068第2版）。
    version_type: ClassVar[type[WorkspaceFileVersion]] = WorkspaceFileVersion
    # 规范化后的相对路径（正斜杠分隔），1～4096个字符；所属计划的校验器再按平台核对规范形式。
    path: str = Field(min_length=1, max_length=4096)
    # 前像：发布该成员之前磁盘必须处于的版本。
    before: WorkspaceFileVersion
    # 后像：发布该成员之后必须观察到的版本。
    after: WorkspaceFileVersion

    @model_validator(mode="after")
    def has_effect(self) -> Self:
        """校验前后像的类型属于本代际，且两者不同。"""
        if type(self.before) is not self.version_type or type(self.after) is not self.version_type:
            raise ValueError("Workspace Mutation文件版本代际不一致")
        if self.before == self.after:
            raise ValueError("Workspace Mutation必须产生变化")
        return self


# 一笔事务的不可变计划：来源Workspace快照加一组按路径排序的文件修改。由planner在规划时构造；
# 审批看到的Diff由它生成，Store保存它，发布与核对只按它执行。
# 校验器保证：成员属于本代际；路径已规范化、不是根、按比较键排序且互不相同；不触及保护路径；
# 前后像总字节不超过上限；fingerprint与内容一致。
class WorkspaceTransactionPlan(DeliveryContract):
    # 本代际允许的成员类型；校验器要求每个成员的类型恰好是它（不接受其他代际的成员）。
    mutation_type: ClassVar[type[WorkspaceMutation]] = WorkspaceMutation
    # 计划代际版本，参与指纹计算。
    spec_version: Literal["harnessix.workspace-transaction-plan/v1"] = (
        "harnessix.workspace-transaction-plan/v1"
    )
    # 事务ID；产品补丁与回滚取Route的计划ID。
    transaction_id: UUID
    # 调用方给出的幂等键；Store里同一request_id只能绑定一份计划。
    request_id: str = Field(min_length=1, max_length=128)
    # 规划时捕获的Workspace快照：根身份，以及各目标与父目录的观察。
    source: WorkspaceSnapshot
    # 文件修改，1～256个，按平台路径比较键升序排列且互不相同；发布按这个顺序逐个进行。
    mutations: tuple[WorkspaceMutation, ...] = Field(min_length=1, max_length=MAX_TRANSACTION_FILES)
    # 规划时间，带时区；只是规划事实，参与指纹，不用于运行时的期限控制。
    created_at: AwareDatetime
    # 除自身外全部字段的规范JSON摘要（`workspace_transaction_plan_fingerprint`）；批准绑定的就是它。
    fingerprint: Revision

    @model_validator(mode="after")
    def complete_plan(self) -> Self:
        """校验成员代际、路径规范与顺序、保护路径、容量上限，以及指纹与内容一致。"""
        if any(type(item) is not self.mutation_type for item in self.mutations):
            raise ValueError("Workspace Transaction Plan成员代际不一致")
        normalized = [
            normalize_workspace_path(item.path, self.source.platform) for item in self.mutations
        ]
        keys = [path_comparison_key(path, self.source.platform) for path in normalized]
        if (
            not _are_paths_normalized(self.mutations, normalized)
            or not _are_keys_sorted_and_unique(keys)
            or _touches_protected_component(normalized)
            or _total_image_bytes(self.mutations) > MAX_TRANSACTION_IMAGE_BYTES
        ):
            raise ValueError("Workspace Transaction路径、顺序或容量无效")
        if self.fingerprint != workspace_transaction_plan_fingerprint(self):
            raise ValueError("Workspace Transaction Plan指纹不一致")
        return self


def _are_paths_normalized(mutations: tuple[WorkspaceMutation, ...], normalized: list[str]) -> bool:
    """判断每个成员的路径都已是规范形式（等于规范化后的结果），且都不是根`.`。

    Args:
        mutations: 计划的成员。
        normalized: 与成员逐一对应的规范化结果。

    Returns:
        全部成立时为`True`。
    """
    return all(
        item.path == path and path != "." for item, path in zip(mutations, normalized, strict=True)
    )


def _are_keys_sorted_and_unique(keys: list[str]) -> bool:
    """判断路径比较键已按升序排列且互不相同；比较键在大小写不敏感的平台上已折叠大小写。

    Args:
        keys: 按成员顺序排列的比较键。

    Returns:
        已严格升序（因而无重复）时为`True`。
    """
    return keys == sorted(keys) and len(keys) == len(set(keys))


def _touches_protected_component(paths: list[str]) -> bool:
    """判断是否有路径的某一段（不区分大小写）是保护组件，或以`.env`开头。

    这是合同层的最后一道检查：即使规划器的检查被绕过，触及`.git`等路径的计划也无法构造或加载。

    Args:
        paths: 规范路径。

    Returns:
        任一路径触及保护组件时为`True`。
    """
    return any(
        component.casefold() in PROTECTED_COMPONENTS or component.casefold().startswith(".env")
        for path in paths
        for component in path.split("/")
    )


def _total_image_bytes(mutations: tuple[WorkspaceMutation, ...]) -> int:
    """计算全部成员前像与后像的字节数之和。

    Args:
        mutations: 计划的成员。

    Returns:
        字节数之和；计划要求它不超过`MAX_TRANSACTION_IMAGE_BYTES`（32 MiB）。
    """
    return sum(item.before.size + item.after.size for item in mutations)


def workspace_transaction_plan_fingerprint(plan: WorkspaceTransactionPlan) -> str:
    """计算事务计划除`fingerprint`外全部字段的规范JSON摘要。

    指纹覆盖事务ID、请求ID、来源快照、全部成员与创建时间，所以任何一项变化都得到不同的指纹，
    旧的批准不能用于新计划。

    Args:
        plan: 事务计划（可以是用占位指纹构造的候选）。

    Returns:
        SHA-256十六进制串。
    """
    return canonical_digest(plan.model_dump(mode="json", exclude={"fingerprint"}, warnings="error"))


# 一笔事务的当前进度，也是事务账本里的一条事件：每次状态变化生成sequence加一的新记录，由Store
# 以CAS保存。由new_transaction_record与transition_transaction_record构造；
# WorkspaceTransactionRuntime据state与cursor决定下一步。
# 校验器保证：prepared时序号与游标为0且未开始；publishing与interrupted已开始、未结束；
# published时游标等于成员数且有起止时间；diverged与unknown有起止时间；record_digest与内容一致。
class WorkspaceTransactionRecord(DeliveryContract):
    # 记录代际版本。
    spec_version: Literal["harnessix.workspace-transaction-record/v1"] = (
        "harnessix.workspace-transaction-record/v1"
    )
    # 事务ID，必须等于`plan.transaction_id`。
    transaction_id: UUID
    # 不可变的事务计划；同一事务的每条记录都带同一份计划。
    plan: WorkspaceTransactionPlan
    # 当前状态。
    state: TransactionState
    # 事件序号：`prepared`为0，之后每次状态变化加1，上限4096。
    sequence: int = Field(ge=0, le=4096)
    # 已确认写入的成员数；成员按计划顺序发布，所以前cursor个成员已是后像。
    cursor: int = Field(ge=0, le=MAX_TRANSACTION_FILES)
    # 首次离开`prepared`的时间；`prepared`时为`None`。
    started_at: AwareDatetime | None = None
    # 进入`published`、`diverged`或`unknown`的时间；其他状态为`None`。
    finished_at: AwareDatetime | None = None
    # 进入diverged或unknown的原因。
    error_code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,127}$")
    # 除自身外全部字段的规范JSON摘要（`workspace_transaction_record_digest`）。
    record_digest: Revision

    @model_validator(mode="after")
    def complete_record(self) -> Self:
        """校验记录绑定自己的计划、各状态下序号、游标与时间的组合合法，以及摘要与内容一致。"""
        member_count = len(self.plan.mutations)
        if self.transaction_id != self.plan.transaction_id or self.cursor > member_count:
            raise ValueError("Workspace Transaction Record绑定无效")
        if not _has_state_fields(self, member_count) or _finishes_before_start(self):
            raise ValueError("Workspace Transaction Record状态字段无效")
        if self.record_digest != workspace_transaction_record_digest(self):
            raise ValueError("Workspace Transaction Record摘要不一致")
        return self


def _has_state_fields(record: WorkspaceTransactionRecord, member_count: int) -> bool:
    """判断记录的序号、游标与时间符合其状态的要求。

    - `prepared`：序号与游标都为0，没有开始时间。
    - `publishing`、`interrupted`：序号大于0，有开始时间，没有结束时间。
    - `published`：游标等于成员数，有开始与结束时间。
    - `diverged`、`unknown`：有开始与结束时间。

    Args:
        record: 待检查的记录。
        member_count: 计划的成员数。

    Returns:
        符合时为`True`。
    """
    if record.state == "prepared":
        return record.sequence == 0 and record.cursor == 0 and record.started_at is None
    if record.state in {"publishing", "interrupted"}:
        return record.sequence > 0 and record.started_at is not None and record.finished_at is None
    if record.state == "published":
        return (
            record.cursor == member_count
            and record.started_at is not None
            and record.finished_at is not None
        )
    return record.started_at is not None and record.finished_at is not None


def _finishes_before_start(record: WorkspaceTransactionRecord) -> bool:
    """判断记录有结束时间却没有开始时间，或结束时间早于开始时间。

    Args:
        record: 待检查的记录。

    Returns:
        时间顺序不合法时为`True`；没有结束时间时为`False`。
    """
    if record.finished_at is None:
        return False
    return record.started_at is None or record.finished_at < record.started_at


def workspace_transaction_record_digest(record: WorkspaceTransactionRecord) -> str:
    """计算事务记录除`record_digest`外全部字段的规范JSON摘要。

    Args:
        record: 事务记录（可以是用占位摘要构造的候选）。

    Returns:
        SHA-256十六进制串。
    """
    return canonical_digest(
        record.model_dump(mode="json", exclude={"record_digest"}, warnings="error")
    )


def new_transaction_record(plan: WorkspaceTransactionPlan) -> WorkspaceTransactionRecord:
    """为一份计划构造初始的`prepared`记录（序号0、游标0）；记录的代际随计划的代际。

    保留权限代际的计划得到v3或v4记录，带父目录历史的v2计划得到v2记录，其余得到v1记录。
    摘要的算法与`transition_transaction_record`相同：先用占位摘要构造未校验的候选，算出摘要后
    再构造经过完整校验的记录。

    Args:
        plan: 已校验的事务计划。

    Returns:
        初始记录，没有开始与结束时间。
    """
    from harnessix.delivery.preserved_mode_contracts import (
        new_preserved_mode_record,
        preserves_file_modes,
    )
    from harnessix.delivery.workspace_v2_contracts import (
        WorkspaceTransactionPlanV2,
        new_transaction_record_v2,
    )

    if preserves_file_modes(plan):
        return new_preserved_mode_record(plan)  # type: ignore[arg-type]
    if isinstance(plan, WorkspaceTransactionPlanV2):
        return new_transaction_record_v2(plan)
    candidate = WorkspaceTransactionRecord.model_construct(
        _fields_set=None,
        transaction_id=plan.transaction_id,
        plan=plan,
        state="prepared",
        sequence=0,
        cursor=0,
        started_at=None,
        finished_at=None,
        error_code=None,
        record_digest="0" * 64,
    )
    return WorkspaceTransactionRecord(
        transaction_id=plan.transaction_id,
        plan=plan,
        state="prepared",
        sequence=0,
        cursor=0,
        started_at=None,
        finished_at=None,
        error_code=None,
        record_digest=workspace_transaction_record_digest(candidate),
    )


def transition_transaction_record(
    record: WorkspaceTransactionRecord,
    *,
    state: TransactionState,
    cursor: int,
    now: datetime,
    error_code: str | None = None,
) -> WorkspaceTransactionRecord:
    """由当前记录构造下一条记录：序号加一，状态与游标取给定值；记录的代际不变。

    只构造，不写库，也不判断迁移是否合法（由Store的`transition`裁决）。首次离开`prepared`时记下
    开始时间；进入`published`、`diverged`或`unknown`时记下结束时间。

    Args:
        record: 当前记录。
        state: 新状态。
        cursor: 新的已确认成员数。
        now: 本次迁移的时间。
        error_code: 进入`diverged`或`unknown`的原因码。

    Returns:
        与`record`同代际的新记录（尚未保存）。

    Raises:
        pydantic.ValidationError: 新记录的状态字段组合不合法（例如`published`时游标不等于成员数）。
    """
    from harnessix.delivery.preserved_mode_contracts import (
        preserves_file_modes,
        transition_preserved_mode_record,
    )
    from harnessix.delivery.workspace_v2_contracts import (
        WorkspaceTransactionRecordV2,
        transition_transaction_record_v2,
    )

    if preserves_file_modes(record.plan):
        return transition_preserved_mode_record(
            record,  # type: ignore[arg-type]
            state=state,
            cursor=cursor,
            now=now,
            error_code=error_code,
        )
    if isinstance(record, WorkspaceTransactionRecordV2):
        return transition_transaction_record_v2(
            record, state=state, cursor=cursor, now=now, error_code=error_code
        )
    started = record.started_at or now
    finished = now if state in {"published", "diverged", "unknown"} else None
    candidate = WorkspaceTransactionRecord.model_construct(
        _fields_set=None,
        transaction_id=record.transaction_id,
        plan=record.plan,
        state=state,
        sequence=record.sequence + 1,
        cursor=cursor,
        started_at=started,
        finished_at=finished,
        error_code=error_code,
        record_digest="0" * 64,
    )
    return WorkspaceTransactionRecord(
        transaction_id=record.transaction_id,
        plan=record.plan,
        state=state,
        sequence=record.sequence + 1,
        cursor=cursor,
        started_at=started,
        finished_at=finished,
        error_code=error_code,
        record_digest=workspace_transaction_record_digest(candidate),
    )


# 审阅Diff里一个文件的结构化条目：变化种类、路径、前后版本，以及是否按二进制处理。
# 由diff_content在生成Diff正文时同步产生，Review JSONL逐条保存。
# 校验器保证：只有重命名带原路径，且重命名的前后版本相同、两个路径不同；
# 新增、删除、修改各自的前后存在性与种类相符。
class WorkspaceDiffEntry(DeliveryContract):
    # 变化种类。
    kind: DiffKind
    # 文件路径；重命名时是改名后的路径。
    path: str = Field(min_length=1, max_length=4096)
    # 仅重命名时存在：改名前的路径。
    original_path: str | None = Field(default=None, min_length=1, max_length=4096)
    # 变化前的版本；新增时是`absent`。
    before: WorkspaceFileVersion
    # 变化后的版本；删除时是`absent`；重命名时与`before`相同。
    after: WorkspaceFileVersion
    # 是否按二进制处理：任一侧正文含NUL或不是合法UTF-8时为真，正文段只写摘要。
    binary: bool

    @model_validator(mode="after")
    def complete_entry(self) -> Self:
        """校验变化种类与原路径、前后存在性的组合自洽。"""
        is_rename = self.kind == "renamed"
        if is_rename != (self.original_path is not None):
            raise ValueError("只有重命名Diff携带原路径")
        if is_rename and (
            self.before.presence != "file"
            or self.after.presence != "file"
            or self.before != self.after
            or self.original_path == self.path
        ):
            raise ValueError("重命名Diff必须绑定相同文件版本的两个路径")
        presence_rule = _DIFF_PRESENCE_RULES.get(self.kind)
        if presence_rule is not None:
            required_presences, message = presence_rule
            if (self.before.presence, self.after.presence) != required_presences:
                raise ValueError(message)
        return self


# 新增、删除、修改三种Diff各自要求的(前像存在性, 后像存在性)，以及不符时的错误消息。
# 重命名不在表里：它的前后像都必须是文件，由`complete_entry`单独校验。
_DIFF_PRESENCE_RULES: dict[str, tuple[tuple[str, str], str]] = {
    "added": (("absent", "file"), "新增Diff状态无效"),
    "deleted": (("file", "absent"), "删除Diff状态无效"),
    "modified": (("file", "file"), "修改Diff状态无效"),
}


# 一笔事务的完整审阅Diff：结构化条目加Diff正文，绑定事务ID与计划指纹。
# 由diff.build_workspace_diff生成；Review JSONL与执行结果里的Diff预览都取自它。
# 校验器保证：正文是合法UTF-8，utf8_bytes与sha256同正文一致。
class WorkspaceDiffDocument(DeliveryContract):
    # Diff文档版本。
    spec_version: Literal["harnessix.workspace-diff/v1"] = "harnessix.workspace-diff/v1"
    # 生成这份Diff的事务ID。
    transaction_id: UUID
    # 生成这份Diff的事务计划指纹。
    plan_fingerprint: Revision
    # 每个文件一条结构化条目（重命名合并为一条），1～256条。
    entries: tuple[WorkspaceDiffEntry, ...] = Field(min_length=1, max_length=MAX_TRANSACTION_FILES)
    # 完整Diff正文（不截断）；不出现在`repr`里。
    text: str = Field(repr=False)
    # 正文的UTF-8字节数，1字节～64 MiB。
    utf8_bytes: int = Field(ge=1, le=MAX_WORKSPACE_DIFF_BYTES)
    # 正文的SHA-256。
    sha256: Revision

    @model_validator(mode="after")
    def complete_document(self) -> Self:
        """校验正文可严格编码为UTF-8，且字节数与SHA-256同声明一致。"""
        import hashlib

        try:
            body = self.text.encode("utf-8", errors="strict")
        except UnicodeError:
            raise ValueError("Workspace Diff不是合法UTF-8") from None
        if len(body) != self.utf8_bytes or hashlib.sha256(body).hexdigest() != self.sha256:
            raise ValueError("Workspace Diff正文与摘要不一致")
        return self
