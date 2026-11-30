"""身份生成：Thread、Turn、Item、Attempt等对象的ID。"""

from secrets import randbits
from time import time_ns
from uuid import UUID


def new_id() -> UUID:
    """生成一个RFC 9562 UUIDv7。

    高位是毫秒时间戳，所以ID大致按创建时间递增，便于索引和排查；同一毫秒内的先后不保证，
    事件的权威顺序始终是数据库里的sequence，不要用ID比较先后。

    位布局（从高到低）：48 位Unix毫秒时间戳、4 位版本号`7`、12 位随机数、2 位变体`10`、
    62 位随机数；随机数来自`secrets.randbits`。

    Returns:
        新生成的UUID。
    """
    milliseconds = time_ns() // 1_000_000
    return UUID(
        int=(milliseconds << 80) | (7 << 76) | (randbits(12) << 64) | (2 << 62) | randbits(62)
    )
