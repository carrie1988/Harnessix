"""内置补丁Tool（`apply_patch_batch`）：把模型提交的多文件修改接到Trusted Action与Workspace事务上。

分三步，对应Router的三个阶段：

- 规划（`resolve_workspace_patch`）：只做路径规范化与保护路径检查，为每个文件声明一项写资源，
  其属性绑定操作类型、期望摘要、新内容摘要与权限。这一步不读文件内容。
- 审批前（`WorkspacePatchTransactionPlanner.prepare`）：读出各文件的前像，核对`expected_sha256`，
  算出后像，保存为与Route同ID的Workspace事务；审批看到的Diff来自这笔事务。
- 执行（`WorkspacePatchActionExecutor`）：只加载并发布这笔已保存的事务。

事务与Route的绑定在每一步都重新核对：事务ID等于计划ID，来源快照等于Route冻结的快照，每个成员的
前后像都能由模型提交的参数重新推出。被批准的Diff、Router冻结的计划与实际写入的内容因此是同一件事。

本模块不负责：Review Artifact的发布（`product_config/workspace_patch_review.py`），
回滚（`rollback_action.py`）。
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, JsonValue

from harnessix.delivery.action_transaction_planning import (
    ACTION_PLANNING_READ_TIMEOUT_SECONDS,
    prepare_action_workspace_transaction,
)
from harnessix.delivery.contracts import (
    MAX_TRANSACTION_FILE_BYTES,
    WorkspaceFileVersion,
    WorkspaceMutation,
    WorkspaceTransactionPlan,
    WorkspaceTransactionRecord,
)
from harnessix.delivery.path_case import CASE_CONFLICT, reject_path_conflicts
from harnessix.delivery.planner import (
    DesiredWorkspaceFile,
    _protected,
    _read_existing_file,
    _target_kind,
)
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.delivery.transaction_action_executor import WorkspaceTransactionActionExecutor
from harnessix.delivery.trusted_action_contracts import (
    WorkspacePatchFile,
    WorkspacePatchInput,
)
from harnessix.delivery.workspace_patch_compact import (
    COMPACT_WORKSPACE_PATCH_DESCRIPTION,
    WORKSPACE_PATCH_COMPACT_VERSION,
    WorkspacePatchContract,
    compact_workspace_patch_schema,
    decode_compact_workspace_patch,
)
from harnessix.delivery.workspace_patch_errors import (
    PLANNER_EDIT_REJECTIONS,
    _sha_mismatch_error,
    locating_patch_file,
    target_exists_error,
    target_missing_error,
    unexecuted_planning_error,
    unsafe_full_replace_error,
    workspace_patch_preparation_error,
    workspace_patch_preparation_timeout_error,
)
from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, RiskLevel, ToolDescriptor
from harnessix.execution.contracts import canonical_digest
from harnessix.patches.contracts import ExactEdit
from harnessix.patches.planner import apply_exact_edits
from harnessix.thread.approvals import tool_fingerprint
from harnessix.tools.contracts import MAX_SCAN_BYTES, ReadToolError
from harnessix.tools.files import _decode
from harnessix.tools.workspace import ReadOperation, is_key_or_certificate_file
from harnessix.trusted_actions.contracts import (
    ActionRoutePlan,
    CanonicalActionResource,
    TrustedToolBinding,
    build_trusted_tool_binding,
)
from harnessix.trusted_actions.router import (
    ActionPlanningContext,
    ResolvedAction,
    TrustedActionDefinition,
    canonical_action_resource,
)
from harnessix.workspace.contracts import (
    PlatformKind,
    WorkspaceResourceRequest,
)
from harnessix.workspace.leases import WorkspaceLeaseStore
from harnessix.workspace.paths import (
    normalize_workspace_path,
    path_comparison_key,
)
from harnessix.workspace.snapshot_ports import WorkspacePureProgressFactory

# 内置补丁Tool在Router里的身份：Tool名、合同版本、执行器ID，以及产品内置Tool共用的来源ID。
WORKSPACE_PATCH_TOOL = "apply_patch_batch"
WORKSPACE_PATCH_VERSION = "harnessix.workspace-patch/v2"
WORKSPACE_PATCH_EXECUTOR = "product.workspace-patch"
PRODUCT_ACTION_SOURCE = "harnessix.product"
# 一次执行持有Workspace租约的时长（秒）。
WORKSPACE_PATCH_LEASE_SECONDS = 300.0

# 由Workspace ID解析当前根目录。
WorkspaceRootResolver = Callable[[str], Path]


def workspace_patch_descriptor(contract: WorkspacePatchContract = "standard") -> ToolDescriptor:
    """返回模型可见合同；执行、租约和恢复字段均由宿主持有。"""

    if contract == "compact":
        return _workspace_patch_descriptor(
            WORKSPACE_PATCH_COMPACT_VERSION,
            COMPACT_WORKSPACE_PATCH_DESCRIPTION,
            compact_workspace_patch_schema(),
        )
    return _workspace_patch_descriptor(
        WORKSPACE_PATCH_VERSION,
        (
            "以需审批、可恢复的事务创建、精确编辑、完整替换或删除最多16个Workspace文本文件；"
            "create必填完整content及mode，expected_sha256省略或null；"
            "edit是修改已有文件的首选操作：必填可信读取的完整expected_sha256和唯一锚定的edits，"
            "保留原文件mode；replace只用于已读取完整文件的整体重写，必填完整content及mode；"
            "delete必填可信读取的expected_sha256，content和mode省略或null。"
            "content是完整正文，可为空，不是Diff；edit不得用局部片段替换整个文件；"
            "同一路径在files中只能出现一次，多处精确修改必须合并到该文件的edits数组；"
            "mode是JSON十进制420或493，Windows只支持420。"
        ),
        WorkspacePatchInput.model_json_schema(),
    )


def _workspace_patch_descriptor(
    version: str, description: str, input_schema: dict[str, JsonValue]
) -> ToolDescriptor:
    return ToolDescriptor(
        name=WORKSPACE_PATCH_TOOL,
        version=version,
        description=description,
        input_schema=input_schema,
        effect_class=EffectClass.NON_IDEMPOTENT_WRITE,
        risk_level=RiskLevel.HIGH,
        requires_idempotency=True,
        requires_approval=True,
        supports_reconciliation=True,
        supports_parallel_calls=False,
    )


def workspace_patch_executor_evidence() -> str:
    """绑定当前原生执行端口、成员级取消和只观察恢复语义。"""

    if os.name == "nt":
        return canonical_digest(
            {
                "implementation": "workspace-transaction-runtime/windows-ntfs-v2",
                "action": WORKSPACE_PATCH_VERSION,
                "platform": "windows",
                "file_mode": "logical-0644",
                "metadata": "ordinary-stream-default-security",
                "rename_api": "nt-same-directory-65",
                "replacement_leaf_sharing": "read-delete",
                "temporary_cleanup": "before-rename-request",
                "member_checkpoint": True,
                "reconcile_writes": False,
            }
        )

    return canonical_digest(
        {
            "implementation": "workspace-transaction-runtime/v1",
            "action": WORKSPACE_PATCH_VERSION,
            "platform": "posix",
            "member_checkpoint": True,
            "reconcile_writes": False,
        }
    )


def workspace_patch_binding(contract: WorkspacePatchContract = "standard") -> TrustedToolBinding:
    """从公开Descriptor构造稳定Binding，供运行时和无状态Doctor共同复用。"""

    descriptor = workspace_patch_descriptor(contract)
    return build_trusted_tool_binding(
        source="builtin",
        source_id=PRODUCT_ACTION_SOURCE,
        tool=descriptor.name,
        tool_version=descriptor.version,
        tool_fingerprint=tool_fingerprint(descriptor),
        input_schema_sha256=canonical_digest(descriptor.input_schema),
        effect_class=descriptor.effect_class,
        risk_level=descriptor.risk_level,
        recovery_mode="durable_ledger",
        executor_id=WORKSPACE_PATCH_EXECUTOR,
    )


def build_workspace_patch_definition(
    transactions: SQLiteWorkspaceTransactionStore,
    leases: WorkspaceLeaseStore,
    workspace_root: WorkspaceRootResolver,
    *,
    contract: WorkspacePatchContract = "standard",
) -> TrustedActionDefinition:
    """从同一Descriptor构造Router Binding、资源解析器和Delivery Executor。"""

    binding = workspace_patch_binding(contract)

    def resolve(arguments: BaseModel, context: ActionPlanningContext) -> ResolvedAction:
        checked = _arguments(arguments)
        if context.cwd != ".":
            raise KernelError("workspace_patch_cwd_unsupported", "Workspace Patch只支持根级cwd")
        return resolve_workspace_patch(
            checked,
            context.capabilities.platform,
            parent_closure=context.snapshot_ports is not None,
        )

    compact = contract == "compact"
    return TrustedActionDefinition(
        binding=binding,
        input_model=WorkspacePatchInput,
        resolve=resolve,
        executor=WorkspacePatchActionExecutor(
            transactions,
            leases,
            workspace_root,
        ),
        # 紧凑合同显式公布较短Schema，解码仍是同一严格模型。
        input_schema=compact_workspace_patch_schema() if compact else None,
        decode_arguments=decode_compact_workspace_patch if compact else None,
        patch_targets=True,
    )


def resolve_workspace_patch(
    proposal: WorkspacePatchInput,
    platform: PlatformKind,
    *,
    parent_closure: bool = False,
) -> ResolvedAction:
    """按目标平台规范化路径，并绑定目标内容摘要、操作和所有父目录。"""

    normalized = _normalized_files(proposal, platform)
    resources: list[CanonicalActionResource] = []
    workspace: dict[tuple[str, str], WorkspaceResourceRequest] = {}
    for path, item in normalized:
        resources.append(_action_resource(path, item))
        workspace[(path, "write")] = WorkspaceResourceRequest(path=path, access="write")
        parts = [] if parent_closure else path.split("/")[:-1]
        for index in range(len(parts) + 1):
            parent = "/".join(parts[:index]) or "."
            workspace[(parent, "read")] = WorkspaceResourceRequest(path=parent, access="read")
    return ResolvedAction(
        resources=tuple(resources),
        workspace_resources=tuple(workspace[key] for key in sorted(workspace)),
    )


class WorkspacePatchTransactionPlanner:
    """查询优先地把已冻结Route物化为同身份Delivery事务。"""

    def __init__(
        self,
        transactions: SQLiteWorkspaceTransactionStore,
        workspace_root: WorkspaceRootResolver,
    ) -> None:
        self._transactions = transactions
        self._workspace_root = workspace_root

    @property
    def transactions(self) -> SQLiteWorkspaceTransactionStore:
        """本Planner保存与加载事务所用的账本。"""
        return self._transactions

    def prepare(
        self,
        route: ActionRoutePlan,
        proposal: WorkspacePatchInput,
        *,
        checkpoint: Callable[[], None] | None = None,
    ) -> WorkspaceTransactionRecord:
        """复用精确计划；不存在时才捕获来源、验证前置条件并保存Blob。

        在审批前调用：把Route冻结的补丁物化为同ID的Workspace事务并保存为`prepared`。
        只读工作区，不写任何Workspace文件。已有同ID的事务时核对后直接返回。

        Args:
            route: Router冻结的计划。
            proposal: 模型提交的补丁，必须就是Route里冻结的参数。
            checkpoint: 规划期间调用的取消与期限检查。

        Raises:
            KernelError: `delivery_action_mismatch`补丁、Route与事务不是同一件事。
                可由模型改正的确定性拒绝以`workspace_patch_errors`里的三类错误抛出，并带上出错
                的files下标：`expected_sha256`与当前内容不符、某一项不产生变化、目标存在性与
                操作不符、编辑锚点找不到等；规划超时是`workspace_patch_preparation_timeout`。
                其余见`prepare_workspace_transaction`与Store的`save`。
        """

        checked = _validate_route_intent(route, proposal)
        try:
            existing = self._transactions.load(route.execution.plan_id)
        except KernelError as error:
            if error.code != "delivery_transaction_not_found":
                raise
        else:
            _validate_transaction(route, checked, existing.plan, self._transactions.blob)
            return existing
        root = self._workspace_root(route.execution.workspace.workspace_id)
        try:
            desired = _desired_files(
                checked,
                route.execution.workspace.platform,
                root,
                checkpoint=checkpoint,
            )
            prepared = prepare_action_workspace_transaction(
                route, root, desired, self._transactions, checkpoint=checkpoint
            )
        except KernelError as error:
            if error.code not in {"delivery_metadata_unsupported", CASE_CONFLICT}:
                raise
            # 来源文件带setuid/setgid/sticky位、路径与磁盘名称只差大小写，都是确定性拒绝；
            # 此时只读了工作区，未写入任何文件。
            raise unexecuted_planning_error(error) from None
        except ReadToolError as error:
            if error.code != "timeout":
                raise
            raise workspace_patch_preparation_timeout_error() from None
        _validate_transaction(route, checked, prepared.plan, prepared.blobs.__getitem__)
        saved = self._transactions.save(prepared)
        _validate_transaction(route, checked, saved.plan, self._transactions.blob)
        return saved

    def load(
        self,
        route: ActionRoutePlan,
        proposal: WorkspacePatchInput,
        *,
        checkpoint: Callable[[], None] | None = None,
        pure_progress: WorkspacePureProgressFactory | None = None,
    ) -> WorkspaceTransactionRecord:
        """加载Route对应的已保存事务，并核对它仍与Route和补丁参数一致。

        执行与对账只走这里：事务不存在时不重建，缺失的规划不能在执行时补做。

        Raises:
            KernelError: `delivery_transaction_not_found`事务不存在；
                `delivery_action_mismatch`事务与Route或补丁不一致；
                `delivery_store_corrupt`账本损坏。
        """
        checked = _validate_route_intent(route, proposal)
        if pure_progress is not None:
            record = self._transactions.load(
                route.execution.plan_id, checkpoint=checkpoint, pure_progress=pure_progress
            )
        else:
            record = (
                self._transactions.load(route.execution.plan_id)
                if checkpoint is None
                else self._transactions.load(route.execution.plan_id, checkpoint=checkpoint)
            )
        _validate_transaction(route, checked, record.plan, self._transactions.blob)
        return record


class WorkspacePatchActionExecutor(WorkspaceTransactionActionExecutor):
    """用原严格Patch Planner装配共享事务执行器；原调用签名和租约保持。"""

    def __init__(
        self,
        transactions: SQLiteWorkspaceTransactionStore,
        leases: WorkspaceLeaseStore,
        workspace_root: WorkspaceRootResolver,
        *,
        lease_seconds: float = WORKSPACE_PATCH_LEASE_SECONDS,
    ) -> None:
        self._planner = WorkspacePatchTransactionPlanner(transactions, workspace_root)
        super().__init__(
            transactions,
            leases,
            workspace_root,
            lambda plan, arguments: self._planner.load(plan, _arguments(arguments)),
            lease_seconds=lease_seconds,
        )


def _arguments(arguments: BaseModel) -> WorkspacePatchInput:
    """把Router解码出的参数对象经严格JSON校验还原为补丁输入。"""
    try:
        return WorkspacePatchInput.model_validate_json(arguments.model_dump_json())
    except ValueError:
        raise KernelError(
            "workspace_patch_arguments_invalid", "Workspace Patch参数类型不一致"
        ) from None


def _normalized_files(
    proposal: WorkspacePatchInput,
    platform: PlatformKind,
) -> tuple[tuple[str, WorkspacePatchFile], ...]:
    """规范化各文件项的路径并按比较键排序。

    拒绝根路径、同批重复的路径、保护路径，以及Windows上的可执行权限。只看参数，不读工作区。
    """
    normalized: list[tuple[str, WorkspacePatchFile]] = []
    keys: set[str] = set()
    for item in proposal.files:
        if platform == "windows" and item.mode == 0o755:
            raise KernelError("delivery_metadata_unsupported", "Windows事务不模拟POSIX可执行模式")
        path = normalize_workspace_path(item.path, platform)
        key = path_comparison_key(path, platform)
        if path == "." or key in keys or _protected(path, platform):
            raise KernelError("delivery_path_denied", "Workspace Patch路径不允许写入")
        keys.add(key)
        normalized.append((path, item.model_copy(update={"path": path})))
    return tuple(sorted(normalized, key=lambda pair: path_comparison_key(pair[0], platform)))


def _desired_files(
    proposal: WorkspacePatchInput,
    platform: PlatformKind,
    root: Path,
    *,
    checkpoint: Callable[[], None] | None = None,
) -> dict[str, DesiredWorkspaceFile]:
    """为每个文件项算出目标内容与权限。

    读文件受规划读取期限与调用方检查点约束；某一项被拒绝时，错误带上它在files里的下标。
    """
    desired: dict[str, DesiredWorkspaceFile] = {}
    operation = ReadOperation(timeout_seconds=ACTION_PLANNING_READ_TIMEOUT_SECONDS)

    def check() -> None:
        operation.checkpoint()
        if checkpoint is not None:
            checkpoint()

    files = _normalized_files(proposal, platform)
    # 先于存在性判定：A.txt指向已有a.txt时应提示改用磁盘名称，而不是报“目标已存在”。
    reject_path_conflicts(root, [path for path, _ in files], platform)
    positions = _file_positions(proposal, platform)
    for path, item in files:
        check()
        with locating_patch_file(positions[path]):
            desired[path] = _desired_file(root, path, platform, item, operation, check)
    return desired


def _file_positions(proposal: WorkspacePatchInput, platform: PlatformKind) -> dict[str, int]:
    """规范路径在模型所发files数组中的下标；拒绝消息用它指出出错的是哪一项。"""
    return {
        normalize_workspace_path(item.path, platform): index
        for index, item in enumerate(proposal.files)
    }


def _desired_file(
    root: Path,
    path: str,
    platform: PlatformKind,
    item: WorkspacePatchFile,
    operation: ReadOperation,
    check: Callable[[], None],
) -> DesiredWorkspaceFile:
    """一个文件项的目标内容与权限；edit与replace先按expected_sha256核对当前文件。"""
    _require_target_presence_before_planning(root, path, platform, item.operation)
    if item.operation == "delete":
        return DesiredWorkspaceFile(None)
    if item.operation != "create":
        # replace先于无变化判定核对SHA：内容相同但SHA过期是可纠正的SHA不符，而非未绑定的无变化。
        before, mode = _read_existing_file(
            root, path, platform, checkpoint=check, patch_targets=True
        )
        if hashlib.sha256(before).hexdigest() != item.expected_sha256:
            raise _sha_mismatch_error()
        if item.operation == "edit":
            assert item.edits is not None
            # edit保留现有文件的真实权限（含0664、0777等），见ADR 0068第2版。
            edited = _apply_workspace_exact_edits(before, item.edits, operation, path=path)
            return DesiredWorkspaceFile(edited, mode)
    return DesiredWorkspaceFile((item.content or "").encode("utf-8"), item.mode)


def _require_target_presence_before_planning(
    root: Path, path: str, platform: PlatformKind, operation: str
) -> None:
    """先于无变化判定确认目标存在性与操作相符；其余观察异常仍交严格规划器分类。"""

    kind = _target_kind(root, path, platform)
    if operation == "create" and kind is not None and kind != "missing":
        raise target_exists_error(kind)
    if operation != "create" and kind is not None and kind != "file":
        raise target_missing_error(operation, kind)


def _apply_workspace_exact_edits(
    before: bytes,
    edits: tuple[ExactEdit, ...],
    operation: ReadOperation,
    recorded_sha256: str | None = None,
    *,
    path: str,
) -> bytes:
    """把精确编辑错误收敛为尚未执行、可由模型修正的正式拒绝；复核已保存计划时传入其后像摘要。

    密钥与证书文件的锚点拒绝不透露内容位置（ADR 0172）。
    """

    try:
        _decode(before)
        return apply_exact_edits(
            before,
            edits,
            operation,
            max_bytes=min(MAX_TRANSACTION_FILE_BYTES, MAX_SCAN_BYTES),
            recorded_sha256=recorded_sha256,
            conceal_content=is_key_or_certificate_file(path),
        )
    except ReadToolError as error:
        raise workspace_patch_preparation_error(
            "workspace_patch_edit_source_invalid",
            f"edit needs a UTF-8 text file within the size limit, this file is not "
            f"({error.code}); change it with the command tool instead",
        ) from None
    except KernelError as error:
        if error.code not in PLANNER_EDIT_REJECTIONS:
            raise
        raise workspace_patch_preparation_error(error.code, error.message) from None


def _action_resource(path: str, item: WorkspacePatchFile) -> CanonicalActionResource:
    """为一个文件项声明写资源：标识是路径，属性绑定操作、期望摘要、新内容摘要、编辑摘要与权限。"""
    after_sha256 = (
        hashlib.sha256((item.content or "").encode("utf-8")).hexdigest()
        if item.operation in {"create", "replace"}
        else None
    )
    return canonical_action_resource(
        kind="workspace",
        access="write",
        identifier={"location": "workspace", "path": path},
        attributes={
            "operation": item.operation,
            "expected_sha256": item.expected_sha256,
            "after_sha256": after_sha256,
            "edits_sha256": (
                canonical_digest([edit.model_dump(mode="json") for edit in item.edits])
                if item.edits is not None
                else None
            ),
            "mode": item.mode,
        },
    )


def _validate_route_intent(
    route: ActionRoutePlan,
    proposal: WorkspacePatchInput,
) -> WorkspacePatchInput:
    """要求Route确是内置补丁的计划，且它冻结的参数与资源能由这份补丁重新推出；返回校验后的补丁。"""
    checked = WorkspacePatchInput.model_validate(proposal)
    expected_resources = tuple(
        sorted(
            resolve_workspace_patch(checked, route.execution.workspace.platform).resources,
            key=lambda item: (
                item.kind,
                item.access,
                item.identifier_sha256,
                item.attributes_sha256,
            ),
        )
    )
    if (
        route.binding.tool != WORKSPACE_PATCH_TOOL
        or route.binding.executor_id != WORKSPACE_PATCH_EXECUTOR
        or route.execution.plan_id != route.invocation.invocation_id
        or route.invocation.arguments != checked.model_dump(mode="json")
        or route.resources != expected_resources
    ):
        raise KernelError("delivery_action_mismatch", "Delivery事务与Action Route不一致")
    return checked


def _validate_transaction(
    route: ActionRoutePlan,
    proposal: WorkspacePatchInput,
    transaction: WorkspaceTransactionPlan,
    read_blob: Callable[[str], bytes],
) -> None:
    """要求事务绑定这条Route，且每个成员符合对应的文件项。

    绑定指：事务ID等于计划ID、请求ID由计划ID导出、来源快照等于Route冻结的快照、成员路径与补丁
    规范化后的路径逐一相同。
    """
    files = _normalized_files(proposal, transaction.source.platform)
    expected = {path: item for path, item in files}
    if (
        transaction.transaction_id != route.execution.plan_id
        or transaction.request_id != _request_id(route.execution.plan_id)
        or transaction.source != route.execution.workspace
        or tuple(item.path for item in transaction.mutations) != tuple(expected)
    ):
        raise KernelError("delivery_action_mismatch", "Delivery计划未绑定原Action计划")
    positions = _file_positions(proposal, transaction.source.platform)
    for mutation in transaction.mutations:
        with locating_patch_file(positions[mutation.path]):
            _validate_mutation(expected[mutation.path], mutation, read_blob)


def _validate_mutation(
    item: WorkspacePatchFile,
    mutation: WorkspaceMutation,
    read_blob: Callable[[str], bytes] | None = None,
) -> None:
    """要求一个事务成员的前后像符合对应的文件项。

    前像：create要求原先不存在，其余操作要求摘要等于`expected_sha256`。后像：delete为不存在；
    edit为把编辑重新应用到前像的结果，权限不变；create与replace为所给的内容与权限。
    replace的新内容不足原文件的四分之三时拒绝：多半是把局部片段当成了全文。
    """
    _require_target_presence(item, mutation)
    if item.operation != "create" and mutation.before.sha256 != item.expected_sha256:
        raise _sha_mismatch_error()
    if item.operation == "delete":
        is_after_valid = mutation.after.presence == "absent"
    elif item.operation == "edit":
        expected_body = _reapply_edits(item, mutation, read_blob)
        is_after_valid = _is_file_image(mutation.after, expected_body, mode=mutation.before.mode)
    else:
        expected_body = (item.content or "").encode("utf-8")
        # 新内容不足原文件的3/4时拒绝：多半是把局部片段当成了全文。
        if item.operation == "replace" and len(expected_body) * 4 < mutation.before.size * 3:
            raise unsafe_full_replace_error(len(expected_body), mutation.before.size)
        is_after_valid = _is_file_image(mutation.after, expected_body, mode=item.mode)
    if not is_after_valid:
        raise KernelError("workspace_patch_precondition_failed", "Workspace Patch前置条件不成立")


def _reapply_edits(
    item: WorkspacePatchFile,
    mutation: WorkspaceMutation,
    read_blob: Callable[[str], bytes] | None,
) -> bytes:
    """把edit文件项的编辑重新应用到事务前像的正文上，返回应得的后像正文。

    前像正文经受信的`read_blob`端口按摘要读出；编辑的应用与规划时使用同一个函数
    （`_apply_workspace_exact_edits`）。

    Raises:
        KernelError: `delivery_action_mismatch`，没有提供`read_blob`；编辑无法应用时的错误见
            `_apply_workspace_exact_edits`。
    """
    assert item.edits is not None and mutation.before.sha256 is not None
    if read_blob is None:
        raise KernelError("delivery_action_mismatch", "edit校验缺少受信前镜像读取端口")
    before = read_blob(mutation.before.sha256)
    return _apply_workspace_exact_edits(
        before, item.edits, ReadOperation(), mutation.after.sha256, path=mutation.path
    )


def _is_file_image(version: WorkspaceFileVersion, body: bytes, *, mode: int | None) -> bool:
    """判断文件版本是否正好是“内容为`body`、权限为`mode`的普通文件”。

    比较存在性、内容摘要、大小与权限四项；摘要只在版本是普通文件时才计算。
    """
    return (
        version.presence == "file"
        and version.sha256 == hashlib.sha256(body).hexdigest()
        and version.size == len(body)
        and version.mode == mode
    )


def _require_target_presence(item: WorkspacePatchFile, mutation: WorkspaceMutation) -> None:
    """目标现状与操作不符是模型可改正的确定拒绝；后像不符仍属规划完整性故障。"""

    if item.operation == "create":
        if mutation.before.presence != "absent":
            raise target_exists_error()
    elif mutation.before.presence != "file":
        raise target_missing_error(item.operation)


def _request_id(plan_id: UUID) -> str:
    return f"action:{plan_id}"


def workspace_patch_supported(root: Path | None = None) -> bool:
    """广告本机安全端口；Windows还必须只读验证当前Workspace位于本地NTFS。"""

    if os.name == "nt":
        from harnessix.delivery.windows_filesystem import windows_workspace_transaction_supported

        return root is not None and windows_workspace_transaction_supported(root)

    return os.name == "posix" and all(
        hasattr(os, name) for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC")
    )
