"""产品Action目录：从同一已验证绑定生成模型描述与Router注册。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, RiskLevel, ToolDescriptor, utc_now
from harnessix.execution.contracts import canonical_digest
from harnessix.product_config.action_contracts import (
    ProductActionCapabilityEvidence,
    ProductActionCapabilityReport,
)
from harnessix.trusted_actions.contracts import TrustedToolBinding
from harnessix.trusted_actions.router import TrustedActionDefinition, TrustedActionRouter

# 产品内置Action在Router里的来源标识；本目录独占这个命名空间。
_PRODUCT_SOURCE_ID = "harnessix.product"


@dataclass(frozen=True, slots=True)
class ProductActionCatalogEntry:
    """一个已验证产品能力的描述、执行定义与探测证据。

    由`action_composition`在启动探测通过后为每个能力创建一条，交给`ProductActionCatalog`
    核对；创建后不可变。

    Attributes:
        description: 展示给模型的工具描述，必须是非空白的单行文本，不超过 1000 个Unicode字符。
        definition: 交给`TrustedActionRouter`注册的执行定义，包含Binding、输入模型或输入Schema。
        evidence: 本次启动探测得到的能力证据；能力标识必须等于Binding的工具名，
            `binding_digest`必须等于Binding的摘要。
    """

    description: str
    definition: TrustedActionDefinition
    evidence: ProductActionCapabilityEvidence


class ProductActionCatalog:
    """保证模型广告集合与Trusted Action可执行集合来自同一事实。

    构造时逐项核对能力报告里“已验证”的能力与可执行条目一一对应、证据相同、Binding与工具
    描述的摘要一致；之后不可变。`install`把条目注册进Router，`definitions`给出展示给模型的
    工具描述，两者出自同一组条目。
    """

    def __init__(
        self,
        report: ProductActionCapabilityReport,
        entries: tuple[ProductActionCatalogEntry, ...],
    ) -> None:
        """核对并冻结能力报告与可执行条目。

        Args:
            report: 本次启动的能力报告（含省略的能力）。
            entries: 已验证能力的可执行条目，须按能力标识排序，且与报告里已验证的能力一一对应。

        Raises:
            KernelError: `product_action_catalog_invalid`，条目未排序、能力或工具名重复；
                `product_action_catalog_mismatch`，条目与报告不对应，或条目的证据、Binding、
                输入Schema、工具指纹与定义不一致。
        """
        checked_report = ProductActionCapabilityReport.model_validate_json(
            report.model_dump_json(warnings="error")
        )
        ordered = tuple(sorted(entries, key=lambda item: item.evidence.capability_id))
        if entries != ordered:
            raise KernelError("product_action_catalog_invalid", "产品Action目录必须稳定排序")
        entry_ids = [item.evidence.capability_id for item in entries]
        if len(set(entry_ids)) != len(entry_ids):
            raise KernelError("product_action_catalog_invalid", "产品Action目录能力重复")
        verified = tuple(item for item in checked_report.capabilities if item.status == "verified")
        if tuple(item.capability_id for item in verified) != tuple(entry_ids):
            raise KernelError(
                "product_action_catalog_mismatch",
                "产品Action能力报告与可执行目录不一致",
            )
        descriptors: list[ToolDescriptor] = []
        for entry, evidence in zip(entries, verified, strict=True):
            if entry.evidence != evidence:
                raise KernelError(
                    "product_action_catalog_mismatch",
                    "产品Action目录使用了不同能力证据",
                )
            descriptors.append(_validate_entry(entry))
        if len({item.name for item in descriptors}) != len(descriptors):
            raise KernelError("product_action_catalog_invalid", "产品Action Tool名称重复")
        self._report = checked_report
        self._entries = entries
        self._descriptors = tuple(descriptors)

    @property
    def report(self) -> ProductActionCapabilityReport:
        """本次启动的能力报告（已验证与省略的能力都在内）；每次返回独立副本。"""
        return self._report.model_copy(deep=True)

    def definitions(self) -> tuple[ToolDescriptor, ...]:
        """返回展示给模型的工具描述。

        Returns:
            每个已验证条目一个工具描述，按能力标识排序；没有已验证能力时是空元组。
            每次调用返回深拷贝，调用方修改返回值不影响目录。
        """
        return tuple(item.model_copy(deep=True) for item in self._descriptors)

    def install(self, router: TrustedActionRouter) -> None:
        """在证据有效期内注册全部定义，并复核Router观察到的精确绑定。

        流程：
        1. 能力报告的创建时间晚于当前时间，或任一能力证据的`expires_at`不晚于当前时间时，
           不注册，直接抛错；
        2. Router的产品命名空间（来源`builtin`、来源标识`harnessix.product`）里已有任何Binding时，
           不注册，直接抛错，防止两个目录叠加注册；
        3. 一次性注册全部条目的执行定义；
        4. 读回产品命名空间的全部Binding，按（来源、来源标识、工具名）比对Binding摘要，
           与条目不完全相同时抛错。此时定义已经注册进Router，本方法不回滚注册。

        Args:
            router: 本次启动的Trusted Action Router；产品命名空间在调用前必须为空。

        Raises:
            KernelError: `product_action_capability_expired`，报告时间在未来或某条证据已过期；
                `product_action_catalog_mismatch`，产品命名空间里已有其他注册，或注册后Router里的
                Binding与条目不一致。
        """

        now = utc_now()
        if self._report.created_at > now or any(
            item.expires_at <= now for item in self._report.capabilities
        ):
            raise KernelError("product_action_capability_expired", "产品Action能力证据已过期")
        if router.bindings(source="builtin", source_id=_PRODUCT_SOURCE_ID):
            raise KernelError(
                "product_action_catalog_mismatch",
                "产品Action命名空间已被其他注册占用",
            )
        router.register_many(tuple(entry.definition for entry in self._entries))
        expected = {
            (
                entry.definition.binding.source,
                entry.definition.binding.source_id,
                entry.definition.binding.tool,
            ): entry.definition.binding.binding_digest
            for entry in self._entries
        }
        observed = {
            (binding.source, binding.source_id, binding.tool): binding.binding_digest
            for binding in router.bindings(source="builtin", source_id=_PRODUCT_SOURCE_ID)
        }
        if observed != expected:
            raise KernelError(
                "product_action_catalog_mismatch",
                "产品Action广告与Router注册结果不一致",
            )


def _validate_entry(entry: ProductActionCatalogEntry) -> ToolDescriptor:
    """核对一个条目自洽，并由它的Binding推导出展示给模型的工具描述。

    描述的各项属性（是否需要审批、幂等、可对账、可并行）都从Binding推出；推导结果的指纹必须
    等于Binding里记录的工具指纹，否则模型看到的工具与Router执行的不是同一个。

    流程：
    1. 核对Binding属于产品命名空间、证据指向同一工具与同一Binding、描述是合格的单行文本；
    2. 取输入Schema（定义里`input_schema`为`None`时由输入模型生成），其规范摘要必须等于
       Binding的`input_schema_sha256`；
    3. 由Binding推导工具描述，其规范摘要必须等于Binding的`tool_fingerprint`。

    Args:
        entry: 待核对的目录条目。

    Returns:
        由该条目的Binding、描述与输入Schema推导出的工具描述。

    Raises:
        KernelError: 任一步核对不通过时抛出，错误码都是`product_action_catalog_mismatch`。
    """
    definition = entry.definition
    binding = definition.binding
    if not _is_product_binding(entry) or not _is_valid_description(entry.description):
        raise KernelError("product_action_catalog_mismatch", "产品Action目录绑定无效")
    schema = (
        definition.input_model.model_json_schema()
        if definition.input_schema is None
        else definition.input_schema
    )
    if canonical_digest(schema) != binding.input_schema_sha256:
        raise KernelError("product_action_catalog_mismatch", "产品Action输入Schema不一致")
    descriptor = _descriptor_from_binding(binding, entry.description, schema)
    if canonical_digest(descriptor.model_dump(mode="json")) != binding.tool_fingerprint:
        raise KernelError("product_action_catalog_mismatch", "产品Action Tool指纹不一致")
    return descriptor


# 工具描述的长度上限，单位是Unicode字符数（`len(str)`）：1000 个字符。
_MAX_DESCRIPTION_LENGTH = 1000


def _is_product_binding(entry: ProductActionCatalogEntry) -> bool:
    """判断条目的Binding是否来自产品内置来源，且能力证据指向同一个工具与同一个Binding。

    Args:
        entry: 待核对的目录条目。

    Returns:
        Binding来源是`builtin`、来源标识是`harnessix.product`、证据的能力标识等于工具名、
        证据的Binding摘要等于Binding摘要，四项全部成立时返回真，否则返回假。
    """
    binding = entry.definition.binding
    evidence = entry.evidence
    return (
        binding.source == "builtin"
        and binding.source_id == _PRODUCT_SOURCE_ID
        and evidence.capability_id == binding.tool
        and evidence.binding_digest == binding.binding_digest
    )


def _is_valid_description(description: str) -> bool:
    """判断工具描述是否是非空白的单行文本（不含NUL、回车、换行），且不超过 1000 个字符。

    Args:
        description: 准备展示给模型的工具描述。

    Returns:
        描述去掉首尾空白后非空、不含NUL、回车与换行、长度不超过 1000 个Unicode字符时返回真，
        否则返回假。
    """
    return (
        bool(description.strip())
        and "\x00" not in description
        and "\r" not in description
        and "\n" not in description
        and len(description) <= _MAX_DESCRIPTION_LENGTH
    )


def _descriptor_from_binding(
    binding: TrustedToolBinding, description: str, schema: dict[str, Any]
) -> ToolDescriptor:
    """由Binding推导展示给模型的工具描述。

    各项属性都只看Binding：非幂等写与破坏性操作要求幂等键；只读且低风险以外的工具都需要审批；
    有恢复方式（`recovery_mode`不是`none`）的支持对账；只读工具可以并行调用。

    Args:
        binding: 条目的Trusted Tool Binding，提供工具名、版本、副作用类别、风险等级与恢复方式。
        description: 展示给模型的工具描述，调用方已核对为合格的单行文本。
        schema: 工具的输入JSON Schema，调用方已核对其摘要等于Binding记录的摘要。

    Returns:
        新建的工具描述；相同的三项输入总是得到相同的描述，因此它的摘要可以与Binding的工具指纹比对。
    """
    return ToolDescriptor(
        name=binding.tool,
        version=binding.tool_version,
        description=description,
        input_schema=schema,
        effect_class=binding.effect_class,
        risk_level=binding.risk_level,
        requires_idempotency=binding.effect_class
        in {EffectClass.NON_IDEMPOTENT_WRITE, EffectClass.DESTRUCTIVE},
        requires_approval=(
            binding.effect_class is not EffectClass.READ_ONLY
            or binding.risk_level is not RiskLevel.LOW
        ),
        supports_reconciliation=binding.recovery_mode != "none",
        supports_parallel_calls=binding.effect_class is EffectClass.READ_ONLY,
    )
