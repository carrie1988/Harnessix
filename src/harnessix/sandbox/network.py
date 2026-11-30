"""Sandbox与网络隔离：规范化网络目的地并执行策略匹配。"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.sandbox.contracts import (
    DestinationProtocol,
    NetworkPolicy,
    NetworkPolicySnapshot,
    NetworkResolution,
    canonical_domain,
    network_policy_snapshot_digest,
)

# 把主机名解析成IP地址文本的函数；测试用它替换系统解析器。
AddressResolver = Callable[[str], Sequence[str]]
# TCP与UDP端口号的最大值；合法端口是 1 到 65535。
_MAX_PORT = 65535


def system_resolver(hostname: str) -> tuple[str, ...]:
    """用系统解析器把主机名解析成去重、升序的IP地址文本。

    只取TCP类型的结果；`sockaddr`第一项不是字符串的条目（不属于IPv4或IPv6的地址族）忽略。

    Args:
        hostname: 规范域名。

    Returns:
        去重、升序的IP地址文本；系统没有返回地址时为空元组。

    Raises:
        KernelError: `network_resolution_failed`，解析失败。
    """
    try:
        addresses: set[str] = set()
        for _, _, _, _, sockaddr in socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM):
            value = sockaddr[0]
            if isinstance(value, str):
                addresses.add(value)
        return tuple(sorted(addresses))
    except OSError:
        raise KernelError("network_resolution_failed", "网络目标解析失败") from None


def _allowed_address(value: str, *, allow_private: bool) -> str:
    """校验一个解析结果并返回其压缩写法；不允许私有地址时，凡不是公网地址的一律拒绝。

    拒绝非公网地址（回环、私网、链路本地等，`is_global`为假）
    防止一个公网域名被解析到内网或本机服务上，借策略里放行的域名访问宿主所在的内网。

    Args:
        value: 解析器返回的地址文本。
        allow_private: 策略是否允许非公网地址（只有`restricted`模式可以为真）。

    Returns:
        地址的压缩写法（例如IPv6的`::1`）。

    Raises:
        KernelError: `network_resolution_failed`，不是合法IP地址；`network_destination_denied`，
            不允许私有地址而地址不是公网地址。
    """
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise KernelError("network_resolution_failed", "网络目标返回非法地址") from None
    if not allow_private and not address.is_global:
        raise KernelError("network_destination_denied", "网络目标解析到非公网地址")
    return address.compressed


def resolve_network_policy(
    policy: NetworkPolicy,
    *,
    resolver: AddressResolver = system_resolver,
    now: datetime | None = None,
) -> NetworkPolicySnapshot:
    """解析策略里的全部域名目标，把策略连同解析结果冻结成带摘要的快照。

    每条域名规则解析一次。解析结果里只要有一个地址不是公网地址，而策略又没有允许私有地址，
    整个策略就被拒绝，而不是丢掉那个地址。none、full模式和只有CIDR目标的策略不触发解析。

    流程：
    1. 确定解析时刻并要求带时区；
    2. 按策略顺序逐条解析域名目标，校验每个地址，去重排序，地址数必须在 1 到 16 之间；
    3. 每条域名生成一条解析记录，过期时刻是解析时刻加`resolution_ttl_seconds`；
    4. 计算摘要并构造快照（合同校验每个域名恰有一条记录）。

    Args:
        policy: 要冻结的网络策略。
        resolver: 主机名解析函数；测试用它注入固定结果。
        now: 解析时刻，必须带时区，默认取当前UTC时间；解析记录的过期时刻是它加上策略的
            `resolution_ttl_seconds`。

    Returns:
        快照，其摘要覆盖策略与全部解析记录。

    Raises:
        KernelError: `network_policy_invalid`（时间不带时区，或结果不符合快照合同）；
            `network_resolution_failed`（解析失败、返回非法地址，或地址数不在1到16之间）；
            `network_destination_denied`（解析到非公网地址而策略不允许）。
    """
    # 第1步：解析时刻。
    checked_now = now or datetime.now(UTC)
    if checked_now.tzinfo is None:
        raise KernelError("network_policy_invalid", "网络策略时间必须包含时区")
    resolutions: list[NetworkResolution] = []
    try:
        # 第2、3步：逐条解析域名目标并生成解析记录。
        for destination in policy.destinations:
            if destination.kind != "domain":
                continue
            values = tuple(
                sorted(
                    {
                        _allowed_address(value, allow_private=policy.allow_private_addresses)
                        for value in resolver(destination.value)
                    }
                )
            )
            if not values or len(values) > 16:
                raise KernelError("network_resolution_failed", "网络目标解析结果数量无效")
            resolutions.append(
                NetworkResolution(
                    hostname=destination.value,
                    addresses=values,
                    resolved_at=checked_now,
                    expires_at=checked_now + timedelta(seconds=policy.resolution_ttl_seconds),
                )
            )
        # 第4步：摘要载荷与快照合同字段一一对应（不含`digest`）。
        payload = {
            "spec_version": "harnessix.network-policy-snapshot/v1",
            "policy": policy.model_dump(mode="json", warnings="error"),
            "resolutions": [item.model_dump(mode="json") for item in resolutions],
        }
        from harnessix.execution.contracts import canonical_digest

        return NetworkPolicySnapshot(
            policy=policy,
            resolutions=tuple(resolutions),
            digest=canonical_digest(payload),
        )
    except KernelError:
        raise
    except (ValidationError, ValueError, TypeError):
        raise KernelError("network_policy_invalid", "网络策略快照不符合契约") from None


def authorized_addresses(
    snapshot: NetworkPolicySnapshot,
    host: str,
    port: int,
    protocol: DestinationProtocol,
    *,
    now: datetime | None = None,
) -> tuple[str, ...]:
    """判断快照是否授权一个连接目标，返回允许连接的地址。

    域名目标要求快照里有同名、同协议且含该端口的规则，并且它的解析记录尚未过期；返回的是冻结的
    解析地址，不重新解析。IP字面量要求落在某条同协议且含该端口的CIDR规则内，并且除非策略允许
    私有地址，它必须是公网地址；返回该地址的压缩写法。

    Args:
        snapshot: 网络策略快照；调用时重算摘要，内容被改动过的快照不被接受。
        host: 域名或IP字面量；域名先取规范形式再匹配。
        port: 目标端口。
        protocol: 按哪种协议的规则来匹配。
        now: 判断解析记录是否过期的时刻，默认取当前UTC时间。

    Returns:
        允许连接的IP地址，至少一个。

    Raises:
        KernelError: `network_destination_denied`（未授权、解析已过期、none模式，或主机与端口
            无效）；`network_policy_changed`（快照摘要与内容不符）；
            `network_gateway_not_required`（full模式不经选择性授权）。
    """
    _verify_selective_snapshot(snapshot)
    if type(port) is not int or not 1 <= port <= _MAX_PORT:
        raise KernelError("network_destination_denied", "网络端口无效")
    checked_now = now or datetime.now(UTC)
    address = _parse_ip_literal(host)
    if address is None:
        return _authorize_domain(snapshot, host, port, protocol, checked_now)
    return _authorize_ip_literal(snapshot, address, port, protocol)


def _verify_selective_snapshot(snapshot: NetworkPolicySnapshot) -> None:
    """确认快照未被改动，并且是需要逐个目标授权的选择性模式（`limited`或`restricted`）。

    先重算摘要：快照内容在冻结后被改动过时，摘要与内容不再一致。
    然后排除两种不经选择性授权的模式：`none`模式禁止一切网络；`full`模式直接接入默认网络，
    不经过选择性网关。

    Args:
        snapshot: 网络策略快照。

    Raises:
        KernelError: `network_policy_changed`（摘要与内容不符）；
            `network_destination_denied`（`none`模式）；`network_gateway_not_required`（`full`
            模式）。
    """
    if snapshot.digest != network_policy_snapshot_digest(snapshot):
        raise KernelError("network_policy_changed", "网络策略快照已经变化")
    if snapshot.policy.mode == "none":
        raise KernelError("network_destination_denied", "当前Sandbox禁止网络")
    if snapshot.policy.mode == "full":
        raise KernelError("network_gateway_not_required", "full模式不由选择性网关授权")


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """`host`是IPv4或IPv6字面量时返回解析出的地址；不是IP字面量（按域名处理）时返回None。

    Args:
        host: 连接目标的主机部分（IPv6不带方括号）。

    Returns:
        解析出的地址对象，或`None`。
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _authorize_domain(
    snapshot: NetworkPolicySnapshot,
    host: str,
    port: int,
    protocol: DestinationProtocol,
    now: datetime,
) -> tuple[str, ...]:
    """按域名规则授权：返回快照里冻结的解析地址，不重新解析。

    只有同时满足以下条件才授权：`host`能规范成域名；快照里有一条同名、同协议且端口列表含`port`
    的域名规则；快照里有该域名的解析记录，并且`now`早于记录的过期时刻。

    这里不重新解析域名：连接只能落在策略冻结时取证过的地址上。仅靠域名判定无法消除DNS重绑定（见
    `docs/research/trusted-execution-and-delivery.md`），所以授权按冻结的IP地址进行。

    Args:
        snapshot: 已确认未改动的选择性网络策略快照。
        host: 连接目标的主机名。
        port: 目标端口（已校验为 1 到 65535）。
        protocol: 按哪种协议的规则匹配。
        now: 判断过期的时刻，必须带时区。

    Returns:
        冻结的解析地址，至少一个。

    Raises:
        KernelError: `network_destination_denied`，主机名无效、没有匹配的规则、没有解析记录，
            或解析记录已过期。
    """
    try:
        hostname = canonical_domain(host)
    except ValueError:
        raise KernelError("network_destination_denied", "网络目标主机无效") from None
    has_matching_rule = any(
        item.kind == "domain"
        and item.value == hostname
        and item.protocol == protocol
        and port in item.ports
        for item in snapshot.policy.destinations
    )
    resolution = next((item for item in snapshot.resolutions if item.hostname == hostname), None)
    if not has_matching_rule or resolution is None or now >= resolution.expires_at:
        raise KernelError("network_destination_denied", "网络目标未授权或解析已过期")
    return resolution.addresses


def _authorize_ip_literal(
    snapshot: NetworkPolicySnapshot,
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    port: int,
    protocol: DestinationProtocol,
) -> tuple[str, ...]:
    """按CIDR规则授权一个IP字面量，返回只含该地址压缩写法的元组。

    策略没有允许私有地址时，`address`必须是公网地址（`is_global`），否则直接拒绝，不再匹配规则；
    然后按策略里规则的顺序找第一条同协议、端口列表含`port`、网段包含`address`的CIDR规则。

    Args:
        snapshot: 已确认未改动的选择性网络策略快照。
        address: 连接目标的IP地址。
        port: 目标端口。
        protocol: 按哪种协议的规则匹配。

    Returns:
        `(address的压缩写法,)`。

    Raises:
        KernelError: `network_destination_denied`，地址不是允许的公网地址，或没有匹配的规则。
    """
    if not snapshot.policy.allow_private_addresses and not address.is_global:
        raise KernelError("network_destination_denied", "网络IP不属于允许的公网范围")
    for destination in snapshot.policy.destinations:
        if (
            destination.kind == "cidr"
            and destination.protocol == protocol
            and port in destination.ports
            and address in ipaddress.ip_network(destination.value)
        ):
            return (address.compressed,)
    raise KernelError("network_destination_denied", "网络IP或端口未授权")
