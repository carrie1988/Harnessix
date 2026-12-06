"""终端界面的运行时间检查点：任务实际运行每满一段时间，问用户是否继续（ADR 0148）。

内核给每个Turn一个固定的墙钟预算，到时把Turn判为失败，等待审批的时间也算在内。交互使用时
用户就在屏幕前：界面自己累计任务实际运行的时间（等待审批、等待回答不算），满60分钟时询问；
5分钟内没有回应才暂停本轮，避免没人看着时一直运行。计时只在界面进程内，不写入会话记录。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal
from uuid import UUID

# 收尾说明与宿主的判定共用一份文本（Beta Issue #4）。
from harnessix.product_runtime.wrap_up import WRAP_UP_PROMPT as WRAP_UP_PROMPT

# 任务实际运行每满这么久（单位秒，60 分钟），询问一次是否继续。
CHECKPOINT_SECONDS: Final = 3600.0
# 询问出现后这么久（单位秒，5 分钟）没有回应，就暂停本轮。
UNANSWERED_PAUSE_SECONDS: Final = 300.0
# 交互模式下内核的墙钟预算，单位秒（24 小时，协议允许的最大值）：到时询问由本模块负责，
# 步数上限照旧。
INTERACTIVE_TIMEOUT_SECONDS: Final = 86_400.0
# Agent自己在运行的状态；等待用户审批、回答的状态不计入运行时间。
_RUNNING_STATES: Final = frozenset(
    {"accepted", "preparing_context", "calling_model", "executing_tools", "finalizing"}
)
# 无人回应暂停本轮后，用户选“继续”时作为新一轮提交的用户输入。
CONTINUE_PROMPT: Final = "继续完成上一轮没有做完的任务。"
# 检查点询问的结果：`continue`接着运行（或暂停后开始新的一轮继续做），`wrap_up`让它收尾并给出
# 总结，`stop`结束本轮（暂停后选它就停在那里）。
CheckpointChoice = Literal["continue", "wrap_up", "stop"]


@dataclass(slots=True)
class ActiveTimeMeter:
    """累计界面观察到的任务实际运行时间；两次观察之间只有前一次处于运行状态才计时。

    由`TurnPacing`创建，每秒经`observe`喂一次当前Turn的状态；只在界面进程内，不写入会话记录，
    重新打开界面后从零开始。只在事件循环线程里使用，不加锁。

    Attributes:
        limit: 询问间隔，单位秒；默认`CHECKPOINT_SECONDS`。
        active: 当前Turn已累计的实际运行时间，单位秒；换Turn或`restart`后归零。
        _turn_id: 正在计时的Turn；还没有观察到Turn时为None。
        _running_since: 上一次观察时任务处于运行状态时，那次观察的单调时钟读数（秒）；否则为None。
    """

    limit: float = CHECKPOINT_SECONDS
    active: float = 0.0
    _turn_id: UUID | None = None
    _running_since: float | None = None

    def observe(self, turn_id: UUID | None, status: str | None, now: float) -> None:
        """记录一次观察：上一次观察时任务在运行，才把这段间隔计入实际运行时间。

        Turn换了就从零重新累计。

        Args:
            turn_id: 当前Turn；没有Turn时为`None`。
            status: 当前Turn的状态。
            now: 单调时钟读数（秒）。
        """
        if turn_id is not None and turn_id != self._turn_id:
            # 新的一轮（用户发了新任务，或暂停后继续）：重新计时。
            self._turn_id, self.active, self._running_since = turn_id, 0.0, None
        if self._running_since is not None:
            self.active += max(0.0, now - self._running_since)
        self._running_since = now if status in _RUNNING_STATES else None

    @property
    def due(self) -> bool:
        """累计的实际运行时间是否已经达到询问间隔。"""
        return self.active >= self.limit

    def restart(self) -> None:
        """用户已经回答了这次询问：同一轮接着运行时重新计时。"""
        self.active = 0.0


def checkpoint_minutes(seconds: float) -> int:
    """把秒数换成界面显示的整分钟数，至少为1。

    Args:
        seconds: 时长，单位秒。

    Returns:
        四舍五入后的分钟数；不足半分钟时为1。
    """
    return max(1, round(seconds / 60))
