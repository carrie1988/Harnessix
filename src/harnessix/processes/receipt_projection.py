"""Owner回执的私有认证与Lease字段投影；不执行状态提交或进程控制。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.processes.owner_receipt import OwnerReceipt, read_owner_receipt
from harnessix.processes.supervision_contracts import ProcessLease


async def read_terminal_owner_receipt(
    lease: ProcessLease, directory: Path, *, accepted_sequence: int
) -> OwnerReceipt:
    """重新读取并认证终态回执，并要求它与`exited` Lease的全部进程事实一致。

    调用方持有原句柄锁；终态缓存不能替代原文件MAC和Lease身份事实。

    流程：
    1. Lease必须是`exited`；
    2. 在线程里读取并认证`receipt.json`（HMAC、Process ID、Lease里的Owner身份）；
    3. 回执的状态、Owner身份、PID、开始与结束时间、退出码、停止原因、两路输出摘要必须逐项
       等于Lease；`accepted_sequence`不为0时回执序号还必须等于它（防止回执在投影之后被替换）。

    Args:
        lease: 句柄当前的Lease。
        directory: 该进程的Run目录。
        accepted_sequence: 句柄最后一次投影的回执序号；0表示句柄没有投影过回执（例如恢复端
            新建的句柄），此时不比较序号。

    Returns:
        通过认证且与Lease一致的终态回执（v1或带原始字节观察的v2）。

    Raises:
        KernelError: `process_owner_receipt_invalid`，Lease不是`exited`、回执与Lease不一致或
            序号不符；以及`read_owner_receipt`的认证错误（`process_owner_receipt_missing`等）。
    """
    if lease.state != "exited":
        raise KernelError("process_owner_receipt_invalid", "Process缺少已知退出事实")
    receipt = await asyncio.to_thread(
        read_owner_receipt,
        directory / "receipt.json",
        owner_token=lease.owner_token,
        process_id=lease.process_id,
        owner_identity=lease.owner_identity,
    )
    fields = (
        "state",
        "owner_identity",
        "pid",
        "started_at",
        "finished_at",
        "returncode",
        "stop_reason",
        "stdout",
        "stderr",
    )
    if any(getattr(receipt, name) != getattr(lease, name) for name in fields) or (
        accepted_sequence and receipt.sequence != accepted_sequence
    ):
        raise KernelError("process_owner_receipt_invalid", "Process原回执与退出Lease不一致")
    return receipt


def lease_changes_from_receipt(current: ProcessLease, receipt: OwnerReceipt) -> dict[str, object]:
    """把一份已认证的回执投影成Lease字段的变更。

    只投影原脱敏事实；raw和Owner序号不得混入Lease或替代Store的CAS序号。每种回执状态的投影：
    - `running`：Lease已是`stopping`时保持`stopping`，否则为`running`；写入Owner身份、PID、
      开始时间与两路输出摘要；
    - `failed`：目标进程没能启动，记为`failed/launch_failed`，写入结束时间与输出摘要；
    - `unknown`：照抄结束事实；回执没有PID（目标从未启动）时Owner身份清为`None`；
    - 其余（`exited`）：写入完整的退出事实，包括退出码与停止原因。
    每种情况Lease序号都加 1。

    Args:
        current: 句柄当前的Lease。
        receipt: 已通过认证、序号大于已投影序号的回执。

    Returns:
        交给`_validated_lease`的字段名到新值的映射；是否构成合法迁移由合同校验与存储判定。
    """
    if receipt.state == "running":
        return {
            "state": "stopping" if current.state == "stopping" else "running",
            "sequence": current.sequence + 1,
            "owner_identity": receipt.owner_identity,
            "pid": receipt.pid,
            "started_at": receipt.started_at,
            "stdout": receipt.stdout,
            "stderr": receipt.stderr,
        }
    if receipt.state == "failed":
        return {
            "state": "failed",
            "sequence": current.sequence + 1,
            "finished_at": receipt.finished_at,
            "stop_reason": "launch_failed",
            "stdout": receipt.stdout,
            "stderr": receipt.stderr,
        }
    if receipt.state == "unknown":
        return {
            "state": "unknown",
            "sequence": current.sequence + 1,
            "owner_identity": receipt.owner_identity if receipt.pid is not None else None,
            "pid": receipt.pid,
            "started_at": receipt.started_at,
            "finished_at": receipt.finished_at,
            "stop_reason": receipt.stop_reason,
            "stdout": receipt.stdout,
            "stderr": receipt.stderr,
        }
    return {
        "state": "exited",
        "sequence": current.sequence + 1,
        "owner_identity": receipt.owner_identity,
        "pid": receipt.pid,
        "started_at": receipt.started_at,
        "finished_at": receipt.finished_at,
        "returncode": receipt.returncode,
        "stop_reason": receipt.stop_reason,
        "stdout": receipt.stdout,
        "stderr": receipt.stderr,
    }
