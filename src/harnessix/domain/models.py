"""各数据合同的基类与时间。位于依赖图底部，不导入本项目的其他模块。"""

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict


def utc_now() -> datetime:
    """得出带 UTC 时区的当前时间，合同中的时间戳都使用它。

    Returns:
        系统时钟的当前时间。
    """
    return datetime.now(UTC)


# 数据合同的基类：不接受未声明的字段，实例不可变。子类的说明写在类上方的注释里：docstring 会
# 写进公开的 JSON Schema，修改它等于修改格式。
class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
