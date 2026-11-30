"""通用命令Profile的严格公共输入；执行边界仍由宿主Profile冻结。"""

from __future__ import annotations

import json
from typing import Annotated

from pydantic import BeforeValidator, ConfigDict, Field, JsonValue, ValidationError, field_validator
from pydantic_core import PydanticCustomError

from harnessix.domain.models import ContractModel

# 通用命令工具的合同版本，写入工具描述的version；参数形态变化时升版本。
PRODUCT_COMMAND_VERSION = "harnessix.product-command/v2"
# 一条命令的长度上限，单位是UTF-8字节：16384 字节（16 KiB）。`RunCommandInput.cmd`的
# 字段约束`max_length`也用这个值，但`max_length`按Unicode字符数计；真正的字节上限由
# `command_within_limit`与`bounded_command`按UTF-8编码后的长度检查。
MAX_COMMAND_BYTES = 16_384
# 固定措辞的harnessix_错误可原样反馈给模型（参数反馈白名单）：只含长度，不含命令正文。
# 超长命令几乎都是把整份文件内容写进了命令；不说明原因时模型只会再发一条同样超长的命令。
_COMMAND_TOO_LONG = (
    "cmd is {size} UTF-8 bytes; the limit is {limit}. Do not embed file contents in a command: "
    "create or edit files with apply_patch_batch and then run them with a short command, or "
    "split the work into several shorter commands"
)


def _explicit_profile(value: object) -> object:
    """拒绝显式传入的`null`Profile，其余值原样交给后续校验。

    Profile可省略，但显式传入的null不是固定Profile ID；省略时默认值不经过此校验。

    Args:
        value: 模型参数里`profile`键的原始值（校验前）。

    Returns:
        原样返回`value`；它是否是合法的Profile ID由随后的`pattern`约束检查。

    Raises:
        ValueError: `value`是`None`（参数里显式写了`null`）时抛出，消息`Profile必须是固定ID字符串`。
    """
    if value is None:
        raise ValueError("Profile必须是固定ID字符串")
    return value


# 工具名已确定Profile：参数可省略，传入时须为固定ID；省略时不序列化，规范化参数再次解码一致。
OptionalProfileId = Annotated[
    str | None,
    BeforeValidator(_explicit_profile),
    Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$", exclude_if=lambda value: value is None),
]


# 通用命令工具（`run_command`类）的参数合同：模型在容器内运行的一条Shell命令。
# 由`decode_run_command`从模型给出的JSON参数严格解码；`process_action`把`cmd`追加到Profile
# 固定的程序与参数之后，作为容器进程的最后一个argv。类文档字符串已存在，按规则不改动。
class RunCommandInput(ContractModel):
    """模型提供一条有界UTF-8 Shell命令；Profile由工具名绑定，可省略，传入时必须等于固定值。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # 可省略的Profile ID；`None`表示模型没有传（序列化时省略），传入时必须等于工具绑定的
    # Profile ID，由解码函数核对。
    profile: OptionalProfileId = None
    # 要执行的Shell命令全文：非空白、不含NUL、UTF-8编码后不超过`MAX_COMMAND_BYTES`字节；
    # 可以含管道、重定向与多行。
    cmd: str = Field(min_length=1, max_length=MAX_COMMAND_BYTES)

    @field_validator("cmd", mode="before")
    @classmethod
    def command_within_limit(cls, value: object) -> object:
        """先于字符数上限判断UTF-8字节数：超长时给出实际长度、上限与改法，其余校验照旧。

        只处理`str`且能按UTF-8编码的值；其他类型或无法编码的字符串原样放行，由后续的类型
        与`bounded_command`校验拒绝。超过`MAX_COMMAND_BYTES`字节时抛出错误类型
        `harnessix_command_too_long`，消息模板`_COMMAND_TOO_LONG`（含实际字节数与上限）。
        """
        if type(value) is str:
            try:
                size = len(value.encode("utf-8"))
            except UnicodeError:
                return value
            if size > MAX_COMMAND_BYTES:
                raise PydanticCustomError(
                    "harnessix_command_too_long",
                    _COMMAND_TOO_LONG,
                    {"size": size, "limit": MAX_COMMAND_BYTES},
                )
        return value

    @field_validator("cmd")
    @classmethod
    def bounded_command(cls, value: str) -> str:
        """命令必须是有效UTF-8、不是空白、不含NUL，且不超过字节上限。

        无法按UTF-8编码（例如含孤立代理字符）时抛出`ValueError`（`Command编码必须是有效UTF-8`）；
        全是空白、含NUL或超过`MAX_COMMAND_BYTES`字节时抛出错误类型`harnessix_command_invalid`。
        """
        try:
            size = len(value.encode("utf-8"))
        except UnicodeError:
            raise ValueError("Command编码必须是有效UTF-8") from None
        if not value.strip() or "\x00" in value or size > MAX_COMMAND_BYTES:
            raise PydanticCustomError(
                "harnessix_command_invalid",
                "cmd must be a non-blank shell command without NUL characters, at most "
                "{limit} UTF-8 bytes",
                {"limit": MAX_COMMAND_BYTES},
            )
        return value


def run_command_schema(profile_id: str) -> dict[str, JsonValue]:
    """生成通用命令工具展示给模型的参数JSON Schema，只声明实际必填的`cmd`。

    Schema里的`maxLength`按字符计，只是提示；UTF-8字节上限由严格解码器再次校验。

    Args:
        profile_id: 工具绑定的Profile ID，写进`profile`属性的`const`。

    Returns:
        新建的Schema字典：`cmd`必填，`profile`可省略，不允许其他键。
    """

    return {
        "type": "object",
        "properties": {
            "profile": {
                "type": "string",
                "const": profile_id,
                "description": f'可省略：工具名已确定Profile；传入时必须等于固定值"{profile_id}"。',
            },
            "cmd": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_COMMAND_BYTES,
                "pattern": r"^[^\u0000]+$",
                "description": (
                    "必填非空白Shell命令，允许管道、重定向和多行；必须是有效UTF-8、"
                    "不含NUL且最多16384 UTF-8字节。"
                ),
            },
        },
        "required": ["cmd"],
        "additionalProperties": False,
    }


def decode_run_command(
    profile_id: str,
    arguments: dict[str, JsonValue],
) -> RunCommandInput:
    """按严格合同解析通用命令工具的参数，并确认显式给出的Profile就是工具绑定的那个。

    参数先序列化成JSON（不转义非ASCII，拒绝NaN与无穷大）再按严格模式校验，与持久化后
    再次解码得到相同结果。

    Args:
        profile_id: 工具绑定的Profile ID。
        arguments: 模型给出的工具参数。

    Returns:
        校验通过的参数模型；`profile`为`None`表示模型省略了它。

    Raises:
        pydantic.ValidationError: 参数不符合合同；原样抛出，供上层按白名单反馈给模型。
        ValueError: 参数无法序列化，或Profile与工具绑定的不一致。
    """
    try:
        checked = RunCommandInput.model_validate_json(
            json.dumps(arguments, ensure_ascii=False, allow_nan=False)
        )
    except ValidationError:
        # 原样交给参数反馈：它只按白名单公开字段位置与固定措辞，不回显参数值。
        raise
    except (ValueError, TypeError):
        raise ValueError("Command Profile参数无效") from None
    if checked.profile not in (None, profile_id):
        raise ValueError("Command Profile不匹配")
    return checked


# 沙箱外命令理由的UTF-8字节上限；理由在审批时展示给用户。
# `HostCommandInput.reason`的字段约束`max_length`也用这个值（按Unicode字符数计），字节上限
# 由`bounded_reason`检查。
MAX_HOST_REASON_BYTES = 500


# 沙箱外命令工具的参数合同：在`RunCommandInput`的`profile`与`cmd`之外另需`reason`。
# 由`decode_host_command`严格解码；类文档字符串已存在，按规则不改动。
class HostCommandInput(RunCommandInput):
    """沙箱外命令另需理由（ADR 0113第2.2节）：说明为什么沙箱内做不到，审批时展示给用户。"""

    # 为什么沙箱内的命令做不到：非空白单行文本，UTF-8编码后不超过 500 字节；审批对话框
    # 原样展示给用户。
    reason: str = Field(min_length=1, max_length=MAX_HOST_REASON_BYTES)

    @field_validator("reason")
    @classmethod
    def bounded_reason(cls, value: str) -> str:
        """理由必须是有效UTF-8的非空白单行文本，且不超过字节上限。

        无法按UTF-8编码时抛出`ValueError`（`理由编码必须是有效UTF-8`）；全是空白、含NUL、
        回车或换行、或超过 500 字节时抛出`ValueError`（`理由必须是非空白单行且最多500 UTF-8字节`）。
        """
        try:
            size = len(value.encode("utf-8"))
        except UnicodeError:
            raise ValueError("理由编码必须是有效UTF-8") from None
        if not value.strip() or any(char in value for char in "\x00\r\n") or size > 500:
            raise ValueError("理由必须是非空白单行且最多500 UTF-8字节")
        return value


def host_command_schema(profile_id: str) -> dict[str, JsonValue]:
    """沙箱外命令工具展示给模型的参数Schema：在通用命令Schema上增加必填的`reason`。

    Args:
        profile_id: 工具绑定的Profile ID。

    Returns:
        新建的Schema字典：`cmd`与`reason`必填，`profile`可省略，不允许其他键。
    """
    schema = run_command_schema(profile_id)
    properties = dict(schema["properties"])  # type: ignore[arg-type]
    properties["reason"] = {
        "type": "string",
        "minLength": 1,
        "maxLength": MAX_HOST_REASON_BYTES,
        "description": (
            "必填单行理由：为什么沙箱内的命令做不到（例如需要联网安装依赖），"
            "会在审批时展示给用户；最多500 UTF-8字节。"
        ),
    }
    return {**schema, "properties": properties, "required": ["cmd", "reason"]}


def decode_host_command(profile_id: str, arguments: dict[str, JsonValue]) -> HostCommandInput:
    """按严格合同解析沙箱外命令工具的参数；错误约定同`decode_run_command`。

    Args:
        profile_id: 工具绑定的Profile ID。
        arguments: 模型给出的工具参数。

    Returns:
        校验通过的参数模型；`profile`为`None`表示模型省略了它。

    Raises:
        pydantic.ValidationError: 参数不符合合同；原样抛出，供上层按白名单反馈给模型。
        ValueError: 参数无法序列化（`沙箱外命令参数无效`），或显式给出的Profile与工具绑定的
            不一致（`Command Profile不匹配`）。
    """
    try:
        checked = HostCommandInput.model_validate_json(
            json.dumps(arguments, ensure_ascii=False, allow_nan=False)
        )
    except ValidationError:
        raise
    except (ValueError, TypeError):
        raise ValueError("沙箱外命令参数无效") from None
    if checked.profile not in (None, profile_id):
        raise ValueError("Command Profile不匹配")
    return checked
