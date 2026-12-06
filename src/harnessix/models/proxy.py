"""产品模型请求的代理选择（ADR 0014修订，按主流工具的做法读取代理环境变量）。

顺序：显式配置的代理 → `HTTPS_PROXY`/`HTTP_PROXY`（遵守`NO_PROXY`）→ 直连。
没有显式配置代理时，本机回环与已声明的内网自托管端点直连。SOCKS等其他协议的代理暂不支持，按直连
处理并由诊断提示。代理地址可能含账号密码，只在内存里使用，不写入配置、事件或日志。

调用方：`product_runtime.provider_bundle`构造真实Provider时选代理，`models.provider_registry`按协议种类把代理地址
换成传输并注入Provider；`product_config.endpoint_probe`探测端点时用同一规则选代理，并显示
`unsupported_proxy_notice`的提示。

`httpx2`只属于Anthropic SDK的HTTP栈，在`anthropic_proxy_transport`内部才导入：只使用OpenAI兼容端点的
进程（例如`harnessix model-smoke`验收一个OpenAI兼容端点）导入本模块时不加载它。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx

from harnessix.models.config import LOOPBACK_HOSTS

if TYPE_CHECKING:
    import httpx2

# 支持的代理URL协议；其他协议（如`socks5`）的代理按直连处理。
_SUPPORTED_SCHEMES = frozenset({"http", "https"})


def model_request_proxy(
    base_url: str,
    environ: Mapping[str, str],
    *,
    configured: str | None = None,
    direct: bool = False,
) -> str | None:
    """返回本次模型请求应使用的代理地址；None表示直连。

    判断顺序：
    1. `configured`不为None时直接用它（显式配置优先，即使端点是本机或自托管）；
    2. `direct`为真、端点没有主机名或主机名是本机回环时直连；
    3. 按端点协议读取环境变量：HTTPS端点读`HTTPS_PROXY`/`https_proxy`，其余读`HTTP_PROXY`/
       `http_proxy`（大写优先）；没有设置、或代理协议不是`http`/`https`时直连；
    4. 主机名命中`NO_PROXY`（没有时读`no_proxy`）时直连，否则用环境变量里的代理。

    Args:
        base_url: 模型端点URL。
        environ: 读取代理变量的环境（产品传入`os.environ`）。
        configured: 端点定义里显式配置的本机代理；None表示没有配置。
        direct: 为真表示端点已声明为内网自托管端点，不走环境代理。

    Returns:
        代理URL（去掉首尾空白）；None表示直连。
    """

    if configured is not None:
        return configured
    endpoint = urlsplit(base_url)
    if direct or endpoint.hostname is None or endpoint.hostname in LOOPBACK_HOSTS:
        return None
    candidate = _environment_value(environ, "https" if endpoint.scheme == "https" else "http")
    if candidate is None or urlsplit(candidate).scheme not in _SUPPORTED_SCHEMES:
        return None
    if _bypassed(endpoint.hostname, environ.get("NO_PROXY", environ.get("no_proxy", ""))):
        return None
    return candidate


def openai_proxy_transport(proxy: str | None) -> httpx.AsyncHTTPTransport | None:
    """需要代理时构造不读环境的Transport交给Provider；直连时返回None，沿用Provider默认。

    Args:
        proxy: `model_request_proxy`的结果；None表示直连。

    Returns:
        经代理的`httpx`传输，交给`OpenAIChatProvider`；直连时为None。
    """

    return None if proxy is None else httpx.AsyncHTTPTransport(trust_env=False, proxy=proxy)


def anthropic_proxy_transport(proxy: str | None) -> httpx2.AsyncHTTPTransport | None:
    """`openai_proxy_transport`的httpx2版本，交给Anthropic Provider。

    Args:
        proxy: `model_request_proxy`的结果；None表示直连。

    Returns:
        经代理的`httpx2`传输，交给`AnthropicProvider`；直连时为None。
    """
    if proxy is None:
        return None
    import httpx2

    return httpx2.AsyncHTTPTransport(trust_env=False, proxy=proxy)


def unsupported_proxy_notice(environ: Mapping[str, str]) -> str | None:
    """只设置了SOCKS等不支持的代理时给出提示，避免用户以为请求已经走了代理。

    检查`HTTPS_PROXY`、`https_proxy`、`ALL_PROXY`、`all_proxy`四个变量：有非空值、且其中没有任何
    一个的协议是`http`或`https`时给出提示。

    Args:
        environ: 要检查的环境。

    Returns:
        给用户看的中文提示；不需要提示时为None。
    """

    values = [
        environ.get(name, "") for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
    ]
    schemes = {urlsplit(value).scheme for value in values if value}
    if schemes and not schemes & _SUPPORTED_SCHEMES:
        return "检测到 SOCKS 等代理，Harnessix 只支持 HTTP 代理；请设置 HTTPS_PROXY=http://…"
    return None


def _environment_value(environ: Mapping[str, str], scheme: str) -> str | None:
    """读取某个协议的代理环境变量，大写名优先，空白值按未设置处理。

    Args:
        environ: 要读取的环境。
        scheme: `https`或`http`，决定读`HTTPS_PROXY`/`https_proxy`还是`HTTP_PROXY`/`http_proxy`。

    Returns:
        去掉首尾空白的代理URL；没有设置或只有空白时为None。
    """
    upper = f"{scheme.upper()}_PROXY"
    value = environ.get(upper) or environ.get(upper.lower())
    return value.strip() if value and value.strip() else None


def _bypassed(host: str, no_proxy: str) -> bool:
    """`*`表示全部直连；其余按域名后缀匹配（`.example.com`与`example.com`等价），忽略端口。

    `NO_PROXY`按逗号拆分，每项去空白、转小写；恰好含一个冒号的项去掉端口部分，含多个冒号的项
    （IPv6地址）原样比较。主机名等于该项、或以`.该项`结尾时命中。

    Args:
        host: 端点主机名（`urlsplit`给出的小写形式）。
        no_proxy: `NO_PROXY`的原始值。

    Returns:
        命中任一项时为真，表示直连。
    """

    for entry in (item.strip().lower() for item in no_proxy.split(",")):
        name = entry.rsplit(":", 1)[0].lstrip(".") if entry.count(":") == 1 else entry.lstrip(".")
        if entry == "*" or (name and (host == name or host.endswith("." + name))):
            return True
    return False
