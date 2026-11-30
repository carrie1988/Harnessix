"""Eval 报告的有界原子读写。"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import ContractModel
from harnessix_evals.campaign_contracts import CodingEvalCampaignPlan, CodingEvalCampaignReport
from harnessix_evals.campaign_execution_contracts import CodingEvalCampaignExecutionState
from harnessix_evals.contracts import CodingEvalReport
from harnessix_evals.suite_contracts import (
    CodingEvalSuiteCaseReport,
    CodingEvalSuitePlan,
    CodingEvalSuiteReport,
)
from harnessix_evals.suite_execution_contracts import CodingEvalSuiteExecutionState

# 单次报告`report.json`的写入与读取上限：1 MiB。以下各上限与 Evals 模块设计第 10 节的上限表一致。
MAX_EVAL_REPORT_BYTES = 1024 * 1024
# Campaign 计划`campaign-plan.json`的上限：256 KiB。
MAX_EVAL_CAMPAIGN_PLAN_BYTES = 256 * 1024
# Campaign 报告`campaign-report.json`的上限：1 MiB。
MAX_EVAL_CAMPAIGN_REPORT_BYTES = 1024 * 1024
# Campaign 进度账本`campaign-state.json`的上限：256 KiB。
MAX_EVAL_CAMPAIGN_EXECUTION_STATE_BYTES = 256 * 1024
# Suite 计划`suite-plan.json`的上限：512 KiB。
MAX_EVAL_SUITE_PLAN_BYTES = 512 * 1024
# Case 报告`case-report.json`的上限：2 MiB。
MAX_EVAL_SUITE_CASE_REPORT_BYTES = 2 * 1024 * 1024
# Suite 进度账本`suite-state.json`的上限：512 KiB。
MAX_EVAL_SUITE_EXECUTION_STATE_BYTES = 512 * 1024
# Suite 报告`suite-report.json`的上限：8 MiB。
MAX_EVAL_SUITE_REPORT_BYTES = 8 * 1024 * 1024


def eval_report_sha256(report: CodingEvalReport) -> str:
    """计算单次报告的摘要。

    Args:
        report: 单次报告。

    Returns:
        报告按缩进 2 格序列化为 JSON 并追加换行后的 UTF-8 字节的 SHA-256，
        与`write_eval_report`写入的文件内容逐字节对应；运行状态的`report_sha256`保存这个值。
    """
    body = (report.model_dump_json(indent=2) + "\n").encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def eval_campaign_report_sha256(report: CodingEvalCampaignReport) -> str:
    """计算 Campaign 报告的摘要。

    Args:
        report: Campaign 报告。

    Returns:
        报告按缩进 2 格序列化为 JSON 并追加换行后的 UTF-8 字节的 SHA-256，
        与写入的文件内容逐字节对应；Campaign 进度账本的`report_sha256`保存这个值。
    """
    body = (report.model_dump_json(indent=2) + "\n").encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def eval_suite_report_sha256(report: CodingEvalSuiteReport) -> str:
    """计算 Suite 报告的摘要。

    Args:
        report: Suite 报告。

    Returns:
        报告按缩进 2 格序列化为 JSON 并追加换行后的 UTF-8 字节的 SHA-256，
        与写入的文件内容逐字节对应；Suite 进度账本的`report_sha256`保存这个值。
    """
    body = (report.model_dump_json(indent=2) + "\n").encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def _write_report(
    path: Path,
    report: ContractModel,
    max_bytes: int,
    *,
    too_large_code: str,
    path_denied_code: str,
    write_failed_code: str,
    label: str,
) -> None:
    """以“同目录临时文件、`fsync`、原子替换、目录`fsync`”的方式写入一个合同对象，权限 0600。

    流程：
    1. 序列化为缩进 2 格的 JSON 并追加换行，超过`max_bytes`时拒绝；
    2. 解析父目录的真实路径；目标本身是符号链接时拒绝，防止写穿到链接指向的文件；
    3. 在同一目录以`O_CREAT | O_EXCL`创建随机名称的临时文件（权限 0600），写完后`fsync`；
    4. 原子替换目标文件，再`fsync`父目录，使替换在崩溃后仍然可见；
    5. 无论成功与否都尝试删除临时文件。
    崩溃发生在任一步时，目标文件要么是旧内容，要么是完整的新内容。

    Args:
        path: 目标文件路径；父目录必须已存在。
        report: 要写入的合同对象。
        max_bytes: 序列化结果的字节上限。
        too_large_code: 超过上限时的错误码。
        path_denied_code: 目标是符号链接时的错误码。
        write_failed_code: 文件操作失败时的错误码。
        label: 写进错误消息的文件名称，例如“Campaign报告”。

    Raises:
        KernelError: 超过上限时为`too_large_code`（消息“<label>超过大小上限”）；目标是符号链接时为
            `path_denied_code`（消息“<label>目标不能是符号链接”）；父目录不存在或任一文件操作失败时
            为`write_failed_code`（消息“<label>写入失败”）。
    """
    body = (report.model_dump_json(indent=2) + "\n").encode("utf-8")
    if len(body) > max_bytes:
        raise KernelError(too_large_code, f"{label}超过大小上限")
    descriptor: int | None = None
    temporary: Path | None = None
    try:
        parent = path.parent.resolve(strict=True)
        target = parent / path.name
        if target.is_symlink():
            raise KernelError(path_denied_code, f"{label}目标不能是符号链接")
        temporary = parent / f".{path.name}.{uuid4().hex}.tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        remaining = memoryview(body)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError
            remaining = remaining[written:]
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = None
        os.replace(temporary, target)
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except KernelError:
        raise
    except OSError:
        raise KernelError(write_failed_code, f"{label}写入失败") from None
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass


def _read_report[T: ContractModel](
    path: Path,
    model: type[T],
    max_bytes: int,
    *,
    invalid_code: str,
    label: str,
    require_private_mode: bool = False,
) -> T:
    """以不跟随符号链接的方式读取一个有大小上限的 JSON 文件，并按严格模式解析为合同对象。

    流程：
    1. 以`O_NOFOLLOW`打开（最后一级是符号链接时失败），核对是普通文件且大小不超过`max_bytes`；
       `require_private_mode`为真时还要求权限位恰为 0600；
    2. 以 64 KiB 为块最多读取`max_bytes + 1`字节，读到的总数超过上限时拒绝；
    3. 按严格模式解析，合同自身的一致性校验在这一步执行。

    Args:
        path: 要读取的文件。
        model: 目标合同类型。
        max_bytes: 文件字节上限。
        invalid_code: 任一步失败时的错误码。
        label: 写进错误消息的文件名称。
        require_private_mode: 为真时要求文件权限恰为 0600。

    Returns:
        解析并通过校验的合同对象。

    Raises:
        KernelError: 文件缺失、是符号链接、不是普通文件、超过上限、权限不符、
            内容不是合法 JSON 或不满足合同时抛出，错误码为`invalid_code`，消息为“<label>缺失、
            损坏或超过上限”。
    """
    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size > max_bytes
            or (require_private_mode and info.st_mode & 0o777 != 0o600)
        ):
            raise OSError
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining:
            chunk = os.read(descriptor, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        body = b"".join(chunks)
        if len(body) > max_bytes:
            raise OSError
        return model.model_validate_json(body, strict=True)
    except (OSError, ValueError, ValidationError):
        raise KernelError(invalid_code, f"{label}缺失、损坏或超过上限") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def write_eval_report(path: Path, report: CodingEvalReport) -> None:
    """在目标目录内 fsync 临时文件后原子替换，不跟随既有符号链接。

    写入方式见`_write_report`（临时文件、`fsync`、原子替换，权限 0600）；写入前不重新解析。

    Args:
        path: 目标文件，即 Run 目录下的`report.json`。
        report: 要写入的单次报告。

    Raises:
        KernelError: 序列化结果超过 1 MiB 时为`eval_report_too_large`；目标是符号链接时
            为`eval_report_path_denied`；其他文件操作失败时为`eval_report_write_failed`。
    """

    _write_report(
        path,
        report,
        MAX_EVAL_REPORT_BYTES,
        too_large_code="eval_report_too_large",
        path_denied_code="eval_report_path_denied",
        write_failed_code="eval_report_write_failed",
        label="Eval 报告",
    )


def read_eval_report(path: Path) -> CodingEvalReport:
    """从受限JSON文件读取并校验单次Eval报告。

    读取方式见`_read_report`：不跟随符号链接、只接受普通文件、上限 1 MiB，
    不检查权限位（单次报告允许其他权限），按严格模式解析并执行合同的一致性校验。

    Args:
        path: 要读取的文件，即 Run 目录下的`report.json`。

    Returns:
        解析并通过校验的单次报告。

    Raises:
        KernelError: 文件缺失、类型或权限不符、超过上限、内容损坏或不满足合同时抛出，
            错误码`eval_report_invalid`。
    """
    return _read_report(
        path,
        CodingEvalReport,
        MAX_EVAL_REPORT_BYTES,
        invalid_code="eval_report_invalid",
        label="Eval 报告",
    )


def write_eval_campaign_plan(path: Path, plan: CodingEvalCampaignPlan) -> None:
    """在首个请求前原子固定Campaign运行ID、环境和价格上下文。

    写入前先把对象导出为 JSON 再按严格模式重新解析，绕过校验构造的对象不会落盘；
    写入方式见`_write_report`（临时文件、`fsync`、原子替换，权限 0600）。

    Args:
        path: 目标文件，即 Case 目录下的`campaign-plan.json`。
        plan: 要写入的 Campaign 计划。

    Raises:
        KernelError: 重新解析失败时为`eval_campaign_plan_invalid`；序列化结果超过 256 KiB 时
            为`eval_campaign_plan_too_large`；目标是符号链接时为`eval_campaign_plan_path_denied`；
            其他文件操作失败时为`eval_campaign_plan_write_failed`。
    """

    try:
        plan = CodingEvalCampaignPlan.model_validate_json(plan.model_dump_json(), strict=True)
    except ValueError:
        raise KernelError("eval_campaign_plan_invalid", "Campaign计划无效") from None
    _write_report(
        path,
        plan,
        MAX_EVAL_CAMPAIGN_PLAN_BYTES,
        too_large_code="eval_campaign_plan_too_large",
        path_denied_code="eval_campaign_plan_path_denied",
        write_failed_code="eval_campaign_plan_write_failed",
        label="Campaign计划",
    )


def read_eval_campaign_plan(path: Path) -> CodingEvalCampaignPlan:
    """从受限JSON文件读取并校验Eval Campaign计划。

    读取方式见`_read_report`：不跟随符号链接、只接受普通文件、上限 256 KiB，并要求权限恰为 0600，
    按严格模式解析并执行合同的一致性校验。

    Args:
        path: 要读取的文件，即 Case 目录下的`campaign-plan.json`。

    Returns:
        解析并通过校验的 Campaign 计划。

    Raises:
        KernelError: 文件缺失、类型或权限不符、超过上限、内容损坏或不满足合同时抛出，
            错误码`eval_campaign_plan_invalid`。
    """
    return _read_report(
        path,
        CodingEvalCampaignPlan,
        MAX_EVAL_CAMPAIGN_PLAN_BYTES,
        invalid_code="eval_campaign_plan_invalid",
        label="Campaign计划",
        require_private_mode=True,
    )


def write_eval_campaign_report(path: Path, report: CodingEvalCampaignReport) -> None:
    """原子发布不包含模型正文、Diff、凭据或宿主绝对路径的Campaign报告。

    写入前先把对象导出为 JSON 再按严格模式重新解析，绕过校验构造的对象不会落盘；
    写入方式见`_write_report`（临时文件、`fsync`、原子替换，权限 0600）。

    Args:
        path: 目标文件，即 Case 目录下的`campaign-report.json`。
        report: 要写入的 Campaign 报告。

    Raises:
        KernelError: 重新解析失败时为`eval_campaign_report_invalid`；序列化结果超过 1 MiB 时
            为`eval_campaign_report_too_large`；目标是符号链接时
            为`eval_campaign_report_path_denied`；其他文件操作失败时
            为`eval_campaign_report_write_failed`。
    """

    try:
        report = CodingEvalCampaignReport.model_validate_json(report.model_dump_json(), strict=True)
    except ValueError:
        raise KernelError("eval_campaign_report_invalid", "Campaign报告无效") from None
    _write_report(
        path,
        report,
        MAX_EVAL_CAMPAIGN_REPORT_BYTES,
        too_large_code="eval_campaign_report_too_large",
        path_denied_code="eval_campaign_report_path_denied",
        write_failed_code="eval_campaign_report_write_failed",
        label="Campaign报告",
    )


def read_eval_campaign_report(path: Path) -> CodingEvalCampaignReport:
    """从受限JSON文件读取并校验Eval Campaign报告。

    读取方式见`_read_report`：不跟随符号链接、只接受普通文件、上限 1 MiB，并要求权限恰为 0600，
    按严格模式解析并执行合同的一致性校验。

    Args:
        path: 要读取的文件，即 Case 目录下的`campaign-report.json`。

    Returns:
        解析并通过校验的 Campaign 报告。

    Raises:
        KernelError: 文件缺失、类型或权限不符、超过上限、内容损坏或不满足合同时抛出，
            错误码`eval_campaign_report_invalid`。
    """
    return _read_report(
        path,
        CodingEvalCampaignReport,
        MAX_EVAL_CAMPAIGN_REPORT_BYTES,
        invalid_code="eval_campaign_report_invalid",
        label="Campaign报告",
        require_private_mode=True,
    )


def write_eval_campaign_execution_state(
    path: Path, state: CodingEvalCampaignExecutionState
) -> None:
    """以原子替换持久化Campaign执行状态。

    写入前先把对象导出为 JSON 再按严格模式重新解析，绕过校验构造的对象不会落盘；
    写入方式见`_write_report`（临时文件、`fsync`、原子替换，权限 0600）。

    Args:
        path: 目标文件，即 Case 目录下的`campaign-state.json`。
        state: 要写入的 Campaign 进度账本。

    Raises:
        KernelError: 重新解析失败时为`eval_campaign_execution_state_invalid`；
            序列化结果超过 256 KiB 时为`eval_campaign_execution_state_too_large`；
            目标是符号链接时为`eval_campaign_execution_state_path_denied`；
            其他文件操作失败时为`eval_campaign_execution_state_write_failed`。
    """
    try:
        state = CodingEvalCampaignExecutionState.model_validate_json(
            state.model_dump_json(), strict=True
        )
    except ValueError:
        raise KernelError("eval_campaign_execution_state_invalid", "Campaign执行状态无效") from None
    _write_report(
        path,
        state,
        MAX_EVAL_CAMPAIGN_EXECUTION_STATE_BYTES,
        too_large_code="eval_campaign_execution_state_too_large",
        path_denied_code="eval_campaign_execution_state_path_denied",
        write_failed_code="eval_campaign_execution_state_write_failed",
        label="Campaign执行状态",
    )


def read_eval_campaign_execution_state(path: Path) -> CodingEvalCampaignExecutionState:
    """读取并校验可恢复的Campaign执行状态。

    读取方式见`_read_report`：不跟随符号链接、只接受普通文件、上限 256 KiB，并要求权限恰为 0600，
    按严格模式解析并执行合同的一致性校验。

    Args:
        path: 要读取的文件，即 Case 目录下的`campaign-state.json`。

    Returns:
        解析并通过校验的 Campaign 进度账本。

    Raises:
        KernelError: 文件缺失、类型或权限不符、超过上限、内容损坏或不满足合同时抛出，
            错误码`eval_campaign_execution_state_invalid`。
    """
    return _read_report(
        path,
        CodingEvalCampaignExecutionState,
        MAX_EVAL_CAMPAIGN_EXECUTION_STATE_BYTES,
        invalid_code="eval_campaign_execution_state_invalid",
        label="Campaign执行状态",
        require_private_mode=True,
    )


def write_eval_suite_plan(path: Path, plan: CodingEvalSuitePlan) -> None:
    """在任一Case请求前原子固定跨任务、跨仓库Suite计划。

    写入前先把对象导出为 JSON 再按严格模式重新解析，绕过校验构造的对象不会落盘；
    写入方式见`_write_report`（临时文件、`fsync`、原子替换，权限 0600）。

    Args:
        path: 目标文件，即 Suite 运行根目录下的`suite-plan.json`。
        plan: 要写入的 Suite 计划。

    Raises:
        KernelError: 重新解析失败时为`eval_suite_plan_invalid`；序列化结果超过 512 KiB 时
            为`eval_suite_plan_too_large`；目标是符号链接时为`eval_suite_plan_path_denied`；
            其他文件操作失败时为`eval_suite_plan_write_failed`。
    """

    try:
        plan = CodingEvalSuitePlan.model_validate_json(plan.model_dump_json(), strict=True)
    except ValueError:
        raise KernelError("eval_suite_plan_invalid", "Eval Suite计划无效") from None
    _write_report(
        path,
        plan,
        MAX_EVAL_SUITE_PLAN_BYTES,
        too_large_code="eval_suite_plan_too_large",
        path_denied_code="eval_suite_plan_path_denied",
        write_failed_code="eval_suite_plan_write_failed",
        label="Eval Suite计划",
    )


def read_eval_suite_plan(path: Path) -> CodingEvalSuitePlan:
    """读取私有、有界且完整校验的Eval Suite计划。

    读取方式见`_read_report`：不跟随符号链接、只接受普通文件、上限 512 KiB，并要求权限恰为 0600，
    按严格模式解析并执行合同的一致性校验。

    Args:
        path: 要读取的文件，即 Suite 运行根目录下的`suite-plan.json`。

    Returns:
        解析并通过校验的 Suite 计划。

    Raises:
        KernelError: 文件缺失、类型或权限不符、超过上限、内容损坏或不满足合同时抛出，
            错误码`eval_suite_plan_invalid`。
    """
    return _read_report(
        path,
        CodingEvalSuitePlan,
        MAX_EVAL_SUITE_PLAN_BYTES,
        invalid_code="eval_suite_plan_invalid",
        label="Eval Suite计划",
        require_private_mode=True,
    )


def write_eval_suite_case_report(path: Path, report: CodingEvalSuiteCaseReport) -> None:
    """原子持久化单个Case的完整脱敏证据。

    写入前先把对象导出为 JSON 再按严格模式重新解析，绕过校验构造的对象不会落盘；
    写入方式见`_write_report`（临时文件、`fsync`、原子替换，权限 0600）。

    Args:
        path: 目标文件，即 Case 目录下的`case-report.json`。
        report: 要写入的 Case 报告。

    Raises:
        KernelError: 重新解析失败时为`eval_suite_case_report_invalid`；序列化结果超过 2 MiB 时
            为`eval_suite_case_report_too_large`；目标是符号链接时
            为`eval_suite_case_report_path_denied`；其他文件操作失败时
            为`eval_suite_case_report_write_failed`。
    """

    try:
        report = CodingEvalSuiteCaseReport.model_validate_json(
            report.model_dump_json(), strict=True
        )
    except ValueError:
        raise KernelError("eval_suite_case_report_invalid", "Eval Suite Case报告无效") from None
    _write_report(
        path,
        report,
        MAX_EVAL_SUITE_CASE_REPORT_BYTES,
        too_large_code="eval_suite_case_report_too_large",
        path_denied_code="eval_suite_case_report_path_denied",
        write_failed_code="eval_suite_case_report_write_failed",
        label="Eval Suite Case报告",
    )


def read_eval_suite_case_report(path: Path) -> CodingEvalSuiteCaseReport:
    """读取私有、有界且完整校验的单个Suite Case报告。

    读取方式见`_read_report`：不跟随符号链接、只接受普通文件、上限 2 MiB，并要求权限恰为 0600，
    按严格模式解析并执行合同的一致性校验。

    Args:
        path: 要读取的文件，即 Case 目录下的`case-report.json`。

    Returns:
        解析并通过校验的 Case 报告。

    Raises:
        KernelError: 文件缺失、类型或权限不符、超过上限、内容损坏或不满足合同时抛出，
            错误码`eval_suite_case_report_invalid`。
    """

    return _read_report(
        path,
        CodingEvalSuiteCaseReport,
        MAX_EVAL_SUITE_CASE_REPORT_BYTES,
        invalid_code="eval_suite_case_report_invalid",
        label="Eval Suite Case报告",
        require_private_mode=True,
    )


def write_eval_suite_execution_state(path: Path, state: CodingEvalSuiteExecutionState) -> None:
    """以原子替换持久化Suite连续完成前缀。

    写入前先把对象导出为 JSON 再按严格模式重新解析，绕过校验构造的对象不会落盘；
    写入方式见`_write_report`（临时文件、`fsync`、原子替换，权限 0600）。

    Args:
        path: 目标文件，即 Suite 运行根目录下的`suite-state.json`。
        state: 要写入的 Suite 进度账本。

    Raises:
        KernelError: 重新解析失败时为`eval_suite_execution_state_invalid`；
            序列化结果超过 512 KiB 时为`eval_suite_execution_state_too_large`；
            目标是符号链接时为`eval_suite_execution_state_path_denied`；
            其他文件操作失败时为`eval_suite_execution_state_write_failed`。
    """

    try:
        state = CodingEvalSuiteExecutionState.model_validate_json(
            state.model_dump_json(), strict=True
        )
    except ValueError:
        raise KernelError("eval_suite_execution_state_invalid", "Eval Suite执行状态无效") from None
    _write_report(
        path,
        state,
        MAX_EVAL_SUITE_EXECUTION_STATE_BYTES,
        too_large_code="eval_suite_execution_state_too_large",
        path_denied_code="eval_suite_execution_state_path_denied",
        write_failed_code="eval_suite_execution_state_write_failed",
        label="Eval Suite执行状态",
    )


def read_eval_suite_execution_state(path: Path) -> CodingEvalSuiteExecutionState:
    """读取并校验可恢复的Suite执行状态。

    读取方式见`_read_report`：不跟随符号链接、只接受普通文件、上限 512 KiB，并要求权限恰为 0600，
    按严格模式解析并执行合同的一致性校验。

    Args:
        path: 要读取的文件，即 Suite 运行根目录下的`suite-state.json`。

    Returns:
        解析并通过校验的 Suite 进度账本。

    Raises:
        KernelError: 文件缺失、类型或权限不符、超过上限、内容损坏或不满足合同时抛出，
            错误码`eval_suite_execution_state_invalid`。
    """

    return _read_report(
        path,
        CodingEvalSuiteExecutionState,
        MAX_EVAL_SUITE_EXECUTION_STATE_BYTES,
        invalid_code="eval_suite_execution_state_invalid",
        label="Eval Suite执行状态",
        require_private_mode=True,
    )


def write_eval_suite_report(path: Path, report: CodingEvalSuiteReport) -> None:
    """原子发布不含Prompt、Diff、Tool参数或输出正文的Suite聚合报告。

    写入前先把对象导出为 JSON 再按严格模式重新解析，绕过校验构造的对象不会落盘；
    写入方式见`_write_report`（临时文件、`fsync`、原子替换，权限 0600）。

    Args:
        path: 目标文件，即 Suite 运行根目录下的`suite-report.json`。
        report: 要写入的 Suite 报告。

    Raises:
        KernelError: 重新解析失败时为`eval_suite_report_invalid`；序列化结果超过 8 MiB 时
            为`eval_suite_report_too_large`；目标是符号链接时为`eval_suite_report_path_denied`；
            其他文件操作失败时为`eval_suite_report_write_failed`。
    """

    try:
        report = CodingEvalSuiteReport.model_validate_json(report.model_dump_json(), strict=True)
    except ValueError:
        raise KernelError("eval_suite_report_invalid", "Eval Suite报告无效") from None
    _write_report(
        path,
        report,
        MAX_EVAL_SUITE_REPORT_BYTES,
        too_large_code="eval_suite_report_too_large",
        path_denied_code="eval_suite_report_path_denied",
        write_failed_code="eval_suite_report_write_failed",
        label="Eval Suite报告",
    )


def read_eval_suite_report(path: Path) -> CodingEvalSuiteReport:
    """读取私有、有界且可重算的Eval Suite报告。

    读取方式见`_read_report`：不跟随符号链接、只接受普通文件、上限 8 MiB，并要求权限恰为 0600，
    按严格模式解析并执行合同的一致性校验。

    Args:
        path: 要读取的文件，即 Suite 运行根目录下的`suite-report.json`。

    Returns:
        解析并通过校验的 Suite 报告。

    Raises:
        KernelError: 文件缺失、类型或权限不符、超过上限、内容损坏或不满足合同时抛出，
            错误码`eval_suite_report_invalid`。
    """
    return _read_report(
        path,
        CodingEvalSuiteReport,
        MAX_EVAL_SUITE_REPORT_BYTES,
        invalid_code="eval_suite_report_invalid",
        label="Eval Suite报告",
        require_private_mode=True,
    )
