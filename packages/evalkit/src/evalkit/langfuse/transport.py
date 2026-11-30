"""显式发送已生成的投影；不跟随重定向、不自动重试、不回传响应正文。"""

from __future__ import annotations

import json
from typing import cast
from urllib.parse import urlsplit

import httpx
from pydantic import JsonValue

from evalkit.errors import EvalkitError
from evalkit.langfuse.contracts import LangfuseExport

# 写入接口响应正文的大小上限，单位是字节（64 KiB）；超过时按导出失败处理，不继续读取。
_MAX_RESPONSE_BYTES = 65_536
# 一次score-create批处理请求包含的评分事件数。
_SCORE_BATCH_SIZE = 50
# 一次OTLP请求的正文上限：Langfuse worker整体解析一次请求，2026-11-10一次66 MB的请求
# 使worker两次堆溢出、整次运行的Trace丢失。按Span顺序分批，单个Span超过上限时独自成批。
# 单位是字节（5 MiB）。
MAX_TRACE_REQUEST_BYTES = 5 * 1024 * 1024


def client(
    base_url: str, public_key: str, secret_key: str, transport: httpx.BaseTransport | None = None
) -> httpx.Client:
    """只接受HTTPS或本机HTTP端点；不读取代理环境变量，凭据只放在认证头里。

    流程：
    1. 校验端点（`_base_url`）；
    2. 校验两个凭据：非空、不超过 8192 个字符、只含ASCII字符，且每个字符的码位不小于 33
       （排除空格与码位 0～31 的控制字符）；
    3. 创建客户端：HTTP Basic认证；每个请求带`x-langfuse-ingestion-version: 4`请求头；
       连接、读、写与连接池等待的超时各 10 秒；不跟随重定向；`trust_env=False`使客户端
       不读取代理等环境变量。

    Args:
        base_url: Langfuse端点，可以带自定义部署前缀，例如`http://127.0.0.1:3300/prefix`。
        public_key: Langfuse公钥，作为Basic认证的用户名。
        secret_key: Langfuse私钥，作为Basic认证的密码。
        transport: 替换的httpx传输层，测试用来注入模拟服务；`None`表示使用真实网络。

    Returns:
        以端点加`/`为基础地址的httpx客户端；调用方负责关闭，通常以`with`使用。

    Raises:
        EvalkitError: 端点无效时为`langfuse_endpoint_invalid`；凭据无效时为
            `langfuse_credentials_invalid`。
    """
    endpoint = _base_url(base_url)
    if any(
        not key or len(key) > 8192 or not key.isascii() or any(ord(c) < 33 for c in key)
        for key in (public_key, secret_key)
    ):
        raise EvalkitError("langfuse_credentials_invalid", "Langfuse凭据无效")
    return httpx.Client(
        base_url=endpoint + "/",
        auth=httpx.BasicAuth(public_key, secret_key),
        headers={"x-langfuse-ingestion-version": "4"},
        timeout=httpx.Timeout(10.0),
        follow_redirects=False,
        trust_env=False,
        transport=transport,
    )


def _base_url(value: str) -> str:
    """校验Langfuse端点并去掉末尾的`/`。

    接受条件：有主机名；协议为`https`，或协议为`http`且主机是`localhost`、`127.0.0.1`、
    `::1`之一（明文只允许发往本机）；端口可解析；不含用户名与密码（凭据不得写在地址里）；
    不含查询串与片段；整个字符串不含空白字符。路径前缀保留，用于自定义部署前缀。

    Args:
        value: 操作者给出的端点地址。

    Returns:
        去掉末尾全部`/`后的端点地址。

    Raises:
        EvalkitError: 任一接受条件不满足时抛出，错误码`langfuse_endpoint_invalid`。
    """
    try:
        url = urlsplit(value)
        # 读取端口以触发校验：端口不是数字或超出范围时抛出ValueError。
        _ = url.port
        local_http = url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not url.hostname
            or not (url.scheme == "https" or local_http)
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or any(character.isspace() for character in value)
        ):
            raise ValueError
    except ValueError:
        raise EvalkitError("langfuse_endpoint_invalid", "Langfuse端点须为HTTPS或本机HTTP") from None
    return value.rstrip("/")


def _post(http: httpx.Client, path: str, body: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """发送一个JSON写入请求，并有界读取响应。

    流程：
    1. 以流式方式发送POST；状态码不是 200 或 207 时拒绝（重定向也在此被拒绝）；
    2. 逐块读取响应正文，累计超过 64 KiB 时放弃；
    3. 空正文按`{}`处理，否则必须是JSON对象。
    失败时不重试；错误消息不包含响应正文。

    Args:
        http: `client`创建的客户端。
        path: 相对于端点的接口路径，例如`api/public/otel/v1/traces`。
        body: 请求的JSON正文。

    Returns:
        响应正文解析出的JSON对象；正文为空时是空字典。

    Raises:
        EvalkitError: 状态码不是 200 或 207 时为`langfuse_export_rejected`；网络错误、超时、
            响应过大或不是JSON对象时为`langfuse_export_failed`。
    """
    try:
        with http.stream("POST", path, json=body) as response:
            if response.status_code not in {200, 207}:
                raise EvalkitError("langfuse_export_rejected", "Langfuse拒绝导出；未自动重试")
            raw = bytearray()
            for chunk in response.iter_bytes():
                raw.extend(chunk)
                if len(raw) > _MAX_RESPONSE_BYTES:
                    raise ValueError
            value = json.loads(raw or b"{}")
            if not isinstance(value, dict):
                raise ValueError
            return value
    except EvalkitError:
        raise
    except (httpx.HTTPError, ValueError, RecursionError):
        raise EvalkitError("langfuse_export_failed", "Langfuse导出失败；本地报告已保留") from None


def _score_batch(scores: tuple[dict[str, JsonValue], ...]) -> tuple[list[JsonValue], set[str]]:
    """把一批评分包装为score-create摄入事件。

    每个事件的`id`等于评分ID，`timestamp`取评分的证据时间，`body`是去掉`timestamp`后的评分；
    事件ID固定，重发不会产生新评分。

    Args:
        scores: 投影中连续的一批评分。

    Returns:
        （事件列表, 本批全部事件ID的集合）；集合用于核对服务端是否逐个确认。
    """
    batch: list[JsonValue] = []
    ids: set[str] = set()
    for score in scores:
        event_id = str(score["id"])
        ids.add(event_id)
        batch.append(
            {
                "id": event_id,
                "type": "score-create",
                "timestamp": score["timestamp"],
                "body": {key: value for key, value in score.items() if key != "timestamp"},
            }
        )
    return batch, ids


def trace_requests(
    export: LangfuseExport, limit: int = MAX_TRACE_REQUEST_BYTES
) -> list[dict[str, JsonValue]]:
    """把唯一的resourceSpans按Span顺序切成若干OTLP请求，每次请求的JSON正文不超过limit字节。

    流程：
    1. 取出唯一的`resourceSpans`与`scopeSpans`，每个请求都复用相同的资源与scope；
    2. 先计算不含任何Span的请求骨架大小，再按顺序累加每个Span的大小（加 1 字节逗号）；
    3. 当前批次非空且再加一个Span会超过`limit`时结束当前批次，从骨架大小重新累计；
    4. 最后一批总是输出，因此至少返回一个请求。
    大小按`json.dumps`默认格式（带空格、非ASCII字符转义）计算，不小于httpx实际发送的紧凑
    UTF-8正文，因此实际正文同样不超过`limit`。单个Span本身超过`limit`时独自成批，不丢弃
    也不拆开。

    Args:
        export: 由`build_export`生成并经合同校验的投影。
        limit: 每个请求正文的大小上限，单位是字节；默认`MAX_TRACE_REQUEST_BYTES`。

    Returns:
        按原Span顺序排列的OTLP请求正文列表；把各请求的Span依次拼接即得到原Span序列。
    """

    # 形状由build_export生成并经合同校验：唯一resourceSpans、唯一scopeSpans。
    (resource_spans,) = export.resource_spans
    (scope_spans,) = cast(list[dict[str, JsonValue]], resource_spans["scopeSpans"])
    resource, scope = resource_spans["resource"], scope_spans["scope"]
    spans = cast(list[JsonValue], scope_spans["spans"])

    def request(chunk: list[JsonValue]) -> dict[str, JsonValue]:
        """用共同的资源与scope包装一批Span。

        Args:
            chunk: 本批Span，保持原顺序。

        Returns:
            一个OTLP/HTTP JSON请求正文。
        """
        return {
            "resourceSpans": [
                {"resource": resource, "scopeSpans": [{"scope": scope, "spans": chunk}]}
            ]
        }

    # 不含任何Span的请求骨架大小，单位是字节。
    overhead = len(json.dumps(request([])).encode())
    requests: list[dict[str, JsonValue]] = []
    chunk: list[JsonValue] = []
    # 当前批次的累计大小，单位是字节。
    size = overhead
    for span in spans:
        span_bytes = len(json.dumps(span).encode()) + 1
        if chunk and size + span_bytes > limit:
            requests.append(request(chunk))
            chunk, size = [], overhead
        chunk.append(span)
        size += span_bytes
    requests.append(request(chunk))
    return requests


def send(
    export: LangfuseExport,
    *,
    base_url: str,
    public_key: str,
    secret_key: str,
    transport: httpx.BaseTransport | None = None,
) -> None:
    """调用方须先获得显式联网授权；失败只影响导出，本地评测结果不变。

    Trace使用OTLP/HTTP JSON，按MAX_TRACE_REQUEST_BYTES分批；全部批次被接受后才发送评分，
    评分使用score-create批处理以保留证据时间。重发使用固定身份、名称和时间，禁止为补发数据重新执行被测系统。

    流程：
    1. 创建客户端（校验端点与凭据），之后的请求都在同一客户端内完成，结束时关闭；
    2. 依次发送每个Trace批次到`api/public/otel/v1/traces`；响应带`partialSuccess`且它不是
       对象或`rejectedSpans`不为 0 时，立即停止，不再发送后续Trace，也不发送评分；
    3. 每 50 个评分为一批发送到`api/public/ingestion`；响应的`errors`非空，或`successes`中
       状态为 200、201、202 的事件ID集合不等于本批事件ID集合时，立即停止。
    任何一步失败都不重试；已被接受的批次留在服务端，以相同身份重发不会产生重复数据。

    Args:
        export: 要发送的投影。
        base_url: Langfuse端点，见`client`。
        public_key: Langfuse公钥。
        secret_key: Langfuse私钥。
        transport: 替换的httpx传输层，测试用；`None`表示使用真实网络。

    Raises:
        EvalkitError: 端点或凭据无效时为`langfuse_endpoint_invalid`或
            `langfuse_credentials_invalid`；服务端拒绝时为`langfuse_export_rejected`；
            网络失败或响应无效时为`langfuse_export_failed`；Trace或评分没有被全部接受时为
            `langfuse_export_partial`。
    """
    with client(base_url, public_key, secret_key, transport) as http:
        # 1. 先发全部Trace批次；任一批被部分拒收即停止，不发送评分。
        for body in trace_requests(export, MAX_TRACE_REQUEST_BYTES):
            response = _post(http, "api/public/otel/v1/traces", body)
            partial = response.get("partialSuccess")
            if partial is not None and (
                not isinstance(partial, dict) or str(partial.get("rejectedSpans", "0")) != "0"
            ):
                raise EvalkitError("langfuse_export_partial", "Langfuse拒收部分Trace；未发送评分")
        # 2. 再分批发送评分；每批必须逐个事件确认。
        for offset in range(0, len(export.scores), _SCORE_BATCH_SIZE):
            batch, ids = _score_batch(export.scores[offset : offset + _SCORE_BATCH_SIZE])
            response = _post(http, "api/public/ingestion", {"batch": batch})
            successes = response.get("successes")
            # 服务端以成功状态确认的事件ID；successes不是列表时视为没有确认任何事件。
            accepted = (
                {
                    str(item.get("id"))
                    for item in successes
                    if isinstance(item, dict) and item.get("status") in (200, 201, 202)
                }
                if isinstance(successes, list)
                else set()
            )
            if response.get("errors") or accepted != ids:
                raise EvalkitError("langfuse_export_partial", "Langfuse评分未全部确认；未自动重试")
