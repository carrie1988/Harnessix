"""有界读取Langfuse v4实验、根Observation及评分并逐项核对；HTTP接收不等于验收通过。"""

from __future__ import annotations

import json
import math
import time
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from evalkit.errors import EvalkitError
from evalkit.langfuse.contracts import LangfuseExport, LangfuseReadback
from evalkit.langfuse.transport import client

# 一次分页读取最多请求的页数；每页至多 100 条，101 页可容纳`_MAX_ITEMS_PER_EXPERIMENT`条
# 再多一页，用于发现超出上限的结果。超过页数仍有下一页时判为不符。
_MAX_PAGES = 101
# 一次分页读取（一个实验的条目、或一个Trace的Observation）累计接受的最多条数。
_MAX_ITEMS_PER_EXPERIMENT = 10_000
# 读取实验条目时每个条目附带的评分上限（请求参数`scoreLimit`）；单个试次的评分超过它时
# 读回无法看到全部评分，因此在发请求前以`langfuse_readback_unsupported`拒绝。
_SCORE_LIMIT = 50
# 与投影相同的元数据属性前缀；读回时去掉它得到元数据键。
_METADATA = "langfuse.observation.metadata."
# v2 observations的basic字段 ← 投影写在试次每个Observation上的会话与用户属性；未设置时读回空字符串。
_TRACE_FIELDS = {"sessionId": "langfuse.session.id", "userId": "langfuse.user.id"}


def _mismatch() -> EvalkitError:
    """构造（不抛出）读回内容与原证据不符的统一异常。

    远端出现多余、重复、错绑或值不同的数据时使用；这类问题等待也不会消失，因此立即失败，
    不再轮询。

    Returns:
        错误码为`langfuse_readback_mismatch`的异常，由调用方抛出。
    """
    return EvalkitError("langfuse_readback_mismatch", "Langfuse读回与原证据身份、评分或元数据不符")


def _get(http: httpx.Client, path: str, params: dict[str, Any], deadline: float) -> dict[str, Any]:
    """在总预算内发送一个只读GET请求，并有界读取一页响应。

    流程：
    1. 预算已用完时不再发请求；
    2. 单个请求的超时取 10 秒与剩余预算中较小的一个；状态码必须是 200；
    3. 逐块读取正文，每读一块检查一次预算，累计超过 2 MiB 时放弃；
    4. 正文必须是JSON对象，且`data`是数组、`meta`是对象。
    失败时不重试；错误消息不包含响应正文。

    Args:
        http: `evalkit.langfuse.transport.client`创建的客户端。
        path: 相对于端点的接口路径，例如`api/public/experiments`。
        params: 查询参数。
        deadline: 整次读回的截止时刻，`time.monotonic()`的取值，单位秒。

    Returns:
        一页响应的JSON对象，保证含数组`data`与对象`meta`。

    Raises:
        EvalkitError: 预算用完时为`langfuse_readback_timeout`；状态码不是 200 时为
            `langfuse_readback_rejected`；网络错误、超时、响应超过 2 MiB 或格式无效时为
            `langfuse_readback_invalid`。
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise EvalkitError("langfuse_readback_timeout", "Langfuse读回超时；没有重跑被测系统")
    try:
        with http.stream("GET", path, params=params, timeout=min(10.0, remaining)) as response:
            if response.status_code != 200:
                raise EvalkitError("langfuse_readback_rejected", "Langfuse拒绝读回请求")
            body = bytearray()
            for chunk in response.iter_bytes():
                if time.monotonic() > deadline:
                    raise EvalkitError("langfuse_readback_timeout", "Langfuse读回超出预算")
                body.extend(chunk)
                if len(body) > 2 * 1024 * 1024:
                    raise ValueError
            result = json.loads(body)
            if (
                not isinstance(result, dict)
                or not isinstance(result.get("data"), list)
                or not isinstance(result.get("meta"), dict)
            ):
                raise ValueError
            return result
    except (httpx.HTTPError, ValueError, RecursionError):
        raise EvalkitError("langfuse_readback_invalid", "Langfuse读回失败或响应格式无效") from None


def _pages(
    http: httpx.Client, path: str, params: dict[str, Any], deadline: float
) -> list[dict[str, Any]]:
    """按游标分页读取一个列表接口的全部条目。

    流程：
    1. 每页请求 100 条（`limit=100`），其余查询参数不变；
    2. 每个条目必须是带字符串`id`的对象；
    3. 累计条数超过`_MAX_ITEMS_PER_EXPERIMENT`时拒绝；
    4. 响应的`meta.cursor`为空时读完返回；否则游标必须是没出现过的字符串（防止服务端
       返回循环游标），用它请求下一页；
    5. 读满`_MAX_PAGES`页仍有下一页时拒绝。

    Args:
        http: 读回客户端。
        path: 相对于端点的接口路径。
        params: 第一页的查询参数；本函数复制后再加入`limit`与`cursor`，不修改调用方的字典。
        deadline: 整次读回的截止时刻，`time.monotonic()`的取值。

    Returns:
        全部页的条目，按服务端返回的顺序拼接。

    Raises:
        EvalkitError: 条目形状不对、条数或页数超限、游标无效或重复时为
            `langfuse_readback_mismatch`；请求失败的错误码见`_get`。
    """
    result: list[dict[str, Any]] = []
    # 已经用过的游标，用来发现循环分页。
    seen: set[str] = set()
    params = {**params, "limit": 100}
    for _ in range(_MAX_PAGES):
        page = _get(http, path, params, deadline)
        if any(
            not isinstance(item, dict) or not isinstance(item.get("id"), str)
            for item in page["data"]
        ):
            raise _mismatch()
        result.extend(page["data"])
        if len(result) > _MAX_ITEMS_PER_EXPERIMENT:
            raise _mismatch()
        cursor = (page.get("meta") or {}).get("cursor")
        if not cursor:
            return result
        if not isinstance(cursor, str) or cursor in seen:
            raise _mismatch()
        seen.add(cursor)
        params["cursor"] = cursor
    raise _mismatch()


def _attributes(span: dict[str, Any]) -> dict[str, Any]:
    """把投影中一个Span的OTLP属性列表还原为字典。

    Args:
        span: 投影中的OTLP Span对象。

    Returns:
        属性名 → 值：`intValue`还原为整数，`stringValue`与`boolValue`原样取出。
    """
    result = {}
    for item in span["attributes"]:
        value = item["value"]
        result[item["key"]] = (
            int(value["intValue"]) if "intValue" in value else next(iter(value.values()))
        )
    return result


def _json_value(value: Any) -> Any:
    """把可能是JSON字符串的值解析出来，使字符串形式与已解析形式可以比较。

    Args:
        value: 投影或远端的输入、输出字段。

    Returns:
        `value`是合法JSON字符串时返回解析结果；否则原样返回。
    """
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _metadata_scalar_matches(expected: Any, actual: Any) -> bool:
    """比较一个元数据值与远端读回的值。

    Args:
        expected: 投影中的值（字符串、整数或布尔值）。
        actual: 远端元数据中同名键的值；键不存在时为`None`。

    Returns:
        布尔值只接受相等的布尔值或JSON规范字符串`true`/`false`；整数只接受相等的整数或其
        十进制字符串；其他值要求相等。不按数字或任意字符串推断真值。
    """
    if type(expected) is bool:
        return (type(actual) is bool and actual == expected) or (
            type(actual) is str and actual == json.dumps(expected)
        )
    if type(expected) is int:
        return (type(actual) is int and actual == expected) or (
            type(actual) is str and actual == str(expected)
        )
    return bool(actual == expected)


def _verify_metadata(attrs: dict[str, Any], metadata: Any) -> None:
    """核对根Observation的元数据与投影一致。

    只核对以元数据前缀开头、且值的字符串形式不超过 200 个字符的属性；更长的值不核对。

    Args:
        attrs: 投影中根Span的属性（`_attributes`的结果）。
        metadata: 远端实验条目的`metadata`字段。

    Raises:
        EvalkitError: 远端元数据不是对象，或任一核对的值不符时抛出，错误码
            `langfuse_readback_mismatch`。
    """
    if not isinstance(metadata, dict):
        raise _mismatch()
    for key, value in attrs.items():
        if key.startswith(_METADATA) and len(str(value)) <= 200:
            # v4可按JSON规范字符串返回整数及布尔值；不接受宽松真值转换。
            if not _metadata_scalar_matches(value, metadata.get(key.removeprefix(_METADATA))):
                raise _mismatch()


def _score_value_matches(data_type: str, expected: Any, actual: Any) -> bool:
    """比较一个评分值与远端读回的值。

    Args:
        data_type: 投影中评分的类型，`NUMERIC`或`CATEGORICAL`。
        expected: 投影中的评分值。
        actual: 远端读回的评分值。

    Returns:
        类别评分要求相等；数值评分要求远端值是整数或浮点数（布尔值不接受），且与投影值的
        相对误差不超过 1e-9（或绝对误差不超过 1e-12）。
    """
    if data_type != "NUMERIC":
        return bool(actual == expected)
    # Langfuse以双精度存取数值评分，读回可能有末位舍入差（如36.345758→36.345758000000004）。
    return type(actual) in (int, float) and math.isclose(
        actual, expected, rel_tol=1e-9, abs_tol=1e-12
    )


def _verify_score(score: dict[str, Any], source: dict[str, Any]) -> None:
    """核对一个远端评分与投影中同ID的评分一致。

    核对项：名称、类型与环境相等；值按`_score_value_matches`相符；评分对象是投影中的那个
    Observation（`subject`为`kind=observation`且ID与Trace ID相同）；时间相差不超过 1 毫秒
    （API时间精度为毫秒）。

    Args:
        score: 远端读回的评分。
        source: 投影中同ID的评分。

    Raises:
        EvalkitError: 任一核对项不符或远端时间无法解析时抛出，错误码`langfuse_readback_mismatch`。
    """
    for key in ("name", "dataType", "environment"):
        if score.get(key) != source[key]:
            raise _mismatch()
    if not _score_value_matches(source["dataType"], source["value"], score.get("value")):
        raise _mismatch()
    subject = score.get("subject")
    expected = {"kind": "observation", "id": source["observationId"], "traceId": source["traceId"]}
    if not isinstance(subject, dict) or any(
        subject.get(key) != value for key, value in expected.items()
    ):
        raise _mismatch()
    try:
        delta = datetime.fromisoformat(score["timestamp"]) - datetime.fromisoformat(
            source["timestamp"]
        )
    except (KeyError, TypeError, ValueError):
        raise _mismatch() from None
    if abs(delta.total_seconds()) > 0.001:
        raise _mismatch()


def _verify_scores(remote: Any, scores: list[dict[str, Any]]) -> bool:
    """核对一个实验条目上的远端评分。

    流程：
    1. 远端评分必须是对象列表，每个都有字符串`id`与`name`；
    2. 只考察来源为`API`且名称属于本试次投影评分的远端评分，其他评分（例如界面上的人工评分）
       不参与；
    3. 考察的评分ID不得重复，且都必须是投影中的评分ID；
    4. 逐个核对内容（`_verify_score`）。

    Args:
        remote: 远端实验条目的`scores`字段。
        scores: 投影中挂在该试次根Observation上的全部评分。

    Returns:
        投影评分全部可见时为真；只看到一部分（尚未写入完成）时为假。

    Raises:
        EvalkitError: 形状不对、重复、多余或内容不符时抛出，错误码`langfuse_readback_mismatch`。
    """
    if not isinstance(remote, list) or any(
        not isinstance(score, dict)
        or not isinstance(score.get("id"), str)
        or not isinstance(score.get("name"), str)
        for score in remote
    ):
        raise _mismatch()
    names = {score["name"] for score in scores}
    actual = [
        score for score in remote if score.get("source") == "API" and score.get("name") in names
    ]
    expected = {score["id"]: score for score in scores}
    if len({score.get("id") for score in actual}) != len(actual) or any(
        score.get("id") not in expected for score in actual
    ):
        raise _mismatch()
    for score in actual:
        _verify_score(score, expected[score["id"]])
    return len(actual) == len(scores)


def _verify_item(item: dict[str, Any], span: dict[str, Any], scores: list[dict[str, Any]]) -> bool:
    """核对一个远端实验条目与投影中对应的根Span及其评分。

    核对项：Trace ID、实验条目ID与数据集ID相等；输入与输出按JSON值相等；元数据一致；评分一致。

    Args:
        item: 远端实验条目，`id`等于根Span ID。
        span: 投影中对应的根Span。
        scores: 投影中挂在该根Span上的全部评分。

    Returns:
        评分全部可见时为真，部分可见时为假（见`_verify_scores`）。

    Raises:
        EvalkitError: 任一核对项不符时抛出，错误码`langfuse_readback_mismatch`。
    """
    attrs = _attributes(span)
    if (
        item.get("traceId") != span["traceId"]
        or item.get("experimentItemId") != attrs["langfuse.experiment.item.id"]
        or item.get("experimentDatasetId") != attrs["langfuse.experiment.dataset.id"]
    ):
        raise _mismatch()
    for name in ("input", "output"):
        if _json_value(item.get(name)) != _json_value(attrs[f"langfuse.observation.{name}"]):
            raise _mismatch()
    _verify_metadata(attrs, item.get("metadata"))
    return _verify_scores(item.get("scores"), scores)


def _experiment_complete(
    experiments: list[dict[str, Any]],
    items: list[dict[str, Any]],
    expected: dict[str, dict[str, Any]],
    scores: dict[str, list[dict[str, Any]]],
) -> bool:
    """单个实验：远端多出、重复或错绑任何一项都立即失败；不足则继续等待。

    流程：
    1. 按ID查到的实验至多一个，实验条目ID不得重复；
    2. 实验已可见时，其数据集ID与名称必须等于投影；
    3. 每个远端条目都必须对应投影中的一个根Span，并逐个核对（`_verify_item`）；
    4. 条目数等于投影槽位数、实验可见、全部评分可见，且实验的`itemCount`等于投影槽位数时
       才算完整。

    Args:
        experiments: `api/public/experiments`按实验ID读回的实验列表。
        items: `api/public/experiment-items`读回的该实验全部条目。
        expected: 投影中属于该实验的根Span，键为根Span ID；至少一项。
        scores: 根Span ID → 投影中挂在它上面的评分。

    Returns:
        该实验在远端已完整且一致时为真；数据尚未全部可见时为假，调用方继续轮询。

    Raises:
        EvalkitError: 远端有多余、重复、错绑或内容不符的数据时抛出，错误码
            `langfuse_readback_mismatch`。
    """
    if len(experiments) > 1 or len({item["id"] for item in items}) != len(items):
        raise _mismatch()
    attrs = _attributes(next(iter(expected.values())))
    if experiments and (
        experiments[0].get("datasetId") != attrs["langfuse.experiment.dataset.id"]
        or experiments[0].get("name") != attrs["langfuse.experiment.name"]
    ):
        raise _mismatch()
    complete = len(items) == len(expected) and len(experiments) == 1
    for item in items:
        if item["id"] not in expected:
            raise _mismatch()
        complete = _verify_item(item, expected[item["id"]], scores[item["id"]]) and complete
    return complete and experiments[0].get("itemCount") == len(expected)


def _step_matches(remote: dict[str, Any], span: dict[str, Any]) -> None:
    """单个步骤：类型、名称、父节点、模型与用量必须与投影一致。

    核对项：远端`type`转小写后等于投影的Observation类型；名称相等；父Observation ID等于投影的
    父Span ID；投影有模型名称时远端模型相等；投影有用量时，远端`usageDetails`必须是对象且
    投影中的每一项都相等（远端多出的项不核对）。

    Args:
        remote: v2 observations接口读回的一个步骤Observation。
        span: 投影中同ID的步骤Span。

    Raises:
        EvalkitError: 任一核对项不符时抛出，错误码`langfuse_readback_mismatch`。
    """
    attrs = _attributes(span)
    if (
        str(remote.get("type", "")).lower() != attrs["langfuse.observation.type"]
        or remote.get("name") != span["name"]
        or remote.get("parentObservationId") != span.get("parentSpanId")
    ):
        raise _mismatch()
    model = attrs.get("langfuse.observation.model.name")
    if model is not None and remote.get("model") != model:
        raise _mismatch()
    usage = attrs.get("langfuse.observation.usage_details")
    if usage is not None:
        actual = remote.get("usageDetails")
        if not isinstance(actual, dict) or any(
            actual.get(key) != value for key, value in json.loads(usage).items()
        ):
            raise _mismatch()


def _trace_fields(root: dict[str, Any]) -> dict[str, str]:
    """取投影中一个试次的会话与用户字段，作为读回时每个Observation的期望值。

    Args:
        root: 投影中试次的根Span。

    Returns:
        `{"sessionId": 会话标识, "userId": 用户标识}`；投影没有设置的字段为空字符串。
    """
    attrs = _attributes(root)
    return {field: str(attrs.get(key, "")) for field, key in _TRACE_FIELDS.items()}


def _trace_complete(
    remote: list[dict[str, Any]],
    root_id: str,
    expected: dict[str, dict[str, Any]],
    fields: dict[str, str],
) -> bool:
    """一个Trace内只能有根Observation和投影的步骤，每一行的会话与用户字段都与投影一致；缺少的视为尚未可见。

    v4事件存储在后台合并前，同身份重发会读到多行；每一行都必须与投影一致，只计一次。
    设有会话或用户时根Observation也必须可见。

    Args:
        remote: v2 observations接口按Trace ID读回的全部Observation。
        root_id: 试次根Span的ID。
        expected: 投影中该Trace的步骤Span，键为Span ID；没有逐步记录时为空。
        fields: `_trace_fields`给出的会话与用户期望值。

    Returns:
        全部步骤都已可见，且根Observation已可见（或会话与用户都没有设置）时为真；
        否则为假，调用方继续轮询。

    Raises:
        EvalkitError: 任一Observation的会话或用户字段不符、出现投影之外的Observation，或步骤
            内容不符时抛出，错误码`langfuse_readback_mismatch`。
    """
    seen = set()
    root_seen = False
    for observation in remote:
        if any((observation.get(name) or "") != value for name, value in fields.items()):
            raise _mismatch()
        identity = observation["id"]
        if identity == root_id:
            root_seen = True
            continue
        if identity not in expected:
            raise _mismatch()
        _step_matches(observation, expected[identity])
        seen.add(identity)
    return len(seen) == len(expected) and (root_seen or not any(fields.values()))


def read_back(
    export: LangfuseExport,
    *,
    base_url: str,
    public_key: str,
    secret_key: str,
    timeout_seconds: float = 120,
    transport: httpx.BaseTransport | None = None,
) -> LangfuseReadback:
    """轮询v4公开Experiments与Experiment Items API，核对全部实验、槽位和评分；
    再经v2 observations核对步骤及每个Observation的会话与用户字段。不重发、不重跑。

    流程：
    1. 读回预算必须是有限数，且在 0（不含）到 600 秒（含）之间；
    2. 拆分投影：带实验ID属性的Span是试次根Span，按实验分组并记下每个Trace的根Span ID与
       会话、用户期望值；其余是步骤Span，按Trace分组；评分按所挂的根Span分组。任一试次的
       评分超过`_SCORE_LIMIT`时，不发请求即拒绝；
    3. 查询下界取全部Span中最早的开始时间再减 1 秒，作为每个实验查询的`fromStartTime`；
    4. 在截止时刻前循环：逐个实验读取实验与实验条目并核对；对有步骤或设有会话、用户的
       Trace读取全部Observation并核对；全部完整时生成收据返回；
    5. 未完整且已到截止时刻时超时失败；否则等待至多 0.5 秒后整轮重读。
    远端数据不符（多余、重复、错绑、值不同）时立即失败，不再轮询；只有“尚未全部可见”才会
    继续等待。

    Args:
        export: 已发送的投影。
        base_url: Langfuse端点，规则见`evalkit.langfuse.transport.client`。
        public_key: Langfuse公钥。
        secret_key: Langfuse私钥。
        timeout_seconds: 整次读回的预算，单位秒，默认 120；包含全部请求与等待时间。
        transport: 替换的httpx传输层，测试用；`None`表示使用真实网络。

    Returns:
        读回收据，记录实验数、试次数、评分数、步骤数与核验完成时间（UTC）。

    Raises:
        EvalkitError: 预算无效时为`langfuse_readback_budget_invalid`；单个试次评分过多时为
            `langfuse_readback_unsupported`；端点或凭据无效时为`langfuse_endpoint_invalid`或
            `langfuse_credentials_invalid`；预算内没有读到完整数据时为`langfuse_readback_timeout`；
            请求被拒绝时为`langfuse_readback_rejected`；请求失败或响应无效时为
            `langfuse_readback_invalid`；远端数据与投影不符时为`langfuse_readback_mismatch`。
    """
    if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 600:
        raise EvalkitError("langfuse_readback_budget_invalid", "Langfuse读回预算必须在0到600秒之间")
    # 2. 拆分投影，得到每个实验、每个Trace与每个根Span的期望值。
    raw = json.loads(export.model_dump_json())
    spans = raw["resource_spans"][0]["scopeSpans"][0]["spans"]
    # 实验ID → {根Span ID → 根Span}。
    by_experiment: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    # Trace ID → {步骤Span ID → 步骤Span}。
    steps: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    # Trace ID → 根Span ID。
    roots: dict[str, str] = {}
    # Trace ID → 该试次每个Observation应有的会话与用户字段。
    fields: dict[str, dict[str, str]] = {}
    for span in spans:
        experiment = _attributes(span).get("langfuse.experiment.id")
        if experiment is None:
            steps[span["traceId"]][span["spanId"]] = span
        else:
            by_experiment[experiment][span["spanId"]] = span
            roots[span["traceId"]] = span["spanId"]
            fields[span["traceId"]] = _trace_fields(span)
    # 根Span ID → 挂在它上面的投影评分。
    scores: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for score in raw["scores"]:
        scores[score["observationId"]].append(score)
    if any(len(values) > _SCORE_LIMIT for values in scores.values()):
        raise EvalkitError("langfuse_readback_unsupported", "单个试次的分数超过读回上限")
    # 3. 查询下界：最早Span开始时间（纳秒截断到微秒）再减 1 秒。
    start = (
        datetime(1970, 1, 1, tzinfo=UTC)
        + timedelta(microseconds=min(int(span["startTimeUnixNano"]) for span in spans) // 1000)
        - timedelta(seconds=1)
    )
    query = {"fromStartTime": start.isoformat()}
    # 整次读回的截止时刻，单位秒（time.monotonic()的取值）。
    deadline = time.monotonic() + timeout_seconds
    with client(base_url, public_key, secret_key, transport) as http:
        # 4～5. 整轮重读，直到全部完整、发现不符或预算用完。
        while True:
            # 本轮是否全部完整；每个核对函数都先执行再与它合并，不符的数据总会被发现。
            complete = True
            for experiment_id, expected in by_experiment.items():
                experiments = _pages(
                    http, "api/public/experiments", {**query, "id": experiment_id}, deadline
                )
                items = _pages(
                    http,
                    "api/public/experiment-items",
                    {
                        **query,
                        "experimentId": experiment_id,
                        "fields": "dataset,metadata,io,scores",
                        "scoreLimit": _SCORE_LIMIT,
                    },
                    deadline,
                )
                complete = _experiment_complete(experiments, items, expected, scores) and complete
            # 只有带步骤或设有会话、用户字段的Trace需要经v2 observations核对。
            for trace_id, root_id in roots.items():
                expected_steps = steps.get(trace_id, {})
                if not expected_steps and not any(fields[trace_id].values()):
                    continue
                observations = _pages(
                    http,
                    "api/public/v2/observations",
                    {"traceId": trace_id, "fields": "core,basic,usage,model"},
                    deadline,
                )
                complete = (
                    _trace_complete(observations, root_id, expected_steps, fields[trace_id])
                    and complete
                )
            if complete:
                return LangfuseReadback(
                    source_report_digest=export.source_report_digest,
                    experiments=len(by_experiment),
                    verified_trials=len(roots),
                    verified_steps=sum(len(values) for values in steps.values()),
                    verified_scores=len(raw["scores"]),
                    verified_at=datetime.now(UTC),
                )
            if time.monotonic() >= deadline:
                raise EvalkitError("langfuse_readback_timeout", "Langfuse读回不完整；本地证据保留")
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
