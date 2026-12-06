"""配置向导的国内模型服务商菜单：接口地址、API Key变量名与推荐模型。

接口地址与变量名核对于2026-11-10各家官方文档（DeepSeek、阿里云百炼、智谱开放平台），变量名沿用
各家文档的写法，用户可同时设好几家的Key、切换服务商不必改环境变量。每家第一个模型是默认选项：
便宜且够日常编码用。上下文窗口、思考方式与牌价不在这里重复登记，仍由按端点核对的各表决定。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from harnessix.models.config import ProviderKind


@dataclass(frozen=True, slots=True)
class VendorModel:
    """菜单里的一个推荐模型：发给服务商的模型名，以及显示在旁边的一句特点说明。

    Attributes:
        model: 发给服务商的模型名，写入Profile的`model`。
        note: 菜单里显示在模型名旁边的一句中文特点说明，不写入配置。
    """

    model: str
    note: str


@dataclass(frozen=True, slots=True)
class Vendor:
    """配置向导菜单里的一家服务商。

    Attributes:
        vendor_id: 稳定标识，也是命令行`--vendor`的取值。
        name: 服务商名称。
        base_url: 模型接口地址，写入配置时作为Provider的`base_url`。
        api_key_env: 保存API Key的环境变量名，沿用该服务商文档的写法。
        models: 推荐模型，第一个是默认选项；不能为空。
        menu_label: 菜单里显示的名称；留空时显示`name`。
    """

    vendor_id: str
    name: str
    base_url: str
    api_key_env: str
    models: tuple[VendorModel, ...]
    menu_label: str = ""

    @property
    def label(self) -> str:
        """菜单里的名称；需要说明旗下模型时比name多一段括注。"""

        return self.menu_label or self.name

    @property
    def default_model(self) -> VendorModel:
        """用户不挑选时采用的模型：推荐列表的第一个。"""
        return self.models[0]


# 配置向导菜单里的服务商，按显示顺序排列；每家的推荐模型第一个是默认选项。
VENDORS: Final[tuple[Vendor, ...]] = (
    Vendor(
        "deepseek",
        "DeepSeek 官方",
        "https://api.deepseek.com",
        "DEEPSEEK_API_KEY",
        (
            VendorModel("deepseek-flash", "便宜、速度快"),
            VendorModel("deepseek-v4-pro", "能力更强"),
        ),
    ),
    Vendor(
        "bailian",
        "阿里云百炼",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "DASHSCOPE_API_KEY",
        (
            VendorModel("qwen3.8-flash", "便宜、速度快"),
            VendorModel("qwen3.8-max", "千问能力最强"),
            VendorModel("deepseek-v4-pro", "百炼提供的 DeepSeek"),
        ),
        menu_label="阿里云百炼（通义千问、DeepSeek）",
    ),
    Vendor(
        "zhipu",
        "智谱 GLM",
        "https://open.bigmodel.cn/api/paas/v4",
        "ZAI_API_KEY",
        (
            VendorModel("glm-5.3-flash", "便宜"),
            VendorModel("glm-5.3-flashx", "比 Flash 更快"),
            VendorModel("glm-5.3", "智谱能力最强"),
        ),
    ),
)
# 全部服务商标识，顺序与`VENDORS`相同；命令行`--vendor`只接受这些值。
VENDOR_IDS: Final = tuple(item.vendor_id for item in VENDORS)
# 菜单里每一家服务商、以及菜单最后的“其他兼容 OpenAI 接口的服务”一项所用的协议种类：这些接口全部是
# OpenAI兼容的Chat Completions接口。这是服务商预设的数据，不是按协议种类的分支。
VENDOR_PROVIDER_KIND: Final[ProviderKind] = "openai_chat"


def vendor_by_id(vendor_id: str) -> Vendor:
    """按标识取菜单里的服务商。

    Args:
        vendor_id: 服务商标识，必须是`VENDOR_IDS`之一。

    Returns:
        对应的服务商。

    Raises:
        StopIteration: `vendor_id`不在`VENDOR_IDS`里。
    """
    return next(item for item in VENDORS if item.vendor_id == vendor_id)


# 阿里云百炼共享接口域名；按端点核对的牌价、上下文窗口与思考预设表都以它登记百炼。
BAILIAN_HOST: Final = "dashscope.aliyuncs.com"
# 阿里云百炼北京地域的业务空间专属域名{WorkspaceId}.cn-beijing.maas.aliyuncs.com（2026-11-13核对
# 官方文档）：与共享域名同一地域、同一套型号与按量牌价，阿里云推荐生产环境使用。
# 其他地域另有牌价与型号，不归并。
_BAILIAN_BEIJING_WORKSPACE: Final = re.compile(
    r"[a-z0-9][a-z0-9-]{0,62}\.cn-beijing\.maas\.aliyuncs\.com"
)


def endpoint_host(base_url: str) -> str | None:
    """按端点核对的各表（牌价、上下文窗口、思考预设）用的主机名。

    百炼北京的专属域名归到共享域名，其余原样。

    Beta Issue #6：专属域名此前一律按未知端点处理，底栏显示“费用未知”。

    Args:
        base_url: Provider的接口地址。

    Returns:
        地址的主机名（小写）；百炼北京专属域名返回`BAILIAN_HOST`；地址没有主机名时为None。
    """
    host = urlsplit(base_url).hostname
    if host is not None and _BAILIAN_BEIJING_WORKSPACE.fullmatch(host):
        return BAILIAN_HOST
    return host
