"""产品Patch回滚（`rollback_workspace_patch`）：用原after作前置条件、原before作目标，保存独立逆向事务。

回滚是一次新的Trusted Action，有自己的Route、Diff与人工批准；原补丁的批准不能当作回滚的授权。
只有每个文件都仍是原补丁写入后的版本时才规划成功：之后被改动过的文件不会被覆盖，整笔回滚以
`workspace_rollback_conflict`拒绝。回滚发布之后，原补丁补建且已变空的父目录一并删除。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from functools import partial
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ValidationError

from harnessix.delivery.action_transaction_planning import prepare_action_workspace_transaction
from harnessix.delivery.contracts import WorkspaceTransactionPlan, WorkspaceTransactionRecord
from harnessix.delivery.parent_directories import (
    planned_new_directories,
    remove_empty_directories,
)
from harnessix.delivery.planner import DesiredWorkspaceFile
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.delivery.transaction_action_executor import WorkspaceTransactionActionExecutor
from harnessix.delivery.trusted_action import (
    PRODUCT_ACTION_SOURCE,
    WorkspaceRootResolver,
)
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ContractModel, EffectClass, RiskLevel, ToolDescriptor
from harnessix.execution.contracts import canonical_digest
from harnessix.thread.approvals import tool_fingerprint
from harnessix.trusted_actions.contracts import (
    ActionRoutePlan,
    TrustedToolBinding,
    build_trusted_tool_binding,
)
from harnessix.trusted_actions.router import (
    ActionPlanningContext,
    ResolvedAction,
    TrustedActionDefinition,
    canonical_action_resource,
)
from harnessix.workspace.contracts import WorkspaceResourceRequest
from harnessix.workspace.leases import WorkspaceLeaseStore
from harnessix.workspace.snapshot import capture_workspace_snapshot

# 回滚Tool在Router里的身份：Tool名、合同版本与执行器ID。
# 模型调用时使用的Tool名。
WORKSPACE_ROLLBACK_TOOL = "rollback_workspace_patch"
# Tool版本，进入Tool指纹与Binding。
WORKSPACE_ROLLBACK_VERSION = "harnessix.workspace-patch-rollback/v1"
# 执行器ID，Router据此把Route交给回滚执行器。
WORKSPACE_ROLLBACK_EXECUTOR = "product.workspace-patch-rollback"


class WorkspaceRollbackInput(ContractModel):
    """仅指定本会话成功Patch事务；根、文件目标和批准由宿主决定。"""

    # 要回滚的`apply_patch_batch`成功结果里返回的事务ID。
    transaction_id: UUID


def decode_workspace_rollback_input(value: object) -> WorkspaceRollbackInput:
    """复用严格JSON入口，拒绝未知字段、非UUID及用户提供的执行权限。

    Args:
        value: 调用参数（JSON对象），通常来自模型调用或Route冻结的参数。

    Returns:
        严格校验后的回滚输入。

    Raises:
        KernelError: `workspace_rollback_arguments_invalid`，参数不是只含合法UUID
            `transaction_id`的对象，或无法序列化为JSON。
    """

    try:
        return WorkspaceRollbackInput.model_validate_json(json.dumps(value, allow_nan=False))
    except (ValidationError, ValueError, TypeError):
        raise KernelError(
            "workspace_rollback_arguments_invalid", "Patch回滚参数不符合契约"
        ) from None


def workspace_rollback_descriptor() -> ToolDescriptor:
    """返回需要全新批准、冲突拒绝且可恢复的产品回滚工具。

    Returns:
        回滚Tool描述符：高风险非幂等写入，需审批、需幂等键、支持对账、不可并行。
    """

    return ToolDescriptor(
        name=WORKSPACE_ROLLBACK_TOOL,
        version=WORKSPACE_ROLLBACK_VERSION,
        description="回滚本会话一次成功的apply_patch_batch；transaction_id使用该调用返回的UUID。"
        "生成完整逆向Diff并重新审批；当前文件必须仍与原修改后版本一致，后续改动不会被覆盖。",
        input_schema=WorkspaceRollbackInput.model_json_schema(),
        effect_class=EffectClass.NON_IDEMPOTENT_WRITE,
        risk_level=RiskLevel.HIGH,
        requires_idempotency=True,
        requires_approval=True,
        supports_reconciliation=True,
        supports_parallel_calls=False,
    )


def workspace_rollback_binding() -> TrustedToolBinding:
    """Doctor和运行时从同一Descriptor捕获不可伪造的宿主Binding。

    Returns:
        回滚Tool的Trusted Tool Binding（来源`builtin`、恢复方式`durable_ledger`）；
        `_validate_route`要求Route的Binding与它完全相等。
    """

    descriptor = workspace_rollback_descriptor()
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
        executor_id=WORKSPACE_ROLLBACK_EXECUTOR,
    )


def _original(
    transactions: SQLiteWorkspaceTransactionStore, transaction_id: UUID, workspace_id: str
) -> WorkspaceTransactionRecord:
    """加载要回滚的原事务；它必须已发布，且属于同一个Workspace。

    Workspace一致的检查防止用别的工作区的事务ID读取那个工作区的原正文。会话归属另由
    `product_config/workspace_rollback.authorize_workspace_rollback`检查。

    Args:
        transactions: 事务账本。
        transaction_id: 原补丁事务ID。
        workspace_id: 当前Workspace的ID。

    Returns:
        已发布的原事务记录。

    Raises:
        KernelError: `delivery_transaction_not_found`事务不存在；
            `workspace_rollback_source_invalid`未发布或属于别的Workspace。
    """
    record = transactions.load(transaction_id)
    if record.state != "published" or record.plan.source.workspace_id != workspace_id:
        raise KernelError("workspace_rollback_source_invalid", "Patch回滚来源不符合条件")
    return record


def _before_body(transactions: SQLiteWorkspaceTransactionStore, digest: str | None) -> bytes:
    """普通文件的原before必须有合法Blob身份，缺失证明不猜测正文。

    Args:
        transactions: 事务账本。
        digest: 原前像的SHA-256；`None`表示记录缺少摘要。

    Returns:
        原前像的完整正文。

    Raises:
        KernelError: `delivery_record_invalid`摘要缺失；读取Blob的错误见
            `SQLiteWorkspaceTransactionStore.blob`。
    """
    if digest is None:
        raise KernelError("delivery_record_invalid", "回滚原镜像证明缺失")
    return transactions.blob(digest)


def resolve_workspace_rollback(
    original: WorkspaceTransactionPlan, *, parent_closure: bool = False
) -> ResolvedAction:
    """仅从已校验镜像版本构造逆向资源，不读取或限制原Blob正文的文本编码。

    每个原成员反过来：原先不存在的文件要删除（`delete`），原先存在、补丁删掉的要重建
    （`create`），其余整文件恢复（`replace`）。资源属性的`expected_sha256`是原后像摘要，
    `after_sha256`与`mode`是原前像的摘要与权限。父目录读资源的声明规则与
    `resolve_workspace_patch`相同。

    Args:
        original: 原补丁的事务计划。
        parent_closure: 为真时只声明根目录读资源，父目录由快照的父目录历史覆盖。

    Returns:
        Action写资源（按原成员顺序）与去重排序后的Workspace资源。
    """

    resources = []
    workspace: dict[tuple[str, str], WorkspaceResourceRequest] = {}
    for mutation in original.mutations:
        before, after = mutation.before, mutation.after
        operation = (
            "delete"
            if before.presence == "absent"
            else "create"
            if after.presence == "absent"
            else "replace"
        )
        resources.append(
            canonical_action_resource(
                kind="workspace",
                access="write",
                identifier={"location": "workspace", "path": mutation.path},
                attributes={
                    "operation": operation,
                    "expected_sha256": after.sha256,
                    "after_sha256": before.sha256,
                    "mode": before.mode,
                },
            )
        )
        workspace[(mutation.path, "write")] = WorkspaceResourceRequest(
            path=mutation.path, access="write"
        )
        parents = [] if parent_closure else mutation.path.split("/")[:-1]
        for index in range(len(parents) + 1):
            parent = "/".join(parents[:index]) or "."
            workspace[(parent, "read")] = WorkspaceResourceRequest(path=parent, access="read")
    return ResolvedAction(
        resources=tuple(resources),
        workspace_resources=tuple(workspace[key] for key in sorted(workspace)),
    )


class WorkspaceRollbackTransactionPlanner:
    """查询优先地保存同身份逆向计划，严格保留第三内容与原事务。

    审批前由回滚授权流程（`product_config/workspace_rollback`）调用`prepare`，执行器与对账经
    `load`加载。逆向事务与Route同ID；原事务记录始终不变。

    Attributes:
        transactions: 事务账本；原事务与逆向事务都在其中。
    """

    def __init__(
        self, transactions: SQLiteWorkspaceTransactionStore, workspace_root: WorkspaceRootResolver
    ) -> None:
        """保存账本与根目录解析函数的引用；不打开也不关闭Store。

        Args:
            transactions: 事务账本。
            workspace_root: 由Workspace ID解析根目录。
        """
        self.transactions = transactions
        self._workspace_root = workspace_root

    def prepare(
        self,
        route: ActionRoutePlan,
        arguments: BaseModel,
        *,
        checkpoint: Callable[[], None] | None = None,
    ) -> WorkspaceTransactionRecord:
        """只在计划尚不存在时读取原镜像并规划；复用路径不重写文件。

        在审批前调用：把逆向修改保存为与Route同ID的`prepared`事务。只读工作区。

        流程：
        1. 核对Route确是这次回滚的计划，并加载已发布的原事务（`_validate_route`）。
        2. 已有同ID事务时核对它仍是原事务的精确逆向，直接返回。
        3. 由原前像构造目标：原先不存在的删除，其余恢复原正文与原权限。
        4. 按Route快照代际规划逆向事务；当前文件已是回滚目标时规划器报`delivery_no_change`，
           转换为`workspace_rollback_conflict`。
        5. 要求逆向事务每个成员的前像恰好是原后像、后像恰好是原前像，否则
           `workspace_rollback_conflict`（文件在补丁之后又被改过、被删除或权限变了）；
           然后保存并返回。
        第3、4步只读工作区；任何一步失败都不保存事务，不写Workspace文件。

        Args:
            route: Router冻结的回滚计划。
            arguments: Route冻结的参数对象。
            checkpoint: 规划期间的取消与期限检查；`None`时只受规划读取期限约束。

        Returns:
            与Route同ID、状态为`prepared`的逆向事务记录（重放时是已有记录）。

        Raises:
            KernelError: `workspace_rollback_source_invalid`原事务未发布或属于别的Workspace；
                `workspace_rollback_conflict`某个文件已不是原补丁写入后的版本；
                `delivery_action_mismatch`Route、参数与原事务不是同一件事；
                其余见`prepare_action_workspace_transaction`与Store的`save`。
        """

        # 第1步：Route与原事务。
        original = self._validate_route(route, arguments)
        # 第2步：查询优先。
        try:
            record = self.transactions.load(route.execution.plan_id)
        except KernelError as error:
            if error.code != "delivery_transaction_not_found":
                raise
        else:
            self._validate_record(route, original.plan, record.plan)
            return record
        root = self._workspace_root(route.execution.workspace.workspace_id)
        # 第3步：目标是原前像。
        desired = {
            mutation.path: DesiredWorkspaceFile(
                None
                if mutation.before.presence == "absent"
                else _before_body(self.transactions, mutation.before.sha256),
                mutation.before.mode,
            )
            for mutation in original.plan.mutations
        }
        # 第4步：规划逆向事务。
        try:
            prepared = prepare_action_workspace_transaction(
                route, root, desired, self.transactions, checkpoint=checkpoint
            )
        except KernelError as error:
            # 原Mutation保证before/after不同；当前已是回滚目标也属于前置版本冲突。
            if error.code == "delivery_no_change":
                raise KernelError(
                    "workspace_rollback_conflict", "Patch回滚目标存在后续改动"
                ) from None
            raise
        # 第5步：逆向事务必须精确对应原事务，再保存。
        self._validate_record(route, original.plan, prepared.plan)
        return self.transactions.save(prepared)

    def load(self, route: ActionRoutePlan, arguments: BaseModel) -> WorkspaceTransactionRecord:
        """执行和恢复只加载原计划；缺失记录不能自动重建或补写。

        Args:
            route: Router冻结的回滚计划。
            arguments: Route冻结的参数对象。

        Returns:
            已保存且是原事务精确逆向的事务记录（任意状态）。

        Raises:
            KernelError: `delivery_transaction_not_found`逆向事务不存在；其余见`_validate_route`
                与`_validate_inverse_record`。
        """

        original = self._validate_route(route, arguments)
        record = self.transactions.load(route.execution.plan_id)
        self._validate_record(route, original.plan, record.plan)
        return record

    def _validate_route(
        self, route: ActionRoutePlan, arguments: BaseModel
    ) -> WorkspaceTransactionRecord:
        """要求Route确是回滚计划，且它冻结的参数与资源能由原事务重新推出；返回原事务记录。

        这一检查防止把一条Route的批准用于另一笔原事务：Binding、参数、计划ID与调用ID、
        资源摘要必须全部一致。

        Args:
            route: Router冻结的回滚计划。
            arguments: Route冻结的参数对象。

        Returns:
            已发布的原事务记录。

        Raises:
            KernelError: `workspace_rollback_arguments_invalid`参数不合法；原事务的错误见
                `_original`；`delivery_action_mismatch`Route与原事务不一致。
        """
        proposal = decode_workspace_rollback_input(arguments.model_dump(mode="json"))
        original = _original(
            self.transactions, proposal.transaction_id, route.execution.workspace.workspace_id
        )
        resources = resolve_workspace_rollback(original.plan).resources
        if (
            route.binding != workspace_rollback_binding()
            or route.invocation.arguments != proposal.model_dump(mode="json")
            or route.execution.plan_id != route.invocation.invocation_id
            or tuple(
                (r.kind, r.access, r.identifier_sha256, r.attributes_sha256)
                for r in route.resources
            )
            != tuple(
                sorted(
                    (r.kind, r.access, r.identifier_sha256, r.attributes_sha256) for r in resources
                )
            )
        ):
            raise KernelError("delivery_action_mismatch", "回滚事务与原Action不一致")
        return original

    @staticmethod
    def _validate_record(
        route: ActionRoutePlan,
        original: WorkspaceTransactionPlan,
        inverse: WorkspaceTransactionPlan,
    ) -> None:
        """核对逆向计划绑定这条Route并精确反转原计划，见`_validate_inverse_record`。

        Args:
            route: Router冻结的回滚计划。
            original: 原事务计划。
            inverse: 逆向事务计划。

        Raises:
            KernelError: 见`_validate_inverse_record`。
        """
        _validate_inverse_record(route, original, inverse)


def _remove_created_directories(
    planner: WorkspaceRollbackTransactionPlanner,
    route: ActionRoutePlan,
    arguments: BaseModel,
    root: Path,
) -> None:
    """回滚发布后删除原Patch补建、现已为空的父目录；原有目录和仍有内容的目录保留（ADR 0137）。

    作为执行器的`after_publish`收尾，在仍持有Workspace租约时调用。删除是尽力而为：
    删不掉的目录保留，不报错。

    Args:
        planner: 回滚规划器，提供账本与Route核对。
        route: Router冻结的回滚计划。
        arguments: Route冻结的参数对象。
        root: Workspace根目录。

    Raises:
        KernelError: 重新核对Route失败时的错误，见`_validate_route`；读取原计划父目录历史失败的错误
            见`planned_new_directories`。
    """

    original = planner._validate_route(route, arguments)
    remove_empty_directories(
        root, planned_new_directories(original.plan, planner.transactions.blob)
    )


def _validate_inverse_record(
    route: ActionRoutePlan,
    original: WorkspaceTransactionPlan,
    inverse: WorkspaceTransactionPlan,
) -> None:
    """同时绑定新Action来源及原镜像，不把第三内容作为可覆盖前置版本。

    Args:
        route: Router冻结的回滚计划。
        original: 原事务计划。
        inverse: 逆向事务计划。

    Raises:
        KernelError: `delivery_action_mismatch`逆向事务的ID、请求ID、来源快照或成员数与Route不符；
            `workspace_rollback_conflict`某个成员不是原成员的精确反转（路径、前像=原后像、
            后像=原前像），即文件在补丁之后又被改过。
    """
    if (
        inverse.transaction_id != route.execution.plan_id
        or inverse.request_id != f"action:{route.execution.plan_id}"
        or inverse.source != route.execution.workspace
        or len(inverse.mutations) != len(original.mutations)
    ):
        raise KernelError("delivery_action_mismatch", "逆向事务未绑定原Action来源")
    if any(
        (new.path, new.before, new.after) != (old.path, old.after, old.before)
        for old, new in zip(original.mutations, inverse.mutations, strict=True)
    ):
        raise KernelError("workspace_rollback_conflict", "Patch回滚目标存在后续改动")


def build_workspace_rollback_definition(
    transactions: SQLiteWorkspaceTransactionStore,
    leases: WorkspaceLeaseStore,
    workspace_root: WorkspaceRootResolver,
) -> TrustedActionDefinition:
    """复用原事务Executor，不把原事务批准当作回滚授权。

    Args:
        transactions: 事务账本。
        leases: Workspace租约Store。
        workspace_root: 由Workspace ID解析根目录。

    Returns:
        回滚的Trusted Action定义：执行器与补丁共用`WorkspaceTransactionActionExecutor`，
        加载走`WorkspaceRollbackTransactionPlanner.load`，发布后清理原补丁补建的空目录。
    """

    planner = WorkspaceRollbackTransactionPlanner(transactions, workspace_root)

    def resolve(arguments: BaseModel, context: ActionPlanningContext) -> ResolvedAction:
        """规划阶段的资源解析：按当前Workspace加载已发布的原事务，声明逆向资源。

        Args:
            arguments: Router解码出的参数对象。
            context: Router提供的规划上下文。

        Returns:
            逆向资源，见`resolve_workspace_rollback`。

        Raises:
            KernelError: `workspace_rollback_arguments_invalid`、`workspace_patch_cwd_unsupported`；
                原事务的错误见`_original`；快照捕获的错误见`capture_workspace_snapshot`。
        """
        proposal = decode_workspace_rollback_input(arguments.model_dump(mode="json"))
        if context.cwd != ".":
            raise KernelError("workspace_patch_cwd_unsupported", "Patch回滚只支持根级cwd")
        snapshot = capture_workspace_snapshot(
            context.workspace_root, platform=context.capabilities.platform
        )
        original = _original(transactions, proposal.transaction_id, snapshot.workspace_id)
        return resolve_workspace_rollback(
            original.plan, parent_closure=context.snapshot_ports is not None
        )

    return TrustedActionDefinition(
        binding=workspace_rollback_binding(),
        input_model=WorkspaceRollbackInput,
        resolve=resolve,
        executor=WorkspaceTransactionActionExecutor(
            transactions,
            leases,
            workspace_root,
            planner.load,
            after_publish=partial(_remove_created_directories, planner),
        ),
        patch_targets=True,
    )
