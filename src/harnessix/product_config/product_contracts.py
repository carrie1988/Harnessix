"""产品就绪合同：定义配置草案、写入收据与启动预检事实。"""

from __future__ import annotations

from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import AwareDatetime, Field, field_validator, model_validator

from harnessix.execution.contracts import canonical_digest
from harnessix.models.config import LOOPBACK_HOSTS, LoopbackProxyUrl, with_validated_base_url
from harnessix.product_config.action_contracts import ProductActionCapabilityReport
from harnessix.product_config.contracts import (
    ConfigurationDiagnosticReport,
    ProductConfigContract,
    ProviderKind,
    ThinkingMode,
    ThinkingProtocol,
)
from harnessix.product_config.profile_options import ThinkingBudgetTokens, ThinkingEffortOption
from harnessix.product_config.runtime_options import ServiceFailureRetries
from harnessix.tools.contracts import Revision

# 预检的两种用途：startup是启动Agent Server前的把关，doctor是用户主动运行的诊断。
PreflightMode = Literal["startup", "doctor"]
PreflightPlatform = Literal["posix", "windows"]
PreflightCategory = Literal[
    "config",
    "profile",
    "dependency",
    "secret",
    "workspace",
    "state",
    "platform",
    "tui",
    "git",
    "action",
]
# required的检查必须全部通过，报告才算就绪；advisory的检查不影响就绪结论。
PreflightRequirement = Literal["required", "advisory"]
PreflightStatus = Literal["passed", "failed", "skipped"]

_IDENTIFIER = r"^[a-z][a-z0-9_-]{0,63}$"
_SECRET_NAME = r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$"


def _single_line(value: str) -> str:
    if not value.strip() or "\x00" in value or "\r" in value or "\n" in value:
        raise ValueError("配置文本必须是非空单行")
    return value


class ConfigurationDraft(ProductConfigContract):
    """配置向导的非敏感最小输入；API Key值不属于该合同。"""

    spec_version: Literal["harnessix.configuration-draft/v1"] = "harnessix.configuration-draft/v1"
    provider_kind: ProviderKind
    provider_id: str = Field(default="primary", pattern=_IDENTIFIER)
    profile_id: str = Field(default="primary", pattern=_IDENTIFIER)
    base_url: str = Field(max_length=2048)
    model: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9_.:/-]+$")
    secret_name: str = Field(default="model-api-key", pattern=_SECRET_NAME)
    secret_version: str = Field(default="environment-v1", min_length=1, max_length=128)
    environment_variable: str = Field(default="MODEL_API_KEY", pattern=r"^[A-Z_][A-Z0-9_]{0,127}$")
    output_token_parameter: Literal["max_completion_tokens", "max_tokens"] | None = None
    # 思考协议与工具选择由向导按已求证端点预设或显式传入；未声明协议时不思考。
    thinking_protocol: ThinkingProtocol | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    omit_tool_choice: bool = Field(default=False, exclude_if=lambda value: value is False)
    thinking: ThinkingMode | None = Field(default=None, exclude_if=lambda value: value is None)
    context_window_tokens: int | None = Field(
        default=None, ge=8192, le=2_097_152, exclude_if=lambda value: value is None
    )
    # 用户显式声明这是自己部署的内网端点：允许明文HTTP并套用本地模型预设。
    self_hosted: bool = Field(default=False, exclude_if=lambda value: value is False)
    proxy_url: LoopbackProxyUrl = None
    service_failure_retries: ServiceFailureRetries = None
    # 思考强度与思考Token上限：未给出时由向导按已核实的端点与模型决定（ADR 0146）。
    thinking_effort: ThinkingEffortOption = None
    thinking_budget_tokens: ThinkingBudgetTokens = None

    @model_validator(mode="before")
    @classmethod
    def valid_base_url(cls, data: object) -> object:
        """校验并规范化base_url；是否接受内网明文地址取决于同一对象上的self_hosted。"""
        return with_validated_base_url(data, private_network_field="self_hosted")

    @field_validator("secret_version")
    @classmethod
    def valid_secret_version(cls, value: str) -> str:
        """凭据版本必须是非空的单行文本。"""
        return _single_line(value)

    @model_validator(mode="after")
    def valid_provider_options(self) -> Self:
        """Anthropic草案不带OpenAI专属选项；思考模式须有思考协议；本机与自托管端点不设代理。"""
        if self.provider_kind == "anthropic" and (
            self.output_token_parameter is not None
            or self.thinking_protocol is not None
            or self.omit_tool_choice
        ):
            raise ValueError("Anthropic配置草案不能包含OpenAI输出Token、思考协议或工具选择参数")
        if self.thinking not in (None, "off") and self.thinking_protocol is None:
            raise ValueError("配置草案的思考模式要求声明思考协议")
        local = self.self_hosted or urlsplit(self.base_url).hostname in LOOPBACK_HOSTS
        if self.proxy_url is not None and local:
            raise ValueError("本机和内网自托管端点直接连接，不经代理")
        return self


class ConfigurationWriteReceipt(ProductConfigContract):
    """配置文件原子创建或CAS替换的脱敏收据。"""

    spec_version: Literal["harnessix.configuration-write-receipt/v1"] = (
        "harnessix.configuration-write-receipt/v1"
    )
    operation: Literal["created", "replaced"]
    previous_source_sha256: Revision | None = None
    source_sha256: Revision
    config_sha256: Revision
    occurred_at: AwareDatetime
    receipt_sha256: Revision

    @model_validator(mode="after")
    def valid_receipt(self) -> Self:
        """新建没有旧文件摘要、替换一定有，且摘要与内容相符。"""
        if (self.operation == "created") != (
            self.previous_source_sha256 is None
        ) or self.receipt_sha256 != configuration_write_receipt_digest(self):
            raise ValueError("配置写入收据不一致")
        return self


def configuration_write_receipt_digest(receipt: ConfigurationWriteReceipt) -> str:
    """配置写入收据除`receipt_sha256`外全部内容的规范摘要。"""
    return canonical_digest(
        receipt.model_dump(mode="json", exclude={"receipt_sha256"}, warnings="error")
    )


class ProductPreflightCheck(ProductConfigContract):
    """一项不含原始异常或宿主路径的产品启动检查。"""

    check_id: str = Field(pattern=r"^product_[a-z0-9_]{1,119}$")
    category: PreflightCategory
    requirement: PreflightRequirement
    status: PreflightStatus
    code: str = Field(pattern=r"^[a-z][a-z0-9_]{1,127}$")
    remediation_id: str | None = Field(
        default=None,
        pattern=r"^[a-z][a-z0-9_]{1,127}$",
    )
    duration_ms: int = Field(ge=0, le=300_000)


class ProductPreflightReport(ProductConfigContract):
    """Preflight与Doctor共享的版本化、摘要绑定事实。"""

    spec_version: Literal["harnessix.product-preflight/v1"] = "harnessix.product-preflight/v1"
    mode: PreflightMode
    platform: PreflightPlatform
    workspace_fingerprint: Revision
    config_sha256: Revision | None = None
    selected_profile: str | None = Field(default=None, pattern=_IDENTIFIER)
    configuration: ConfigurationDiagnosticReport | None = None
    action_config_sha256: Revision | None = None
    actions: ProductActionCapabilityReport | None = None
    checks: tuple[ProductPreflightCheck, ...] = Field(min_length=1, max_length=64)
    ready: bool
    generated_at: AwareDatetime
    report_sha256: Revision

    @model_validator(mode="after")
    def valid_report(self) -> Self:
        """核对报告自洽：检查项、绑定关系、就绪结论与摘要。

        要求：检查按`check_id`排序且唯一；带配置诊断时配置摘要与所选Profile同诊断一致，
        不带时两者都为空；带Action能力报告时Action配置摘要与它一致；`ready`当且仅当有配置
        诊断、诊断就绪且全部required检查通过；摘要与内容相符。
        """
        check_ids = [item.check_id for item in self.checks]
        has_sorted_unique_checks = check_ids == sorted(check_ids) and len(set(check_ids)) == len(
            check_ids
        )
        if (
            not has_sorted_unique_checks
            or not _is_configuration_bound(self)
            or not _is_action_config_bound(self)
            or self.ready != _expected_ready(self)
            or self.report_sha256 != product_preflight_report_digest(self)
        ):
            raise ValueError("产品Preflight报告不一致")
        return self


def _is_configuration_bound(report: ProductPreflightReport) -> bool:
    """判断报告的配置摘要与所选Profile是否与它嵌入的配置诊断一致。

    带配置诊断时两者必须分别等于诊断里的配置摘要与所选Profile；不带时两者都必须为`None`。
    """
    configuration = report.configuration
    if configuration is None:
        return report.config_sha256 is None and report.selected_profile is None
    return (
        report.config_sha256 == configuration.config_sha256
        and report.selected_profile == configuration.selected_profile
    )


def _is_action_config_bound(report: ProductPreflightReport) -> bool:
    """判断Action配置摘要是否与嵌入的Action能力报告一致；没有能力报告时不要求。"""
    return report.actions is None or report.action_config_sha256 == report.actions.config_sha256


def _expected_ready(report: ProductPreflightReport) -> bool:
    """按报告内容推出的就绪结论：有配置诊断、诊断就绪，且每项`required`检查都通过。"""
    configuration = report.configuration
    return (
        configuration is not None
        and configuration.ready
        and all(item.status == "passed" for item in report.checks if item.requirement == "required")
    )


def product_preflight_report_digest(report: ProductPreflightReport) -> str:
    """预检报告除`report_sha256`外全部内容的规范摘要。"""
    return canonical_digest(
        report.model_dump(mode="json", exclude={"report_sha256"}, warnings="error")
    )
