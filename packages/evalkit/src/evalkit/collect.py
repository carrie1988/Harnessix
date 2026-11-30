"""HTTP采集执行方式（未实现，见ADR 0120）。

逐条调用服务类系统并冻结原始响应，只产出试次记录，不判分。

Harbor执行方式见evalkit.harbor。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from pydantic import JsonValue

from evalkit.contracts import (
    Cost,
    DatasetItem,
    RunPlan,
    TrialRecord,
    TrialStatus,
    Usage,
)

# ---------------------------------------------------------------- HTTP采集


@dataclass(frozen=True)
class CollectedResponse:
    """`Collector.call`对一个条目调用一次服务类系统的结果；创建后不可变。

    HTTP采集尚未实现，目前没有代码创建或读取本类；字段含义按ADR 0120 决策5的设计：
    原始响应冻结为制品，其余字段写入试次记录。

    Attributes:
        status: 这次调用对应的试次状态，取值见`evalkit.contracts.TrialStatus`。
        reason: 状态的固定原因码，写入试次的`reason`。
        body: 服务返回的原始响应正文字节，冻结为制品后由判分器读取。
        usage: 服务报告的模型用量；没有报告时为全部未知的`Usage()`。
        cost: 服务报告的原币种成本；没有报告时为未知的`Cost()`。
        system_refs: 服务自报的引用（键为小写蛇形标识），写入试次的`system_refs`。
    """

    status: TrialStatus
    reason: str
    body: bytes
    usage: Usage
    cost: Cost
    system_refs: Mapping[str, str]


class Collector(Protocol):
    """服务类系统的一次调用；认证由实现方持有，凭据不进入试次。

    由被测系统一侧实现并交给`collect`；evalkit不实现任何具体的Collector。
    """

    def call(self, item: DatasetItem, request: JsonValue) -> CollectedResponse:
        """对一个条目调用一次服务类系统。

        Args:
            item: 计划数据集中的条目。
            request: 调用方为该条目准备的请求内容（JSON值），由`collect`的`requests`按
                `item_id`取出。

        Returns:
            这次调用的状态、原始响应与用量；实现方不得把凭据放进任何字段。
        """
        ...


def collect(
    plan: RunPlan,
    arm_id: str,
    requests: Mapping[str, JsonValue],
    collector: Collector,
    evidence_root: Path,
) -> tuple[TrialRecord, ...]:
    """逐条调用并冻结原始响应；异常停批时未执行的槽位保留为missing。

    尚未实现（ADR 0120 决策5），每次调用都抛出`NotImplementedError`。

    Args:
        plan: 已冻结的运行计划。
        arm_id: 执行方式为`http_collect`的组别ID。
        requests: 条目ID到该条目请求内容（JSON值）的映射。
        collector: 被测系统一侧提供的调用实现。
        evidence_root: 证据库根目录，原始响应冻结在它之下。

    Returns:
        该组别全部槽位的试次记录（实现后）。

    Raises:
        NotImplementedError: 当前总是抛出。
    """
    raise NotImplementedError("HTTP采集执行（ADR 0120 决策3）")


def import_frozen_responses(
    plan: RunPlan, arm_id: str, frozen_dir: Path, evidence_root: Path
) -> tuple[TrialRecord, ...]:
    """导入已冻结的响应快照（含清单摘要），不调用被测系统。

    尚未实现（ADR 0120 第6节的通用性验证），每次调用都抛出`NotImplementedError`。

    Args:
        plan: 已冻结的运行计划。
        arm_id: 要导入的组别ID。
        frozen_dir: 存放已冻结响应快照及其清单的目录。
        evidence_root: 证据库根目录，导入的制品以相对它的路径登记。

    Returns:
        该组别全部槽位的试次记录（实现后）。

    Raises:
        NotImplementedError: 当前总是抛出。
    """
    raise NotImplementedError("冻结快照导入（ADR 0120 第6节通用性验证）")
