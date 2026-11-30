"""真实Provider受控验证：在固定预算内执行验证流程并生成可审计报告。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from uuid import UUID

from harnessix.agent.ports import NoTools
from harnessix.agent.runtime import AgentRuntime
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import FailureCategory, KernelError
from harnessix.domain.models import (
    ApprovalDecision,
    ApprovalOutcome,
    EffectClass,
    RiskLevel,
    ToolDescriptor,
)
from harnessix.models.config import OpenAIChatConfig
from harnessix.models.contracts import ModelProvider, ResponseFailed
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.smoke.contracts import (
    Execution,
    SmokeConfig,
    SmokeReason,
    SmokeReport,
    count_expected_attempts,
    count_expected_tool_calls,
)
from harnessix.thread.models import (
    ApprovalRequestContent,
    TextContent,
    ToolCallContent,
    ToolResultContent,
    Turn,
    TurnStatus,
    TurnStatusV18,
)
from harnessix.thread.reducer import get_turn, replay

# 由配置创建Provider的工厂；返回的异步上下文管理器在退出时关闭Provider。
ProviderFactory = Callable[[SmokeConfig], AbstractAsyncContextManager[ModelProvider]]
# text场景要求模型原样输出的固定标记。
TEXT_MARKER = "HARNESSIX_SMOKE_OK"


def _create_sdk_provider(config: SmokeConfig) -> AbstractAsyncContextManager[ModelProvider]:
    """创建内置的Provider实现；对应的SDK在这里才导入，未安装时抛出`ImportError`。"""
    sdk_config = config.provider_config()
    if isinstance(sdk_config, OpenAIChatConfig):
        from harnessix.models.openai_chat import OpenAIChatProvider

        return OpenAIChatProvider(sdk_config)
    from harnessix.models.anthropic import AnthropicProvider

    return AnthropicProvider(sdk_config)


class _MarkerTool:
    """tool与approval场景使用的唯一工具：只存在于内存，返回本次运行随机生成的标记。

    标记每次运行都不同，模型只有真的调用了工具才能在回答里给出它。工具只接受一次无参数的
    调用；`calls`记录被执行的次数，供报告核对。
    """

    def __init__(self, *, approval: bool) -> None:
        self.marker = "HARNESSIX_" + token_hex(16)
        self.approval = approval
        self.calls = 0

    def definitions(self) -> tuple[ToolDescriptor, ...]:
        """实现工具运行时的`definitions`：声明只读、无参数的`smoke.read_marker`。"""
        return (
            ToolDescriptor(
                name="smoke.read_marker",
                version="1",
                description="读取本次内存验收标记；无参数，不访问文件或网络，仅允许调用一次",
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                effect_class=EffectClass.READ_ONLY,
                risk_level=RiskLevel.LOW,
                requires_idempotency=False,
                requires_approval=self.approval,
                supports_reconciliation=False,
            ),
        )

    async def execute(self, call: ToolCallContent, cancel: CancelToken) -> ToolResultContent:
        """实现工具运行时的`execute`：第一次且参数为空的调用返回标记，其余返回失败。"""
        cancel.checkpoint()
        self.calls += 1
        if self.calls != 1 or call.tool != "smoke.read_marker" or call.arguments:
            return ToolResultContent(call_id=call.call_id, outcome="failed")
        return ToolResultContent(
            call_id=call.call_id, outcome="succeeded", output={"marker": self.marker}
        )


def _build_report(
    config: SmokeConfig,
    execution: Execution,
    turn: Turn,
    tool: _MarkerTool,
    *,
    is_approval_verified: bool,
    is_replay_verified: bool,
) -> SmokeReport:
    """由最终的Turn与工具计数生成报告，并判定是否通过。

    回答取最后一个工具结果之后的全部助手文本，去掉首尾空白后必须与期望的标记完全相等。
    通过还要求：Turn正常完成、用量完整、模型尝试次数与工具调用次数符合场景、重放一致，
    approval场景另需审批恢复已验证。Provider类失败只把错误码映射进固定枚举，不带原文。
    """
    is_content_verified = _extract_final_answer(turn) == _select_expected_marker(config, tool)
    is_tool_usage_verified = _is_tool_usage_as_expected(config, turn, tool)
    is_passed = (
        turn.status == TurnStatus.COMPLETED
        and is_content_verified
        and is_tool_usage_verified
        and turn.usage_is_complete
        and len(turn.model_attempts) == count_expected_attempts(config.scenario)
        and is_replay_verified
        and (config.scenario != "approval" or is_approval_verified)
    )
    provider_failure = _map_provider_failure(turn)
    return SmokeReport(
        provider=config.provider,
        scenario=config.scenario,
        execution=execution,
        reason=_decide_reason(turn, is_passed=is_passed),
        turn_status=TurnStatusV18(turn.status),
        failure_category=turn.error.category if turn.error else None,
        provider_failure=provider_failure,
        attempts_started=len(turn.model_attempts),
        known_input_tokens=turn.usage.input_tokens,
        known_output_tokens=turn.usage.output_tokens,
        usage_complete=turn.usage_is_complete,
        tool_calls=tool.calls,
        content_verified=is_content_verified,
        approval_restart_verified=is_approval_verified,
        replay_verified=is_replay_verified,
    )


def _extract_final_answer(turn: Turn) -> str:
    """取出模型的最终回答：最后一个工具结果之后的全部助手文本，去掉首尾空白。

    Turn里没有工具结果（`text`场景）时，取整个Turn里的助手文本。
    """
    result_positions = [
        i for i, item in enumerate(turn.items) if isinstance(item.content, ToolResultContent)
    ]
    final_items = turn.items[result_positions[-1] + 1 :] if result_positions else turn.items
    return "".join(
        item.content.text
        for item in final_items
        if isinstance(item.content, TextContent) and item.content.kind == "assistant_message"
    ).strip()


def _select_expected_marker(config: SmokeConfig, tool: _MarkerTool) -> str:
    """返回回答必须完全等于的标记：`text`场景是`TEXT_MARKER`，其余场景是工具本次随机生成的标记。"""
    return TEXT_MARKER if config.scenario == "text" else tool.marker


def _is_tool_usage_as_expected(config: SmokeConfig, turn: Turn, tool: _MarkerTool) -> bool:
    """判断工具执行次数是否符合场景，且Turn里的每个工具结果都是`succeeded`。"""
    return tool.calls == count_expected_tool_calls(config.scenario) and all(
        item.content.outcome == "succeeded"
        for item in turn.items
        if isinstance(item.content, ToolResultContent)
    )


def _map_provider_failure(turn: Turn) -> ResponseFailed | None:
    """把Provider类失败映射成`ResponseFailed`；Turn没有失败或失败不属于Provider类时返回None。

    错误码去掉`provider_`前缀后按`ResponseFailed`校验，不在枚举里的错误码记为`unknown`，
    因此报告不携带供应商的原始文字。
    """
    if turn.error is None or turn.error.category != FailureCategory.PROVIDER:
        return None
    try:
        return ResponseFailed.model_validate(
            {
                "code": turn.error.code.removeprefix("provider_"),
                "retryable": turn.error.retryable,
            }
        )
    except ValueError:
        return ResponseFailed(code="unknown")


def _decide_reason(turn: Turn, *, is_passed: bool) -> SmokeReason:
    """决定报告结论。

    全部检查通过时为`passed`；Turn已完成但检查不符时为`check_failed`；其余为`runtime_failed`。
    """
    if is_passed:
        return "passed"
    if turn.status == TurnStatus.COMPLETED:
        return "check_failed"
    return "runtime_failed"


async def _exercise(
    config: SmokeConfig, execution: Execution, provider: ModelProvider, root: Path
) -> SmokeReport:
    """在`root`下的私有Session库里跑一个Turn，再重新打开同一个库核对持久化结果。

    approval场景的Turn会停在等待审批：重新打开后确认恢复出的Turn与停下时一致、工具尚未
    执行，再提交批准并继续到结束。最后核对事件重放得到的Thread与库里保存的投影相等。
    """
    tool = _MarkerTool(approval=config.scenario == "approval")
    runtime_tools = NoTools() if config.scenario == "text" else tool
    prompt = _build_prompt(config)
    store = SQLiteSessionStore(root / "session.db")
    async with AgentRuntime(store, provider, runtime_tools) as runtime:
        thread = await runtime.create_thread(str(root))
        turn = await runtime.run_turn(
            thread.thread_id, prompt, request_id="model-smoke", budget=config.budget()
        )
    reopened = SQLiteSessionStore(root / "session.db")
    is_approval_verified = False
    async with AgentRuntime(reopened, provider, runtime_tools) as runtime:
        recovered = get_turn(await reopened.get_thread(thread.thread_id), turn.turn_id)
        if config.scenario == "approval" and recovered.status == TurnStatus.WAITING_APPROVAL:
            recovered, is_approval_verified = await _approve_after_restart(
                runtime, thread.thread_id, turn, recovered, tool
            )
        snapshot = await reopened.get_thread(thread.thread_id)
        is_replay_verified = replay(await reopened.events(thread.thread_id)) == snapshot
        return _build_report(
            config,
            execution,
            recovered,
            tool,
            is_approval_verified=is_approval_verified,
            is_replay_verified=is_replay_verified,
        )


def _build_prompt(config: SmokeConfig) -> str:
    """返回本场景发给模型的固定指令。"""
    if config.scenario == "text":
        return f"请只输出 {TEXT_MARKER}，不要添加其他内容。"
    return "请调用唯一的内存标记读取工具一次，参数为空对象；随后只输出结果中的 marker 值。"


async def _approve_after_restart(
    runtime: AgentRuntime, thread_id: UUID, turn: Turn, recovered: Turn, tool: _MarkerTool
) -> tuple[Turn, bool]:
    """重新打开Session库后提交批准，并把停在等待审批的Turn继续到结束。

    只有当恢复出的Turn与停下时完全相等、恰好有一个审批请求、工具尚未执行时，才提交批准；
    否则原样返回`recovered`，审批恢复记为未验证。

    Returns:
        继续执行后的Turn，以及审批恢复是否已验证（提交批准之后工具仍未执行时为True）。
    """
    requests = [i.content for i in recovered.items if isinstance(i.content, ApprovalRequestContent)]
    if not (recovered == turn and len(requests) == 1 and tool.calls == 0):
        return recovered, False
    approval = requests[0]
    await runtime.reply_approval(
        thread_id,
        turn.turn_id,
        approval.approval_id,
        fingerprint=approval.request_fingerprint,
        decision=ApprovalDecision(outcome=ApprovalOutcome.APPROVED, actor="受控内存夹具验收"),
    )
    # 批准只记录决定，工具应在`resume_turn`继续执行Turn时才运行；只有此刻工具调用次数仍为 0，
    # 审批恢复才记为已验证。
    is_approval_verified = tool.calls == 0
    return await runtime.resume_turn(thread_id, turn.turn_id), is_approval_verified


async def run_smoke(
    config: SmokeConfig,
    *,
    allow_network: bool = False,
    provider_factory: ProviderFactory | None = None,
) -> SmokeReport:
    """运行一次固定场景的模型验收并返回报告；预期内的失败都体现在报告的`reason`里。

    显式启用才创建 Provider；注入工厂由宿主负责，不能据此断言离线。验收使用临时目录里的
    私有Session库，结束后删除，不读写产品状态。

    步骤与每一步失败时的报告结论：
    1. `allow_network`不严格为True：`network_not_enabled`，不创建Provider。
    2. 把配置序列化后重新校验：失败为`configuration_invalid`。
    3. 用工厂创建Provider上下文：`ImportError`为`dependency_missing`，`ValueError`为
       `configuration_invalid`，其他异常为`internal_error`。
    4. 进入Provider上下文，在临时目录里执行场景并核对（`_exercise`）：`KernelError`为
       `runtime_failed`并带失败分类，其他异常为`internal_error`；检查不符的结论由报告本身给出。

    Args:
        config: 验收配置；这里会重新校验一次，绕过校验构造的对象不能放宽上限。
        allow_network: 必须严格为True才会创建Provider、读取凭据或发出请求。
        provider_factory: 替换内置Provider的工厂。

    Returns:
        验收报告。`asyncio.CancelledError`与`KeyboardInterrupt`不被捕获，原样传播。
    """
    execution: Execution = "injected" if provider_factory is not None else "sdk_default"
    if allow_network is not True:
        return SmokeReport(
            reason="network_not_enabled", execution=execution, attempts_started=0, tool_calls=0
        )
    try:
        checked = SmokeConfig.model_validate_json(config.model_dump_json())
    except ValueError:
        return SmokeReport(reason="configuration_invalid", execution=execution)
    try:
        context = (provider_factory or _create_sdk_provider)(checked)
    except ImportError:
        return SmokeReport(reason="dependency_missing", execution=execution)
    except ValueError:
        return SmokeReport(reason="configuration_invalid", execution=execution)
    except Exception:
        return SmokeReport(reason="internal_error", execution=execution)
    try:
        async with context as provider:
            with TemporaryDirectory(prefix="harnessix-smoke-") as directory:
                report = await _exercise(checked, execution, provider, Path(directory))
        return report
    except KernelError as error:
        return SmokeReport(
            reason="runtime_failed",
            execution=execution,
            failure_category=error.to_failure().category,
        )
    except Exception:
        # 不捕获 CancelledError / KeyboardInterrupt；上下文先完成资源清理。
        return SmokeReport(reason="internal_error", execution=execution)
