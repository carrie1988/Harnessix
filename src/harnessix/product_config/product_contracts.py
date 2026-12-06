"""产品就绪合同：定义配置草案、写入收据与启动预检事实。"""

from __future__ import annotations

from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import AwareDatetime, Field, field_validator, model_validator

from harnessix.execution.contracts import canonical_digest
from harnessix.models.config import (
    LOOPBACK_HOSTS,
    LoopbackProxyUrl,
    ProviderKind,
    provider_kind_traits,
    with_validated_base_url,
)
from harnessix.product_config.action_contracts import ProductActionCapabilityReport
from harnessix.product_config.contracts import (
    ConfigurationDiagnosticReport,
    ProductConfigContract,
    ThinkingMode,
    ThinkingProtocol,
)
from harnessix.product_config.profile_options import ThinkingBudgetTokens, ThinkingEffortOption
from harnessix.product_config.runtime_options import ServiceFailureRetries
from harnessix.tools.contracts import Revision

# 预检的两种用途：startup是启动Agent Server前的把关，doctor是用户主动运行的诊断。
PreflightMode = Literal["startup", "doctor"]
# 预检运行的宿主平台：`posix`是macOS与Linux，`windows`是Windows
# （由`preflight.support.native_platform`归一化）。
PreflightPlatform = Literal["posix", "windows"]
# 一项预检检查所属的类别，按检查对象划分：配置文件与配置诊断、Profile、可选依赖、凭据、Workspace、
# 产品状态目录、平台读取端口、终端界面、Git、Trusted Action。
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
# 一项预检检查的结论：`passed`通过，`failed`未通过；`skipped`表示没有执行，原因是前置检查失败，
# 或者建议项的对象不存在（例如没有配置Git、非必需的终端界面依赖未安装）。
PreflightStatus = Literal["passed", "failed", "skipped"]

# Provider与Profile标识的格式，与`contracts._IDENTIFIER`相同：小写字母开头，共 1 到 64 个字符。
_IDENTIFIER = r"^[a-z][a-z0-9_-]{0,63}$"
# 凭据名称的格式，与`contracts._SECRET_NAME`相同：字母开头，共 1 到 128 个字符。
_SECRET_NAME = r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$"


def _single_line(value: str) -> str:
    """确认一段文本是非空的单行文本，原样返回。

    Args:
        value: 待检查的文本。

    Returns:
        原样的`value`。

    Raises:
        ValueError: `value`只含空白，或含有NUL、回车、换行字符；消息为“配置文本必须是非空单行”。
    """
    if not value.strip() or "\x00" in value or "\r" in value or "\n" in value:
        raise ValueError("配置文本必须是非空单行")
    return value


class ConfigurationDraft(ProductConfigContract):
    """配置向导的非敏感最小输入；API Key值不属于该合同。"""

    # 合同版本标识，固定为`harnessix.configuration-draft/v1`。
    spec_version: Literal["harnessix.configuration-draft/v1"] = "harnessix.configuration-draft/v1"
    provider_kind: ProviderKind  # 端点的协议种类，写入`ProviderDefinition.kind`
    provider_id: str = Field(default="primary", pattern=_IDENTIFIER)  # 生成的Provider标识
    profile_id: str = Field(default="primary", pattern=_IDENTIFIER)  # 生成的Profile标识
    # 端点地址，最长 2048 个字符；校验与规范化见`valid_base_url`。
    base_url: str = Field(max_length=2048)
    # 发给端点的模型名，1 到 256 个字符，只含字母、数字与`_.:/-`。
    model: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9_.:/-]+$")
    # 生成的凭据引用的名称。
    secret_name: str = Field(default="model-api-key", pattern=_SECRET_NAME)
    # 生成的凭据引用的版本，1 到 128 个字符的非空单行文本。
    secret_version: str = Field(default="environment-v1", min_length=1, max_length=128)
    # 运行时读取API Key的环境变量名，默认`MODEL_API_KEY`；配置文件只保存变量名，不保存值。
    environment_variable: str = Field(default="MODEL_API_KEY", pattern=r"^[A-Z_][A-Z0-9_]{0,127}$")
    # OpenAI Chat请求里承载输出上限的参数名；None表示不指定。不是Chat Completions协议的草案
    # （例如Anthropic）必须为None。
    output_token_parameter: Literal["max_completion_tokens", "max_tokens"] | None = None
    # 思考协议与工具选择由向导按已求证端点预设或显式传入；未声明协议时不思考。
    thinking_protocol: ThinkingProtocol | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # 为真时不发送`tool_choice`；含义同`ProviderDefinition.omit_tool_choice`。
    omit_tool_choice: bool = Field(default=False, exclude_if=lambda value: value is False)
    # 思考模式；None表示由向导决定。设为`tool_steps`或`every_step`时必须声明思考协议。
    thinking: ThinkingMode | None = Field(default=None, exclude_if=lambda value: value is None)
    # 模型上下文窗口，单位是模型的真实Token，8192 到 2097152；None表示未声明。
    context_window_tokens: int | None = Field(
        default=None, ge=8192, le=2_097_152, exclude_if=lambda value: value is None
    )
    # 用户显式声明这是自己部署的内网端点：允许明文HTTP并套用本地模型预设。
    self_hosted: bool = Field(default=False, exclude_if=lambda value: value is False)
    # 显式的本机回环HTTP代理；本机回环端点与自托管端点不得设置。None表示按进程环境选择代理。
    proxy_url: LoopbackProxyUrl = None
    # 服务失败后最多自动重试的次数，0 到 20；None表示沿用默认（见`runtime_options`）。
    service_failure_retries: ServiceFailureRetries = None
    # 思考强度与思考Token上限：未给出时由向导按已核实的端点与模型决定（ADR 0146）。
    thinking_effort: ThinkingEffortOption = None  # 思考强度档位`low`/`medium`/`high`
    thinking_budget_tokens: ThinkingBudgetTokens = None  # 思考Token上限，256 到 262144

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
        """校验三条：非Chat协议不带OpenAI专属选项；思考模式须有思考协议；本机与自托管端点不设代理。"""
        traits = provider_kind_traits(self.provider_kind)
        if not traits.chat_completions and (
            self.output_token_parameter is not None
            or self.thinking_protocol is not None
            or self.omit_tool_choice
        ):
            raise ValueError(
                f"{traits.display_name}配置草案不能包含OpenAI输出Token、思考协议或工具选择参数"
            )
        if self.thinking not in (None, "off") and self.thinking_protocol is None:
            raise ValueError("配置草案的思考模式要求声明思考协议")
        local = self.self_hosted or urlsplit(self.base_url).hostname in LOOPBACK_HOSTS
        if self.proxy_url is not None and local:
            raise ValueError("本机和内网自托管端点直接连接，不经代理")
        return self


class ConfigurationWriteReceipt(ProductConfigContract):
    """配置文件原子创建或CAS替换的脱敏收据。"""

    # 合同版本标识，固定为`harnessix.configuration-write-receipt/v1`。
    spec_version: Literal["harnessix.configuration-write-receipt/v1"] = (
        "harnessix.configuration-write-receipt/v1"
    )
    # `created`表示新建了原本不存在的配置文件，`replaced`表示比对旧摘要后替换了已有文件。
    operation: Literal["created", "replaced"]
    # 被替换的旧文件字节的SHA-256；`created`时为None，`replaced`时必有。
    previous_source_sha256: Revision | None = None
    source_sha256: Revision  # 新写入的文件字节的SHA-256
    config_sha256: Revision  # 新配置内容的规范摘要（`contracts.product_config_digest`）
    occurred_at: AwareDatetime  # 写入完成的时间（带时区）
    receipt_sha256: Revision  # 除本字段外全部内容的规范摘要

    @model_validator(mode="after")
    def valid_receipt(self) -> Self:
        """新建没有旧文件摘要、替换一定有，且摘要与内容相符。"""
        if (self.operation == "created") != (
            self.previous_source_sha256 is None
        ) or self.receipt_sha256 != configuration_write_receipt_digest(self):
            raise ValueError("配置写入收据不一致")
        return self


def configuration_write_receipt_digest(receipt: ConfigurationWriteReceipt) -> str:
    """计算配置写入收据除`receipt_sha256`外全部内容的规范摘要。

    Args:
        receipt: 写入收据；可以是`model_construct`构造、尚未校验的候选对象。

    Returns:
        64 个小写十六进制字符的SHA-256摘要。
    """
    return canonical_digest(
        receipt.model_dump(mode="json", exclude={"receipt_sha256"}, warnings="error")
    )


class ProductPreflightCheck(ProductConfigContract):
    """一项不含原始异常或宿主路径的产品启动检查。"""

    # 检查的稳定标识，以`product_`开头，例如`product_workspace_binding`；报告按它排序。
    check_id: str = Field(pattern=r"^product_[a-z0-9_]{1,119}$")
    category: PreflightCategory  # 检查所属的类别
    requirement: PreflightRequirement  # 检查是否影响就绪结论
    status: PreflightStatus  # 检查结论
    # 结果的稳定原因码（例如`product_workspace_ready`或失败时的错误码），不含异常原文或路径。
    code: str = Field(pattern=r"^[a-z][a-z0-9_]{1,127}$")
    # 修复建议的标识（例如`set_environment_secret`）；None表示没有修复建议。
    remediation_id: str | None = Field(
        default=None,
        pattern=r"^[a-z][a-z0-9_]{1,127}$",
    )
    # 检查耗时，单位是毫秒，0 到 300000；时钟出错时记 0（`preflight.support.PreflightRecorder`）。
    duration_ms: int = Field(ge=0, le=300_000)


class ProductPreflightReport(ProductConfigContract):
    """Preflight与Doctor共享的版本化、摘要绑定事实。"""

    # 合同版本标识，固定为`harnessix.product-preflight/v1`。
    spec_version: Literal["harnessix.product-preflight/v1"] = "harnessix.product-preflight/v1"
    mode: PreflightMode  # 预检的用途
    platform: PreflightPlatform  # 运行预检的宿主平台
    # Workspace绝对路径（大小写按平台规范化）加域分隔前缀后的SHA-256，报告不暴露宿主路径。
    workspace_fingerprint: Revision
    # 配置诊断里的`config_sha256`；没有配置诊断时为None。
    config_sha256: Revision | None = None
    # 配置诊断里的`selected_profile`；没有配置诊断时为None。
    selected_profile: str | None = Field(default=None, pattern=_IDENTIFIER)
    # 配置诊断报告；配置无法读取或解析、Profile无法选择、或诊断出现内部错误时为None，
    # 此时报告不就绪。
    configuration: ConfigurationDiagnosticReport | None = None
    # 已加载的Action配置快照的摘要；没有Action配置时为None。
    action_config_sha256: Revision | None = None
    # Action能力报告；没有时为None。
    actions: ProductActionCapabilityReport | None = None
    # 各项检查结果，1 到 64 项，按`check_id`升序且不重复。
    checks: tuple[ProductPreflightCheck, ...] = Field(min_length=1, max_length=64)
    ready: bool  # 就绪结论，条件见`valid_report`
    generated_at: AwareDatetime  # 生成报告的时间（带时区，UTC）
    report_sha256: Revision  # 除本字段外全部内容的规范摘要（`product_preflight_report_digest`）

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

    Args:
        report: 待核对的预检报告。

    Returns:
        绑定关系成立时为真。
    """
    configuration = report.configuration
    if configuration is None:
        return report.config_sha256 is None and report.selected_profile is None
    return (
        report.config_sha256 == configuration.config_sha256
        and report.selected_profile == configuration.selected_profile
    )


def _is_action_config_bound(report: ProductPreflightReport) -> bool:
    """判断Action配置摘要是否与嵌入的Action能力报告一致；没有能力报告时不要求。

    Args:
        report: 待核对的预检报告。

    Returns:
        没有Action能力报告，或`action_config_sha256`等于能力报告的`config_sha256`时为真。
    """
    return report.actions is None or report.action_config_sha256 == report.actions.config_sha256


def _expected_ready(report: ProductPreflightReport) -> bool:
    """按报告内容推出应有的就绪结论。

    Args:
        report: 预检报告。

    Returns:
        有配置诊断、诊断就绪，且每项`required`检查都是`passed`时为真；`advisory`检查不影响结论。
    """
    configuration = report.configuration
    return (
        configuration is not None
        and configuration.ready
        and all(item.status == "passed" for item in report.checks if item.requirement == "required")
    )


def product_preflight_report_digest(report: ProductPreflightReport) -> str:
    """计算预检报告除`report_sha256`外全部内容的规范摘要。

    Args:
        report: 预检报告；可以是`model_construct`构造、尚未校验的候选对象。

    Returns:
        64 个小写十六进制字符的SHA-256摘要。
    """
    return canonical_digest(
        report.model_dump(mode="json", exclude={"report_sha256"}, warnings="error")
    )
