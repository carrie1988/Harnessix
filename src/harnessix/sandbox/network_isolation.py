"""Sandbox与网络隔离：核对Docker内部网络的inspect结果，把它冻结成受管出口绑定。

本模块只解析并校验调用方取得的`docker network inspect`输出；不运行任何命令，也不创建网络。
"""

from __future__ import annotations

import json
from typing import Any

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import canonical_digest
from harnessix.sandbox.contracts import ManagedEgressBinding, NetworkPolicySnapshot

# 接受的`network inspect`输出字节上限。
MAX_NETWORK_INSPECT_BYTES = 64 * 1024
# 内部网络必须带的两个标签：它所服务的网络策略快照摘要，以及出口网关摘要。
POLICY_LABEL = "com.harnessix.network-policy"
GATEWAY_LABEL = "com.harnessix.egress-gateway"


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """`json.loads`的对象钩子：对象里出现重复键时拒绝整份输出。"""
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate key")
        value[key] = item
    return value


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
    if (
        type(inspect_output) is not bytes
        or not inspect_output
        or len(inspect_output) > MAX_NETWORK_INSPECT_BYTES
        or type(proxy_port) is not int
        or not 1 <= proxy_port <= 65535
    ):
        raise KernelError("network_attestation_invalid", "Docker网络证明输入无效")
    try:
        decoded = inspect_output.decode("utf-8")
        payload = json.loads(decoded, object_pairs_hook=_object, parse_constant=lambda _: _fail())
        if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
            raise ValueError
        network = payload[0]
        labels = network.get("Labels")
        containers = network.get("Containers")
        if (
            network.get("Name") != network_name
            or network.get("Internal") is not True
            or network.get("Driver") != "bridge"
            or not isinstance(labels, dict)
            or labels.get(POLICY_LABEL) != policy.digest
            or labels.get(GATEWAY_LABEL) != gateway_digest
            or not isinstance(containers, dict)
        ):
            raise ValueError
        names = []
        for container in containers.values():
            if not isinstance(container, dict) or not isinstance(container.get("Name"), str):
                raise ValueError
            names.append(container["Name"])
        if names != ["harnessix-egress"]:
            raise ValueError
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


def _fail() -> None:
    raise ValueError("non-finite JSON")
