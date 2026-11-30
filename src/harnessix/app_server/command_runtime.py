"""协议命令的持久幂等生命周期；不复制Agent状态机或更改命令身份。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import suppress
from uuid import UUID

from pydantic import JsonValue

from harnessix.agent.runtime import AgentRuntime
from harnessix.domain.errors import KernelError
from harnessix.protocol.contracts import CommandParams, ProtocolModel, validate_protocol_input
from harnessix.protocol.requests import ProtocolRequestError, ProtocolRequestStore


class AgentServiceError(RuntimeError):
    """应用服务向协议层报告的失败：只带稳定错误码与可以公开的说明。

    Attributes:
        code: 稳定的机器可读标识，原样进入错误Response的`data.code`。
        message: 说明文字；写入账本或发给客户端之前都要经过公开数据保护。
        retryable: 原样重试是否可能成功。
    """

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        """创建一个服务层失败。

        Args:
            code: 稳定错误码，原样进入错误Response的`data.code`。
            message: 说明文字；写入账本或发给客户端之前都要经过公开数据保护。
            retryable: 原样重试是否可能成功；默认假。
        """
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def service_error(error: KernelError | ProtocolRequestError) -> AgentServiceError:
    """把内核或账本错误转成服务层错误，保留稳定错误码和重试标志；说明文字须经公开数据保护后才可存储
    或返
    回。

    Args:
        error: 内核的`KernelError`或账本的`ProtocolRequestError`。

    Returns:
        错误码与说明相同的`AgentServiceError`；只有`KernelError`带过来的`retryable`为真时才可重试，
        账本错误一律不可重试。
    """
    return AgentServiceError(
        error.code, str(error), retryable=isinstance(error, KernelError) and error.retryable
    )


async def execute_command[Params: CommandParams, Result: ProtocolModel](
    runtime: AgentRuntime,
    requests: ProtocolRequestStore,
    client_instance_id: UUID,
    method: str,
    params: Params,
    operation: Callable[[], Awaitable[Result]],
    result_model: type[Result],
    *,
    after_result: Callable[[Result], None] | None = None,
) -> Result:
    """按幂等语义执行一条协议命令：认领、执行或重放、结算。

    顺序是：整条命令的输入先过公开数据保护；在账本里认领；账本已有终态时重放它（成功结果重新
    解析后返回，失败结果重新抛出）；否则执行`operation`，结果通过公开数据保护后记为`completed`。
    `KernelError`与账本错误转成`AgentServiceError`并记为`failed`（`idempotency_conflict`不改写
    原记录）。其他异常不结算，记录保持`accepted`，同一命令重发时会再次执行`operation`，
    因此`operation`自身必须按request_id幂等。

    步骤与失败去向：
    1. 输入保护：客户端身份、方法与参数整体通过`validate_public_input`；失败时抛出对应的
       `AgentServiceError`，账本不认领。
    2. 认领：`requests.claim`按客户端身份与`request_id`认领；指纹不同时为`idempotency_conflict`。
    3. 账本已有终态：先对记下的结果做出站保护；`completed`重新解析成`result_model`后返回，
       `failed`按记下的错误码重新抛出（`_replay_failure`）。
    4. 执行`operation`，结果通过出站保护后记为`completed`并返回。
    5. 第2至4步抛出`KernelError`或`ProtocolRequestError`时，由`_settle_failure`把失败记为
       `failed`（未认领或`idempotency_conflict`时不记），再抛出。

    Args:
        runtime: 提供公开数据保护的Agent Runtime。
        requests: 命令幂等账本。
        client_instance_id: 握手时确定的客户端身份。
        method: 协议方法名，与参数一起构成命令指纹。
        params: 已通过合同校验的参数。
        operation: 真正执行命令的协程。
        result_model: 结果合同；重放时用它解析账本里的结果。
        after_result: 结果确定可以公开之后调用的回调（执行与重放都会调用），用来调度后台工作。

    Returns:
        命令的结果。

    Raises:
        AgentServiceError: 输入或输出未通过公开数据保护、命令失败、重放到失败结果，或
            `idempotency_conflict`。
    """
    # 第1步：整条命令（客户端身份、方法、线上形状的参数）先过入站保护；失败时账本不认领。
    wire = params.model_dump(mode="json", by_alias=True)
    try:
        await runtime.validate_public_input(
            {"client_instance_id": str(client_instance_id), "method": method, "params": wire}
        )
    except KernelError as error:
        raise service_error(error) from None
    claimed = False
    try:
        # 第2步：认领；`claimed`标记之后的失败才需要记入账本。
        claim = await requests.claim(
            client_instance_id,
            params.request_id,
            method,
            wire,
        )
        claimed = True
        # 第3步：账本已有终态时先做出站保护，再重放成功结果或失败。
        if claim.record.state != "accepted":
            await runtime.validate_public_output(claim.record.outcome)
        if claim.record.state == "completed":
            result = validate_protocol_input(result_model, claim.record.outcome)
            if after_result is not None:
                after_result(result)
            return result
        if claim.record.state == "failed":
            raise _replay_failure(claim.record.outcome)
        # 第4步：首次执行（或上次执行没有结算、记录仍是`accepted`时再次执行）。
        result = await operation()
        await runtime.validate_public_output(result.model_dump(mode="json", by_alias=True))
        await requests.complete(
            client_instance_id,
            params.request_id,
            result.model_dump(mode="json", by_alias=True),
        )
        if after_result is not None:
            after_result(result)
        return result
    # 第5步：内核与账本错误结算为`failed`后抛出；其他异常不结算，记录保持`accepted`。
    except (KernelError, ProtocolRequestError) as error:
        # 认领之前的失败没有账本记录可写；`idempotency_conflict`属于另一条命令的记录，不能改写。
        should_record = claimed and error.code != "idempotency_conflict"
        failure = await _settle_failure(
            runtime,
            requests,
            client_instance_id,
            params.request_id,
            error,
            should_record=should_record,
        )
        raise failure from None


def _replay_failure(outcome: object) -> AgentServiceError:
    """把账本里记下的失败结果重建成错误。

    缺少错误码或说明时分别用`command_failed`与“协议命令失败”；
    只有`retryable`严格为`True`时才可重试。

    Args:
        outcome: 账本记录的`outcome`，正常是`_failure_outcome`写下的对象。

    Returns:
        重建的`AgentServiceError`；记录不是对象时为`command_failed`。
    """
    if isinstance(outcome, dict):
        return AgentServiceError(
            str(outcome.get("code", "command_failed")),
            str(outcome.get("message", "协议命令失败")),
            retryable=outcome.get("retryable") is True,
        )
    return AgentServiceError("command_failed", "协议命令失败")


async def _settle_failure(
    runtime: AgentRuntime,
    requests: ProtocolRequestStore,
    client_instance_id: UUID,
    request_id: str,
    error: KernelError | ProtocolRequestError,
    *,
    should_record: bool,
) -> AgentServiceError:
    """把命令失败转成可公开的错误，需要时记入账本，返回要抛给协议层的错误。

    流程：
    1. 转成服务层错误，并对它的失败结果做出站保护；保护本身失败时改用保护失败的错误；
    2. `should_record`为真时把这份错误记为命令的`failed`结果；
       记账失败（`ProtocolRequestError`）被忽略，客户端仍收到同一个错误，记录保持`accepted`。

    Args:
        runtime: 提供公开数据保护的Agent Runtime。
        requests: 命令幂等账本。
        client_instance_id: 握手时确定的客户端身份。
        request_id: 命令的幂等身份。
        error: 命令执行或账本操作抛出的错误。
        should_record: 为真时记入账本；命令尚未认领或错误是`idempotency_conflict`时调用方传假。

    Returns:
        要抛给协议层的错误。
    """
    failure = service_error(error)
    try:
        await runtime.validate_public_output(_failure_outcome(failure))
    except KernelError as protection_error:
        failure = service_error(protection_error)
    if should_record:
        with suppress(ProtocolRequestError):
            await requests.fail(client_instance_id, request_id, _failure_outcome(failure))
    return failure


def _failure_outcome(failure: AgentServiceError) -> dict[str, JsonValue]:
    """构造账本与出站保护共用的失败结果形状：错误码、说明与是否可重试。

    Args:
        failure: 服务层错误。

    Returns:
        `{"code": ..., "message": ..., "retryable": ...}`。
    """
    return {"code": failure.code, "message": failure.message, "retryable": failure.retryable}
