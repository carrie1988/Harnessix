"""Session身份、事件/投影与Artifact的来源认证；来源认证不授予公开或执行权。

`SessionPublicationBinding`持有宿主提供的一把独立密钥，为一个逻辑Store签发并验证Seal
（HMAC-SHA256）：Store身份、Thread投影的签名检查点、Artifact正文；事件Seal委托给
`publication_seal.py`。相邻事件用无密钥的链前缀摘要串接，前缀只因被检查点签名才可信。

“认证”证明的是：这些字节由持有该密钥的宿主为这个Store写下，且此后未被改动。它不证明内容
可以公开，也不构成执行或恢复的授权。

本模块不访问数据库、不决定事务边界（见`sqlite_publication.py`），也不负责密钥的持久化。
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from harnessix.context.tool_result_contracts import ModelHistoryInspectionV3
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.publication import PublicOutputProtection
from harnessix.session.publication_seal import (
    Digest,
    EventPublicationAuthority,
    PublicationScope,
    original_artifact_scope_digest,
)
from harnessix.thread.models import AgentEvent, Thread, ToolCallRejectionContent
from harnessix.thread.tool_rejections import require_closed_rejections

# 空事件链的前缀摘要；也用作签发前Seal里`tag`字段的占位值。
EMPTY_PREFIX = "0" * 64
# 认证读取接受的单个投影原文上限。
MAX_PROJECTION_BYTES = 64 * 1024 * 1024
# 单个Thread可认证历史的上限：事件原字节与Seal的累计字节数、事件个数。超过后追加被拒绝。
MAX_HISTORY_BYTES = 64 * 1024 * 1024
MAX_HISTORY_EVENTS = 100_000
# MAC输入的域前缀：Artifact的Seal与Store身份/检查点的Seal即使声明相同也不能互相冒充。
_DOMAIN = b"harnessix.session-store-publication/v1\x00"
_ARTIFACT_DOMAIN = b"harnessix.artifact-publication/v1\x00"


def unproven() -> KernelError:
    """构造“历史缺少匹配的来源认证”错误（`publication_history_unproven`）。

    各条认证失败路径都用它，有意不区分失败在哪一步。
    """
    return KernelError("publication_history_unproven", "Session历史缺少匹配的来源认证")


def original_bytes(value: object, maximum: int) -> bytes:
    """先限制原文本长度再编码；数据库输入不接受隐式类型转换。"""
    if type(value) is not str or len(value) > maximum:
        raise unproven()
    body = value.encode("utf-8")
    if len(body) > maximum:
        raise unproven()
    return body


# 投影内容版本：v21起可以含工具调用拒绝事实（以及v2 Fork快照），v22起可以含工作集视图；
# 当前最高版本是v22。
_REJECTION_FACTS_VERSION = 21
_WORKING_SET_VIEW_VERSION = 22
_LATEST_PROJECTION_CONTENT_VERSION = 22


def require_projection_content_version(thread: Thread, version: int) -> None:
    """投影没有内嵌版本；旧声明不得容纳v21拒绝事实或v22工作集视图，包括继承历史。

    `version`必须是 1 到 22 的整数。声明的版本低于22时，投影里不得有使用工作集视图（v3模型历史
    检查记录）的Turn；低于21时，投影与继承来的Fork历史里都不得有工具调用拒绝，Fork快照也必须是
    v1格式。任一条件不成立都抛出`unproven()`的错误。
    """
    if type(version) is not int or not 1 <= version <= _LATEST_PROJECTION_CONTENT_VERSION:
        raise unproven()
    if version < _WORKING_SET_VIEW_VERSION and _uses_working_set_view(thread):
        raise unproven()
    if version < _REJECTION_FACTS_VERSION and _uses_rejection_facts(thread):
        raise unproven()


def _uses_rejection_facts(thread: Thread) -> bool:
    """投影是否用到了v21引入的内容：非v1格式的Fork快照，或者本Thread的Turn、继承来的Fork历史里
    有工具调用拒绝。"""
    if (
        thread.fork_snapshot is not None
        and thread.fork_snapshot.spec_version != "harnessix.thread-fork/v1"
    ):
        return True
    groups = (turn.items for turn in thread.turns)
    return any(
        isinstance(item.content, ToolCallRejectionContent) for items in groups for item in items
    ) or (
        thread.fork_snapshot is not None
        and any(
            isinstance(item.content, ToolCallRejectionContent)
            for item in thread.fork_snapshot.items
        )
    )


def _uses_working_set_view(thread: Thread) -> bool:
    """任一Turn的模型历史检查记录是否使用了v3合同（工作集视图）。"""
    return any(
        isinstance(inspection, ModelHistoryInspectionV3)
        for turn in thread.turns
        for inspection in turn.model_history_inspections
    )


def extend_prefix(previous: str, encoded_event_seal: bytes) -> str:
    """无密钥链摘要只由认证Checkpoint赋予信任，单独存储值不构成证明。"""
    return hashlib.sha256(
        bytes.fromhex(previous) + hashlib.sha256(encoded_event_seal).digest()
    ).hexdigest()


# 各类Seal的公共部分：格式版本、用途、签发它的Store与Key身份，以及对其余全部字段的HMAC（tag）。
# 由SessionPublicationBinding及其Artifact签发方构造和验证，序列化后与被认证的事实同事务入库；
# 严格模式、拒绝未知字段、不可变。
class _Identity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    version: Annotated[int, Field(ge=1, le=1)] = 1
    purpose: str
    store_id: UUID
    key_id: UUID
    tag: Digest


class StoreIdentitySeal(_Identity):
    """认证逻辑Store身份；不代表物理文件、Tenant或不可回滚目录。"""

    purpose: Literal["store_identity"] = "store_identity"


class ProjectionPublicationSeal(_Identity):
    """可信Reducer的原投影字节与已认证事件前缀；不重扫聚合并补签旧材料。"""

    purpose: Literal["derived_projection"] = "derived_projection"
    thread_id: UUID
    sequence: Annotated[int, Field(ge=1, le=MAX_HISTORY_EVENTS)]
    history_bytes: Annotated[int, Field(ge=1, le=MAX_HISTORY_BYTES)]
    # 原声明的缺省版本保持20，新投影签发显式使用当前22。
    projection_version: Annotated[int, Field(ge=20, le=22)] = 20
    prefix_sha256: Digest
    snapshot_sha256: Digest


class ArtifactPublicationSeal(_Identity):
    """认证原始Artifact行身份、正文和Manifest；不授予当前公开读取权限。"""

    purpose: Literal["artifact_body"] = "artifact_body"
    artifact_id: UUID
    thread_id: UUID
    turn_id: UUID
    call_id: UUID
    workspace_scope: Digest
    artifact_purpose: Literal[
        "tool_result",
        "batch_plan",
        "batch_effect",
        "process_output",
        "action_review",
        "action_output",
    ]
    publication_epoch: UUID
    publication_policy: Literal["harnessix.public-output-protection/v1"]
    scope_sha256: Digest
    manifest_sha256: Digest
    body_sha256: Digest
    size_bytes: Annotated[int, Field(ge=0, le=1024 * 1024)]
    expires_at: Annotated[str, Field(min_length=1, max_length=64)]
    created_at: Annotated[str, Field(min_length=1, max_length=64)]


def _claims(value: _Identity, domain: bytes = _DOMAIN) -> bytes:
    """Seal的MAC输入：域前缀加上除`tag`外全部字段的规范JSON（键排序、紧凑分隔符）。"""
    return (
        domain
        + json.dumps(
            value.model_dump(mode="json", exclude={"tag"}),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    )


def _signed[T: _Identity](value: T, key: bytearray, domain: bytes = _DOMAIN) -> bytes:
    """计算声明的HMAC并填入`tag`，返回可以直接入库的Seal字节。"""
    return (
        value.model_copy(update={"tag": hmac.digest(key, _claims(value, domain), "sha256").hex()})
        .model_dump_json()
        .encode()
    )


def _verified[T: _Identity](
    kind: type[T],
    body: object,
    key: bytearray,
    store_id: UUID,
    key_id: UUID,
    domain: bytes = _DOMAIN,
) -> T:
    """解析并验证一份入库的Seal：限长、结构合法、Store与Key身份相符、MAC以常数时间比较通过。

    任何一步失败都抛`publication_history_unproven`。
    """
    if type(body) is not bytes or not 1 <= len(body) <= 4096:
        raise unproven()
    try:
        value = kind.model_validate_json(body)
    except Exception:
        raise unproven() from None
    if (
        value.store_id != store_id
        or value.key_id != key_id
        or not hmac.compare_digest(
            value.tag, hmac.digest(key, _claims(value, domain), "sha256").hex()
        )
    ):
        raise unproven()
    return value


class ArtifactPublicationAuthority:
    """只处理Artifact签发与验真；共享Binding密钥生命周期，不另复制密钥。"""

    def __init__(self, binding: SessionPublicationBinding) -> None:
        self._binding = binding

    def identity(self) -> tuple[UUID, UUID]:
        """返回所属Binding的`(store_id, key_id)`；密钥已关闭时按`publication_key_unavailable`失败。

        调用方把这两个身份写进待签发的Artifact声明。
        """
        self._binding._ensure_open()
        return self._binding._store_id, self._binding._key_id

    def scope_digest(self, protection: PublicOutputProtection) -> str:
        """返回Session冻结保护Scope的摘要。

        `protection`必须就是签发事件所用的那个对象，且其Scope元数据未变，否则按
        `publication_scope_changed`失败：Artifact不能由另一个保护对象代为签发。
        """
        self._binding._ensure_open()
        return original_artifact_scope_digest(self._binding._events, protection)

    def issue(self, claims: ArtifactPublicationSeal, protection: PublicOutputProtection) -> bytes:
        """为Artifact声明签发Seal并返回其字节，由调用方与正文同一行、同一事务入库。

        声明里的Store与Key身份必须属于本Binding；`scope_sha256`由这里按当前Scope填写，调用方
        给出的值被覆盖。

        Raises:
            KernelError: `publication_history_unproven`（身份不属于本Binding）、
                `publication_scope_changed`、`publication_key_unavailable`。
        """
        if (claims.store_id, claims.key_id) != self.identity():
            raise unproven()
        scope = self.scope_digest(protection)
        return _signed(
            claims.model_copy(update={"scope_sha256": scope}),
            self._binding._key,
            _ARTIFACT_DOMAIN,
        )

    def verify(self, body: object, claims: ArtifactPublicationSeal) -> None:
        """验证入库的Artifact Seal由本Binding签发，且除`tag`与`scope_sha256`外逐字段等于`claims`。

        `claims`由调用方从当前Artifact行重新构造，因此行内任何被认证字段的改动都会使验证失败。
        `scope_sha256`受MAC保护但不参与比较：它记录的是签发当时的Scope。

        Raises:
            KernelError: `publication_history_unproven`、`publication_key_unavailable`。
        """
        store_id, key_id = self.identity()
        actual = _verified(
            ArtifactPublicationSeal,
            body,
            self._binding._key,
            store_id,
            key_id,
            _ARTIFACT_DOMAIN,
        )
        if actual.model_dump(exclude={"tag", "scope_sha256"}) != claims.model_dump(
            exclude={"tag", "scope_sha256"}
        ):
            raise unproven()


class SessionPublicationBinding:
    """宿主拥有稳定逻辑身份和独立密钥；Store拥有同事务事实，不持有模型凭据。"""

    def __init__(
        self, store_id: UUID, key_id: UUID, key: bytes | bytearray, protection: PublicationScope
    ) -> None:
        """绑定一个逻辑Store的身份、密钥与保护Scope。

        Args:
            store_id: 逻辑Store的稳定身份，写入每一份Seal。
            key_id: 密钥的身份；验证时Seal里的Key身份必须与它相同。
            key: 32字节的HMAC密钥；本对象保存自己的可变副本，`close`时清零。
            protection: 签发新事件与Artifact时使用的冻结保护Scope。

        Raises:
            KernelError: `publication_history_unproven`（`store_id`类型不对）、
                `publication_key_unavailable`（密钥不合规）、`publication_scope_unavailable`。
        """
        if type(store_id) is not UUID:
            raise unproven()
        self._events = EventPublicationAuthority(key_id, key, protection)
        self._store_id, self._key_id = store_id, key_id
        self._key = bytearray(key)
        self._closed = False
        self.artifact = ArtifactPublicationAuthority(self)

    def _ensure_open(self) -> None:
        if self._closed:
            raise KernelError("publication_key_unavailable", "Session认证密钥不可用")

    def header(self) -> bytes:
        """签发本Store的身份Seal；初始化空库时写入`agent_publication_store`。"""
        self._ensure_open()
        return _signed(
            StoreIdentitySeal(store_id=self._store_id, key_id=self._key_id, tag=EMPTY_PREFIX),
            self._key,
        )

    def verify_header(self, body: object) -> None:
        """验证库中的身份Seal由本Binding的Store与密钥签发；不符时按`publication_history_unproven`失败。"""
        self._ensure_open()
        _verified(StoreIdentitySeal, body, self._key, self._store_id, self._key_id)

    async def issue_event(self, event: AgentEvent) -> tuple[bytes, bytes]:
        """保护并签发一条新事件，返回`(事件原字节, Seal字节)`；两者须在同一事务内入库。

        入库的必须是这里返回的原字节：Seal绑定的是它的摘要，重新序列化事件得到的字节不保证相同。
        """
        self._ensure_open()
        body, seal = await self._events.issue_new_event(self._store_id, event, CancelToken())
        return body, seal.model_dump_json().encode()

    def verify_event(
        self, seal: object, body: bytes, event_id: UUID, thread_id: UUID, sequence: int
    ) -> AgentEvent:
        """验证事件Seal与原字节属于本Store的这个Thread、事件与序号，返回解析出的事件。"""
        self._ensure_open()
        if type(seal) is not bytes:
            raise unproven()
        return self._events.verify_event(
            seal,
            body,
            store_id=self._store_id,
            thread_id=thread_id,
            event_id=event_id,
            sequence=sequence,
        )

    def projection(self, thread: Thread, encoded: str, prefix: str, history_bytes: int) -> bytes:
        """为Thread投影签发检查点Seal并返回其字节。

        Args:
            thread: 已归约出的Thread；提供身份与序号，并须满足拒绝闭合。
            encoded: 即将入库的投影原文；Seal绑定它的SHA-256。
            prefix: 到`thread.sequence`为止的事件链前缀摘要。
            history_bytes: 到该序号为止事件原字节与Seal的累计字节数。
        """
        self._ensure_open()
        require_closed_rejections(thread)
        return _signed(
            ProjectionPublicationSeal(
                store_id=self._store_id,
                key_id=self._key_id,
                thread_id=thread.thread_id,
                sequence=thread.sequence,
                prefix_sha256=prefix,
                history_bytes=history_bytes,
                projection_version=22,
                snapshot_sha256=hashlib.sha256(
                    original_bytes(encoded, MAX_PROJECTION_BYTES)
                ).hexdigest(),
                tag=EMPTY_PREFIX,
            ),
            self._key,
        )

    def verify_projection(self, body: object, thread_id: UUID) -> ProjectionPublicationSeal:
        """验证检查点Seal并确认它属于`thread_id`，返回其中的声明。"""
        self._ensure_open()
        value = _verified(ProjectionPublicationSeal, body, self._key, self._store_id, self._key_id)
        if value.thread_id != thread_id:
            raise unproven()
        return value

    def close(self) -> None:
        """清零密钥副本并关闭事件签发方；可重复调用，此后签发与验证都按`publication_key_unavailable`失败。"""
        if not self._closed:
            self._events.close()
            self._key[:] = b"\0" * len(self._key)
            self._closed = True
