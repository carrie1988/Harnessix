"""加载、匹配并验证版本化模型价格快照。"""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, field_validator, model_validator

from harnessix.domain.models import ContractModel
from harnessix.domain.usage import ModelIdentifier, TokenCount
from harnessix.models.config import ModelHTTPConfig

# 价格快照与计费上下文里的标识符：1 到 128 个字符，只含字母、数字与`_.:/-`。
Identifier = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:/-]+$")]
# 每百万 Token 的单价，严格十进制字符串：整数部分最多 12 位，小数部分最多 12 位，不接受科学计数法；
# 单位是价格快照币种的货币单位。
Rate = Annotated[
    str, Field(strict=True, max_length=25, pattern=r"^(0|[1-9][0-9]{0,11})(\.[0-9]{1,12})?$")
]
# 金额，严格的非负十进制字符串，小数部分最多 18 位；单位是对应币种的货币单位（例如美元、人民币元）。
Amount = Annotated[str, Field(strict=True, pattern=r"^(0|[1-9][0-9]*)(\.[0-9]{1,18})?$")]
# SHA-256 摘要，64 位小写十六进制。
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
# 支持的币种；报告按币种分别汇总，不做汇率换算。
Currency = Literal["USD", "CNY"]
# 缓存写入的保留时长档位：`5m`为 5 分钟，`1h`为 1 小时。
CacheTTL = Literal["5m", "1h"]


def content_digest(value: ContractModel) -> str:
    """计算合同对象的内容摘要。

    Args:
        value: 任意合同对象。

    Returns:
        对象按 JSON 模式导出、键排序、无空白（分隔符为`,`与`:`）编码后的 SHA-256，
        64 位小写十六进制。价格快照、计划、配置与报告的指纹都用它计算。
    """
    encoded = json.dumps(value.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def rate_units(rate: str) -> int:
    """把每百万 Token 单价换算为 12 位定点整数。

    每百万单价的 12 位定点整数；乘 Token 后即为 10^-18 货币单位：
    `Token 数 × 单价 / 10^6`货币单位 = `Token 数 × (单价 × 10^12)`个 10^-18 货币单位。

    Args:
        rate: 符合`Rate`格式的单价字符串，例如`2.5`。

    Returns:
        `整数部分 × 10^12 + 小数部分右补零到 12 位`。
    """
    whole, _, fraction = rate.partition(".")
    return int(whole) * 10**12 + int(fraction.ljust(12, "0"))


def amount_units(amount: str) -> int:
    """把金额字符串换算为以 10^-18 个货币单位计的整数。

    Args:
        amount: 符合`Amount`格式的金额字符串，例如`0.25`。

    Returns:
        `整数部分 × 10^18 + 小数部分右补零到 18 位`，例如`0.25`得到 250000000000000000。
    """
    whole, _, fraction = amount.partition(".")
    return int(whole) * 10**18 + int(fraction.ljust(18, "0"))


def format_amount(units: int) -> str:
    """把以 10^-18 个货币单位计的整数格式化为金额字符串，不做舍入。

    Args:
        units: 非负整数金额，单位为 10^-18 个货币单位。

    Returns:
        十进制金额字符串：没有小数部分时只写整数（例如`1`），否则去掉小数末尾的零（例如`0.25`）。
    """
    whole, fraction = divmod(units, 10**18)
    return f"{whole}.{fraction:018d}".rstrip("0").rstrip(".") if fraction else str(whole)


# 统一输入单价：全部输入 Token 按同一个每百万 Token 单价计价。
# `kind`：判别字段，固定为`flat`。`per_million`：输入单价，格式见`Rate`。
class FlatInputPrice(ContractModel):
    kind: Literal["flat"] = "flat"
    per_million: Rate


# 分项输入单价：未缓存输入、缓存读取与缓存写入分别计价，用量必须提供三项明细。
# `kind`：判别字段，固定为`partitioned`。`uncached_per_million`：未缓存输入单价。
# `cache_read_per_million`：缓存读取单价。`cache_creation_per_million`：缓存写入单价。
# `cache_write_ttl`：本快照缓存写入单价对应的保留时长档位，见字段上方的说明。
class PartitionedInputPrice(ContractModel):
    kind: Literal["partitioned"] = "partitioned"
    uncached_per_million: Rate
    cache_read_per_million: Rate
    cache_creation_per_million: Rate
    # 必填的 null 表示本快照费率不依赖 TTL，不是默认采用 5 分钟。
    cache_write_ttl: CacheTTL | None


# 计费上下文：可信宿主声明、并经响应事实核对的计费范围，内嵌在 Campaign 计划与价格绑定里。
# 计价时它的计费 Provider、区域、服务等级与推理模式必须全部有值，并与价格快照逐项相等。
class BillingContext(ContractModel):
    """可信宿主核对的计费上下文；不是从 Adapter 类型或请求模型猜测。"""

    # 计费平台标识，例如`openai`、`anthropic`；`None`表示未声明，计价结果为`unknown`。
    billing_provider: Identifier | None = None
    # 计费区域；`None`表示未声明。
    region: Identifier | None = None
    # 服务等级；`None`表示未声明。
    service_tier: Identifier | None = None
    # 推理模式；`None`表示未声明。
    inference_mode: Identifier | None = None
    # 缓存写入的保留时长档位；`None`表示未声明或无法从响应确定。
    cache_write_ttl: CacheTTL | None = None


# 版本化价格快照（Schema 为`spec/price-snapshot-v1.schema.json`）：一个模型在一个计费范围、
# 一段时间、一个输入阶梯内的单价，内嵌在 Campaign 计划与价格绑定里，摘要由`digest`给出。
class PriceSnapshot(ContractModel):
    # 价格快照合同版本，固定为`harnessix.price/v1`。
    spec_version: Literal["harnessix.price/v1"] = "harnessix.price/v1"
    # 价格版本名，格式见`Identifier`。
    version: Identifier
    # 价格来源地址，最多 2048 个字符，按产品`ModelHTTPConfig.validate_url`的规则校验。
    source_url: str = Field(max_length=2048)
    # 计费平台标识。
    billing_provider: Identifier
    # 适用的实际模型；模型请求报告的实际模型必须与它相等。
    model: ModelIdentifier
    # 计费区域。
    region: Identifier
    # 服务等级。
    service_tier: Identifier
    # 推理模式。
    inference_mode: Identifier
    # 单价与金额的币种。
    currency: Currency
    # 生效起点（含），带时区。
    valid_from: AwareDatetime
    # 生效终点（不含），带时区，必须晚于`valid_from`；模型请求的开始与结束都必须落
    # 在`[valid_from, valid_until)`。
    valid_until: AwareDatetime
    # 输入阶梯下限（含），单位是 Provider 报告的输入 Token 数。
    input_tokens_min: TokenCount
    # 输入阶梯上限（含），单位同上；`None`表示没有上限。
    input_tokens_max: TokenCount | None
    # 输入单价：统一单价或分项单价，按`kind`区分。
    input_price: Annotated[FlatInputPrice | PartitionedInputPrice, Field(discriminator="kind")]
    # 每百万输出 Token 的单价；输出 Token 已包含推理 Token，推理部分不再另计。
    output_per_million: Rate

    @field_validator("source_url")
    @classmethod
    def validate_source(cls, value: str) -> str:
        """按产品模型 HTTP 配置的地址规则校验价格来源地址；不合格时由该规则抛出错误。"""
        ModelHTTPConfig.validate_url(value)
        return value

    @model_validator(mode="after")
    def validate_ranges(self) -> Self:
        """校验生效区间与输入阶梯。

        `valid_until`不晚于`valid_from`时报“价格生效区间必须非空”；输入阶梯上限小于下限时报
        “输入价格区间无效”。
        """
        if self.valid_until <= self.valid_from:
            raise ValueError("价格生效区间必须非空")
        if self.input_tokens_max is not None and self.input_tokens_max < self.input_tokens_min:
            raise ValueError("输入价格区间无效")
        return self

    @property
    def digest(self) -> str:
        """价格快照的内容摘要（`content_digest`），64 位小写十六进制。

        价格绑定用它核对快照未被改写。
        """
        return content_digest(self)
