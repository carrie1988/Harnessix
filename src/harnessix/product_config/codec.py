"""产品配置：严格编解码不可信配置或协议负载。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import time
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.product_config.contracts import (
    ProductConfigSnapshot,
    ProductConfigV2,
    product_config_digest,
)

# 配置文件的三项上限：字节数、JSON嵌套深度、节点（对象、数组与标量）总数。
# 配置是不可信输入，先按这组预算拒绝，再交给合同校验；Action配置文件沿用同一预算。
MAX_PRODUCT_CONFIG_BYTES = 256 * 1024  # 字节数上限：256 KiB
MAX_PRODUCT_CONFIG_DEPTH = 32  # 嵌套深度上限：根对象为第 0 层，超过 32 层即拒绝
MAX_PRODUCT_CONFIG_NODES = 20_000  # 节点总数上限，单位是个


class BoundedConfigSizeError(ValueError):
    """内部信号：配置为空、包含NUL或超过统一字节上限。"""


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """把JSON对象的键值对组装成字典，有重复键时拒绝（作为`object_pairs_hook`使用）。

    标准解析会悄悄保留后一个，同一文件可能被读出两种含义。

    Args:
        pairs: 一个JSON对象里按出现顺序排列的键值对。

    Returns:
        由键值对组成的字典。

    Raises:
        ValueError: 某个键出现了不止一次。
    """
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    """拒绝`NaN`、`Infinity`、`-Infinity`这类非有限数常量（作为`parse_constant`使用）。

    Args:
        _: 解析器遇到的常量名（不使用）。

    Raises:
        ValueError: 总是抛出。
    """
    raise ValueError("non-finite number")


def _check_shape(value: Any, *, depth: int = 0, count: list[int] | None = None) -> None:
    """递归核对已解析的JSON：深度与节点总数不超过上限，标量只能是字符串、有限数、布尔或null。

    Args:
        value: 当前节点。
        depth: 当前节点的深度，根为 0。
        count: 跨递归共享的节点计数器（单元素列表）；None表示从根开始新建计数器。

    Raises:
        ValueError: 深度超过`MAX_PRODUCT_CONFIG_DEPTH`、节点数超过`MAX_PRODUCT_CONFIG_NODES`、
            对象键不是字符串，或标量类型不受支持（包括非有限浮点数）。
    """
    nodes = [0] if count is None else count  # 已访问的节点总数，所有递归层共用
    nodes[0] += 1
    if depth > MAX_PRODUCT_CONFIG_DEPTH or nodes[0] > MAX_PRODUCT_CONFIG_NODES:
        raise ValueError("JSON shape limit")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("JSON object key")
            _check_shape(item, depth=depth + 1, count=nodes)
    elif isinstance(value, list):
        for item in value:
            _check_shape(item, depth=depth + 1, count=nodes)
    elif not isinstance(value, str | int | float | bool | None) or (
        isinstance(value, float) and not math.isfinite(value)
    ):
        raise ValueError("unsupported JSON scalar")


def decode_bounded_config_json(body: bytes) -> tuple[str, dict[str, Any]]:
    """按产品配置统一预算解析严格UTF-8 JSON对象，并拒绝重复键与异常形状。

    只做JSON层面的解析，不做合同校验；调用方把各类异常转成自己的`KernelError`。

    Args:
        body: 配置文件的原始字节。

    Returns:
        （解码后的文本，解析出的根对象）。

    Raises:
        BoundedConfigSizeError: 正文为空、含NUL或超过字节上限。
        UnicodeError: 不是严格的UTF-8。
        ValueError: JSON不合法、有重复键或非有限数、形状超限，或根不是对象。
        RecursionError: 嵌套深到解析器无法处理。
    """

    if not body or len(body) > MAX_PRODUCT_CONFIG_BYTES or b"\x00" in body:
        raise BoundedConfigSizeError("config size")
    text = body.decode("utf-8", errors="strict")
    raw = json.loads(
        text,
        object_pairs_hook=_object,
        parse_constant=_reject_constant,
    )
    _check_shape(raw)
    if not isinstance(raw, dict):
        raise ValueError("root must be object")
    return text, raw


def decode_product_config_bytes(body: bytes) -> ProductConfigV2:
    """把配置文件的字节解析成v2配置，并完成全部合同校验。

    只接受`spec_version`为`harnessix.product-config/v2`的配置。产品配置的其他版本（包括旧版本写下
    的v1）按“版本不受支持”拒绝并提示重新配置（ADR 0200）；缺少版本的正文按无效配置拒绝。

    Args:
        body: 配置文件的原始字节。

    Returns:
        通过全部合同校验的v2配置。

    Raises:
        KernelError: `product_config_size`，正文为空、含NUL或超过字节上限；
            `product_config_version_unsupported`，`spec_version`是产品配置的其他版本（以
            `harnessix.product-config/`开头，但不是v2）；
            `product_config_invalid`，JSON不合法、没有可识别的版本或内容不符合合同。
            错误消息不含校验细节与文件内容。
    """
    try:
        text, raw = decode_bounded_config_json(body)
    except BoundedConfigSizeError:
        raise KernelError("product_config_size", "产品配置为空或超过字节上限") from None
    except UnicodeError, json.JSONDecodeError, ValueError, RecursionError:
        raise KernelError("product_config_invalid", "产品配置JSON或领域契约无效") from None
    version = raw.get("spec_version")
    if _is_unsupported_config_version(version):
        raise KernelError(
            "product_config_version_unsupported",
            "产品配置文件由其他版本的 Harnessix 写入，当前版本只读取 harnessix.product-config/v2；"
            "请运行 harnessix code configure 重新生成",
        )
    try:
        if version == "harnessix.product-config/v2":
            # 使用 JSON 校验路径保留 strict 模式，同时允许 JSON Array 映射为不可变 Tuple。
            return ProductConfigV2.model_validate_json(text, strict=True)
        raise ValueError("unsupported version")
    except UnicodeError, json.JSONDecodeError, ValidationError, ValueError, RecursionError:
        raise KernelError("product_config_invalid", "产品配置JSON或领域契约无效") from None


def _is_unsupported_config_version(version: object) -> bool:
    """判断`spec_version`是否表明这是本产品配置的另一个版本（ADR 0200）。

    只看版本标记，不解析其余字段：以`harnessix.product-config/`开头的字符串就是产品配置的版本标记。
    当前版本只读取v2，旧版本写下的v1也属于“版本不受支持”。不是这种形状的值（缺失、类型不对、
    其他前缀）不算“版本不受支持”，按配置无效处理。

    Args:
        version: 配置JSON顶层`spec_version`的值，任意类型。

    Returns:
        是产品配置的版本标记、却不是v2时为True。
    """
    if not isinstance(version, str) or not version.startswith("harnessix.product-config/"):
        return False
    return version != "harnessix.product-config/v2"


def _private_file(path: Path) -> tuple[int, ...] | None:
    """POSIX上要求配置文件是当前用户独占的普通文件（0600、无硬链接），并返回它的身份指纹。

    指纹用于在读取前后比较，发现读取期间文件被替换或改写。其他平台不做这项检查，返回None。
    配置文件里有凭据的环境变量名与端点地址，其他用户可写时能把请求导向别的端点。

    Args:
        path: 配置文件路径（不跟随末段的符号链接）。

    Returns:
        POSIX上为（设备、inode、权限位、属主、属组、链接数、大小、修改时间、状态变更时间）；
        其他平台为None。

    Raises:
        KernelError: `product_config_unavailable`，`lstat`失败；`product_config_permissions`，不是
            普通文件、硬链接数不为 1、属主不是当前用户，或组与其他人有任何权限（`0o077`）。
    """
    if os.name != "posix":
        return None
    try:
        info = path.lstat()
    except OSError:
        raise KernelError("product_config_unavailable", "产品配置文件不可用") from None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise KernelError("product_config_permissions", "产品配置文件权限或身份不安全")
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def read_product_config_bytes(path: str | Path) -> bytes:
    """读出配置文件的全部字节：不跟随符号链接，大小不超过配置上限。

    POSIX上还要求文件由当前用户独占（权限0600、没有硬链接），并核对读取前后文件没有变化。
    “无法安全读取”与“读取期间变化”先在2秒内重试，仍失败才报出；其他错误立即报出。
    重试间隔 0.05 秒。

    Args:
        path: 配置文件路径，可以是相对路径。

    Returns:
        配置文件的全部字节。

    Raises:
        KernelError: `product_config_missing`，文件不存在；`product_config_unavailable`，路径或
            目录不可用、无法安全读取；`product_config_permissions`，文件权限或身份不安全；
            `product_config_size`，超过字节上限；`product_config_changed`，读取期间文件变化。
    """
    candidate = Path(path).absolute()
    if not candidate.name or candidate.name in {".", ".."}:
        raise KernelError("product_config_unavailable", "产品配置路径无效")
    try:
        parent = candidate.parent.resolve(strict=True)
    except OSError, RuntimeError:
        raise KernelError("product_config_unavailable", "产品配置目录不可用") from None
    target = parent / candidate.name
    if not os.path.lexists(target):
        # 与“读不到”分开：只有确实没有配置文件，启动失败才提示去运行configure。
        raise KernelError("product_config_missing", "产品配置文件不存在")
    deadline = time.monotonic() + _TRANSIENT_READ_SECONDS
    while True:
        try:
            return _read_once(target)
        except KernelError as error:
            if error.code not in _TRANSIENT_READ_CODES or time.monotonic() >= deadline:
                raise
        time.sleep(0.05)


# 几个进程同时首次启动时（Beta Issue #15的场景），另一个进程正在同一目录里替换信任记录等文件，
# Windows上偶尔打不开这个目录（共享冲突）或读到替换中的文件；短暂重试后再如实失败。
_TRANSIENT_READ_CODES = frozenset({"product_config_unavailable", "product_config_changed"})
_TRANSIENT_READ_SECONDS = 2.0  # 上面两种失败的重试总时长，单位是秒
# 不跟随符号链接，遇到管道不等待。Windows 没有这两个标志，但需要指明按二进制读取。
_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_BINARY", 0)
)


def _read_once(target: Path) -> bytes:
    """读一次配置文件；读取前后各取一次文件指纹，不一致即报`product_config_changed`。

    Args:
        target: 配置文件，父目录已解析符号链接。

    Returns:
        配置文件的全部字节。

    Raises:
        KernelError: `product_config_size`，超过字节上限；`product_config_unavailable`，
            打不开，或是符号链接、管道等；`product_config_changed`，读取前后指纹不同；以及`_private_file`的错误。
    """
    before = _private_file(target)
    try:
        with open(os.open(target, _READ_FLAGS), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise KernelError("product_config_unavailable", "产品配置不是普通文件")
            body = file.read(MAX_PRODUCT_CONFIG_BYTES + 1)
    except OSError:
        raise KernelError("product_config_unavailable", "产品配置无法安全读取") from None
    if len(body) > MAX_PRODUCT_CONFIG_BYTES:
        raise KernelError("product_config_size", "产品配置超过字节上限")
    after = _private_file(target)
    if before is not None and before != after:
        raise KernelError("product_config_changed", "产品配置在读取期间发生变化")
    return body


def load_product_config(path: str | Path) -> ProductConfigSnapshot:
    """读取并解析配置文件；v2配置连同文件摘要、内容摘要和读取时间包成快照返回。

    Args:
        path: 配置文件路径。

    Returns:
        配置快照：`source_sha256`是文件原始字节的SHA-256，`config_sha256`是配置内容的规范摘要。

    Raises:
        KernelError: 见`read_product_config_bytes`与`decode_product_config_bytes`。
    """
    body = read_product_config_bytes(path)
    document = decode_product_config_bytes(body)
    return ProductConfigSnapshot(
        source_sha256=hashlib.sha256(body).hexdigest(),
        config_sha256=product_config_digest(document),
        loaded_at=utc_now(),
        config=document,
    )


def canonical_product_config_bytes(config: ProductConfigV2) -> bytes:
    """配置写入文件时的规范字节：键排序、两格缩进、保留非ASCII字符、以换行结尾的UTF-8 JSON。

    取默认值时声明为不序列化的字段不会出现在结果里。

    Args:
        config: 已通过校验的v2配置。

    Returns:
        UTF-8编码的JSON字节。
    """
    return (
        json.dumps(
            config.model_dump(mode="json", warnings="error"),
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
