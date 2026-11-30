"""Sandbox与网络隔离：核对Docker内部网络的inspect结果，把它冻结成受管出口绑定。

本模块只解析并校验调用方取得的`docker network inspect`输出；不运行任何命令，也不创建网络。
"""

from __future__ import annotations

import json
from typing import Any, NoReturn

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import canonical_digest
from harnessix.sandbox.contracts import ManagedEgressBinding, NetworkPolicySnapshot

# 接受的`network inspect`输出字节上限。
MAX_NETWORK_INSPECT_BYTES = 64 * 1024
# 内部网络必须带的标签：它所服务的网络策略快照摘要（本标签）与出口网关摘要（`GATEWAY_LABEL`）。
# 标签值必须与Profile绑定的摘要一致，防止容器被接入为另一份策略或另一个网关准备的网络。
POLICY_LABEL = "com.harnessix.network-policy"
# 内部网络上声明出口网关摘要的标签名。
GATEWAY_LABEL = "com.harnessix.egress-gateway"
# TCP端口号的最大值；合法的代理端口是 1 到 65535。
_MAX_PORT = 65535


def _build_object_rejecting_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """`json.loads`的对象钩子：按原顺序构造字典；同一个对象里出现重复键时抛出`ValueError`。

    重复键会让“同一份输出”有两种读法（取第一个值或最后一个值），所以整份输出被拒绝。

    Args:
        pairs: 一个JSON对象的（键，值）列表，按出现顺序。

    Returns:
        由这些键值构成的字典。

    Raises:
        ValueError: 有重复键。
    """
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate key")
        value[key] = item
    return value


def _reject_non_finite_constant(constant: str) -> NoReturn:
    """`json.loads`的常量钩子：输出里出现`NaN`、`Infinity`或`-Infinity`时抛出`ValueError`。

    Args:
        constant: JSON解析器遇到的非有限常量文本。

    Raises:
        ValueError: 总是抛出。
    """
    raise ValueError("non-finite JSON")


def attest_internal_network(
    inspect_output: bytes,
    *,
    network_name: str,
    proxy_port: int,
    policy: NetworkPolicySnapshot,
    gateway_digest: str,
) -> ManagedEgressBinding:
    """核对一份`docker network inspect`输出，证明该网络是只接了出口网关的内部网络。

    要求输出恰好描述一个网络，并且：名字相符；`Internal`为true；驱动是bridge；标签里的策略摘要、
    网关摘要与参数一致；接入的容器只有一个，名为`harnessix-egress`。JSON里有重复键或非有限数
    也拒绝。通过后把整份网络描述摘要成取证值：之后重新查询若得到相同的绑定，说明网络没有变化。

    步骤：
    1. 检查输入：`inspect_output`是 1 字节到`MAX_NETWORK_INSPECT_BYTES`字节的`bytes`，`proxy_port`
       是 1 到 65535 之间的`int`；不满足时抛出`network_attestation_invalid`；
    2. 把输出解析成唯一一个网络描述（见`_parse_single_network`）；
    3. 核对网络的名字、内部属性、驱动、标签与接入的容器（见`_verify_managed_internal_network`）；
    4. 摘要整份网络描述并构造出口绑定。
    第2到4步的任何失败（包括出口绑定不符合合同，例如网络名不符合受管命名）都抛出
    `network_policy_unenforceable`。

    Args:
        inspect_output: `docker network inspect <network_name>`的标准输出原文。
        network_name: 期望的网络名。
        proxy_port: 出口代理在该网络内监听的端口。
        policy: 该网络所服务的网络策略快照。
        gateway_digest: 期望的出口网关摘要。

    Returns:
        出口绑定，其`internal_network_attestation`是整份网络描述的摘要。

    Raises:
        KernelError: `network_attestation_invalid`（输出为空或超过64 KiB，或端口无效）；
            `network_policy_unenforceable`（输出不能证明上述各项，或网络名不符合受管命名）。
    """
    # 第1步：输入大小与端口。
    if (
        type(inspect_output) is not bytes
        or not inspect_output
        or len(inspect_output) > MAX_NETWORK_INSPECT_BYTES
        or type(proxy_port) is not int
        or not 1 <= proxy_port <= _MAX_PORT
    ):
        raise KernelError("network_attestation_invalid", "Docker网络证明输入无效")
    # 第2到4步：解析、核对、摘要；任何失败都按不能证明报告。
    try:
        network = _parse_single_network(inspect_output)
        _verify_managed_internal_network(
            network,
            network_name=network_name,
            policy_digest=policy.digest,
            gateway_digest=gateway_digest,
        )
        attestation = canonical_digest(network)
        return ManagedEgressBinding(
            network_name=network_name,
            proxy_url=f"http://harnessix-egress:{proxy_port}",
            policy_digest=policy.digest,
            gateway_digest=gateway_digest,
            internal_network_attestation=attestation,
        )
    except (UnicodeError, ValueError, TypeError, json.JSONDecodeError):
        raise KernelError(
            "network_policy_unenforceable", "Docker内部网络不能通过完整性证明"
        ) from None


def _parse_single_network(inspect_output: bytes) -> dict[str, Any]:
    """把`network inspect`输出按UTF-8解码并解析为JSON，返回其中唯一的网络描述对象。

    Args:
        inspect_output: `docker network inspect`的标准输出原文。

    Returns:
        唯一的网络描述（JSON对象）。

    Raises:
        UnicodeError: 输出不是合法的UTF-8。
        ValueError: JSON无效、含重复键或非有限数，或顶层不是只含一个对象的数组。
    """
    payload = json.loads(
        inspect_output.decode("utf-8"),
        object_pairs_hook=_build_object_rejecting_duplicates,
        parse_constant=_reject_non_finite_constant,
    )
    if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
        raise ValueError
    network: dict[str, Any] = payload[0]
    return network


def _verify_managed_internal_network(
    network: dict[str, Any], *, network_name: str, policy_digest: str, gateway_digest: str
) -> None:
    """确认网络描述就是受管的内部网络，只接入了出口网关容器。

    要求：`Name`等于`network_name`；`Internal`恰好是`true`
    （容器无法经这个网络直接访问外网）；`Driver`是`bridge`；`Labels`是对象，
    且两个受管标签分别等于`policy_digest`与`gateway_digest`；`Containers`是对象，
    其中只有一个容器，名字是`harnessix-egress`，所以网络里除出口网关外没有别的容器可以中转流量。

    Args:
        network: 解析出的网络描述。
        network_name: 期望的网络名。
        policy_digest: 期望的网络策略快照摘要。
        gateway_digest: 期望的出口网关摘要。

    Raises:
        ValueError: 任一项要求不满足。
    """
    labels = network.get("Labels")
    containers = network.get("Containers")
    if (
        network.get("Name") != network_name
        or network.get("Internal") is not True
        or network.get("Driver") != "bridge"
        or not isinstance(labels, dict)
        or labels.get(POLICY_LABEL) != policy_digest
        or labels.get(GATEWAY_LABEL) != gateway_digest
        or not isinstance(containers, dict)
    ):
        raise ValueError
    if _list_attached_container_names(containers) != ["harnessix-egress"]:
        raise ValueError


def _list_attached_container_names(containers: dict[str, Any]) -> list[str]:
    """按出现顺序列出网络描述里每个已接入容器的`Name`。

    Args:
        containers: 网络描述的`Containers`对象（容器ID到容器描述）。

    Returns:
        容器名列表；没有接入容器时为空列表。

    Raises:
        ValueError: 某个容器描述不是对象，或它的`Name`不是字符串。
    """
    names = []
    for container in containers.values():
        if not isinstance(container, dict) or not isinstance(container.get("Name"), str):
            raise ValueError
        names.append(container["Name"])
    return names
