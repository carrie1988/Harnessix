"""Owner回执的轮询间隔（ADR 0168）：从1毫秒起逐次加倍，到调用方原来的固定间隔为止。

简单命令的回执在几毫秒内出现，固定间隔会让每条命令平均白等半个间隔；运行较久的命令几次之后
就回到原来的间隔，轮询只多出几次。非职责：不读取回执、不决定何时停止轮询。
"""

from __future__ import annotations

from collections.abc import Iterator

# 第一次轮询前的等待，单位秒（1 毫秒）；之后每次加倍，直到调用方给出的上限。
FIRST_POLL_SECONDS = 0.001


def receipt_poll_delays(ceiling_seconds: float, *, limit: int | None = None) -> Iterator[float]:
    """1、2、4……毫秒，每项不超过`ceiling_seconds`，之后一直是它；给出limit时共limit项，否则无限。

    例如`ceiling_seconds=0.01, limit=500`给出1、2、4、8毫秒，之后496个10毫秒，合计约4.975秒。

    Args:
        ceiling_seconds: 每次等待的上限，单位秒，应大于 0；它不小于1毫秒时序列从1毫秒开始加倍，
            小于1毫秒时每项都等于它。
        limit: 序列的项数；为`None`时序列无限，由调用方决定何时停止。

    Yields:
        下一次轮询前应等待的秒数。
    """
    delay_seconds, count = FIRST_POLL_SECONDS, 0
    while limit is None or count < limit:
        yield min(delay_seconds, ceiling_seconds)
        delay_seconds, count = min(delay_seconds * 2, ceiling_seconds), count + 1
