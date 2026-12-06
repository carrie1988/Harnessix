"""真实Provider受控验证：定义版本化数据合同及其跨字段一致性校验。"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import ConfigDict, Field, field_validator, model_validator

from harnessix.domain.errors import FailureCategory
from harnessix.domain.models import ContractModel
from harnessix.models.config import (
    ChatCapabilities,
    ModelHTTPConfig,
    ProviderKind,
    provider_kind_traits,
)
from harnessix.models.contracts import ResponseFailed
from harnessix.thread.models import Budget, TurnStatusV18

# 验收场景：text只要求模型原样输出固定标记；tool要求调用一次内存工具并输出它返回的标记；
# approval在tool之上要求先审批，并验证重新打开Session库后能提交审批并继续。
Scenario = Literal["text", "tool", "approval"]
# Provider的来源：内置实现，或宿主注入的工厂。
Execution = Literal["sdk_default", "injected"]
# 报告的结论。passed之外的每一项都指明停在哪一步：未允许网络、配置无效、缺少Provider依赖、
# Turn没有正常完成（runtime_failed）、Turn完成但检查项不符（check_failed）、内部错误、被中断。
SmokeReason = Literal[
    "passed",
    "network_not_enabled",
    "configuration_invalid",
    "dependency_missing",
    "runtime_failed",
    "check_failed",
    "internal_error",
    "cancelled",
]


# `harnessix model-smoke --config`读取的验收配置，由用户编写，交给run_smoke使用。
# 采用strict模式：字段不做类型转换。凭据只以环境变量名出现（api_key_env），值不进入配置。
# 各上限固定收紧：单次输出最多512 Token、Turn最多8192 Token、期限最多60秒。
# 校验器保证：base_url通过端点URL校验；不是Chat Completions协议的配置（例如Anthropic）不带Chat
# 专属参数。
class SmokeConfig(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # 配置合同版本，固定为 `harnessix.model-smoke-config/v1`。
    spec_version: Literal["harnessix.model-smoke-config/v1"] = "harnessix.model-smoke-config/v1"
    # 受验的 Provider 协议种类，取值见 `models.config.ProviderKind`。
    provider: ProviderKind
    # Provider 的基础端点 URL，至多 2048 个字符，规则见 `validate_url`。
    base_url: str = Field(max_length=2048)
    # 请求的模型标识，1～256 个字符，只含字母、数字与 `_.:/-`。
    model: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9_.:/-]+$")
    # 存放 API Key 的环境变量名（大写标识符，至多 128 个字符）；配置里只有名字，没有凭据值。
    api_key_env: str = Field(pattern=r"^[A-Z_][A-Z0-9_]{0,127}$")
    # 固定验收场景，默认 `text`。
    scenario: Scenario = "text"
    # 每次 Provider 请求的输出上限，单位是 Provider 计量的 Token，1～512，默认 128。
    max_output_tokens: int = Field(default=128, ge=1, le=512)
    # Turn 的 Token 预算（`Budget.max_tokens`），1～8192，默认 8192：按已记账的输入加输出 Token
    # 检查；发送前按字节保守估算输入，2048 放不下工具场景的第二次请求。
    max_tokens: int = Field(default=8192, ge=1, le=8192)
    # Provider 请求总期限与 Turn 时限，单位秒，大于 0 且不超过 60，默认 30。
    timeout_seconds: float = Field(default=30, gt=0, le=60, allow_inf_nan=False)
    # OpenAI 兼容平台使用的输出上限参数名；None 时用 `max_completion_tokens`。不是 Chat Completions
    # 协议的配置（例如 Anthropic）不得设置。
    output_token_parameter: Literal["max_completion_tokens", "max_tokens"] | None = None

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        """复用`ModelHTTPConfig.validate_url`：只接受HTTPS或本机回环HTTP的端点。"""
        return ModelHTTPConfig.validate_url(value)

    @model_validator(mode="after")
    def validate_provider_option(self) -> Self:
        """`output_token_parameter`是Chat Completions专属参数，其他协议的配置不得携带。"""
        traits = provider_kind_traits(self.provider)
        if not traits.chat_completions and self.output_token_parameter is not None:
            raise ValueError(f"{traits.display_name} 不接受 Chat 专属参数")
        return self

    def provider_config(self) -> ModelHTTPConfig:
        """转成对应Provider的运行配置。

        验收只发一次尝试、不重试；只有非text场景声明工具调用能力，且不并行；请求、响应、
        帧与分块数的上限按验收场景固定。Chat Completions协议未指定输出Token参数时用
        `max_completion_tokens`；其他协议只有共用的连接字段。

        固定值：单次读写期限取 `timeout_seconds` 与 10 秒中较小者；请求体至多 64 KiB，响应至多
        512 KiB，单帧至多 64 KiB，流分块至多 2048 个。

        Returns:
            `provider` 这种协议自己的配置类的实例（`ProviderKindTraits.config_model`）：
            `openai_chat` 为 `OpenAIChatConfig`，`anthropic` 为 `AnthropicConfig`。
        """
        common = ModelHTTPConfig(
            base_url=self.base_url,
            model=self.model,
            api_key_env=self.api_key_env,
            capabilities=ChatCapabilities(
                tool_calls=self.scenario != "text", parallel_tool_calls=False
            ),
            max_output_tokens=self.max_output_tokens,
            max_attempts=1,
            retry_delay_seconds=0,
            timeout_seconds=self.timeout_seconds,
            io_timeout_seconds=min(10, self.timeout_seconds),
            max_request_bytes=65536,
            max_response_bytes=524288,
            max_frame_bytes=65536,
            max_chunks=2048,
        ).model_dump()
        traits = provider_kind_traits(self.provider)
        if traits.chat_completions:
            common["output_token_parameter"] = (
                self.output_token_parameter or "max_completion_tokens"
            )
        return traits.config_model(**common)

    def budget(self) -> Budget:
        """本场景的Turn预算：text一步，tool与approval两步，每步至多一次工具调用。

        Returns:
            Turn 预算：步数 1 或 2；Token 预算取 `max_tokens`；时限取 `timeout_seconds`；单步输出
            至多 8192 个字符；每步至多 1 次工具调用。
        """
        return Budget(
            max_steps=1 if self.scenario == "text" else 2,
            max_tokens=self.max_tokens,
            timeout_seconds=self.timeout_seconds,
            max_output_chars=8192,
            max_tool_calls_per_step=1,
        )


class SmokeReport(ContractModel):
    """仅输出固定枚举与计数，不接受供应商任意字符串。"""

    # 报告合同版本，固定为 `harnessix.model-smoke-report/v1`。
    spec_version: Literal["harnessix.model-smoke-report/v1"] = "harnessix.model-smoke-report/v1"
    # 已进入场景时的 Provider 协议族；配置读取或校验之前就结束时为 None。
    provider: ProviderKind | None = None
    # 已进入场景时的验收场景；同上，未进入时为 None。
    scenario: Scenario | None = None
    # Provider 来源：`sdk_default`（内置工厂）或 `injected`（宿主注入的工厂，不证明离线）。
    execution: Execution = "sdk_default"
    # 结论，取值见 `SmokeReason`。
    reason: SmokeReason
    # 最终读到的 Turn 状态（固定用 v18 状态集，保持 v1 Schema 稳定）；没有 Turn 时为 None。
    turn_status: TurnStatusV18 | None = None
    # Agent 记录的结构化失败类别；没有失败时为 None。
    failure_category: FailureCategory | None = None
    # Provider 的闭集失败码与是否可重试；没有 Provider 失败时为 None。
    provider_failure: ResponseFailed | None = None
    # 已持久化的模型尝试意图数，不证明网络已到达或已计费；没有 Turn 时为 None。
    attempts_started: int | None = Field(default=None, ge=0, strict=True)
    # 已知输入用量下界，单位是 Provider 报告的 Token 数；未知时为 None。
    known_input_tokens: int | None = Field(default=None, ge=0, strict=True)
    # 已知输出用量下界，单位是 Provider 报告的 Token 数；未知时为 None。
    known_output_tokens: int | None = Field(default=None, ge=0, strict=True)
    # 本 Turn 的用量是否完整；为 True 时上面两个计数才是完整用量。
    usage_complete: bool = False
    # 内存工具实际执行的次数；没有进入执行时为 None。
    tool_calls: int | None = Field(default=None, ge=0, strict=True)
    # 最终回答是否精确等于期望的随机标记。
    content_verified: bool = False
    # approval 场景：关闭并重开 Session 库后按原审批指纹批准并继续的前置检查是否都成立。
    approval_restart_verified: bool = False
    # 事件 Replay 的结果是否与持久快照一致。
    replay_verified: bool = False

    @model_validator(mode="after")
    def validate_pass(self) -> Self:
        """`reason`为`passed`时，本场景的全部检查项必须同时成立，否则校验失败。"""
        if self.reason == "passed" and not _is_fully_verified(self):
            raise ValueError("Smoke 通过必须满足全部场景检查")
        return self


def count_expected_attempts(scenario: Scenario | None) -> int:
    """返回场景应发起的模型尝试次数。

    `text`场景为 1 次；`tool`与`approval`场景为 2 次：第 1 次调用工具，第 2 次给出回答。

    Args:
        scenario: 验收场景；None 按非 `text` 场景处理。

    Returns:
        1 或 2。
    """
    return 1 if scenario == "text" else 2


def count_expected_tool_calls(scenario: Scenario | None) -> int:
    """返回场景应执行的工具调用次数：`text`场景为 0 次，`tool`与`approval`场景恰好 1 次。

    Args:
        scenario: 验收场景；None 按非 `text` 场景处理。

    Returns:
        0 或 1。
    """
    return 0 if scenario == "text" else 1


def _is_fully_verified(report: SmokeReport) -> bool:
    """判断报告是否满足本场景的全部检查项；四组检查按顺序求值，任一组不满足即返回False。

    Args:
        report: 待判断的报告。

    Returns:
        全部满足时为 True，否则为 False。
    """
    return (
        _has_run_identity(report)
        and _is_turn_completed_cleanly(report)
        and _has_verified_observations(report)
        and _has_expected_counts(report)
    )


def _has_run_identity(report: SmokeReport) -> bool:
    """判断报告是否标明了验收的Provider与场景。

    Args:
        report: 待判断的报告。

    Returns:
        两项都不为 None 时为 True，否则为 False。
    """
    return report.provider is not None and report.scenario is not None


def _is_turn_completed_cleanly(report: SmokeReport) -> bool:
    """判断Turn是否正常完成，且报告没有记录失败类别或Provider失败。

    Args:
        report: 待判断的报告。

    Returns:
        Turn 状态为 `completed` 且两种失败都为 None 时为 True，否则为 False。
    """
    return (
        report.turn_status == TurnStatusV18.COMPLETED
        and report.failure_category is None
        and report.provider_failure is None
    )


def _has_verified_observations(report: SmokeReport) -> bool:
    """判断用量是否完整、输入与输出Token是否都已知，以及回答内容与事件重放是否都已核对。

    Args:
        report: 待判断的报告。

    Returns:
        五项都成立时为 True，否则为 False。
    """
    return (
        report.usage_complete
        and report.content_verified
        and report.replay_verified
        and report.known_input_tokens is not None
        and report.known_output_tokens is not None
    )


def _has_expected_counts(report: SmokeReport) -> bool:
    """判断模型尝试次数与工具调用次数是否符合场景；`approval`场景还要求审批恢复已验证。

    Args:
        report: 待判断的报告。

    Returns:
        次数都符合（`approval` 场景另需审批恢复已验证）时为 True，否则为 False。
    """
    return (
        report.attempts_started == count_expected_attempts(report.scenario)
        and report.tool_calls == count_expected_tool_calls(report.scenario)
        and (report.scenario != "approval" or report.approval_restart_verified)
    )
