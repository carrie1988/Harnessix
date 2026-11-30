"""新事件的完整正文保护与认证Seal核心；不自动追认旧事件或授予公开读取权限。"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Annotated, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.publication import (
    PUBLIC_PROTECTION_POLICY,
    PublicOutputProtection,
    protect_json,
    protect_jsonl,
)
from harnessix.thread.models import AgentEvent

# 事件Seal序列化后的字节上限；证明表的CHECK约束用的是同一个值。
MAX_SEAL_BYTES = 4096
# 单个事件正文的字节上限（1 MiB）；更大的正文不签发，也不验证。
_MAX_EVENT_BODY_BYTES = 1024 * 1024
# Scope元数据的上限：绑定条目个数、每个字段值的字符数、规范JSON的字节数。
_MAX_SCOPE_BINDING_COUNT = 32
_MAX_SCOPE_FIELD_CHARS = 256
_MAX_SCOPE_CONTEXT_BYTES = 32 * 1024
# 事件Seal的MAC域前缀，与Store身份、检查点、Artifact的Seal相区分。
_DOMAIN = b"harnessix.session-event-seal/v1\x00"
# 小写十六进制的SHA-256摘要。
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", strict=True)]


class PublicationScope(PublicOutputProtection, Protocol):
    """签发者必须绑定一个有独立身份的冻结材料快照，不接受无保护签发。"""

    def publication_context(self) -> dict[str, object]:
        """返回Scope的身份与版本元数据，不含材料值。

        形状固定为`{"scope_id": <UUID字符串>, "bindings": [{"name": ..., "version": ...}, ...]}`；
        签发方对它取摘要写入Seal，并在每次签发前确认它没有变化。
        """
        ...


class EventPublicationSeal(BaseModel):
    """认证原事件身份、版本和原字节；不包含正文、材料值或可执行恢复授权。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    seal_version: Annotated[int, Field(ge=1, le=1)] = 1
    policy: Literal["harnessix.public-output-protection/v1"] = (
        "harnessix.public-output-protection/v1"
    )
    key_id: UUID
    store_id: UUID
    thread_id: UUID
    event_id: UUID
    sequence: Annotated[int, Field(ge=1)]
    # 原声明的缺省版本保持20；新签发必须显式绑定正文的当前版本22。
    event_schema_version: Annotated[int, Field(ge=20, le=22)] = 20
    scope_sha256: Digest
    body_sha256: Digest
    tag: Digest


def _failure(code: str) -> KernelError:
    """构造事件保护失败的错误；所有失败共用同一条消息，只以错误码区分原因。"""
    return KernelError(code, "事件保护证明不可用或不匹配")


def _claims(seal: EventPublicationSeal) -> bytes:
    """域分离的规范声明；MAC字段自身不参与MAC输入。"""
    return (
        _DOMAIN
        + json.dumps(
            seal.model_dump(mode="json", exclude={"tag"}, warnings="error"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    )


def _digest_scope_context(protection: PublicationScope) -> str:
    """校验Scope元数据的形状与大小，返回其规范JSON的SHA-256。

    读取或校验中的任何异常都收敛为`publication_scope_unavailable`，不向上暴露Scope实现的错误。
    """
    try:
        value = protection.publication_context()
        _validate_scope_context(value)
        body = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        if len(body) > _MAX_SCOPE_CONTEXT_BYTES:
            raise ValueError
        return hashlib.sha256(body).hexdigest()
    except Exception:
        raise _failure("publication_scope_unavailable") from None


def _validate_scope_context(value: object) -> None:
    """校验Scope元数据的形状。

    元数据必须恰好有`scope_id`与`bindings`两个键：`scope_id`是规范形式的UUID字符串；`bindings`
    是至多 32 个条目的列表，每个条目的规则见`_validate_scope_binding`。

    Raises:
        ValueError: 任一条件不成立。
    """
    if type(value) is not dict or set(value) != {"scope_id", "bindings"}:
        raise ValueError
    scope_id = value["scope_id"]
    if type(scope_id) is not str or str(UUID(scope_id)) != scope_id:
        raise ValueError
    bindings = value["bindings"]
    if type(bindings) is not list or len(bindings) > _MAX_SCOPE_BINDING_COUNT:
        raise ValueError
    for binding in bindings:
        _validate_scope_binding(binding)


def _validate_scope_binding(binding: object) -> None:
    """校验Scope元数据的一个绑定条目：恰有`name`与`version`两个键，值都是 1 到 256 个字符的字符串。

    Raises:
        ValueError: 条件不成立。
    """
    if type(binding) is not dict or set(binding) != {"name", "version"}:
        raise ValueError
    if any(
        type(field) is not str or not 1 <= len(field) <= _MAX_SCOPE_FIELD_CHARS
        for field in binding.values()
    ):
        raise ValueError


def _verify_event(
    key_id: UUID,
    key: bytearray,
    encoded_seal: bytes,
    body: bytes,
    store_id: UUID,
    thread_id: UUID,
    event_id: UUID,
    sequence: int,
) -> AgentEvent:
    """先约束输入与原身份，再验证MAC和完整正文摘要，不反序列化未经认证的事件。

    步骤（任一步不成立即抛错，后面的步骤不再执行）：

    1. 输入的类型与大小合法（见`_require_well_formed_inputs`）。
    2. 解析Seal；Seal记录的密钥、Store、Thread、事件与序号必须等于调用方给出的身份。
    3. Seal的MAC正确，且Seal记录的正文摘要等于`body`的SHA-256（见`_require_authentic_body`）。
    4. 到这一步才解析事件正文；事件的Schema版本与身份必须等于Seal记录的值。

    Raises:
        KernelError: `publication_event_invalid`——输入不合法；`publication_history_unproven`——
            Seal无法解析、身份不符、MAC或正文摘要不符、事件解析失败或与Seal不符。
    """
    _require_well_formed_inputs(encoded_seal, body, (store_id, thread_id, event_id), sequence)
    try:
        seal = EventPublicationSeal.model_validate_json(encoded_seal)
    except Exception:
        raise _failure("publication_history_unproven") from None
    if (seal.key_id, seal.store_id, seal.thread_id, seal.event_id, seal.sequence) != (
        key_id,
        store_id,
        thread_id,
        event_id,
        sequence,
    ):
        raise _failure("publication_history_unproven")
    _require_authentic_body(seal, key, body)
    try:
        # 只在原MAC和完整正文摘要验证通过后解析，禁止把新事实声明为旧版本。
        event = AgentEvent.model_validate_json(body)
    except Exception:
        raise _failure("publication_history_unproven") from None
    if (event.schema_version, event.thread_id, event.event_id, event.sequence) != (
        seal.event_schema_version,
        thread_id,
        event_id,
        sequence,
    ):
        raise _failure("publication_history_unproven")
    return event


def _require_well_formed_inputs(
    encoded_seal: bytes, body: bytes, identities: tuple[UUID, UUID, UUID], sequence: int
) -> None:
    """要求验证输入的类型与大小合法，在解析任何内容之前拒绝畸形输入。

    `encoded_seal`必须是 1 到`MAX_SEAL_BYTES`字节的`bytes`，否则抛出`publication_history_unproven`；
    `body`必须是不超过 1 MiB 的`bytes`，`identities`（Store、Thread、事件）必须都是`UUID`，
    `sequence`必须是不小于 1 的整数，否则抛出`publication_event_invalid`。
    """
    if type(encoded_seal) is not bytes or not 1 <= len(encoded_seal) <= MAX_SEAL_BYTES:
        raise _failure("publication_history_unproven")
    if type(body) is not bytes or len(body) > _MAX_EVENT_BODY_BYTES:
        raise _failure("publication_event_invalid")
    if any(type(value) is not UUID for value in identities) or (
        type(sequence) is not int or sequence < 1
    ):
        raise _failure("publication_event_invalid")


def _require_authentic_body(seal: EventPublicationSeal, key: bytearray, body: bytes) -> None:
    """要求Seal的MAC由`key`签发，且Seal记录的正文摘要等于`body`的SHA-256；两项都用常数时间比较。

    Raises:
        KernelError: `publication_history_unproven`。
    """
    actual = hmac.digest(key, _claims(seal), "sha256").hex()
    if not hmac.compare_digest(seal.tag, actual) or not hmac.compare_digest(
        seal.body_sha256, hashlib.sha256(body).hexdigest()
    ):
        raise _failure("publication_history_unproven")


class EventPublicationAuthority:
    """绑定独立持久密钥与原Scope；签发经保护的新事件、验证来源认证，不持有Store。"""

    def __init__(self, key_id: UUID, key: bytes | bytearray, protection: PublicationScope) -> None:
        """`key`必须是32字节，本对象保存自己的可变副本；构造时记下Scope元数据的摘要。

        Raises:
            KernelError: `publication_key_unavailable`、`publication_policy_unsupported`、
                `publication_scope_unavailable`。
        """
        if type(key_id) is not UUID or type(key) not in (bytes, bytearray) or len(key) != 32:
            raise _failure("publication_key_unavailable")
        if PUBLIC_PROTECTION_POLICY != "harnessix.public-output-protection/v1":
            raise _failure("publication_policy_unsupported")
        self._context_sha256 = _digest_scope_context(protection)
        self._protection = protection
        self._key_id = key_id
        self._key = bytearray(key)
        self._closed = False

    def _ensure_open(self) -> None:
        if self._closed:
            raise _failure("publication_key_unavailable")

    def _ensure_original_scope(self) -> None:
        """要求密钥仍可用，且Scope元数据与构造时相同（否则`publication_scope_changed`）。"""
        self._ensure_open()
        if _digest_scope_context(self._protection) != self._context_sha256:
            raise _failure("publication_scope_changed")

    async def issue_new_event(
        self, store_id: UUID, event: AgentEvent, cancel: CancelToken
    ) -> tuple[bytes, EventPublicationSeal]:
        """返回经原Scope保护的冻结字节与Seal；只有新事件CAS事务可持久提交此候选。"""
        self._ensure_original_scope()
        if (
            type(store_id) is not UUID
            or type(event) is not AgentEvent
            or event.schema_version != 22
        ):
            raise _failure("publication_event_invalid")
        try:
            frozen = event.model_copy(deep=True)
            native = frozen.model_dump(mode="json", warnings="error")
        except Exception:
            raise _failure("publication_event_invalid") from None
        # 先对整个原生树执行既有预算，不能先把无限嵌套正文编码成巨型字节串。
        await protect_json(self._protection, native, cancel)
        try:
            # 使用冻结事件的正式编码；公开检查端口不能改写后续提交的原字节。
            body = frozen.model_dump_json(warnings="error").encode()
            if len(body) > 1024 * 1024:
                raise ValueError
            # 严格嵌套合同允许JSON UUID/时间，不接受Python模式强制转换。
            frozen = AgentEvent.model_validate_json(body)
        except Exception:
            raise _failure("publication_event_invalid") from None
        await protect_jsonl(self._protection, body, cancel)
        self._ensure_original_scope()
        candidate = EventPublicationSeal(
            key_id=self._key_id,
            store_id=store_id,
            thread_id=frozen.thread_id,
            event_id=frozen.event_id,
            sequence=frozen.sequence,
            event_schema_version=frozen.schema_version,
            scope_sha256=self._context_sha256,
            body_sha256=hashlib.sha256(body).hexdigest(),
            tag="0" * 64,
        )
        sealed = candidate.model_copy(
            update={"tag": hmac.digest(self._key, _claims(candidate), "sha256").hex()}
        )
        await protect_json(self._protection, sealed.model_dump(mode="json"), cancel)
        self._ensure_original_scope()
        return body, sealed

    def verify_event(
        self,
        encoded_seal: bytes,
        body: bytes,
        *,
        store_id: UUID,
        thread_id: UUID,
        event_id: UUID,
        sequence: int,
    ) -> AgentEvent:
        """只证明原事件来源与完整性；调用方仍须在公开/模型出站点检查当前材料。"""
        self._ensure_open()
        return _verify_event(
            self._key_id,
            self._key,
            encoded_seal,
            body,
            store_id,
            thread_id,
            event_id,
            sequence,
        )

    def close(self) -> None:
        """清零本对象持有的可变密钥副本；不承诺调用者的不可变副本已擦除。"""
        if not self._closed:
            self._key[:] = b"\0" * len(self._key)
            self._closed = True


def original_artifact_scope_digest(
    authority: EventPublicationAuthority, protection: PublicOutputProtection
) -> str:
    """新Artifact必须复用Session冻结Scope，不能由另一个弱保护替身签发。"""
    authority._ensure_original_scope()
    if protection is not authority._protection:
        raise _failure("publication_scope_changed")
    return authority._context_sha256
