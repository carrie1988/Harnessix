"""运行一次模型验收：在临时工作区中启动完整的产品，让模型完成一个固定场景，再重新启动核对记录。"""

import os
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from uuid import UUID

from harnessix.domain.errors import FailureCategory, KernelError
from harnessix.domain.models import utc_now
from harnessix.host.engine import BoundModel
from harnessix.host.postgres import workspace_postgres
from harnessix.product_config.action_codec import product_action_config_snapshot
from harnessix.product_config.action_contracts import build_product_action_config
from harnessix.product_config.contracts import (
    EnvironmentSecretSourceConfig,
    ModelProfile,
    ProductConfigSnapshot,
    ProductConfigV2,
    ProviderDefinition,
    SecretReference,
    build_profile_selection,
    product_config_digest,
)
from harnessix.product_runtime.server import ProductStartup, running_product
from harnessix.protocol.contracts import (
    ApprovalRespondParams,
    PublicApprovalDecision,
    PublicBudget,
    PublicEvent,
    PublicFailure,
    PublicItem,
    TurnView,
)
from harnessix.sdk import AgentClient, InProcessAgentTransport
from harnessix.smoke.contracts import STEPS, Execution, ProviderFailure, SmokeConfig, SmokeReport

# text 场景要求原样输出的内容。
TEXT_MARKER = "HARNESSIX_SMOKE_OK"
# 执行已经结束的状态。
_FINISHED = frozenset({"completed", "failed", "cancelled", "interrupted"})
# 执行已经结束，或者停下来等待批准的状态。
_STOPPED = _FINISHED | {"waiting_approval"}
# 单次读取的事件数。一个场景只有几十个事件。
_PAGE = 256


@dataclass(frozen=True, slots=True)
class _Trial:
    """一次验收使用的内容。

    Attributes:
        config: 验收配置。
        workspace: 临时工作区。
        marker: 期望的回答。只有真的调用了工具，才能知道 tool 场景的内容。
    """

    config: SmokeConfig
    workspace: Path
    marker: str

    @property
    def source(self) -> Path:
        """tool 场景读取的文件。"""
        return self.workspace / "marker.txt"

    @property
    def target(self) -> Path:
        """approval 场景写入的文件。"""
        return self.workspace / "answer.txt"

    @property
    def prompt(self) -> str:
        """给模型的要求。"""
        only = "不要添加其他内容，不要使用其他工具。"
        if self.config.scenario == "text":
            return f"请只输出 {self.marker}，{only}"
        if self.config.scenario == "tool":
            return f"请用 read_file 读取 {self.source} 一次，然后只输出文件的内容，{only}"
        return (
            f"请用 write_file 新建 {self.target}，内容为 {self.marker}，然后只输出这段内容，{only}"
        )

    @property
    def state(self) -> Path:
        """产品的状态目录。"""
        return self.workspace.with_name("state")


def _prepared(config: SmokeConfig, root: Path) -> _Trial:
    """准备工作区与状态目录。

    Args:
        config: 验收配置。
        root: 临时目录。

    Returns:
        本次验收使用的内容。
    """
    secret = "HARNESSIX_" + token_hex(16)
    marker = TEXT_MARKER if config.scenario == "text" else secret
    trial = _Trial(config, root.resolve() / "workspace", marker)
    trial.workspace.mkdir()
    trial.state.mkdir(mode=0o700)
    if config.scenario == "tool":
        trial.source.write_text(marker + "\n")
    return trial


async def run_smoke(
    config: SmokeConfig, *, allow_network: bool = False, models: Sequence[BoundModel] = ()
) -> SmokeReport:
    """运行一次验收。预期内的失败都写在报告中。

    Args:
        config: 验收配置。
        allow_network: 必须为 True 才会读取凭据和发出请求。
        models: 代替配置中的模型，用于测试。

    Returns:
        报告。
    """
    execution: Execution = "injected" if models else "sdk_default"
    if allow_network is not True:
        return SmokeReport(
            reason="network_not_enabled", execution=execution, attempts_started=0, tool_calls=0
        )
    if not models and not os.environ.get(config.api_key_env):
        return SmokeReport(reason="configuration_invalid", execution=execution)
    try:
        with TemporaryDirectory(prefix="harnessix-smoke-") as name:
            report = await _exercise(_prepared(config, Path(name)), models)
    except KernelError:
        # 产品没能启动，与模型服务无关。
        return SmokeReport(
            reason="runtime_failed",
            execution=execution,
            failure_category=FailureCategory.INTERNAL,
        )
    except Exception:
        # 错误的内容可能来自模型服务，不能写进报告。
        return SmokeReport(reason="internal_error", execution=execution)
    return report.model_copy(update={"execution": execution})


async def _exercise(trial: _Trial, models: Sequence[BoundModel]) -> SmokeReport:
    """执行场景，重新启动产品，再核对结果。

    Args:
        trial: 本次验收。
        models: 代替配置中的模型。

    Returns:
        报告。
    """
    startup, state = _startup(trial), trial.state
    try:
        async with _connected(startup, state, models) as client:
            thread = await client.create_thread(str(trial.workspace), request_id="smoke-thread")
            await client.start_turn(
                thread.thread_id,
                trial.prompt,
                request_id="smoke-turn",
                budget=_budget(trial.config),
            )
            before = await _until(client, thread.thread_id, _STOPPED)
        async with _connected(startup, state, models) as client:
            restored = await _history(client, thread.thread_id)
            approved = await _approve(client, thread.thread_id, trial, restored)
            events = await _until(client, thread.thread_id, _FINISHED if approved else _STOPPED)
            turn = (await client.get_thread(thread.thread_id)).latest_turn
    finally:
        workspace_postgres(state).discard()
    assert turn is not None
    return _report(
        trial,
        turn,
        events,
        is_replayed=restored[: len(before)] == before,
        is_approval_verified=approved,
    )


def _startup(trial: _Trial) -> ProductStartup:
    """得出启动产品所需的内容。

    Args:
        trial: 本次验收。

    Returns:
        只有一个模型、不能执行命令的配置。
    """
    config = trial.config
    secret = SecretReference(name="smoke", version="v1")
    product = ProductConfigV2(
        active_profile="smoke",
        secret_sources=(
            EnvironmentSecretSourceConfig(secret=secret, environment_variable=config.api_key_env),
        ),
        providers=(
            ProviderDefinition(
                provider_id="smoke",
                kind=config.provider,
                base_url=config.base_url,
                credential=secret,
                output_token_parameter=config.output_token_parameter,
            ),
        ),
        profiles=(
            ModelProfile(
                profile_id="smoke",
                provider_id="smoke",
                model=config.model,
                max_output_tokens=config.max_output_tokens,
                timeout_seconds=config.timeout_seconds,
                io_timeout_seconds=config.timeout_seconds,
                max_attempts=1,
            ),
        ),
        service_failure_retries=0,
    )
    digest = product_config_digest(product)
    snapshot = ProductConfigSnapshot(
        source_sha256=digest, config_sha256=digest, loaded_at=utc_now(), config=product
    )
    actions = build_product_action_config(workspace_patch_enabled=config.scenario == "approval")
    return ProductStartup(
        snapshot,
        build_profile_selection(product, digest),
        product_action_config_snapshot(actions),
        trial.workspace,
        unattended=False,
    )


def _budget(config: SmokeConfig) -> PublicBudget:
    """得出场景的资源上限。

    Args:
        config: 验收配置。

    Returns:
        资源上限。
    """
    return PublicBudget(
        max_steps=STEPS[config.scenario],
        max_tokens=config.max_tokens,
        timeout_seconds=config.timeout_seconds,
        max_output_chars=8192,
        max_tool_calls_per_step=1,
    )


@asynccontextmanager
async def _connected(
    startup: ProductStartup, state: Path, models: Sequence[BoundModel]
) -> AsyncIterator[AgentClient]:
    """启动产品并连接。

    Args:
        startup: 启动所需的内容。
        state: 状态目录。
        models: 代替配置中的模型。

    Yields:
        客户端。
    """
    async with (
        running_product(startup, state, models=models) as server,
        AgentClient(InProcessAgentTransport(server), client_name="harnessix-smoke") as client,
    ):
        yield client


async def _history(client: AgentClient, thread_id: UUID) -> list[PublicEvent]:
    """从头读取全部事件。

    Args:
        client: 客户端。
        thread_id: 会话。

    Returns:
        事件。
    """
    events: list[PublicEvent] = []
    while True:
        after = events[-1].cursor if events else 0
        page = await client.replay_events(thread_id, after_cursor=after, limit=_PAGE)
        events += page.events
        if not page.has_more:
            return events


async def _until(
    client: AgentClient, thread_id: UUID, statuses: Collection[str]
) -> list[PublicEvent]:
    """等待执行进入指定的状态，然后读取全部事件。

    Args:
        client: 客户端。
        thread_id: 会话。
        statuses: 状态，出现任何一个即返回。

    Returns:
        全部事件。
    """
    async for _ in client.watch_thread(thread_id):
        events = await _history(client, thread_id)
        found = (event.data for event in events if event.data.type == "turn_state_changed")
        if any(data.status in statuses for data in found):
            return events
    raise AssertionError("不会到达")


async def _approve(
    client: AgentClient, thread_id: UUID, trial: _Trial, events: Sequence[PublicEvent]
) -> bool:
    """重新启动后批准原来的写入。

    Args:
        client: 客户端。
        thread_id: 会话。
        trial: 本次验收。
        events: 重新启动后读到的事件。

    Returns:
        有且只有一个等待中的审批，批准之前没有写入文件时为 True。
    """
    requests = [
        (event.turn_id, event.data.item.content)
        for event in events
        if event.data.type == "item_started" and event.data.item.content.kind == "approval_request"
    ]
    if len(requests) != 1 or trial.target.exists():
        return False
    [(turn_id, request)] = requests
    assert turn_id is not None
    await client.respond_approval(
        ApprovalRespondParams(
            request_id="smoke-approval",
            thread_id=thread_id,
            turn_id=turn_id,
            approval_id=request.approval_id,
            fingerprint=request.request_fingerprint,
            decision=PublicApprovalDecision(outcome="approved", actor="model-smoke"),
        )
    )
    return True


def _report(
    trial: _Trial,
    turn: TurnView,
    events: Sequence[PublicEvent],
    *,
    is_replayed: bool,
    is_approval_verified: bool,
) -> SmokeReport:
    """核对结果。

    Args:
        trial: 本次验收。
        turn: 最终的状态。
        events: 全部事件。
        is_replayed: 重新启动后的记录是否与原来一致。
        is_approval_verified: 重新启动后审批是否仍然有效。

    Returns:
        报告。
    """
    items = [event.data.item for event in events if event.data.type == "item_finished"]
    results = [item for item in items if item.content.kind == "tool_result"]
    findings = SmokeReport(
        provider=trial.config.provider,
        scenario=trial.config.scenario,
        reason="check_failed" if turn.status == "completed" else "runtime_failed",
        turn_status=turn.status,
        failure_category=FailureCategory(turn.error.category) if turn.error else None,
        provider_failure=_provider_failure(turn.error),
        attempts_started=turn.model_steps,
        known_input_tokens=turn.usage.input_tokens,
        known_output_tokens=turn.usage.output_tokens,
        usage_complete=turn.usage.input_tokens > 0 and turn.usage.output_tokens > 0,
        tool_calls=len(results),
        content_verified=_answer(items) == trial.marker and _is_written(trial),
        approval_restart_verified=is_approval_verified,
        replay_verified=is_replayed,
    )
    return findings.model_copy(update={"reason": "passed"}) if findings.verified else findings


def _provider_failure(error: PublicFailure | None) -> ProviderFailure | None:
    """取出模型服务的故障。

    Args:
        error: 本轮的错误。

    Returns:
        故障；没有出错，或不是模型服务的问题时为 None。
    """
    if error is None or error.category != "provider":
        return None
    return ProviderFailure(code=error.code, retryable=error.retryable)


def _answer(items: Sequence[PublicItem]) -> str:
    """取出最终的回答。

    Args:
        items: 全部记录。

    Returns:
        最后一段回答，去掉首尾空白；没有回答时为空。
    """
    answers = [item.content.text for item in items if item.content.kind == "assistant_message"]
    return answers[-1].strip() if answers else ""


def _is_written(trial: _Trial) -> bool:
    """检查 approval 场景的文件。

    Args:
        trial: 本次验收。

    Returns:
        内容正确，或不是该场景时为 True。
    """
    if trial.config.scenario != "approval":
        return True
    return trial.target.is_file() and trial.target.read_text().strip() == trial.marker
