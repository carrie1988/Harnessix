"""产品客户端本地恢复元数据合同。"""

from __future__ import annotations

import hashlib
import json
from typing import Literal, Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

# 客户端状态文件的字节上限；超过即拒绝读写。
MAX_CLIENT_STATE_BYTES = 1024 * 1024
# 状态文件里最多记录多少个Thread的游标。
MAX_CLIENT_THREAD_CURSORS = 1000
# JSON数值能精确表示的最大整数（2^53-1）；游标、命令序号与Revision都不得超过它。
MAX_SAFE_JSON_INTEGER = 9_007_199_254_740_991
# Workspace身份（规范化后的路径文本）的UTF-8字节上限。
_WORKSPACE_IDENTITY_MAX_BYTES = 16 * 1024


# 客户端本地状态合同的基类：拒绝未知字段、不可变、严格类型、不接受非有限数值。
class ProductUIContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class ClientThreadCursor(ProductUIContract):
    """一个Thread最近确认的服务端持久事件游标。"""

    thread_id: UUID
    cursor: int = Field(ge=0, le=MAX_SAFE_JSON_INTEGER, strict=True)


# 终端界面保存在工作区状态目录里的恢复元数据（client-state.json），由ClientStateStore读写。
# 只有身份、命令序号与游标，没有会话正文。校验器保证两点：thread_cursors按Thread ID排序且不重复；
# digest等于除它自己以外全部字段的规范JSON的SHA-256，不符即视为文件损坏。
class ClientStateV1(ProductUIContract):
    """不含会话正文的版本化客户端恢复状态。"""

    spec_version: Literal["harnessix.client-state/v1"] = "harnessix.client-state/v1"
    client_instance_id: UUID
    workspace_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 下一条命令要用的序号；每分配一个request_id加一，先写盘再使用。
    next_command_sequence: int = Field(ge=1, le=MAX_SAFE_JSON_INTEGER, strict=True)
    selected_thread_id: UUID | None = None
    thread_cursors: tuple[ClientThreadCursor, ...] = Field(
        default=(), max_length=MAX_CLIENT_THREAD_CURSORS
    )
    # 建立连接时写False，正常关闭时写True。
    clean_shutdown: bool = True
    # 每次变更加一。
    state_revision: int = Field(ge=1, le=MAX_SAFE_JSON_INTEGER, strict=True)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_canonical_state(self) -> Self:
        """游标必须按Thread ID排序且不重复；digest必须与其余字段一致。"""
        identities = tuple(str(item.thread_id) for item in self.thread_cursors)
        if identities != tuple(sorted(identities)) or len(set(identities)) != len(identities):
            raise ValueError("Thread Cursor必须唯一且按Thread ID排序")
        if self.digest != client_state_digest(self):
            raise ValueError("客户端状态摘要不一致")
        return self

    def cursor_for(self, thread_id: UUID) -> int:
        """该Thread最近确认的持久事件游标；没有记录时为0。"""
        return next(
            (item.cursor for item in self.thread_cursors if item.thread_id == thread_id),
            0,
        )


# 一次命令身份分配的结果，由ClientStateStore在写盘之后返回。request_id由客户端身份与序号确定
# （见command_request_id）；state_revision是这次分配写盘后的状态Revision。
class ClientCommandAllocation(ProductUIContract):
    request_id: str = Field(pattern=r"^tui-[0-9a-f]{32}-[0-9a-z]+$", max_length=80)
    sequence: int = Field(ge=1, le=MAX_SAFE_JSON_INTEGER, strict=True)
    state_revision: int = Field(ge=1, le=MAX_SAFE_JSON_INTEGER, strict=True)


def workspace_identity_fingerprint(workspace_identity: str) -> str:
    """摘要化产品边界已规范化的Workspace身份，不持久化原文。"""

    if type(workspace_identity) is not str:
        raise ValueError("Workspace身份必须是字符串")
    encoded = workspace_identity.encode("utf-8")
    if (
        not workspace_identity.strip()
        or b"\0" in encoded
        or len(encoded) > _WORKSPACE_IDENTITY_MAX_BYTES
    ):
        raise ValueError("Workspace身份无效")
    return hashlib.sha256(b"harnessix-workspace-identity/v1\0" + encoded).hexdigest()


def client_state_digest(state: ClientStateV1) -> str:
    """状态的完整性摘要：除`digest`以外全部字段的规范JSON（键排序、紧凑分隔）的SHA-256。"""
    body = json.dumps(
        state.model_dump(mode="json", exclude={"digest"}, warnings="error"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def new_client_state(workspace_fingerprint: str) -> ClientStateV1:
    """为一个工作区生成初始状态：随机的客户端身份，命令序号从1开始，没有选中的Thread与游标。"""
    candidate = ClientStateV1.model_construct(
        client_instance_id=uuid4(),
        workspace_fingerprint=workspace_fingerprint,
        next_command_sequence=1,
        selected_thread_id=None,
        thread_cursors=(),
        clean_shutdown=True,
        state_revision=1,
        digest="0" * 64,
    )
    return ClientStateV1(
        **candidate.model_dump(exclude={"digest"}),
        digest=client_state_digest(candidate),
    )


def evolve_client_state(state: ClientStateV1, **changes: object) -> ClientStateV1:
    """在`state`上应用`changes`，得到Revision加一、摘要重新计算并通过完整校验的新状态。

    Raises:
        ValueError: Revision已到上限，或变更后的状态不符合合同（含`pydantic.ValidationError`）。
    """

    if state.state_revision >= MAX_SAFE_JSON_INTEGER:
        raise ValueError("客户端状态Revision已耗尽")
    candidate = state.model_copy(
        update={
            **changes,
            "state_revision": state.state_revision + 1,
            "digest": "0" * 64,
        }
    )
    sealed = candidate.model_copy(update={"digest": client_state_digest(candidate)})
    return ClientStateV1.model_validate_json(sealed.model_dump_json(), strict=True)


def command_request_id(client_instance_id: UUID, sequence: int) -> str:
    """命令的request_id：`tui-<客户端身份的32位十六进制>-<序号的36进制>`。

    同一身份与序号总得到同一个值，所以重发一条命令时不需要另存它的request_id。

    Raises:
        ValueError: 序号不是1到`MAX_SAFE_JSON_INTEGER`之间的整数。
    """
    if type(sequence) is not int or not 1 <= sequence <= MAX_SAFE_JSON_INTEGER:
        raise ValueError("命令序列无效")
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    digits: list[str] = []
    remaining = sequence
    while remaining:
        remaining, digit = divmod(remaining, 36)
        digits.append(alphabet[digit])
    return f"tui-{client_instance_id.hex}-{''.join(reversed(digits))}"
