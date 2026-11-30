"""协议命令的持久幂等生命周期；不复制Agent状态机或更改命令身份。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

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
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def service_error(error: KernelError | ProtocolRequestError) -> AgentServiceError:
    """保留稳定错误码和重试标志；正文须经公开保护后才可存储或返回。"""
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
    wire = params.model_dump(mode="json", by_alias=True)
    try:
        await runtime.validate_public_input(
            {"client_instance_id": str(client_instance_id), "method": method, "params": wire}
        )
    except KernelError as error:
        raise service_error(error) from None
    claimed = False
    try:
        claim = await requests.claim(
            client_instance_id,
            params.request_id,
            method,
            wire,
        )
        claimed = True
        if claim.record.state != "accepted":
            await runtime.validate_public_output(claim.record.outcome)
        if claim.record.state == "completed":
            result = validate_protocol_input(result_model, claim.record.outcome)
            if after_result is not None:
                after_result(result)
            return result
        if claim.record.state == "failed":
            outcome = claim.record.outcome
            if isinstance(outcome, dict):
                raise AgentServiceError(
                    str(outcome.get("code", "command_failed")),
                    str(outcome.get("message", "协议命令失败")),
                    retryable=outcome.get("retryable") is True,
                )
            raise AgentServiceError("command_failed", "协议命令失败")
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
    except (KernelError, ProtocolRequestError) as error:
        failure = service_error(error)
        try:
            await runtime.validate_public_output(
                {
                    "code": failure.code,
                    "message": failure.message,
                    "retryable": failure.retryable,
                }
            )
        except KernelError as protection_error:
            failure = service_error(protection_error)
        if claimed and error.code != "idempotency_conflict":
            try:
                await requests.fail(
                    client_instance_id,
                    params.request_id,
                    {
                        "code": failure.code,
                        "message": failure.message,
                        "retryable": failure.retryable,
                    },
                )
            except ProtocolRequestError:
                pass
        raise failure from None
