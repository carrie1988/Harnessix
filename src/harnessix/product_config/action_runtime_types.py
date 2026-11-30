"""产品Action Runtime内部类型，隔离恢复扫描与装配模块的循环依赖。"""

from __future__ import annotations

from typing import Protocol
from uuid import UUID

from harnessix.processes.supervision_contracts import ProcessLease


class ProductProcessSupervisor(Protocol):
    """恢复扫描只依赖Process Owner的只读清单与既有对账能力。"""

    def active_leases(self) -> tuple[ProcessLease, ...]:
        """列出尚未进入终态的Process Lease；只读，不触碰进程。

        Returns:
            全部未终结的Lease；没有时为空元组。
        """
        ...

    async def reconcile(self, process_id: UUID) -> ProcessLease:
        """把一个Lease与实际进程对账并返回对账后的Lease；仍无法判定时结果为`unknown`。

        Args:
            process_id: 要对账的进程标识（即计划标识）。

        Returns:
            对账后的Lease。
        """
        ...
