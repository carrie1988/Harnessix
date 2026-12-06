"""固定Product Process Profile的模型工具合同：参数模型、参数Schema、参数解码、工具描述与Binding。

这里的内容决定模型看到的工具（名称、版本、说明与参数Schema）以及宿主签发的Binding；工具描述
进入工具指纹，改动说明文字即改变Binding。执行与输出发布在`process_action`。
"""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import ConfigDict, Field, JsonValue, ValidationError, field_validator

from harnessix.domain.models import ContractModel, EffectClass, RiskLevel, ToolDescriptor
from harnessix.execution.contracts import canonical_digest
from harnessix.product_actions.process_command import (
    PRODUCT_COMMAND_VERSION,
    OptionalProfileId,
    run_command_schema,
)
from harnessix.product_actions.process_profile import process_executor_id, process_tool_name
from harnessix.product_config.action_contracts import ProductProcessProfile, SelectorPolicy
from harnessix.thread.approvals import tool_fingerprint
from harnessix.trusted_actions.contracts import TrustedToolBinding, build_trusted_tool_binding

# 固定检查工具（run_profile）的合同版本，写入工具描述的version；参数形态变化时升版本。
PRODUCT_PROCESS_VERSION = "harnessix.product-process/v2"
# 测试选择器里不允许出现的字符：Shell元字符、换行与NUL。
_SHELL_OPERATOR = re.compile(r"[;&|`$<>\r\n\x00]")
# 以Windows盘符（一个英文字母加冒号，例如`C:`）开头的选择器会被当作绝对路径，一律拒绝。
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")
# 测试选择器的UTF-8长度上限：单个 512 字节，一次调用的全部选择器合计 8192 字节。
_MAX_SELECTOR_BYTES = 512
# 一次调用全部选择器UTF-8字节数之和的上限：8192 字节。
_MAX_SELECTORS_TOTAL_BYTES = 8192


# 固定检查工具（`run_profile`类）的参数合同：模型只能选择要跑的测试目标。
# 由`decode_run_profile`从模型给出的JSON参数严格解码；`process_action`把`selectors`依次追加
# 到Profile固定的程序与参数之后。类文档字符串已存在，按规则不改动。
class RunProfileInput(ContractModel):
    """模型只能提供有界测试选择器，不能提供程序或环境；Profile由工具名绑定，传入时必须等于固定值。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # 可省略的Profile ID；`None`表示模型没有传（序列化时省略），传入时必须等于工具绑定的
    # Profile ID，由`decode_run_profile`核对。
    profile: OptionalProfileId = None
    # 测试选择器，最多 32 个；空元组（默认）表示只运行Profile固定的检查。每个选择器的约束见
    # `safe_selectors`。
    selectors: tuple[str, ...] = Field(default=(), max_length=32)

    @field_validator("selectors")
    @classmethod
    def safe_selectors(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        """每个选择器都是受限的相对测试目标，不能被解释成选项、绝对路径或Shell语法。

        要求：非空且首尾无空白；单个不超过512字节、合计不超过8192字节；不以`-`、`/`、`\\`
        或盘符开头；不含Shell元字符；`::`之前的路径部分没有`..`段。

        拒绝时抛出`ValueError`：元素不是`str`时消息`Process选择器类型无效`，无法按UTF-8编码时
        `Process选择器编码无效`，其余不合格时`Process选择器超出安全边界`。消息都不含选择器内容。
        """
        # 已检查过的选择器UTF-8字节数之和，超过`_MAX_SELECTORS_TOTAL_BYTES`即拒绝。
        total = 0
        for value in values:
            if type(value) is not str:
                raise ValueError("Process选择器类型无效")
            try:
                size = len(value.encode("utf-8"))
            except UnicodeError:
                raise ValueError("Process选择器编码无效") from None
            total += size
            if total > _MAX_SELECTORS_TOTAL_BYTES or not _is_bounded_selector(value, size):
                raise ValueError("Process选择器超出安全边界")
        return values


def _is_bounded_selector(value: str, size: int) -> bool:
    """判断一个测试选择器是否是受限的相对测试目标（`size`是它的UTF-8字节数）。

    要求：非空且首尾没有空白；不超过`_MAX_SELECTOR_BYTES`；不以`-`（会被当成选项）、`/`或`\\`
    （绝对路径）开头，也不以盘符开头；不含Shell元字符、换行与NUL；`::`之前的路径部分没有`..`段
    （不能指向工作区之外）。

    Args:
        value: 一个测试选择器，例如`tests/test_a.py::test_b`。
        size: `value`按UTF-8编码后的字节数，由调用方算好传入。

    Returns:
        全部要求都满足时返回真，否则返回假。
    """
    # `..`段只在`::`之前的文件路径部分检查；其余检查作用于整个选择器。
    path = value.split("::", 1)[0]
    segments = re.split(r"[/\\]", path)
    return (
        bool(value)
        and value == value.strip()
        and size <= _MAX_SELECTOR_BYTES
        and not value.startswith(("-", "/", "\\"))
        and _WINDOWS_DRIVE.match(value) is None
        and _SHELL_OPERATOR.search(value) is None
        and ".." not in segments
    )


def run_profile_schema(
    profile_id: str,
    selector_policy: Literal["none", "bounded_test_selector"] = "bounded_test_selector",
) -> dict[str, JsonValue]:
    """生成固定检查工具展示给模型的参数JSON Schema，声明可省略的Profile与实际选择器策略。

    不自动补全模型参数：省略的`profile`与`selectors`在解码时按默认值处理。Schema里选择器的
    `maxLength`按字符计，只是提示；字节上限由`RunProfileInput.safe_selectors`校验。

    Args:
        profile_id: 工具绑定的Profile ID，写进`profile`属性的`const`。
        selector_policy: `none`表示不接受选择器（`maxItems`为 0）；`bounded_test_selector`
            表示最多 32 个有界相对测试选择器。

    Returns:
        新建的Schema字典：没有必填键，不允许其他键。
    """
    return {
        "type": "object",
        "properties": {
            "profile": {
                "type": "string",
                "const": profile_id,
                "description": f'可省略：工具名已确定Profile；传入时必须等于固定值"{profile_id}"。',
            },
            "selectors": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 512},
                "maxItems": 0 if selector_policy == "none" else 32,
                "default": [],
                "description": (
                    "可省略或传入空数组；此Profile不接受测试选择器。"
                    if selector_policy == "none"
                    else "可省略或传入空数组以执行固定检查；非空时仅接受有界相对测试选择器。"
                ),
            },
        },
        "required": [],
        "additionalProperties": False,
    }


def decode_run_profile(
    profile_id: str,
    selector_policy: SelectorPolicy,
    arguments: dict[str, JsonValue],
) -> RunProfileInput:
    """按严格合同解析固定检查工具的参数，并核对Profile与选择器策略。

    Args:
        profile_id: 工具绑定的Profile ID。
        selector_policy: Profile的选择器策略；本函数只接受`none`与`bounded_test_selector`
            （`shell_command`走`decode_run_command`）。
        arguments: 模型给出的工具参数。

    Returns:
        校验通过的参数模型；`profile`为`None`表示模型省略了它，`selectors`为空元组表示只运行
        固定检查。

    Raises:
        ValueError: 策略不是`none`或`bounded_test_selector`，参数不符合合同，显式给出的Profile
            不是工具绑定的那个，或策略为`none`时给了选择器。消息不含参数值。
    """
    if selector_policy not in {"none", "bounded_test_selector"}:
        raise ValueError("Process Profile选择器策略无效")
    try:
        checked = RunProfileInput.model_validate_json(
            json.dumps(arguments, ensure_ascii=False, allow_nan=False)
        )
    except (ValidationError, ValueError, TypeError):
        raise ValueError("Process Profile参数无效") from None
    if checked.profile not in (None, profile_id) or (
        selector_policy == "none" and checked.selectors
    ):
        raise ValueError("Process Profile或选择器策略不匹配")
    return checked


def process_profile_descriptor(profile: ProductProcessProfile) -> ToolDescriptor:
    """由容器Profile确定性地生成展示给模型的工具描述（名称、版本、说明、参数Schema与风险属性）。

    两类工具都按“非幂等写、高风险、需审批、可对账、不可并行”声明。描述进入工具指纹与Binding：
    改动说明文字即改变Binding。

    Args:
        profile: 已固定的Process Profile；`selector_policy`为`shell_command`时生成通用命令工具，
            否则生成固定检查工具。

    Returns:
        新建的工具描述。版本是合同版本加`:`再加Profile摘要的前 24 个十六进制字符，Profile
        任何内容变化都会得到新版本。
    """
    if profile.selector_policy == "shell_command":
        return ToolDescriptor(
            name=process_tool_name(profile.profile_id, profile.selector_policy),
            version=f"{PRODUCT_COMMAND_VERSION}:{profile.profile_sha256[:24]}",
            description=_shell_command_description(profile),
            input_schema=run_command_schema(profile.profile_id),
            effect_class=EffectClass.NON_IDEMPOTENT_WRITE,
            risk_level=RiskLevel.HIGH,
            requires_idempotency=True,
            requires_approval=True,
            supports_reconciliation=True,
            supports_parallel_calls=False,
        )
    return ToolDescriptor(
        name=process_tool_name(profile.profile_id),
        version=f"{PRODUCT_PROCESS_VERSION}:{profile.profile_sha256[:24]}",
        description=(
            f"在固定无网络只读容器中运行“{profile.description}”（{profile.profile_id} "
            f'{profile.version}）；"profile"可省略（工具名已确定，传入时须为'
            f'"{profile.profile_id}"）；selectors可省略或为空数组。'
            + (
                "此Profile不接受非空选择器。"
                if profile.selector_policy == "none"
                else "非空选择器仅允许受限相对测试目标。"
            )
            + "宿主冻结程序、镜像、资源、环境和Secret。"
            "失败先看diagnostic_preview；完整时不重读日志Artifact。"
        ),
        input_schema=run_profile_schema(profile.profile_id, profile.selector_policy),
        effect_class=EffectClass.NON_IDEMPOTENT_WRITE,
        risk_level=RiskLevel.HIGH,
        requires_idempotency=True,
        requires_approval=True,
        supports_reconciliation=True,
        supports_parallel_calls=False,
    )


def _shell_command_description(profile: ProductProcessProfile) -> str:
    """通用命令Profile的工具说明（发给模型的文字）：固定开头，再按Profile的设置追加四段可选说明。

    四段可选说明依次是：持久依赖目录、容器内工作区路径、一次性可写快照、预设环境变量名；
    结尾固定提示先看`diagnostic_preview`。

    Args:
        profile: 选择器策略为`shell_command`的Process Profile。

    Returns:
        拼接好的单行中文工具说明；只列环境变量名，不含变量值。
    """
    return (
        f"在固定无网络只读容器中执行Shell命令“{profile.description}”（{profile.profile_id} "
        f'{profile.version}）；必填"cmd"，"profile"可省略（工具名已确定，'
        f'传入时须为"{profile.profile_id}"）。cmd必须非空白，允许管道、重定向和多行，'
        "不含NUL且最多16384 UTF-8字节。"
        "宿主冻结Shell、镜像、工作目录、资源、环境和Secret。"
        + (
            "任务依赖目录/harnessix/deps可读写并跨命令保留；源码仍只读。"
            if profile.persistent_dependencies
            else ""
        )
        + (
            f"工作区源码挂载在容器内{profile.workspace_path}，命令从该目录开始。"
            if profile.workspace_path is not None
            else ""
        )
        + (
            "每次命令使用工作区的一次性可写快照：可写入构建产物和临时文件，"
            "命令结束后全部丢弃，修改源码仍须用补丁工具。"
            if profile.workspace_mode == "snapshot"
            else ""
        )
        + (
            "预设环境变量：" + "、".join(name for name, _ in profile.environment) + "。"
            if profile.environment
            else ""
        )
        + "失败先看diagnostic_preview；完整时不重读日志Artifact。"
    )


def product_process_binding(profile: ProductProcessProfile) -> TrustedToolBinding:
    """从固定Profile构造稳定Binding，供运行时和无状态Doctor共同复用。

    Args:
        profile: 已固定的Process Profile。

    Returns:
        产品命名空间（来源`builtin`、来源标识`harnessix.product`）下的Trusted Tool Binding：
        工具指纹与输入Schema摘要取自`process_profile_descriptor`的结果，恢复方式是
        `durable_ledger`，执行器标识取自`process_executor_id`。同一Profile总是得到同一Binding。
    """

    descriptor = process_profile_descriptor(profile)
    return build_trusted_tool_binding(
        source="builtin",
        source_id="harnessix.product",
        tool=descriptor.name,
        tool_version=descriptor.version,
        tool_fingerprint=tool_fingerprint(descriptor),
        input_schema_sha256=canonical_digest(descriptor.input_schema),
        effect_class=descriptor.effect_class,
        risk_level=descriptor.risk_level,
        recovery_mode="durable_ledger",
        executor_id=process_executor_id(profile),
    )
