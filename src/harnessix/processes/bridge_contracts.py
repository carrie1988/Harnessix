"""Agent调用与Process Action的持久身份契约；不依赖Agent运行时。"""

from pathlib import Path
from typing import Literal, Self
from uuid import UUID, uuid5

from pydantic import Field, field_validator, model_validator

from harnessix.domain.digests import digest
from harnessix.tools.contracts import ReadContract, Revision

# Process Action工具版本的固定前缀；完整版本是该前缀加`.`和64位十六进制的宿主绑定指纹。
PROCESS_ACTION_POLICY: Literal["host-process-action/v1"] = "host-process-action/v1"
# AgentProcessCallPlan的版本，同时作为各身份摘要的域标签，避免与其他用途的摘要相撞。
PROCESS_AGENT_POLICY: Literal["agent-host-process/v1"] = "agent-host-process/v1"
# 审批请求可以携带AgentProcessCallPlan的两个模型工具名。现行产品不再登记这两个工具，
# 它们只出现在Session历史里的审批记录中。
PROCESS_AGENT_FRONTENDS = frozenset({"host.process", "run_tests"})
# 由稳定调用身份派生Action ID（UUIDv5）时使用的固定命名空间；改动它会使已记录的Action ID全部对不上。
PROCESS_ACTION_NAMESPACE = UUID("6bdd9f7c-58cf-56ba-9561-45aa4030bf71")


def process_call_request_id(
    thread_id: UUID,
    turn_id: UUID,
    call_id: UUID,
    workspace: str,
    call_fingerprint: str,
) -> str:
    """生成不含Action状态的稳定Agent调用身份。

    Args:
        thread_id: 调用所在的Thread。
        turn_id: 调用所在的Turn。
        call_id: 模型工具调用的ID。
        workspace: Thread的Workspace绝对路径。
        call_fingerprint: Session对该工具调用计算的请求指纹（64 位十六进制）。

    Returns:
        以`agent-host-process/v1`为域标签、对上述五项求出的规范JSON SHA-256（64 位小写十六进制）。
    """
    return digest(
        (
            PROCESS_AGENT_POLICY,
            str(thread_id),
            str(turn_id),
            str(call_id),
            workspace,
            call_fingerprint,
        )
    )


def process_action_identity(
    request_id: str,
    action_fingerprint: str,
    action_tool_version: str,
    binding_fingerprint: str,
    principal_fingerprint: str,
) -> str:
    """把稳定请求身份与Action的指纹、工具版本、宿主绑定和主体指纹合成一个摘要。

    Action ID与幂等键都由它派生，所以同一次Agent调用在同一宿主绑定下重放时得到相同的Action。

    Args:
        request_id: `process_call_request_id`给出的稳定调用身份。
        action_fingerprint: Action请求的指纹。
        action_tool_version: Process Action工具版本（`host-process-action/v1.<绑定指纹>`）。
        binding_fingerprint: 宿主绑定指纹（`HostProcessRuntime.binding_fingerprint`）。
        principal_fingerprint: 发起调用的主体的指纹。

    Returns:
        64 位小写十六进制的规范JSON SHA-256摘要。
    """
    return digest(
        (
            PROCESS_AGENT_POLICY,
            request_id,
            action_fingerprint,
            action_tool_version,
            binding_fingerprint,
            principal_fingerprint,
        )
    )


def process_binding_from_version(version: str) -> str:
    """从Process Action工具版本中取出宿主绑定指纹。

    Args:
        version: Process Action工具版本字符串。

    Returns:
        版本里`host-process-action/v1.`之后的 64 位小写十六进制绑定指纹。

    Raises:
        ValueError: 版本不是`host-process-action/v1.`加64位小写十六进制的形式。
    """
    prefix = f"{PROCESS_ACTION_POLICY}."
    binding = version.removeprefix(prefix)
    if (
        not version.startswith(prefix)
        or len(binding) != 64
        or any(character not in "0123456789abcdef" for character in binding)
    ):
        raise ValueError("进程Action工具版本缺少有效宿主绑定")
    return binding


class AgentProcessCallPlan(ReadContract):
    """可进入Agent事件的有界计划；完整argv仍由ToolCall和Action保存。"""

    # 计划格式版本，固定为`agent-host-process/v1`。
    version: Literal["agent-host-process/v1"] = PROCESS_AGENT_POLICY
    thread_id: UUID  # 调用所在的Thread。
    turn_id: UUID  # 调用所在的Turn。
    call_id: UUID  # 模型工具调用的ID。
    # Thread的Workspace，绝对路径，1～4096 个字符。
    workspace: str = Field(min_length=1, max_length=4096)
    # Session对该工具调用计算的请求指纹。
    call_fingerprint: Revision
    # 由前五项派生的稳定调用身份（`process_call_request_id`）。
    request_id: Revision
    # 由稳定调用身份派生的Action ID（`PROCESS_ACTION_NAMESPACE`下的UUIDv5）。
    action_id: UUID
    # Action请求的指纹；Action Journal的审批记录绑定的是它。
    action_fingerprint: Revision
    # Process Action工具版本，`host-process-action/v1.<宿主绑定指纹>`，1～128 个字符。
    action_tool_version: str = Field(min_length=1, max_length=128)
    # 宿主绑定指纹，必须等于工具版本里的那一段。
    binding_fingerprint: Revision
    # 发起调用的主体的指纹。
    principal_fingerprint: Revision
    # 幂等键，固定为`agent-process:<Action身份摘要>`。
    idempotency_key: str = Field(min_length=1, max_length=256)
    # 请求的程序名，格式同`ProcessRequest.program`。
    program: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
    # 请求参数元组的规范JSON SHA-256；计划里不保存参数原文。
    arguments_sha256: Revision
    # 请求的超时，单位秒，大于 0 且不超过 3600。
    timeout_seconds: float = Field(gt=0, le=3600, allow_inf_nan=False)
    # 除本字段外整份计划的规范JSON SHA-256；Session审批请求绑定的是它。
    approval_fingerprint: Revision

    @field_validator("workspace")
    @classmethod
    def absolute_workspace(cls, value: str) -> str:
        """校验工作区是绝对路径。"""
        if not Path(value).is_absolute():
            raise ValueError("Process调用工作区必须使用绝对路径")
        return value

    @model_validator(mode="after")
    def validate_binding(self) -> Self:
        """校验请求身份、Action ID、幂等键、宿主绑定和审批指纹都能由本计划的其余字段重新算出。"""
        request_id = process_call_request_id(
            self.thread_id,
            self.turn_id,
            self.call_id,
            self.workspace,
            self.call_fingerprint,
        )
        identity = process_action_identity(
            request_id,
            self.action_fingerprint,
            self.action_tool_version,
            self.binding_fingerprint,
            self.principal_fingerprint,
        )
        if self.request_id != request_id:
            raise ValueError("Process稳定请求与Agent调用归属不一致")
        if self.action_id != uuid5(PROCESS_ACTION_NAMESPACE, identity):
            raise ValueError("Process Action ID与稳定调用身份不一致")
        if self.idempotency_key != f"agent-process:{identity}":
            raise ValueError("Process幂等键与稳定调用身份不一致")
        if process_binding_from_version(self.action_tool_version) != self.binding_fingerprint:
            raise ValueError("Process工具版本与宿主绑定不一致")
        if self.approval_fingerprint != digest(
            self.model_dump(mode="json", exclude={"approval_fingerprint"})
        ):
            raise ValueError("Process审批指纹与完整调用计划不一致")
        return self
