"""宿主Git只读查询的成功判定：只有正常结束、输出完整的结果才可解析。"""

from __future__ import annotations

from harnessix.domain.cancellation import TurnCancelled
from harnessix.processes.contracts import ProcessResult
from harnessix.tools.contracts import ReadToolError


def validate_git_result(result: ProcessResult, *, repository_check: bool = False) -> None:
    """要求一次Git读取是可用作成功结果的正常结束，否则抛出对应的读取错误。

    EOF只证明流结束；取消、期限、限额或非零退出均不能算作成功。按以下顺序判断：
    1. 停止原因是`cancelled`：抛出`TurnCancelled`；
    2. 停止原因是`timeout`：报`timeout`；
    3. 不是自行退出、退出码非 0、运行时发过终止信号，或任一路输出没有读到结尾：
       `repository_check`为真时报`not_found`，否则报`io_failed`。

    Args:
        result: 一次Git读取的结果。
        repository_check: 这次读取是否是“确认工作区是Git仓库”的检查；为真时不在仓库里（Git
            非零退出）按`not_found`报告。

    Raises:
        TurnCancelled: 读取被取消。
        ReadToolError: `timeout`、`not_found`或`io_failed`，条件见上。
    """
    if result.stop_reason == "cancelled":
        raise TurnCancelled
    if result.stop_reason == "timeout":
        raise ReadToolError("timeout")
    if (
        result.stop_reason != "exited"
        or result.returncode != 0
        or result.termination != "none"
        or not result.stdout.eof
        or not result.stderr.eof
    ):
        raise ReadToolError("not_found" if repository_check else "io_failed")
