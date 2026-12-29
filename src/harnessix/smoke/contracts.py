"""模型验收的配置与报告。"""

from typing import Literal, Self

from pydantic import ConfigDict, Field, field_validator, model_validator

from harnessix.domain.errors import FailureCategory
from harnessix.domain.models import ContractModel
from harnessix.models.config import ProviderKind, provider_kind_traits, validate_endpoint_url

# 验收场景：text 只要求原样输出固定内容；tool 要求读取一个文件并输出其内容；
# approval 要求写一个文件，写入前重新启动产品并批准。
Scenario = Literal["text", "tool", "approval"]
# 报告的结论。
SmokeReason = Literal[
    "passed",
    "network_not_enabled",
    "configuration_invalid",
    "runtime_failed",
    "check_failed",
    "internal_error",
    "cancelled",
]
# 模型来自配置，还是由调用方提供。
Execution = Literal["sdk_default", "injected"]
# 各场景需要的模型步骤数。
STEPS: dict[Scenario, int] = {"text": 1, "tool": 2, "approval": 2}
# 各场景需要的工具调用数。
TOOL_CALLS: dict[Scenario, int] = {"text": 0, "tool": 1, "approval": 1}


# 验收配置，由用户编写。凭据只写环境变量的名称。
class SmokeConfig(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # 配置的格式版本。
    spec_version: Literal["harnessix.model-smoke-config/v1"] = "harnessix.model-smoke-config/v1"
    # 模型服务使用的接口协议。
    provider: ProviderKind
    # 模型服务的地址。
    base_url: str = Field(max_length=2048)
    # 模型名称，原样传给服务。
    model: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9_.:/-]+$")
    # 保存密钥的环境变量的名称。
    api_key_env: str = Field(pattern=r"^[A-Z_][A-Z0-9_]{0,127}$")
    # 执行哪个场景。
    scenario: Scenario = "text"
    # 每次模型调用最多输出多少 Token。
    max_output_tokens: int = Field(default=128, ge=1, le=512)
    # 整个场景最多使用多少 Token。系统提示词与工具说明每次约占一万。
    max_tokens: int = Field(default=65_536, ge=1, le=65_536)
    # 整个场景的时限，单位是秒。
    timeout_seconds: float = Field(default=30, gt=0, le=60, allow_inf_nan=False)
    # OpenAI 兼容的服务使用的参数名；None 表示 `max_completion_tokens`。
    output_token_parameter: Literal["max_completion_tokens", "max_tokens"] | None = None

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        """只接受 HTTPS 或本机的地址。"""
        return validate_endpoint_url(value)

    @model_validator(mode="after")
    def validate_provider_option(self) -> Self:
        """其他协议没有 `output_token_parameter`。"""
        traits = provider_kind_traits(self.provider)
        if not traits.chat_completions and self.output_token_parameter is not None:
            raise ValueError(f"{traits.display_name} 不接受 Chat 专属参数")
        return self


# 模型服务失败的原因，只有本产品定义的错误码。
class ProviderFailure(ContractModel):
    # 错误码。
    code: str = Field(pattern=r"^[a-z0-9_]{1,128}$")
    # 稍后重试是否可能成功。
    retryable: bool


# 验收报告，只有枚举与计数，不含模型服务返回的内容。
class SmokeReport(ContractModel):
    # 报告的格式版本。
    spec_version: Literal["harnessix.model-smoke-report/v1"] = "harnessix.model-smoke-report/v1"
    # 配置中的接口协议；配置无效时为 None。
    provider: ProviderKind | None = None
    # 配置中的场景；配置无效时为 None。
    scenario: Scenario | None = None
    # 模型的来源。
    execution: Execution = "sdk_default"
    # 结论。
    reason: SmokeReason
    # 对话最后的状态；没有开始时为 None。
    turn_status: str | None = Field(default=None, pattern=r"^[a-z_]{1,64}$")
    # 对话失败的类别；没有失败时为 None。
    failure_category: FailureCategory | None = None
    # 模型服务失败的原因；与服务无关时为 None。
    provider_failure: ProviderFailure | None = None
    # 已经开始的模型步骤数；没有开始执行时为 None。
    attempts_started: int | None = Field(default=None, ge=0, strict=True)
    # 服务报告的输入 Token 合计；没有开始执行时为 None。
    known_input_tokens: int | None = Field(default=None, ge=0, strict=True)
    # 服务报告的输出 Token 合计；没有开始执行时为 None。
    known_output_tokens: int | None = Field(default=None, ge=0, strict=True)
    # 服务是否报告了输入与输出两项用量。
    usage_complete: bool = False
    # 工具调用数；没有开始执行时为 None。
    tool_calls: int | None = Field(default=None, ge=0, strict=True)
    # 最终回答与期望的内容完全一致。
    content_verified: bool = False
    # 重新启动后，原来的审批仍然有效，批准之前没有执行。
    approval_restart_verified: bool = False
    # 重新启动后，从头读到的记录与原来一致。
    replay_verified: bool = False

    @model_validator(mode="after")
    def validate_pass(self) -> Self:
        """结论为通过时，各项检查必须都成立。"""
        if self.reason == "passed" and not self.verified:
            raise ValueError("Smoke 通过必须满足全部场景检查")
        return self

    @property
    def verified(self) -> bool:
        """各项检查是否都成立。"""
        return (
            self.provider is not None
            and self.scenario is not None
            and self.turn_status == "completed"
            and self.attempts_started == STEPS[self.scenario]
            and self.tool_calls == TOOL_CALLS[self.scenario]
            and self.usage_complete
            and self.content_verified
            and self.replay_verified
            and (self.scenario != "approval" or self.approval_restart_verified)
        )
