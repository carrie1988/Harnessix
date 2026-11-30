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
from datetime import UTC, datetime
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
    edit_recorded_by_old_version_error,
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

# ADR 0141改变了edit的换行处理，首个包含新语义的发布版本是0.10.0b41，这是它的发布时间（标签时间，
# UTC）。早于它创建的事务由0.10.0b40或更早的版本记录，其中edit成员的后像可能按旧语义（只逐字节
# 匹配、new_text原样写入）算出；这类成员复核不通过时报“旧版本创建、无法回滚”（ADR 0200）。
EDIT_NEWLINE_SEMANTICS_RELEASED_AT = datetime(2026, 11, 14, 15, 58, 11, tzinfo=UTC)

# 内置补丁Tool在Router里的身份：Tool名、合同版本、执行器ID，以及产品内置Tool共用的来源ID。
# 模型调用时使用的Tool名。
WORKSPACE_PATCH_TOOL = "apply_patch_batch"
# 标准合同的Tool版本；紧凑合同用`WORKSPACE_PATCH_COMPACT_VERSION`。版本进入Tool指纹与Binding，
# 改变它会使已冻结的旧调用与旧批准失效。
WORKSPACE_PATCH_VERSION = "harnessix.workspace-patch/v2"
# Router按它把Route交给本模块的执行器；`_validate_route_intent`用它确认Route属于内置补丁。
WORKSPACE_PATCH_EXECUTOR = "product.workspace-patch"
# 产品内置Tool在Binding里共用的来源ID（`source="builtin"`时的`source_id`）。
PRODUCT_ACTION_SOURCE = "harnessix.product"
# 一次执行持有Workspace租约的时长（秒）；执行器限制它在0到3600秒之间。
WORKSPACE_PATCH_LEASE_SECONDS = 300.0

# 由Workspace ID解析当前根目录的函数；参数是快照的`workspace_id`，返回根目录的绝对路径。
WorkspaceRootResolver = Callable[[str], Path]


def workspace_patch_descriptor(contract: WorkspacePatchContract = "standard") -> ToolDescriptor:
    """返回模型可见合同；执行、租约和恢复字段均由宿主持有。

    Args:
        contract: `standard`返回完整中文描述与`WorkspacePatchInput`的Schema；`compact`返回
            `workspace_patch_compact`里较短的描述与Schema。两种合同解码后是同一个严格输入模型。

    Returns:
        Tool描述符：名字固定为`apply_patch_batch`，标记为需审批、需幂等键、支持对账、
        不可并行的高风险非幂等写入。
    """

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
    """按给定的版本、描述与Schema构造补丁Tool描述符；风险与能力标记两种合同相同。

    Args:
        version: Tool版本字符串，进入Tool指纹。
        description: 发给模型的Tool描述原文。
        input_schema: 发给模型的参数JSON Schema。

    Returns:
        补丁Tool的描述符。
    """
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
    """绑定当前原生执行端口、成员级取消和只观察恢复语义。

    摘要随宿主平台不同：Windows绑定NTFS端口的改名接口、替换源共享方式、临时文件清理时机等
    实现特征；POSIX只绑定实现版本。产品能力证据（`action_composition`、`action_diagnostics`）
    记录这个摘要，执行端口语义变化时摘要随之变化。

    Returns:
        执行端口特征的规范JSON摘要（SHA-256十六进制串）。
    """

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
    """从公开Descriptor构造稳定Binding，供运行时和无状态Doctor共同复用。

    Args:
        contract: 发布哪一种参数合同，见`workspace_patch_descriptor`。

    Returns:
        内置补丁的Trusted Tool Binding：绑定Tool指纹、输入Schema摘要、风险、
        恢复方式`durable_ledger`与执行器`product.workspace-patch`。
    """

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
    """从同一Descriptor构造Router Binding、资源解析器和Delivery Executor。

    Args:
        transactions: 事务账本，执行器与对账从中加载事务。
        leases: Workspace租约Store，执行器在发布期间持有租约。
        workspace_root: 由Workspace ID解析根目录。
        contract: 发布哪一种参数合同，见`workspace_patch_descriptor`。

    Returns:
        Router使用的Trusted Action定义：Binding、输入模型、资源解析函数与执行器；
        紧凑合同另带较短的Schema与解码函数；`patch_targets=True`让快照按写目标策略捕获。
    """

    binding = workspace_patch_binding(contract)

    def resolve(arguments: BaseModel, context: ActionPlanningContext) -> ResolvedAction:
        """规划阶段的资源解析：校验参数并声明写资源与父目录读资源，不读文件内容。

        Args:
            arguments: Router解码出的参数对象。
            context: Router提供的规划上下文；用到它的`cwd`、平台与是否提供快照端口。

        Returns:
            Action资源与Workspace资源，见`resolve_workspace_patch`。

        Raises:
            KernelError: `workspace_patch_cwd_unsupported`当前目录不是Workspace根；
                `workspace_patch_arguments_invalid`参数不是补丁输入；路径错误见`_normalized_files`。
        """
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
    """按目标平台规范化路径，并绑定目标内容摘要、操作和所有父目录。

    每个文件项产生一项Action写资源（属性见`_action_resource`）与一项Workspace写资源；
    不使用父目录闭包时，还为根目录`.`和每一级父目录各声明一项读资源，使快照能发现规划到执行
    之间父目录被替换。使用父目录闭包（第2代快照）时只声明根目录读资源，父目录由快照的
    父目录历史覆盖。只看参数，不读工作区。

    Args:
        proposal: 已通过严格校验的补丁输入。
        platform: 目标Workspace的平台（`posix`或`windows`），决定路径规范化与比较规则。
        parent_closure: 为真时不逐级声明父目录读资源。

    Returns:
        Action资源（按文件项排序）与按`(路径, 访问方式)`排序且去重的Workspace资源。

    Raises:
        KernelError: 路径、重复或权限错误，见`_normalized_files`。
    """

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
    """查询优先地把已冻结Route物化为同身份Delivery事务。

    审批前由内置Review Provider调用`prepare`，执行器与对账经`load`加载。同一Route只对应一笔事务：
    事务ID等于计划ID，请求ID是`action:<计划ID>`。本类不持有状态，可被多个调用方共享。
    """

    def __init__(
        self,
        transactions: SQLiteWorkspaceTransactionStore,
        workspace_root: WorkspaceRootResolver,
    ) -> None:
        """保存账本与根目录解析函数的引用；不打开也不关闭Store。

        Args:
            transactions: 保存与加载事务的账本。
            workspace_root: 由Workspace ID解析根目录。
        """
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

        流程：
        1. 核对Route属于内置补丁且冻结的参数与资源能由`proposal`重新推出。
        2. 已有同ID事务时核对它仍绑定这条Route与补丁，直接返回（幂等重放，不重新读工作区）。
        3. 读取各文件项的当前内容，算出目标内容与权限（`_desired_files`）。
        4. 按Route快照代际规划事务（`prepare_action_workspace_transaction`）。
        5. 保存前、保存后各核对一次事务与Route、补丁一致，返回保存的记录。
        第3、4步只读工作区；确定性拒绝转换为带来源标记的规划期错误，交模型改正后重发。
        第5步保存失败时，已写入CAS的Blob保留，事务记录不存在。

        Args:
            route: Router冻结的计划。
            proposal: 模型提交的补丁，必须就是Route里冻结的参数。
            checkpoint: 规划期间调用的取消与期限检查；它抛出的异常原样传出，此时不保存事务。
                `None`表示只受规划读取期限（`ACTION_PLANNING_READ_TIMEOUT_SECONDS`）约束。

        Returns:
            与Route同ID、状态为`prepared`的事务记录（重放时是已有的记录）。

        Raises:
            KernelError: `delivery_action_mismatch`补丁、Route与事务不是同一件事。
                可由模型改正的确定性拒绝以`workspace_patch_errors`里的三类错误抛出，并带上出错
                的files下标：`expected_sha256`与当前内容不符、某一项不产生变化、目标存在性与
                操作不符、编辑无法应用（`PLANNER_EDIT_REJECTIONS`里的错误码）、replace内容过短；
                规划超时是`workspace_patch_preparation_timeout`。
                其余见`prepare_workspace_transaction`与Store的`save`。
        """

        # 第1步：Route与补丁必须是同一件事。
        checked = _validate_route_intent(route, proposal)
        # 第2步：查询优先，已保存过就只核对。
        try:
            existing = self._transactions.load(route.execution.plan_id)
        except KernelError as error:
            if error.code != "delivery_transaction_not_found":
                raise
        else:
            _validate_transaction(route, checked, existing.plan, self._transactions.blob)
            return existing
        root = self._workspace_root(route.execution.workspace.workspace_id)
        # 第3–4步：只读工作区，算出目标并规划事务。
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
        # 第5步：保存前后各核对一次，保存后的核对经Store读取Blob。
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

        Args:
            route: Router冻结的计划。
            proposal: Route冻结的补丁参数。
            checkpoint: 加载与解引用期间调用的取消与期限检查；`None`时不传给Store。
            pure_progress: 加载第2代记录时用于纯计算阶段的进度控制工厂，原样交给
                `SQLiteWorkspaceTransactionStore.load`；`None`表示不使用。

        Returns:
            已保存且与Route、补丁一致的事务记录（任意状态）。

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
    """用原严格Patch Planner装配共享事务执行器；原调用签名和租约保持。

    执行与对账都经`WorkspacePatchTransactionPlanner.load`加载并核对事务；补丁发布后没有收尾步骤。
    """

    def __init__(
        self,
        transactions: SQLiteWorkspaceTransactionStore,
        leases: WorkspaceLeaseStore,
        workspace_root: WorkspaceRootResolver,
        *,
        lease_seconds: float = WORKSPACE_PATCH_LEASE_SECONDS,
    ) -> None:
        """装配补丁执行器；不打开也不关闭传入的Store。

        Args:
            transactions: 事务账本。
            leases: Workspace租约Store。
            workspace_root: 由Workspace ID解析根目录。
            lease_seconds: 一次执行持有租约的时长（秒），必须大于0且不超过3600。

        Raises:
            ValueError: `lease_seconds`不在允许范围内。
        """
        self._planner = WorkspacePatchTransactionPlanner(transactions, workspace_root)
        super().__init__(
            transactions,
            leases,
            workspace_root,
            lambda plan, arguments: self._planner.load(plan, _arguments(arguments)),
            lease_seconds=lease_seconds,
        )


def _arguments(arguments: BaseModel) -> WorkspacePatchInput:
    """把Router解码出的参数对象经严格JSON校验还原为补丁输入。

    先序列化为JSON再按`WorkspacePatchInput`严格解析，因此任何Pydantic模型都只有在字段与取值
    完全符合补丁合同时才能通过。

    Args:
        arguments: Router解码出的参数对象（标准或紧凑合同解码后的模型）。

    Returns:
        严格校验后的补丁输入。

    Raises:
        KernelError: `workspace_patch_arguments_invalid`，参数不符合补丁合同。
    """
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

    重复按平台比较键判断（Windows不区分大小写），所以`A.txt`与`a.txt`在Windows上算同一路径。
    保护路径是`PROTECTED_COMPONENTS`、读取工具的凭据名称（`.ssh`、`.aws`、`.gnupg`、`id_rsa`、
    `id_dsa`、`id_ecdsa`、`id_ed25519`，见`tools.workspace._DENIED_NAMES`）、以`.env`开头的段，
    以及Windows的8.3短名称，规则见`planner._protected`。

    Args:
        proposal: 补丁输入。
        platform: 目标平台，决定规范化与比较规则。

    Returns:
        `(规范路径, 路径已替换为规范路径的文件项)`，按平台比较键排序。

    Raises:
        KernelError: `delivery_metadata_unsupported`Windows上请求0755权限；
            `delivery_path_denied`路径是根目录、与同批其他项重复或命中保护路径；
            路径语法错误见`normalize_workspace_path`。
    """
    normalized: list[tuple[str, WorkspacePatchFile]] = []
    # 已出现过的平台比较键，用于发现同批重复的路径。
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

    流程：
    1. 规范化路径并排序（`_normalized_files`）。
    2. 整批拒绝互相冲突的路径（`reject_path_conflicts`）：POSIX按磁盘目录的大小写语义识别
       别名与“一项是另一项的父目录”，Windows按比较键识别文件与父目录冲突。
    3. 逐项检查取消与期限，再算出该项的目标（`_desired_file`）；第一项被拒绝即停止。

    Args:
        proposal: 补丁输入。
        platform: 目标平台。
        root: Workspace根目录。
        checkpoint: 调用方的取消与期限检查，每项之前与读文件期间调用；`None`时只检查规划读取期限。

    Returns:
        以规范路径为键的目标：删除为`DesiredWorkspaceFile(None)`，其余为完整目标正文与权限。

    Raises:
        KernelError: 路径错误见`_normalized_files`；`delivery_path_case_conflict`见
            `reject_path_conflicts`；逐项的拒绝见`_desired_file`，并带上files下标。
        ReadToolError: `timeout`，超过`ACTION_PLANNING_READ_TIMEOUT_SECONDS`。
        TurnCancelled: 调用方已取消本次读取（来自`ReadOperation.checkpoint`）。
    """
    desired: dict[str, DesiredWorkspaceFile] = {}
    # 整个规划共用一个读取期限（30 秒），从这里开始计时。
    operation = ReadOperation(timeout_seconds=ACTION_PLANNING_READ_TIMEOUT_SECONDS)

    def check() -> None:
        """依次检查规划读取期限与调用方的检查；任一方抛出的异常原样传出。"""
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
    """规范路径在模型所发files数组中的下标；拒绝消息用它指出出错的是哪一项。

    Args:
        proposal: 补丁输入，`files`保持模型发送的顺序。
        platform: 目标平台，决定路径规范化规则。

    Returns:
        规范路径到它在`files`里的下标（从0开始）的映射。
    """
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
    """一个文件项的目标内容与权限；edit与replace先按expected_sha256核对当前文件。

    流程：
    1. 目标存在性必须与操作相符（`_require_target_presence_before_planning`）。
    2. delete：目标为删除。
    3. edit与replace：读出当前文件，摘要必须等于`expected_sha256`；edit把编辑应用到当前正文，
       保留当前权限。
    4. create与replace：目标是`content`的UTF-8编码与所给权限。

    Args:
        root: Workspace根目录。
        path: 规范路径。
        platform: 目标平台。
        item: 文件项。
        operation: 本次规划共用的读取操作，提供期限与取消状态。
        check: 读文件期间调用的检查函数。

    Returns:
        该文件项的目标内容与权限。

    Raises:
        WorkspacePatchPreparationError: 目标存在性与操作不符，或编辑无法应用。
        WorkspacePatchPreconditionError: 当前文件摘要不等于`expected_sha256`。
        KernelError: 读取当前文件失败，见`planner._read_existing_file`。
    """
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
    """先于无变化判定确认目标存在性与操作相符；其余观察异常仍交严格规划器分类。

    目标种类无法判定（`_target_kind`返回`None`：特殊文件、被拒路径、观察失败）时不在这里拒绝，
    留给严格规划器按原错误码处理。

    Args:
        root: Workspace根目录。
        path: 规范路径。
        platform: 目标平台。
        operation: 文件项的操作：`create`、`edit`、`replace`或`delete`。

    Raises:
        WorkspacePatchPreparationError: `workspace_patch_target_exists`，create的目标已是
            文件或目录；`workspace_patch_target_missing`，其余操作的目标不存在或是目录。
    """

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

    Args:
        before: 当前文件（或事务前像）的完整正文。
        edits: 要应用的精确编辑，按模型发送的顺序。
        operation: 提供期限与取消状态的读取操作。
        recorded_sha256: 复核已保存的事务时传入记录的后像摘要，使按此前语义（只逐字节匹配）
            算出的后像仍被认得（ADR 0141）；规划新事务时为`None`。
        path: 规范路径，用来判断是否是密钥或证书文件。

    Returns:
        应用全部编辑后的完整正文。

    Raises:
        WorkspacePatchPreparationError: `workspace_patch_edit_source_invalid`，正文不是有效UTF-8
            文本或超过扫描上限；编辑本身的确定性拒绝（`PLANNER_EDIT_REJECTIONS`中的错误码）
            以原错误码与原消息转换而来。
        KernelError: `apply_exact_edits`抛出的其他错误原样传出。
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
    """为一个文件项声明写资源：标识是路径，属性绑定操作、期望摘要、新内容摘要、编辑摘要与权限。

    这些属性进入Route的资源摘要，批准因此绑定到具体的操作与内容；参数任何一项变化都会得到
    不同的资源，`_validate_route_intent`据此拒绝不一致的Route。

    Args:
        path: 规范路径。
        item: 文件项。

    Returns:
        规范的Action写资源；create与replace的`after_sha256`是`content`的UTF-8摘要，其余为`None`；
        `edits_sha256`是编辑列表的规范JSON摘要，没有编辑时为`None`。
    """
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
    """要求Route确是内置补丁的计划，且它冻结的参数与资源能由这份补丁重新推出；返回校验后的补丁。

    这一检查防止用一条Route的批准去执行另一份补丁：Tool名、执行器、计划ID与调用ID、冻结的参数
    与资源必须全部对得上。

    Args:
        route: Router冻结的计划。
        proposal: 要核对的补丁参数。

    Returns:
        严格校验后的补丁输入。

    Raises:
        KernelError: `delivery_action_mismatch`，任一项不一致。
    """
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

    Args:
        route: Router冻结的计划。
        proposal: Route冻结的补丁参数。
        transaction: 要核对的事务计划（新规划的或从账本加载的）。
        read_blob: 按摘要读取前像正文的函数，edit成员复核时使用。

    Raises:
        KernelError: `delivery_action_mismatch`事务未绑定这条Route；成员不符的错误见
            `_validate_mutation`，并带上files下标；事务早于`EDIT_NEWLINE_SEMANTICS_RELEASED_AT`
            创建、其中edit成员复核不通过时为`workspace_patch_recorded_by_old_version`。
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
    recorded_by_old_version = transaction.created_at < EDIT_NEWLINE_SEMANTICS_RELEASED_AT
    for mutation in transaction.mutations:
        with locating_patch_file(positions[mutation.path]):
            _validate_mutation(
                expected[mutation.path],
                mutation,
                read_blob,
                recorded_by_old_version=recorded_by_old_version,
            )


def _validate_mutation(
    item: WorkspacePatchFile,
    mutation: WorkspaceMutation,
    read_blob: Callable[[str], bytes] | None = None,
    *,
    recorded_by_old_version: bool = False,
) -> None:
    """要求一个事务成员的前后像符合对应的文件项。

    前像：create要求原先不存在，其余操作要求摘要等于`expected_sha256`。后像：delete为不存在；
    edit为把编辑重新应用到前像的结果，权限不变；create与replace为所给的内容与权限。
    replace的新内容不足原文件的四分之三时拒绝：多半是把局部片段当成了全文。

    Args:
        item: 对应的文件项。
        mutation: 事务里的成员。
        read_blob: 按摘要读取前像正文的函数；edit成员必须提供，其他操作不使用。
        recorded_by_old_version: 事务是否由0.10.0b40或更早的版本记录（创建时间早于
            `EDIT_NEWLINE_SEMANTICS_RELEASED_AT`）；为真时edit成员复核不通过改报旧版本错误。

    Raises:
        WorkspacePatchPreparationError: 目标存在性与操作不符；replace内容过短
            （`workspace_patch_unsafe_full_replace`）；编辑无法应用。
        WorkspacePatchPreconditionError: 前像摘要不等于`expected_sha256`。
        KernelError: `workspace_patch_precondition_failed`后像与文件项推出的结果不同；
            `delivery_action_mismatch`edit成员缺少`read_blob`；
            `workspace_patch_recorded_by_old_version`旧版本记录的edit成员复核不通过。
    """
    _require_target_presence(item, mutation)
    if item.operation != "create" and mutation.before.sha256 != item.expected_sha256:
        raise _sha_mismatch_error()
    if item.operation == "delete":
        is_after_valid = mutation.after.presence == "absent"
    elif item.operation == "edit":
        is_after_valid = _is_reapplied_edit(
            item, mutation, read_blob, recorded_by_old_version=recorded_by_old_version
        )
    else:
        expected_body = (item.content or "").encode("utf-8")
        # 新内容不足原文件的3/4时拒绝：多半是把局部片段当成了全文。
        if item.operation == "replace" and len(expected_body) * 4 < mutation.before.size * 3:
            raise unsafe_full_replace_error(len(expected_body), mutation.before.size)
        is_after_valid = _is_file_image(mutation.after, expected_body, mode=item.mode)
    if not is_after_valid:
        raise KernelError("workspace_patch_precondition_failed", "Workspace Patch前置条件不成立")


def _is_reapplied_edit(
    item: WorkspacePatchFile,
    mutation: WorkspaceMutation,
    read_blob: Callable[[str], bytes] | None,
    *,
    recorded_by_old_version: bool,
) -> bool:
    """判断edit成员记录的后像是否等于把编辑重新应用到前像的结果。

    流程：
    1. 用`_reapply_edits`把编辑重新应用到事务前像，得到应得的后像正文；
    2. 比较记录的后像与应得正文的存在性、摘要、大小与权限（权限沿用前像）。
    旧版本（0.10.0b40及更早）记录的成员在第1步抛出编辑错误、或第2步不相等时，改报
    `workspace_patch_recorded_by_old_version`：这类后像可能按ADR 0141之前的语义算出，当前版本
    无法复核，用户看到的是“旧版本创建、无法回滚”，而不是笼统的前置条件失败。缺少前像读取端口
    （`delivery_action_mismatch`）是调用方的装配错误，原样传出。

    Args:
        item: edit文件项。
        mutation: 对应的事务成员。
        read_blob: 按摘要读取前像正文的函数。
        recorded_by_old_version: 事务是否由0.10.0b40或更早的版本记录。

    Returns:
        记录的后像与应得结果相同时为True；不同且不是旧版本记录时为False。

    Raises:
        KernelError: `workspace_patch_recorded_by_old_version`，见上；`delivery_action_mismatch`
            缺少`read_blob`；不是旧版本记录时，编辑无法应用的错误原样传出
            （见`_apply_workspace_exact_edits`）。
    """
    try:
        expected_body = _reapply_edits(item, mutation, read_blob)
    except KernelError as error:
        if not recorded_by_old_version or error.code == "delivery_action_mismatch":
            raise
        raise edit_recorded_by_old_version_error() from None
    is_after_valid = _is_file_image(mutation.after, expected_body, mode=mutation.before.mode)
    if recorded_by_old_version and not is_after_valid:
        raise edit_recorded_by_old_version_error()
    return is_after_valid


def _reapply_edits(
    item: WorkspacePatchFile,
    mutation: WorkspaceMutation,
    read_blob: Callable[[str], bytes] | None,
) -> bytes:
    """把edit文件项的编辑重新应用到事务前像的正文上，返回应得的后像正文。

    前像正文经受信的`read_blob`端口按摘要读出；编辑的应用与规划时使用同一个函数
    （`_apply_workspace_exact_edits`）。

    Args:
        item: edit文件项，`edits`不为`None`。
        mutation: 对应的事务成员，前像是普通文件。
        read_blob: 按摘要读取前像正文的函数；`None`时拒绝。

    Returns:
        把编辑应用到前像正文后应得的完整后像正文。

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

    Args:
        version: 要判断的文件版本。
        body: 期望的完整正文。
        mode: 期望的权限位；`None`只会与`None`相等，而普通文件版本的权限不为`None`，此时结果为假。

    Returns:
        四项全部相符时为`True`。
    """
    return (
        version.presence == "file"
        and version.sha256 == hashlib.sha256(body).hexdigest()
        and version.size == len(body)
        and version.mode == mode
    )


def _require_target_presence(item: WorkspacePatchFile, mutation: WorkspaceMutation) -> None:
    """目标现状与操作不符是模型可改正的确定拒绝；后像不符仍属规划完整性故障。

    Args:
        item: 文件项。
        mutation: 对应的事务成员。

    Raises:
        WorkspacePatchPreparationError: `workspace_patch_target_exists`create的前像不是`absent`；
            `workspace_patch_target_missing`其余操作的前像不是普通文件。
    """

    if item.operation == "create":
        if mutation.before.presence != "absent":
            raise target_exists_error()
    elif mutation.before.presence != "file":
        raise target_missing_error(item.operation)


def _request_id(plan_id: UUID) -> str:
    """由计划ID导出事务的幂等请求ID，与`prepare_action_workspace_transaction`使用的格式相同。

    Args:
        plan_id: Route的计划ID。

    Returns:
        `action:<计划ID>`。
    """
    return f"action:{plan_id}"


def workspace_patch_supported(root: Path | None = None) -> bool:
    """广告本机安全端口；Windows还必须只读验证当前Workspace位于本地NTFS。

    产品装配（`action_composition`）与诊断（`action_diagnostics`）据此决定是否向模型提供补丁Tool。

    Args:
        root: Workspace根目录；Windows上必须提供，`None`时返回`False`；POSIX上不使用。

    Returns:
        POSIX：系统提供`O_DIRECTORY`、`O_NOFOLLOW`与`O_CLOEXEC`时为`True`。
        Windows：`root`位于支持的本地NTFS卷上时为`True`（见`windows_workspace_transaction_supported`）。
        其他系统为`False`。
    """

    if os.name == "nt":
        from harnessix.delivery.windows_filesystem import windows_workspace_transaction_supported

        return root is not None and windows_workspace_transaction_supported(root)

    return os.name == "posix" and all(
        hasattr(os, name) for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC")
    )
