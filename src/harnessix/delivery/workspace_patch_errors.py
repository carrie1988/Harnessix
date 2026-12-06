"""未执行的原生Patch拒绝及进程内来源标记；不隔离宿主Python代码。

拒绝正文写给模型（英文）：指出出错的files下标、宿主已核对到的事实和最小改法，不含文件内容；
已定位的拒绝还注明整批未应用。界面按错误码另行展示用户文案（product_ui.tool_summary）。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.execution.public_tool_contracts import MAX_WORKSPACE_PATCH_FILES

# 进程内来源标记：只有本模块的工厂函数把它们挂到错误上，`is_*`谓词据此区分“内置规划器给出的
# 拒绝”与别处构造的同类型异常。网关只把带标记的拒绝转成给模型的失败结果并关闭计划。
# 这不是安全边界：同进程的代码可以伪造。
# SHA不符拒绝的标记，由`_sha_mismatch_error`挂上，`is_workspace_patch_sha_mismatch`检查。
_SHA_MISMATCH_ORIGIN = object()
# 无变化拒绝的标记，由`_no_change_error`挂上，`is_workspace_patch_no_change`检查。
_NO_CHANGE_ORIGIN = object()
# 规划期拒绝的标记，由`workspace_patch_preparation_error`挂上，
# `is_workspace_patch_preparation_error`检查。
_PREPARATION_ORIGIN = object()
# 精确编辑规划器（patches.planner）的确定性提案错误：只读了前镜像，模型改正该处编辑即可重发。
PLANNER_EDIT_REJECTIONS = frozenset(
    {
        "patch_context_not_found",
        "patch_ambiguous_context",
        "patch_overlapping_edits",
        "patch_limit_exceeded",
        "patch_no_change",
    }
)


class _LocatedPatchRejection(KernelError):
    """尚未执行的Patch拒绝；file_index是模型所发files数组中的下标，未定位时为None。

    Attributes:
        file_index: 出错的文件项在files数组里的下标，由`locating_patch_file`填入。
        review_plan_id: 抛出这次拒绝的Review所针对的计划ID，由内置Review Provider填入；
            网关只承认与当前计划相同的拒绝。
    """

    def __init__(self, code: str, message: str) -> None:
        """构造尚未定位的拒绝：`file_index`与`review_plan_id`都为`None`，由后续步骤填入。

        Args:
            code: 错误码。
            message: 写给模型的说明，不含文件内容。
        """
        super().__init__(code, message)
        self.file_index: int | None = None
        self.review_plan_id: UUID | None = None


class WorkspacePatchPreconditionError(_LocatedPatchRejection):
    """文件项的`expected_sha256`与文件当前内容不符；补丁没有执行。

    错误码是`workspace_patch_precondition_failed`，正文是写给模型的固定英文说明。
    只有内置规划器抛出的实例带来源标记，见`is_workspace_patch_sha_mismatch`。
    """

    def __init__(self) -> None:
        """构造不带来源标记的SHA不符拒绝；带标记的实例只能经`_sha_mismatch_error`得到。"""
        super().__init__(
            "workspace_patch_precondition_failed",
            "expected_sha256 does not match the current file, which changed after that digest "
            "was read; call read_file on this file and resend with the content_sha256 it returns "
            "(digest_status=complete), never a guessed digest",
        )
        self._sha_origin: object | None = None


def _sha_mismatch_error() -> WorkspacePatchPreconditionError:
    """构造带来源标记的SHA不符拒绝；只供内置补丁规划使用。

    Returns:
        错误码为`workspace_patch_precondition_failed`、带SHA不符来源标记的拒绝。
    """
    error = WorkspacePatchPreconditionError()
    error._sha_origin = _SHA_MISMATCH_ORIGIN
    return error


def is_workspace_patch_sha_mismatch(error: object) -> bool:
    """该错误是否是内置规划器给出的SHA不符拒绝：类型精确，且带本模块的来源标记。

    Args:
        error: 任意对象，通常是Review阶段捕获的异常。

    Returns:
        类型恰好是`WorkspacePatchPreconditionError`（不含子类）且带SHA不符标记时为`True`。
    """
    return (
        type(error) is WorkspacePatchPreconditionError and error._sha_origin is _SHA_MISMATCH_ORIGIN
    )


class WorkspacePatchNoChangeError(_LocatedPatchRejection):
    """文件项不会产生任何变化（文件已经是所给的内容）；补丁没有执行。

    错误码是`delivery_no_change`。

    Attributes:
        unchanged_path: 无变化的文件的规范路径。
        unchanged_sha256: 该文件当前内容的摘要。
        unchanged_mode: 该文件当前的权限。
    """

    def __init__(self) -> None:
        """构造不带来源标记的无变化拒绝；三个`unchanged_*`属性为`None`，由`_no_change_error`填入。"""
        super().__init__(
            "delivery_no_change",
            "the file already has exactly this content, so nothing would change; remove this "
            "entry and resend the remaining files",
        )
        self._no_change_origin: object | None = None
        self.unchanged_path: str | None = None
        self.unchanged_sha256: str | None = None
        self.unchanged_mode: int | None = None


def _no_change_error(path: str, sha256: str, mode: int) -> WorkspacePatchNoChangeError:
    """构造带来源标记的无变化拒绝，并记下是哪个文件、它当前的摘要与权限。

    由`planner._prepare_mutations`在第一个前后完全相同的普通文件处调用；Review据这三个值把拒绝
    绑定到唯一对应的`replace`文件项。

    Args:
        path: 无变化的文件的规范路径。
        sha256: 该文件当前正文的SHA-256。
        mode: 该文件当前的权限位。

    Returns:
        错误码为`delivery_no_change`、带无变化来源标记的拒绝。
    """
    error = WorkspacePatchNoChangeError()
    error._no_change_origin = _NO_CHANGE_ORIGIN
    error.unchanged_path = path
    error.unchanged_sha256 = sha256
    error.unchanged_mode = mode
    return error


def is_workspace_patch_no_change(error: object) -> bool:
    """该错误是否是内置规划器给出的无变化拒绝：类型精确，且带本模块的来源标记。

    Args:
        error: 任意对象。

    Returns:
        类型恰好是`WorkspacePatchNoChangeError`且带无变化标记时为`True`。
    """
    return (
        type(error) is WorkspacePatchNoChangeError and error._no_change_origin is _NO_CHANGE_ORIGIN
    )


class WorkspacePatchPreparationError(_LocatedPatchRejection):
    """可信Patch在执行前发现、可由模型修正的确定性提案错误。

    错误码随具体原因不同（如`workspace_patch_target_exists`、`workspace_patch_unsafe_full_replace`、
    `patch_context_not_found`）；带来源标记的实例只能经`workspace_patch_preparation_error`得到。
    """

    def __init__(self, code: str, message: str) -> None:
        """构造不带来源标记的规划期拒绝。

        Args:
            code: 错误码。
            message: 写给模型的说明，不含文件内容。
        """
        super().__init__(code, message)
        self._preparation_origin: object | None = None


def workspace_patch_preparation_error(code: str, message: str) -> WorkspacePatchPreparationError:
    """构造带来源标记的规划期拒绝；`message`是写给模型的说明，不得包含文件内容。

    Args:
        code: 错误码。
        message: 写给模型的说明。

    Returns:
        带规划期来源标记的拒绝。
    """
    error = WorkspacePatchPreparationError(code, message)
    error._preparation_origin = _PREPARATION_ORIGIN
    return error


def workspace_patch_preparation_timeout_error() -> WorkspacePatchPreparationError:
    """规划只读了工作区、尚未保存事务，超时可如实报告未执行，交模型重试或拆小。

    Returns:
        错误码为`workspace_patch_preparation_timeout`、带规划期来源标记的拒绝。
    """
    return workspace_patch_preparation_error(
        "workspace_patch_preparation_timeout",
        "preparing the approval preview timed out (large workspace or busy disk); the patch "
        "was not executed and the workspace is unchanged; retry, or split it into smaller patches",
    )


def unexecuted_planning_error(error: KernelError) -> WorkspacePatchPreparationError:
    """规划期只读了工作区就确定的拒绝（权限位无法保留、路径只差大小写）：注明本次未执行。

    原说明来自Delivery规划器与路径大小写检查，其他交付路径也在用，含磁盘上的实际名称；
    仍是中文，ADR 0129未改。

    Args:
        error: 规划器抛出的`delivery_metadata_unsupported`或`delivery_path_case_conflict`错误。

    Returns:
        错误码不变、说明末尾追加“本次Patch未执行，工作区没有变化”的规划期拒绝。
    """
    return workspace_patch_preparation_error(
        error.code, f"{error.message}；本次Patch未执行，工作区没有变化"
    )


def is_workspace_patch_preparation_error(error: object) -> bool:
    """该错误是否是内置规划器给出的规划期拒绝：类型精确，且带本模块的来源标记。

    Args:
        error: 任意对象。

    Returns:
        类型恰好是`WorkspacePatchPreparationError`且带规划期标记时为`True`。
    """
    return (
        type(error) is WorkspacePatchPreparationError
        and error._preparation_origin is _PREPARATION_ORIGIN
    )


def target_exists_error(kind: str = "file") -> WorkspacePatchPreparationError:
    """create的目标已存在；kind是现有条目的种类（file或directory），两种情况的改法不同。

    Args:
        kind: `file`（默认）时建议改用edit或replace；其他取值（实际传入`directory`）时建议改用
            目录内的文件路径。

    Returns:
        错误码为`workspace_patch_target_exists`的规划期拒绝。
    """
    return workspace_patch_preparation_error(
        "workspace_patch_target_exists",
        "create targets a path that already exists; to change that file use operation edit "
        "with edits, to overwrite it use replace with its expected_sha256, or pick a new path"
        if kind == "file"
        else "create targets an existing directory; use the path of a file inside it",
    )


def target_missing_error(operation: str, kind: str = "missing") -> WorkspacePatchPreparationError:
    """edit、replace或delete的目标不是现有普通文件；kind是观察到的现状（missing或directory）。

    Args:
        operation: 文件项的操作名（`edit`、`replace`或`delete`），原样写进说明。
        kind: `missing`（默认）时建议检查路径或改用create；其他取值（实际传入`directory`）时
            说明补丁只处理文件。

    Returns:
        错误码为`workspace_patch_target_missing`的规划期拒绝。
    """
    return workspace_patch_preparation_error(
        "workspace_patch_target_missing",
        f"{operation} targets a path that is not an existing regular file; check the path with "
        "glob, or use operation create with content and mode for a new file"
        if kind == "missing"
        else f"{operation} targets a directory; a patch only changes files, so address the "
        "files inside it one by one",
    )


def unsafe_full_replace_error(new_bytes: int, current_bytes: int) -> WorkspacePatchPreparationError:
    """replace的content须是完整新文件；明显短于现有文件多半是把局部片段当成了全文。

    调用条件见`trusted_action._validate_mutation`：新内容字节数 × 4 < 现有文件字节数 × 3。

    Args:
        new_bytes: replace新内容的UTF-8字节数。
        current_bytes: 现有文件的字节数。

    Returns:
        错误码为`workspace_patch_unsafe_full_replace`、说明里给出两边字节数的规划期拒绝。
    """
    return workspace_patch_preparation_error(
        "workspace_patch_unsafe_full_replace",
        f"replace content is {new_bytes} bytes but the file is {current_bytes} bytes, so over a "
        "quarter of it would be deleted; content must be the complete new file. To change part "
        "of the file use operation edit with edits; to remove the file use delete",
    )


# 0.10.0b40及更早版本记录的edit事务无法按当前语义复核时的错误码（ADR 0200）。回滚的规划上下文、
# 补丁执行与对账都公开这个码，用户与模型看到的是“旧版本创建、无法回滚”，而不是笼统的内部失败。
EDIT_RECORDED_BY_OLD_VERSION = "workspace_patch_recorded_by_old_version"


def edit_recorded_by_old_version_error() -> KernelError:
    """构造“这次修改由旧版本记录、当前版本无法复核”的错误。

    Returns:
        错误码为`workspace_patch_recorded_by_old_version`的`KernelError`，由调用方抛出。它不是
        `_LocatedPatchRejection`：不是模型能改正的规划拒绝，网关不会把它当作可重发的失败结果。
    """
    return KernelError(
        EDIT_RECORDED_BY_OLD_VERSION,
        "这次修改由 0.10.0b40 或更早的版本记录，当前版本无法复核它，不能回滚或继续处理；"
        "工作区文件没有被改动",
    )


@contextmanager
def locating_patch_file(index: int) -> Iterator[None]:
    """块内抛出的Patch拒绝记下所属files下标（已定位的不覆盖），模型据此只改出错的一项。

    只处理`_LocatedPatchRejection`及其子类；其他异常原样传出，不改动。

    Args:
        index: 当前文件项在模型所发`files`数组里的下标。

    Yields:
        `None`；块内代码正常结束时本函数什么也不做。

    Raises:
        _LocatedPatchRejection: 块内抛出的拒绝，`file_index`为`None`时先填入`index`再重新抛出。
    """
    try:
        yield
    except _LocatedPatchRejection as error:
        if error.file_index is None:
            error.file_index = index
        raise


def unapplied_batch_notice(file_count: int) -> str:
    """整批被拒后补给模型的事实：批次是原子的，一项被拒时没有任何文件写入，同批的其余文件项也没有。

    只陈述事实，不给重发指令：各条拒绝已写明自己的改法，有的要求删掉出错项。没有这句时，
    模型无从知道同批里无错的文件是否已经写入（Beta HX-13：同一批次连续失败18次，
    其中的新建文件始终没有落盘）。

    Args:
        file_count: 本批`files`的项数。

    Returns:
        英文事实陈述：少于2项时为“Nothing was written.”；否则另说明其余1项或`file_count − 1`项
        也没有应用。
    """
    if file_count < 2:
        return "Nothing was written."
    others = "file entry was" if file_count == 2 else f"{file_count - 1} file entries were"
    return f"Nothing was written: the batch is atomic, so the other {others} not applied either."


def located_patch_message(message: str, file_index: object, file_count: int) -> str:
    """给拒绝正文加上files下标并注明整批未应用；下标必须是合同范围内的整数，否则原样返回。

    未定位的拒绝正文里已写明本次未执行，不再追加：准备超时是英文；规划期的确定性拒绝是中文，
    且原样显示在界面上。

    Args:
        message: 原拒绝正文。
        file_index: 拒绝记录的files下标；只有0 ≤ 下标 < `MAX_WORKSPACE_PATCH_FILES`（16）的`int`
            才被采用，`None`或其他值表示未定位。
        file_count: 本批`files`的项数。

    Returns:
        已定位时为`files[i]: <正文>. <整批未应用说明>`（正文以`edits[`开头时分隔符是`.`）；
        未定位时原样返回`message`。
    """
    if type(file_index) is not int or not 0 <= file_index < MAX_WORKSPACE_PATCH_FILES:
        return message
    separator = "." if message.startswith("edits[") else ": "
    return f"files[{file_index}]{separator}{message}. {unapplied_batch_notice(file_count)}"
