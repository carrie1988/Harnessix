"""Sandbox与网络隔离：受管出口网关，一个只放行网络策略快照所授权目标的HTTP CONNECT代理。

网关对每条连接：只接受`CONNECT host:port`；按快照授权目标，并且只连接快照里冻结的地址，不重新
解析DNS；域名目标还要读完TLS ClientHello，SNI与CONNECT的主机名一致才开始转发。之后是不解密的
双向字节转发，带空闲超时与单向字节上限。

本模块只提供连接处理逻辑与网关摘要的算法：不监听端口，也不创建Docker内部网络或网关容器。
"""

from __future__ import annotations

import asyncio
import ipaddress
import math
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from urllib.parse import urlsplit

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import canonical_digest
from harnessix.sandbox.contracts import (
    DestinationProtocol,
    NetworkPolicySnapshot,
    canonical_domain,
)
from harnessix.sandbox.network import authorized_addresses

# CONNECT请求头（到空行为止）的字节上限，超过即拒绝。
MAX_PROXY_HEADER_BYTES = 16 * 1024
# 为取SNI而缓冲的TLS ClientHello上限（含记录头的字节合计），超过即拒绝。
MAX_TLS_CLIENT_HELLO_BYTES = 64 * 1024
# TLS握手消息类型ClientHello的编号（RFC 8446 中为 1）。
_CLIENT_HELLO_HANDSHAKE_TYPE = 1
# TLS扩展`server_name`（SNI）的类型编号（RFC 6066 中为 0）。
_SERVER_NAME_EXTENSION_TYPE = 0

# 建立到(地址, 端口)的上游连接的函数；测试用它替换真实的网络连接。
Connector = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


@dataclass(frozen=True, slots=True)
class EgressGatewayLimits:
    """出口网关对每条连接施加的时限与流量上限；各项都计入网关摘要。

    Attributes:
        header_timeout_seconds: 读完CONNECT请求头的时限；读取TLS ClientHello也用它。
        connect_timeout_seconds: 连接每一个上游地址的时限。
        idle_timeout_seconds: 转发阶段一个方向上持续没有数据的最长时间。
        max_bytes_each_direction: 每个方向最多转发的字节数，默认1 GiB。
    """

    header_timeout_seconds: float = 10.0
    connect_timeout_seconds: float = 10.0
    idle_timeout_seconds: float = 300.0
    max_bytes_each_direction: int = 1024 * 1024 * 1024


async def _connect(address: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """默认的上游连接函数：直接用`asyncio.open_connection`连接已授权的地址。

    Args:
        address: 快照里冻结的IP地址文本。
        port: 目标端口。

    Returns:
        上游连接的读写流。

    Raises:
        OSError: 连接失败。
    """
    return await asyncio.open_connection(address, port)


def egress_gateway_digest(snapshot: NetworkPolicySnapshot, limits: EgressGatewayLimits) -> str:
    """计算出口网关的摘要：网关实现的版本标识、网络策略快照摘要与各项限额。

    选择性网络的Sandbox Profile在`egress_gateway_digest`字段里绑定这个值，Docker
    内部网络的标签也要声明它；策略、限额或实现版本任一改变，摘要随之改变。

    Args:
        snapshot: 网关所执行的网络策略快照。
        limits: 网关的时限与流量上限。

    Returns:
        64 位小写十六进制摘要。
    """
    return canonical_digest(
        {
            "implementation": "harnessix-managed-egress/v1",
            "policy_digest": snapshot.digest,
            "limits": {
                "header_timeout_seconds": limits.header_timeout_seconds,
                "connect_timeout_seconds": limits.connect_timeout_seconds,
                "idle_timeout_seconds": limits.idle_timeout_seconds,
                "max_bytes_each_direction": limits.max_bytes_each_direction,
            },
        }
    )


def _authority(value: str) -> tuple[str, int]:
    """把CONNECT的目标拆成(主机, 端口)；必须恰好是`host:port`，带用户信息、路径或查询的都拒绝。

    Args:
        value: CONNECT请求行里的目标文本。

    Returns:
        （主机，端口）；主机已由`urlsplit`转为小写，IPv6去掉方括号。

    Raises:
        KernelError: `network_destination_denied`，格式不是`host:port`或端口超出范围。
    """
    try:
        parsed = urlsplit("//" + value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise KernelError("network_destination_denied", "CONNECT目标格式无效") from None
    if (
        host is None
        or port is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise KernelError("network_destination_denied", "CONNECT目标格式无效")
    return host, port


def parse_tls_server_name(handshake: bytes) -> str:
    """从一条完整的TLS ClientHello握手消息中取出SNI主机名；没有SNI的连接被拒绝。

    只接受结构自洽的ClientHello：各长度字段与实际长度吻合，`server_name`扩展里恰有一个
    `host_name`条目，且名字已是规范域名。其余扩展一概跳过，不解析其内容。

    Args:
        handshake: 握手消息，含4字节消息头（类型与长度），不含TLS记录头。

    Returns:
        SNI中的主机名。

    Raises:
        KernelError: `network_tls_identity_denied`，不是合法的ClientHello、SNI不规范或没有SNI。
    """

    try:
        body = _extract_client_hello_body(handshake)
        for extension_type, value in _iterate_client_hello_extensions(body):
            if extension_type == _SERVER_NAME_EXTENSION_TYPE:
                return _parse_server_name_extension(value)
    except (IndexError, UnicodeError, ValueError):
        raise KernelError("network_tls_identity_denied", "TLS ClientHello SNI无效") from None
    raise KernelError("network_tls_identity_denied", "TLS ClientHello缺少SNI")


def _extract_client_hello_body(handshake: bytes) -> memoryview:
    """检查4字节握手消息头，返回ClientHello的消息体。

    消息头是1字节类型（ClientHello为1）加3字节大端长度；长度必须恰好等于消息头之后的字节数，
    并且不超过`MAX_TLS_CLIENT_HELLO_BYTES`。

    Args:
        handshake: 完整的握手消息，含消息头。

    Returns:
        消息体的只读视图（不复制）。

    Raises:
        ValueError: 不足4字节、类型不是ClientHello，或长度与实际不符、超过上限。
    """
    if len(handshake) < 4 or handshake[0] != _CLIENT_HELLO_HANDSHAKE_TYPE:
        raise ValueError
    body_length = int.from_bytes(handshake[1:4], "big")
    if body_length != len(handshake) - 4 or body_length > MAX_TLS_CLIENT_HELLO_BYTES:
        raise ValueError
    return memoryview(handshake)[4:]


def _iterate_client_hello_extensions(body: memoryview) -> Iterator[tuple[int, memoryview]]:
    """按顺序产出ClientHello消息体里的每个扩展：`(扩展类型, 扩展内容)`。

    消息体的布局依次是：`legacy_version`（2字节）与`random`（32字节）；1字节长度的会话ID；
    2字节长度的密码套件列表；1字节长度的压缩方法列表；2字节长度的扩展区。前四项只按长度跳过，
    不解析内容。扩展区必须恰好延伸到消息体末尾，否则说明前面某个长度字段与实际不符。
    每个扩展是2字节类型、2字节长度与内容；越过扩展区末尾的长度不会报错，只会得到截短的内容，
    由解析内容的一方检查。本函数是生成器，调用方找到所需扩展后可以停止，后面的扩展不再读取。

    Args:
        body: ClientHello消息体（不含握手消息头）。

    Yields:
        （扩展类型，扩展内容的视图），按出现顺序。

    Raises:
        IndexError: 消息体在读取单字节长度时就已结束。
        ValueError: 扩展区没有恰好结束在消息体末尾。
    """
    # `cursor`是当前读取位置（相对消息体起点的字节偏移）。
    cursor = 34  # legacy_version(2) + random(32)
    session_length = body[cursor]
    cursor += 1 + session_length
    cipher_length = int.from_bytes(body[cursor : cursor + 2], "big")
    cursor += 2 + cipher_length
    compression_length = body[cursor]
    cursor += 1 + compression_length
    extension_length = int.from_bytes(body[cursor : cursor + 2], "big")
    cursor += 2
    end = cursor + extension_length
    if end != len(body):
        raise ValueError
    while cursor < end:
        extension_type = int.from_bytes(body[cursor : cursor + 2], "big")
        length = int.from_bytes(body[cursor + 2 : cursor + 4], "big")
        cursor += 4
        value = body[cursor : cursor + length]
        cursor += length
        yield extension_type, value


def _parse_server_name_extension(value: memoryview) -> str:
    """解析`server_name`扩展，返回其中唯一的主机名。

    扩展内容是2字节长度的名字列表；列表里必须恰好有一个条目，条目是1字节类型（`host_name`为0）、
    2字节长度与名字本身。名字必须是ASCII，并且已经是规范域名（`canonical_domain`不改变它），
    这样网关比较的就是客户端实际发送的名字，不会因为大小写或末尾的点而放过不同的写法。

    Args:
        value: `server_name`扩展的内容。

    Returns:
        规范域名形式的主机名。

    Raises:
        IndexError: 名字列表为空。
        UnicodeError: 名字不是ASCII。
        ValueError: 各长度与实际不符、条目不止一个、类型不是`host_name`，或名字不是规范域名。
    """
    names_length = int.from_bytes(value[:2], "big")
    if names_length != len(value) - 2:
        raise ValueError
    names = value[2:]
    name_type = names[0]
    name_length = int.from_bytes(names[1:3], "big")
    name = bytes(names[3 : 3 + name_length])
    if name_type != 0 or len(name) != name_length or 3 + name_length != len(names):
        raise ValueError
    decoded = name.decode("ascii")
    if decoded != canonical_domain(decoded):
        raise ValueError
    return decoded


async def read_tls_client_hello(reader: asyncio.StreamReader) -> tuple[bytes, str]:
    """从客户端流中读出完整的ClientHello，返回已读的原始TLS记录与其中的SNI。

    ClientHello可以分在多条TLS记录里：逐条读取握手类型的记录，直到凑齐握手消息声明的长度。
    返回的记录字节由调用方原样转发给上游，握手内容不被改动。

    流程：
    1. 读5字节记录头：内容类型必须是 22（握手），记录长度必须大于 0，已读记录累计不超过上限；
    2. 读出记录体，追加到原始记录与握手缓冲；
    3. 凑够 4 字节握手消息头后，得到握手消息的总长度（不超过上限）；
    4. 握手缓冲达到总长度后停止，最后一条记录不得多出握手以外的字节；解析SNI。

    Args:
        reader: 客户端连接的读取流，位置在CONNECT响应之后。

    Returns:
        （已读取的全部记录字节, SNI主机名）。

    Raises:
        KernelError: `network_tls_identity_denied`，记录不是握手类型、长度为零或累计超过
            `MAX_TLS_CLIENT_HELLO_BYTES`、记录边界与握手长度不吻合，或SNI无效。
        asyncio.IncompleteReadError: 客户端在握手读完之前断开。
    """
    records = bytearray()
    handshake = bytearray()
    # 握手消息的总长度（含 4 字节消息头），读到消息头之前为`None`。
    expected: int | None = None
    while expected is None or len(handshake) < expected:
        header = await reader.readexactly(5)
        if header[0] != 22:
            raise KernelError("network_tls_identity_denied", "CONNECT流不是TLS握手")
        length = int.from_bytes(header[3:5], "big")
        if length <= 0 or len(records) + 5 + length > MAX_TLS_CLIENT_HELLO_BYTES:
            raise KernelError("network_tls_identity_denied", "TLS ClientHello超过上限")
        body = await reader.readexactly(length)
        records.extend(header)
        records.extend(body)
        handshake.extend(body)
        if expected is None and len(handshake) >= 4:
            expected = 4 + int.from_bytes(handshake[1:4], "big")
            if expected > MAX_TLS_CLIENT_HELLO_BYTES:
                raise KernelError("network_tls_identity_denied", "TLS ClientHello超过上限")
    if expected is None or len(handshake) != expected:
        raise KernelError("network_tls_identity_denied", "TLS ClientHello边界无效")
    value = bytes(records)
    return value, parse_tls_server_name(bytes(handshake))


async def _read_request_line(
    reader: asyncio.StreamReader, timeout_seconds: float
) -> tuple[str, str, str]:
    """在`timeout_seconds`秒内读完代理请求头，返回请求行的`(方法, 目标, 协议版本)`。

    请求头读到第一个空行为止，含空行不超过`MAX_PROXY_HEADER_BYTES`字节；请求行必须是ASCII，
    并且恰好由两个空格分成三段。其余头部行不解析。

    Args:
        reader: 客户端连接的读取流。
        timeout_seconds: 读完请求头的时限，单位秒。

    Returns:
        （方法，目标，协议版本）。

    Raises:
        KernelError: `network_proxy_request_denied`，请求头超过上限或请求行格式无效。
        TimeoutError: 时限内没有读完请求头。
        asyncio.IncompleteReadError: 客户端在请求头结束前断开。
        asyncio.LimitOverrunError: 请求头超过`reader`的缓冲上限。
    """
    header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout_seconds)
    if len(header) > MAX_PROXY_HEADER_BYTES:
        raise KernelError("network_proxy_request_denied", "代理请求头超过上限")
    line, *_ = header.split(b"\r\n")
    try:
        method, target, version = line.decode("ascii").split(" ")
    except (UnicodeError, ValueError):
        raise KernelError("network_proxy_request_denied", "代理请求行无效") from None
    return method, target, version


async def _forward_verified_client_hello(
    reader: asyncio.StreamReader,
    upstream_writer: asyncio.StreamWriter,
    host: str,
    timeout_seconds: float,
) -> None:
    """读完客户端的ClientHello，SNI等于CONNECT的主机名时才把读到的记录原样发给上游。

    安全边界：快照只授权了CONNECT里的域名。若不核对SNI，客户端可以CONNECT到一个获准的域名，再在TLS
    里请求同一地址上的另一个站点。读取ClientHello受`timeout_seconds`限制。

    Args:
        reader: 客户端连接的读取流。
        upstream_writer: 已建立的上游连接的写入流。
        host: CONNECT请求里的主机名（已授权）。
        timeout_seconds: 读完ClientHello的时限，单位秒。

    Raises:
        KernelError: `network_tls_identity_denied`，ClientHello无效、缺少SNI，或SNI与主机名不同；
            此时一个字节也不会发给上游。
        TimeoutError: 时限内没有读完ClientHello。
        asyncio.IncompleteReadError: 客户端在ClientHello结束前断开。
    """
    prefix, server_name = await asyncio.wait_for(read_tls_client_hello(reader), timeout_seconds)
    if server_name != canonical_domain(host):
        raise KernelError("network_tls_identity_denied", "TLS SNI与批准目标不一致")
    upstream_writer.write(prefix)
    await upstream_writer.drain()


class ManagedEgressGateway:
    """只允许CONNECT；域名规则同时校验批准DNS快照和TLS SNI。

    一个实例对应一份网络策略快照，构造后不再变化，可以同时处理多条连接；每条连接由一次`handle`
    调用负责到底。实例不持有监听套接字，监听与关闭由使用它的一方负责。

    Attributes:
        snapshot: 用于授权的网络策略快照。
        limits: 生效的时限与流量上限。
        digest: 网关摘要，见`egress_gateway_digest`。
    """

    def __init__(
        self,
        snapshot: NetworkPolicySnapshot,
        *,
        connector: Connector = _connect,
        limits: EgressGatewayLimits | None = None,
    ) -> None:
        """绑定一份选择性网络策略快照，并校验各项限额。

        Args:
            snapshot: limited或restricted模式的网络策略快照。
            connector: 建立上游连接的函数；测试用它替换真实连接。
            limits: 时限与流量上限；为None时用默认值。

        Raises:
            KernelError: `network_policy_unenforceable`（快照不是选择性模式）；
                `network_policy_invalid`（时限不是有限正数，或字节上限不在1字节到16 GiB之间）。
        """
        selected_limits = limits or EgressGatewayLimits()
        if snapshot.policy.mode not in {"limited", "restricted"}:
            raise KernelError("network_policy_unenforceable", "出口网关只接受选择性网络策略")
        if (
            not math.isfinite(selected_limits.header_timeout_seconds)
            or not math.isfinite(selected_limits.connect_timeout_seconds)
            or not math.isfinite(selected_limits.idle_timeout_seconds)
            or selected_limits.header_timeout_seconds <= 0
            or selected_limits.connect_timeout_seconds <= 0
            or selected_limits.idle_timeout_seconds <= 0
            or type(selected_limits.max_bytes_each_direction) is not int
            or not 1 <= selected_limits.max_bytes_each_direction <= 16 * 1024**3
        ):
            raise KernelError("network_policy_invalid", "出口网关时限无效")
        self.snapshot = snapshot
        self.limits = selected_limits
        self.digest = egress_gateway_digest(snapshot, selected_limits)
        self._connector = connector

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """处理一条客户端连接直到它结束；签名符合`asyncio.start_server`的连接回调。

        流程：
        1. 在时限内读完请求头；
        2. 只接受`CONNECT host:port HTTP/1.1`，其余回 405 后结束；
        3. 按快照授权目标（域名按https规则，IP字面量依次尝试https与tcp规则），得到快照里冻结的地址；
        4. 依次尝试这些地址建立上游连接，第一条连上的生效；
        5. 回 200；
        6. 域名目标先读完ClientHello，SNI等于CONNECT的主机名才把它原样发给上游；IP
           字面量目标不核对SNI；
        7. 双向转发，直到任一方向结束、空闲超时或超过字节上限。

        第1到6步被拒绝、超时或连接出错时，只要客户端连接还开着就回一个 403，不说明原因
        （不向沙箱内泄露策略细节）。无论结果如何，返回前都关闭客户端与上游两端；
        本方法不向调用方抛出上述异常。

        Args:
            reader: 客户端连接的读取流。
            writer: 客户端连接的写入流。
        """
        # 上游连接的写入流；`None`表示尚未建立上游连接，`finally`据此决定是否关闭上游。
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            method, target, version = await _read_request_line(
                reader, self.limits.header_timeout_seconds
            )
            if method != "CONNECT" or version != "HTTP/1.1":
                await self._response(writer, 405, "CONNECT Required")
                return
            host, port = _authority(target)
            protocol = self._choose_destination_protocol(host, port)
            addresses = authorized_addresses(self.snapshot, host, port, protocol)
            upstream_reader, upstream_writer = await self._open(addresses, port)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            if protocol == "https" and not _is_ip(host):
                await _forward_verified_client_hello(
                    reader, upstream_writer, host, self.limits.header_timeout_seconds
                )
            await self._relay(reader, writer, upstream_reader, upstream_writer)
        except (
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            TimeoutError,
            KernelError,
            OSError,
        ):
            if not writer.is_closing():
                await self._response(writer, 403, "Egress Denied")
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
                await upstream_writer.wait_closed()
            writer.close()
            await writer.wait_closed()

    def _choose_destination_protocol(self, host: str, port: int) -> DestinationProtocol:
        """决定用哪种协议的规则授权目标：域名目标一律按`https`；IP字面量见`_ip_protocol`。

        域名目标只能经TLS访问，网关随后核对ClientHello里的SNI；IP字面量没有可核对的名字。

        Args:
            host: CONNECT目标的主机。
            port: CONNECT目标的端口。

        Returns:
            `https`或`tcp`。

        Raises:
            KernelError: `network_destination_denied`，IP字面量目标没有任何规则授权。
        """
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return "https"
        return self._ip_protocol(host, port)

    def _ip_protocol(self, host: str, port: int) -> DestinationProtocol:
        """为IP字面量目标找出授权它的协议：先按https、再按tcp匹配CIDR规则，都不匹配则拒绝。

        Args:
            host: IP地址文本。
            port: 目标端口。

        Returns:
            第一个能授权该目标的协议。

        Raises:
            KernelError: `network_destination_denied`，两种协议都未授权。
        """
        for protocol in ("https", "tcp"):
            try:
                authorized_addresses(self.snapshot, host, port, protocol)
            except KernelError:
                continue
            return protocol
        raise KernelError("network_destination_denied", "IP目标协议未授权")

    async def _open(
        self, addresses: tuple[str, ...], port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """按顺序尝试已授权的各个地址，返回第一条连上的；全部失败或超时报`network_connect_failed`。

        每个地址各有`connect_timeout_seconds`的时限。只连接快照冻结的地址，不重新解析DNS，因此DNS
        在执行期间被改写也不能把连接引到未授权的地址。

        Args:
            addresses: 快照授权的地址，按快照顺序。
            port: 目标端口。

        Returns:
            上游连接的读写流。

        Raises:
            KernelError: `network_connect_failed`，全部地址都连接失败或超时。
        """
        for address in addresses:
            try:
                return await asyncio.wait_for(
                    self._connector(address, port), self.limits.connect_timeout_seconds
                )
            except (OSError, TimeoutError):
                continue
        raise KernelError("network_connect_failed", "批准目标连接失败")

    async def _relay(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> None:
        """在两端之间双向复制字节；任一方向结束（含出错）就取消另一方向。

        两个方向各自计空闲超时与字节上限。复制中的错误只让转发结束，不向调用方抛出。

        Args:
            client_reader: 客户端读取流。
            client_writer: 客户端写入流。
            upstream_reader: 上游读取流。
            upstream_writer: 上游写入流。
        """

        async def copy(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
            """把`source`的字节复制到`target`，直到对端关闭（读到空数据）。

            每次至多读 64 KiB；一次读取等待超过空闲时限时抛出`TimeoutError`，
            累计字节超过单向上限时抛出`network_transfer_limit`，两者都只结束本方向的复制。

            Args:
                source: 读取的一端。
                target: 写入的另一端。

            Raises:
                TimeoutError: 空闲超时。
                KernelError: `network_transfer_limit`，超过单向字节上限。
            """
            observed = 0
            while data := await asyncio.wait_for(
                source.read(65536), self.limits.idle_timeout_seconds
            ):
                observed += len(data)
                if observed > self.limits.max_bytes_each_direction:
                    raise KernelError("network_transfer_limit", "出口连接超过字节上限")
                target.write(data)
                await target.drain()

        tasks = {
            asyncio.create_task(copy(client_reader, upstream_writer)),
            asyncio.create_task(copy(upstream_reader, client_writer)),
        }
        # 任一方向结束就取消另一方向，并等待两者都结束；异常被`gather`收集，不再上抛。
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*done, *pending, return_exceptions=True)

    @staticmethod
    async def _response(writer: asyncio.StreamWriter, status: int, reason: str) -> None:
        """向仍打开的客户端连接写一个无正文的HTTP响应；写不出去时忽略。

        Args:
            writer: 客户端写入流；已在关闭中时什么也不做。
            status: HTTP状态码（405 或 403）。
            reason: 状态短语，ASCII文本。
        """
        if writer.is_closing():
            return
        writer.write(
            f"HTTP/1.1 {status} {reason}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n".encode(
                "ascii"
            )
        )
        try:
            await writer.drain()
        except (ConnectionError, OSError):
            pass


def _is_ip(value: str) -> bool:
    """判断文本是否是IP地址字面量。

    Args:
        value: CONNECT目标的主机。

    Returns:
        能解析为IPv4或IPv6地址时返回真，否则返回假。
    """
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True
