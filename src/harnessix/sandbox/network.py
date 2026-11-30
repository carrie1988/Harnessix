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


def system_resolver(hostname: str) -> tuple[str, ...]:
    """用系统解析器把主机名解析成去重、升序的IP地址文本。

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
    """校验一个解析结果并返回其压缩写法；不允许私有地址时，凡不是公网地址的一律拒绝。"""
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
    checked_now = now or datetime.now(UTC)
    if checked_now.tzinfo is None:
        raise KernelError("network_policy_invalid", "网络策略时间必须包含时区")
    resolutions: list[NetworkResolution] = []
    try:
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
    if snapshot.digest != network_policy_snapshot_digest(snapshot):
        raise KernelError("network_policy_changed", "网络策略快照已经变化")
    if snapshot.policy.mode == "none":
        raise KernelError("network_destination_denied", "当前Sandbox禁止网络")
    if snapshot.policy.mode == "full":
        raise KernelError("network_gateway_not_required", "full模式不由选择性网关授权")
    if type(port) is not int or not 1 <= port <= 65535:
        raise KernelError("network_destination_denied", "网络端口无效")
    checked_now = now or datetime.now(UTC)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        try:
            hostname = canonical_domain(host)
        except ValueError:
            raise KernelError("network_destination_denied", "网络目标主机无效") from None
        destination = next(
            (
                item
                for item in snapshot.policy.destinations
                if item.kind == "domain"
                and item.value == hostname
                and item.protocol == protocol
                and port in item.ports
            ),
            None,
        )
        resolution = next(
            (item for item in snapshot.resolutions if item.hostname == hostname), None
        )
        if destination is None or resolution is None or checked_now >= resolution.expires_at:
            raise KernelError("network_destination_denied", "网络目标未授权或解析已过期") from None
        return resolution.addresses
    canonical = address.compressed
    if not snapshot.policy.allow_private_addresses and not address.is_global:
        raise KernelError("network_destination_denied", "网络IP不属于允许的公网范围")
    for destination in snapshot.policy.destinations:
        if (
            destination.kind == "cidr"
            and destination.protocol == protocol
            and port in destination.ports
            and address in ipaddress.ip_network(destination.value)
        ):
            return (canonical,)
    raise KernelError("network_destination_denied", "网络IP或端口未授权")
