"""把已核验Task Pack确定性组合为现有离线Suite执行配置。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid5

from harnessix_evals.campaign_contracts import CodingEvalCampaignPlan
from harnessix_evals.contracts import CodingEvalEnvironment
from harnessix_evals.pricing import (
    Amount,
    BillingContext,
    FlatInputPrice,
    PriceSnapshot,
)
from harnessix_evals.suite_contracts import CodingEvalSuiteCasePlan, CodingEvalSuitePlan
from harnessix_evals.suite_execution_contracts import CodingEvalSuiteRunConfig
from harnessix_evals.task_pack import LoadedCodingEvalTaskPack, _verified_builtin_task_pack
from harnessix_evals.task_pack_contracts import CodingEvalTaskPackCase

# 录制 Provider 的模型名：离线 Suite 的环境身份与价格快照都使用它，二者必须一致。
_RECORDED_MODEL = "harnessix-recorded-v1"
# 离线 Suite 价格快照的版本号。
_PRICE_VERSION = "task-pack-recorded-v1"


def _recorded_price() -> PriceSnapshot:
    """构造录制 Provider 使用的零价格快照。

    Returns:
        模型为`harnessix-recorded-v1`、币种为 USD、输入与输出单价都是每百万 Token 0 元、有效期从
        2020-01-01 到 2100-01-01（UTC）的价格快照；计费 Provider、区域、服务等级与推理模式分别为
        `harnessix-recorded`、`offline`、`eval`、`recorded`。
    """
    return PriceSnapshot(
        version=_PRICE_VERSION,
        source_url="https://harnessix.invalid/pricing/recorded-v1",
        billing_provider="harnessix-recorded",
        model=_RECORDED_MODEL,
        region="offline",
        service_tier="eval",
        inference_mode="recorded",
        currency="USD",
        valid_from=datetime(2020, 1, 1, tzinfo=UTC),
        valid_until=datetime(2100, 1, 1, tzinfo=UTC),
        input_tokens_min=0,
        input_tokens_max=None,
        input_price=FlatInputPrice(per_million="0"),
        output_per_million="0",
    )


def _recorded_billing() -> BillingContext:
    """构造与`_recorded_price`相匹配的计费上下文。

    Returns:
        计费 Provider、区域、服务等级与推理模式分别为`harnessix-recorded`、`offline`、`eval`、
        `recorded`的计费上下文。
    """
    return BillingContext(
        billing_provider="harnessix-recorded",
        region="offline",
        service_tier="eval",
        inference_mode="recorded",
    )


def _identity(suite_id: UUID, pack_id: str, pack_version: int, suffix: str) -> UUID:
    """由 Suite ID 确定性派生一个 Campaign ID 或 Run ID。

    Args:
        suite_id: Suite ID，作为 UUID5 的命名空间。
        pack_id: Pack ID。
        pack_version: Pack 版本。
        suffix: 区分用途的后缀，例如`case:<case_id>:campaign`或`case:<case_id>:trial:1`。

    Returns:
        名称为`task-pack:<pack_id>:<pack_version>:<suffix>`的 UUID5；相同输入总是得到相同的 ID，
        所以同一 Suite ID 重新组合配置时计划不变。
    """
    return uuid5(suite_id, f"task-pack:{pack_id}:{pack_version}:{suffix}")


def _campaign_plan(
    case: CodingEvalTaskPackCase,
    *,
    suite_id: UUID,
    pack_id: str,
    pack_version: int,
    environment: CodingEvalEnvironment,
    price: PriceSnapshot,
    billing_context: BillingContext,
    created_at: datetime,
) -> CodingEvalCampaignPlan:
    """为一个 Case 构造两次 Trial 的 Campaign 计划。

    Args:
        case: Pack 里的一个 Case。
        suite_id: Suite ID，用来派生 Campaign ID 与 Run ID。
        pack_id: Pack ID。
        pack_version: Pack 版本。
        environment: 全部 Trial 共用的执行环境身份。
        price: 计价使用的价格快照，计划内嵌它。
        billing_context: 与价格快照匹配的计费上下文。
        created_at: 计划创建时间，带时区。

    Returns:
        Campaign 计划：Campaign ID 由`case:<case_id>:campaign`派生，两个 Run ID 依次由
        `case:<case_id>:trial:1`与`case:<case_id>:trial:2`派生。

    Raises:
        pydantic.ValidationError: 计划不满足 Campaign 计划合同时抛出。
    """
    prefix = f"case:{case.case_id}"
    return CodingEvalCampaignPlan(
        campaign_id=_identity(suite_id, pack_id, pack_version, f"{prefix}:campaign"),
        task_id=case.task.task_id,
        task_version=case.task.task_version,
        task_fingerprint=case.task.fingerprint,
        environment=environment,
        run_ids=tuple(
            _identity(suite_id, pack_id, pack_version, f"{prefix}:trial:{index}")
            for index in (1, 2)
        ),
        price=price,
        billing_context=billing_context,
        created_at=created_at,
    )


def _case_plan(
    case: CodingEvalTaskPackCase,
    campaign: CodingEvalCampaignPlan,
) -> CodingEvalSuiteCasePlan:
    """由 Case 与其 Campaign 计划构造 Suite 计划里的一个 Case 条目。

    Args:
        case: Pack 里的一个 Case。
        campaign: 该 Case 的 Campaign 计划。

    Returns:
        Suite 的 Case 计划，记录 Case、任务类别、任务身份、仓库身份与 Campaign 计划指纹。
    """
    return CodingEvalSuiteCasePlan(
        case_id=case.case_id,
        task_kind=case.task_kind,
        task_id=case.task.task_id,
        task_version=case.task.task_version,
        task_fingerprint=case.task.fingerprint,
        repository=case.task.repository,
        campaign_plan_fingerprint=campaign.fingerprint,
    )


def build_task_pack_suite_config(
    loaded: LoadedCodingEvalTaskPack,
    *,
    suite_id: UUID,
    work_root: Path,
    environment: CodingEvalEnvironment,
    price: PriceSnapshot,
    billing_context: BillingContext,
    fee_stop_amount: Amount,
    created_at: datetime,
) -> CodingEvalSuiteRunConfig:
    """为内置Pack构造每Case两个Trial的确定性Suite配置。

    流程：
    1. 重新核验 Pack 等同于代码目录里的内置 Pack；
    2. 环境的模型必须等于价格快照的模型，计费上下文的四项必须等于价格快照的对应项；
    3. 按 Pack 的 Case 顺序为每个 Case 构造 Campaign 计划（两个 Trial，ID 由 Suite ID 派生）；
    4. 构造版本为 1 的 Suite 计划与执行配置，费用停止线的币种取价格快照的币种。

    Args:
        loaded: 调用方提供的已加载 Pack，会被重新核验。
        suite_id: Suite ID；同一 ID 总是派生出同样的 Campaign ID 与 Run ID。
        work_root: Suite 的私有运行根目录，原样写入配置。
        environment: 全部 Trial 共用的执行环境身份。
        price: 价格快照，每个 Campaign 计划内嵌一份。
        billing_context: 计费上下文，必须与价格快照的计费 Provider、区域、服务等级和推理模式一致。
        fee_stop_amount: 费用停止线，十进制金额字符串，单位是价格快照的币种；累计已知金额达到它
            且仍有未执行的 Case 时，Suite 在 Case 之间停止。
        created_at: 计划创建时间，带时区。

    Returns:
        Suite 执行配置，包含 Suite 计划、各 Case 的 Campaign 计划、运行根目录与费用停止线。

    Raises:
        KernelError: Pack 核验失败时抛出，错误码见`task_pack._verified_builtin_task_pack`。
        ValueError: 环境模型与价格快照不一致时消息为“Suite环境模型与价格快照不一致”；计费上下文
            不一致时为“Suite计费上下文与价格快照不一致”。
        pydantic.ValidationError: 计划或配置不满足合同时抛出，例如 Case 数量或类别不满足 Suite
            约束（`harnessix-seed`即属此类）。
    """

    # 1. 只信任代码目录里的内置 Pack。
    verified = _verified_builtin_task_pack(loaded)
    manifest = verified.manifest
    # 2. 环境、价格快照与计费上下文必须描述同一个模型与计费口径。
    if environment.model != price.model:
        raise ValueError("Suite环境模型与价格快照不一致")
    for field in ("billing_provider", "region", "service_tier", "inference_mode"):
        if getattr(billing_context, field) != getattr(price, field):
            raise ValueError("Suite计费上下文与价格快照不一致")
    # 3. 每个 Case 一个 Campaign 计划，顺序与 Pack 的 Case 顺序相同。
    campaigns = tuple(
        _campaign_plan(
            case,
            suite_id=suite_id,
            pack_id=manifest.pack_id,
            pack_version=manifest.pack_version,
            environment=environment,
            price=price,
            billing_context=billing_context,
            created_at=created_at,
        )
        for case in manifest.cases
    )
    # 4. 组装 Suite 计划与执行配置。
    plan = CodingEvalSuitePlan(
        suite_id=suite_id,
        suite_version=1,
        environment=environment,
        cases=tuple(
            _case_plan(case, campaign)
            for case, campaign in zip(manifest.cases, campaigns, strict=True)
        ),
        created_at=created_at,
    )
    return CodingEvalSuiteRunConfig(
        plan=plan,
        campaign_plans=campaigns,
        work_root=str(work_root),
        fee_stop_currency=price.currency,
        fee_stop_amount=fee_stop_amount,
    )


def build_task_pack_offline_suite_config(
    loaded: LoadedCodingEvalTaskPack,
    *,
    suite_id: UUID,
    work_root: Path,
    harnessix_revision: str,
    platform: str,
    created_at: datetime,
) -> CodingEvalSuiteRunConfig:
    """为内置Pack构造每Case两个Trial的稳定零费用Recorded Suite。

    离线 Suite 脚本用它组合配置：Provider 为`recorded`，模型为`harnessix-recorded-v1`，隔离方式为
    `fixed-container-no-network`，价格为零，费用停止线为 1 USD（价格为零，停止线不会触发）。

    Args:
        loaded: 调用方提供的已加载 Pack，会被重新核验；离线 Suite 使用`harnessix-engineering`
            版本 2。
        suite_id: Suite ID。
        work_root: Suite 的私有运行根目录。
        harnessix_revision: 被测 Harnessix 源码的提交 ID，40 到 64 位小写十六进制。
        platform: 宿主平台说明，离线 Suite 脚本传`sys.platform`。
        created_at: 计划创建时间，带时区。

    Returns:
        离线 Suite 的执行配置。

    Raises:
        KernelError: Pack 核验失败时抛出。
        pydantic.ValidationError: 参数或组合出的计划不满足合同时抛出。
    """

    return build_task_pack_suite_config(
        loaded,
        suite_id=suite_id,
        work_root=work_root,
        environment=CodingEvalEnvironment(
            harnessix_revision=harnessix_revision,
            provider="recorded",
            model=_RECORDED_MODEL,
            platform=platform,
            isolation="fixed-container-no-network",
        ),
        price=_recorded_price(),
        billing_context=_recorded_billing(),
        fee_stop_amount="1",
        created_at=created_at,
    )
