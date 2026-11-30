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

# 事件Seal序列化后的字节上限：4096字节；证明表的CHECK约束用的是同一个值，读取SQL按4097字节截断。
MAX_SEAL_BYTES = 4096
# 单个事件正文的上限，单位是UTF-8字节：1 MiB；更大的正文不签发，也不验证。
_MAX_EVENT_BODY_BYTES = 1024 * 1024
# Scope元数据的上限：绑定条目的最大个数，32个。
_MAX_SCOPE_BINDING_COUNT = 32
# 绑定条目里`name`与`version`各自的最大长度，单位是Unicode字符数：256个字符。
_MAX_SCOPE_FIELD_CHARS = 256
# Scope元数据规范JSON的最大字节数：32 KiB。
_MAX_SCOPE_CONTEXT_BYTES = 32 * 1024
# 事件Seal的MAC域前缀，与Store身份、检查点、Artifact的Seal相区分。
_DOMAIN = b"harnessix.session-event-seal/v1\x00"
# 小写十六进制的SHA-256摘要（64个字符），严格模式下只接受字符串；
# 本模块与`store_publication`的Seal合同共用。
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", strict=True)]


class PublicationScope(PublicOutputProtection, Protocol):
    """签发事件Seal时使用的保护Scope：在公开输出保护能力之外，还要提供一个有独立身份的冻结材料快照的
    元
    数据。

    签发者不接受无保护签发：没有Scope就无法构造`EventPublicationAuthority`。
    产品里的实现由宿主的Secret保护提供（见`secrets.publication`）。
    """

    def publication_context(self) -> dict[str, object]:
        """返回Scope的身份与版本元数据，不含材料值。

        形状固定为`{"scope_id": <UUID字符串>, "bindings": [{"name": ..., "version": ...}, ...]}`；
        签发方对它取摘要写入Seal，并在每次签发前确认它没有变化。

        Returns:
            Scope元数据字典；形状不符时签发方以`publication_scope_unavailable`失败。
        """
        ...


# 一条事件的认证Seal：绑定原事件的Store、Thread、事件身份、序号、事件格式版本与原字节摘要，
# 以及签发时的Scope摘要；不包含正文、材料值或可执行的恢复授权。
# 由`EventPublicationAuthority.issue_new_event`签发，
# 序列化成JSON字节后写入`agent_event_publications.seal`，与事件行同事务入库；
# 读取时由`_verify_event`验证。
class EventPublicationSeal(BaseModel):
    """认证原事件身份、版本和原字节；不包含正文、材料值或可执行恢复授权。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # Seal格式版本，目前只有1。
    seal_version: Annotated[int, Field(ge=1, le=1)] = 1
    # 签发时使用的公开输出保护策略，目前只有"harnessix.public-output-protection/v1"。
    policy: Literal["harnessix.public-output-protection/v1"] = (
        "harnessix.public-output-protection/v1"
    )
    # 签发所用密钥的身份。
    key_id: UUID
    # 事件所属的逻辑Store身份。
    store_id: UUID
    # 事件所属的Thread。
    thread_id: UUID
    # 事件身份。
    event_id: UUID
    # 事件在Thread里的序号，从1开始。
    sequence: Annotated[int, Field(ge=1)]
    # 事件正文的格式版本（`AgentEvent.schema_version`），20到22。缺省值保持20，
    # 使早期不带这个字段的Seal仍按v20读取；新签发必须显式绑定当前版本22。
    event_schema_version: Annotated[int, Field(ge=20, le=22)] = 20
    # 签发时Scope元数据规范JSON的SHA-256。
    scope_sha256: Digest
    # 事件原文UTF-8字节的SHA-256。
    body_sha256: Digest
    # 对除`tag`外全部字段（加域前缀`_DOMAIN`）计算的HMAC-SHA256；签发前用64个"0"占位。
    tag: Digest


def _failure(code: str) -> KernelError:
    """构造事件保护失败的错误；所有失败共用同一条消息，只以错误码区分原因。

    Args:
        code: 错误码，例如`publication_history_unproven`、`publication_event_invalid`、
            `publication_scope_changed`。

    Returns:
        新的`KernelError`，由调用方`raise`。
    """
    return KernelError(code, "事件保护证明不可用或不匹配")


def _claims(seal: EventPublicationSeal) -> bytes:
    """构造事件Seal的MAC输入：域前缀`_DOMAIN`加上除`tag`外全部字段的规范JSON（键排序、紧凑分隔、
    不转义非ASCII、拒绝非有限数值）。MAC字段自身不参与MAC输入。

    Args:
        seal: 待签发或待验证的Seal。

    Returns:
        MAC输入字节。
    """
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

    Args:
        protection: 提供元数据的保护Scope。

    Returns:
        元数据规范JSON（键排序、紧凑分隔）的SHA-256，64位小写十六进制。

    Raises:
        KernelError: `publication_scope_unavailable`——读取元数据失败、形状不合法，
            或规范JSON超过`_MAX_SCOPE_CONTEXT_BYTES`字节。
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

    元数据必须恰好有`scope_id`与`bindings`两个键：`scope_id`是规范形式的UUID字符串；
    `bindings`是至多32个条目的列表，每个条目的规则见`_validate_scope_binding`。

    Args:
        value: `publication_context()`的返回值。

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
    """校验Scope元数据的一个绑定条目：恰有`name`与`version`两个键，值都是1到256个字符的字符串。

    Args:
        binding: `bindings`列表里的一项。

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
    4. 到这一步才解析事件正文；事件的格式版本与身份必须等于Seal记录的值。

    Args:
        key_id: 本签发方的密钥身份。
        key: 本签发方持有的HMAC密钥副本。
        encoded_seal: 数据库读出的Seal字节。
        body: 数据库读出的事件原文UTF-8字节。
        store_id: 期望的Store身份。
        thread_id: 事件行索引里的Thread身份。
        event_id: 事件行索引里的事件身份。
        sequence: 事件行索引里的序号。

    Returns:
        验证通过后解析出的事件。

    Raises:
        KernelError: `publication_event_invalid`——输入不合法；
            `publication_history_unproven`——Seal无法解析、身份不符、MAC或正文摘要不符、
            事件解析失败或与Seal不符。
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

    Args:
        encoded_seal: Seal字节，必须是1到`MAX_SEAL_BYTES`字节的`bytes`。
        body: 事件原文，必须是不超过1 MiB的`bytes`。
        identities: （Store，Thread，事件）身份，三者都必须恰好是`UUID`。
        sequence: 事件序号，必须是不小于1的整数。

    Raises:
        KernelError: `publication_history_unproven`——`encoded_seal`不合法；
            `publication_event_invalid`——其余任一项不合法。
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

    Args:
        seal: 已解析、身份已核对的Seal。
        key: 本签发方持有的HMAC密钥副本。
        body: 事件原文UTF-8字节。

    Raises:
        KernelError: `publication_history_unproven`。
    """
    actual = hmac.digest(key, _claims(seal), "sha256").hex()
    if not hmac.compare_digest(seal.tag, actual) or not hmac.compare_digest(
        seal.body_sha256, hashlib.sha256(body).hexdigest()
    ):
        raise _failure("publication_history_unproven")


class EventPublicationAuthority:
    """事件Seal的签发与验证方：绑定一把独立持久密钥与构造时的保护Scope，签发经保护检查的新事件、
    验证事件的来源认证；不持有Store，也不访问数据库。

    由`SessionPublicationBinding`创建并独占；
    `close`之后签发与验证都以`publication_key_unavailable`失败。签发前后都会确认Scope元数据没有变
    化，变化时以`publication_scope_changed`失败。
    """

    def __init__(self, key_id: UUID, key: bytes | bytearray, protection: PublicationScope) -> None:
        """保存密钥身份、密钥的可变副本与保护Scope，并记下Scope元数据的摘要。

        Args:
            key_id: 密钥身份，必须恰好是`UUID`。
            key: HMAC密钥，必须是32字节的`bytes`或`bytearray`；本对象保存自己的可变副本，
                `close`时清零。
            protection: 签发时使用的保护Scope；它的元数据在本对象的整个生命周期内不得变化。

        Raises:
            KernelError: `publication_key_unavailable`（密钥身份或密钥不合规）、
                `publication_policy_unsupported`（当前公开输出保护策略不是v1）、
                `publication_scope_unavailable`（Scope元数据不合法）。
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
        """要求密钥尚未被`close`清零。

        Raises:
            KernelError: `publication_key_unavailable`——已关闭。
        """
        if self._closed:
            raise _failure("publication_key_unavailable")

    def _ensure_original_scope(self) -> None:
        """要求密钥仍可用，且Scope元数据与构造时相同。

        Raises:
            KernelError: `publication_key_unavailable`——已关闭；
                `publication_scope_changed`——元数据摘要与构造时不同；
                `publication_scope_unavailable`——元数据读取失败或不合法。
        """
        self._ensure_open()
        if _digest_scope_context(self._protection) != self._context_sha256:
            raise _failure("publication_scope_changed")

    async def issue_new_event(
        self, store_id: UUID, event: AgentEvent, cancel: CancelToken
    ) -> tuple[bytes, EventPublicationSeal]:
        """对一条新事件做公开输出保护检查并签发Seal，返回冻结的原字节与Seal；
        只有新事件的CAS写事务可以把它们持久提交。

        流程：
        1. 确认密钥可用、Scope未变；事件必须恰好是`AgentEvent`且格式版本为22（只签发新事件，
           不追认旧版本事件）；
        2. 深拷贝事件并转成JSON原生树，对整棵树做保护检查（先在原生树上执行预算，
           避免把无限嵌套的正文编码成巨型字节串）；
        3. 用冻结事件的正式编码得到原字节，不超过1 MiB，再按严格合同解析一次；
           对原字节整体做JSONL保护检查；
        4. 再次确认Scope未变，构造Seal并计算MAC；对Seal本身也做保护检查；
        5. 最后一次确认Scope未变后返回。
        任一步失败都抛错，不返回任何字节，调用方的写事务随之回滚。

        Args:
            store_id: 事件所属的逻辑Store身份。
            event: 已分配Thread与序号的新事件。
            cancel: Turn的取消令牌；保护检查期间取消时抛`TurnCancelled`。

        Returns:
            （事件原文UTF-8字节，签发好的Seal）；入库的必须是这里返回的原字节。

        Raises:
            KernelError: `publication_key_unavailable`、`publication_scope_changed`、
                `publication_scope_unavailable`、`publication_event_invalid`（事件类型或版本不对、
                无法序列化或超过1 MiB），以及保护检查的`public_output_*`错误码。
            TurnCancelled: 保护检查期间Turn被取消。
        """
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
        """验证事件Seal与原字节的来源与完整性，返回解析出的事件。

        只证明原事件来源与完整性；调用方仍须在公开或发给模型的出站点检查当前材料。

        Args:
            encoded_seal: 数据库读出的Seal字节。
            body: 数据库读出的事件原文UTF-8字节。
            store_id: 期望的Store身份。
            thread_id: 事件行索引里的Thread身份。
            event_id: 事件行索引里的事件身份。
            sequence: 事件行索引里的序号。

        Returns:
            验证通过后解析出的事件。

        Raises:
            KernelError: `publication_key_unavailable`——已关闭；以及`_verify_event`的错误码。
        """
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
    """返回签发事件所用Scope的元数据摘要，供Artifact Seal使用。

    新Artifact必须复用Session冻结的Scope，不能由另一个保护较弱的替身对象签发。

    Args:
        authority: Session的事件签发方。
        protection: 发布Artifact时使用的保护对象；必须与`authority`构造时的Scope是同一个对象。

    Returns:
        构造时记下的Scope元数据摘要。

    Raises:
        KernelError: `publication_key_unavailable`、`publication_scope_unavailable`、
            `publication_scope_changed`（Scope元数据已变，或`protection`不是同一个对象）。
    """
    authority._ensure_original_scope()
    if protection is not authority._protection:
        raise _failure("publication_scope_changed")
    return authority._context_sha256
