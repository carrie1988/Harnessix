"""Product Action配置的安全读取、严格解码与不可变快照构造。"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.product_config.action_contracts import (
    ProductActionConfigSnapshot,
    ProductActionConfigSource,
    ProductActionConfigV1,
    build_product_action_config,
)
from harnessix.product_config.codec import (
    BoundedConfigSizeError,
    decode_bounded_config_json,
    read_product_config_bytes,
)
from harnessix.product_config.zero_config import zero_config_action_config
from harnessix.sandbox.native_contracts import HostSandboxProbeV2
from harnessix.sandbox.native_probe import probe_native_sandbox


def decode_product_action_config_bytes(body: bytes) -> ProductActionConfigV1:
    """严格解析单一v1 Action配置；错误只暴露稳定、脱敏代码。

    流程：
    1. 按产品配置的共用规则解码有界JSON（检查大小、NUL与JSON语法）；
    2. 顶层`spec_version`必须是`harnessix.product-action-config/v1`；
    3. 以严格模式按`ProductActionConfigV1`校验（含摘要核对）。

    Args:
        body: 配置文件的原始字节。

    Returns:
        校验通过的Action配置。

    Raises:
        KernelError: `product_action_config_size`，正文为空、含NUL或超过字节上限；
            `product_action_config_invalid`，JSON不合法、版本不受支持或内容不符合合同。
    """

    try:
        text, raw = decode_bounded_config_json(body)
    except BoundedConfigSizeError:
        raise KernelError(
            "product_action_config_size", "Product Action配置为空或超过字节上限"
        ) from None
    except (UnicodeError, json.JSONDecodeError, ValueError, RecursionError):
        raise KernelError(
            "product_action_config_invalid", "Product Action配置JSON或领域契约无效"
        ) from None
    try:
        if raw.get("spec_version") != "harnessix.product-action-config/v1":
            raise ValueError("unsupported version")
        return ProductActionConfigV1.model_validate_json(text, strict=True)
    except (ValidationError, ValueError, TypeError):
        raise KernelError(
            "product_action_config_invalid", "Product Action配置JSON或领域契约无效"
        ) from None


def canonical_product_action_config_bytes(config: ProductActionConfigV1) -> bytes:
    """返回稳定、可审计且不含Secret值的Action配置JSON。

    Args:
        config: Action配置；经JSON往返重新校验后再序列化。

    Returns:
        键排序、缩进 2 个空格、不转义非ASCII、以换行结尾的UTF-8字节；同一配置总是得到相同字节。

    Raises:
        pydantic.ValidationError: 配置不满足合同。
    """

    checked = ProductActionConfigV1.model_validate_json(config.model_dump_json(warnings="error"))
    return (
        json.dumps(
            checked.model_dump(mode="json", warnings="error"),
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
            indent=2,
        )
        + "\n"
    ).encode("utf-8")


def product_action_config_snapshot(
    config: ProductActionConfigV1,
    *,
    source_kind: ProductActionConfigSource = "builtin",
    source_bytes: bytes | None = None,
) -> ProductActionConfigSnapshot:
    """从已验证配置构造来源绑定快照；内建来源使用规范JSON作为源字节。

    Args:
        config: Action配置；会重新校验一遍。
        source_kind: 配置来自内建还是文件。
        source_bytes: 配置文件的原始字节，`source_sha256`据此计算；None时用配置的规范JSON。

    Returns:
        新建的配置快照，`loaded_at`为当前时间。

    Raises:
        pydantic.ValidationError: 配置不满足合同。
    """

    checked = ProductActionConfigV1.model_validate_json(config.model_dump_json(warnings="error"))
    body = (
        source_bytes if source_bytes is not None else canonical_product_action_config_bytes(checked)
    )
    return ProductActionConfigSnapshot(
        source_kind=source_kind,
        source_sha256=hashlib.sha256(body).hexdigest(),
        config_sha256=checked.config_sha256,
        loaded_at=utc_now(),
        config=checked,
    )


def load_product_action_config(
    path: str | Path | None,
    *,
    zero_config: bool = False,
    environ: Mapping[str, str] | None = None,
    sandbox_probe: Callable[[], HostSandboxProbeV2] = probe_native_sandbox,
) -> ProductActionConfigSnapshot:
    """安全加载外部Action配置；省略路径时返回版本化内建配置快照。

    用户入口显式请求零配置时，内建配置按本机沙箱能力自动包含命令工具（ADR 0111第2.2节）；
    其余启动（程序化与评测）保持原内建配置。

    Args:
        path: Action配置文件；None表示使用内建配置。
        zero_config: 没有配置文件时，是否按本机能力生成带命令工具的配置。
        environ: 零配置探测Shell所用的环境；None表示进程环境。
        sandbox_probe: 探测本机沙箱能力的函数，测试时替换。

    Returns:
        配置快照：文件来源记下文件原字节的摘要；内建来源（含零配置）记下规范JSON的摘要。

    Raises:
        KernelError: 读取文件失败时是`product_action_config_size`、
            `product_action_config_unavailable`（含文件不存在）、
            `product_action_config_permissions`或`product_action_config_changed`；
            解析失败见`decode_product_action_config_bytes`。
    """

    if path is None:
        if zero_config:
            current = os.environ if environ is None else environ
            config = zero_config_action_config(current, probe=sandbox_probe)
            return product_action_config_snapshot(config)
        return product_action_config_snapshot(build_product_action_config())
    try:
        body = read_product_config_bytes(path)
    except KernelError as error:
        # 产品配置读取错误码到Action配置错误码；表外的错误码一律按不可用处理。
        mappings = {
            "product_config_size": "product_action_config_size",
            "product_config_unavailable": "product_action_config_unavailable",
            "product_config_permissions": "product_action_config_permissions",
            "product_config_changed": "product_action_config_changed",
        }
        code = mappings.get(error.code, "product_action_config_unavailable")
        raise KernelError(code, "Product Action配置文件无法安全读取") from None
    config = decode_product_action_config_bytes(body)
    return product_action_config_snapshot(config, source_kind="file", source_bytes=body)
