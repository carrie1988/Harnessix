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

# 空事件链的前缀摘要（64个"0"，形同一个全零SHA-256十六进制值）；第一条事件的链前缀由它延伸而来。
# 它也用作签发前Seal里`tag`字段的占位值，`_signed`计算MAC时排除`tag`，所以占位值不影响结果。
EMPTY_PREFIX = "0" * 64
# 认证读取接受的单个投影原文上限，单位是UTF-8字节：64 MiB。
# 读取SQL用`substr(snapshot_json,1,67108865)`只取上限加一个字符，超长的行不会被整段载入内存。
MAX_PROJECTION_BYTES = 64 * 1024 * 1024
# 单个Thread可认证历史的累计上限，单位是字节：每条事件原文的UTF-8字节数加上它的Seal字节数，
# 累计不超过64 MiB；追加时超过即以`publication_history_limit`拒绝，读取时超过即同样失败。
MAX_HISTORY_BYTES = 64 * 1024 * 1024
# 单个Thread可认证历史的事件个数上限：100000条；追加或读取的事件序号超过它时以
# `publication_history_limit`失败。
MAX_HISTORY_EVENTS = 100_000
# Store身份Seal与投影检查点Seal的MAC输入域前缀（以NUL结尾）。
_DOMAIN = b"harnessix.session-store-publication/v1\x00"
# Artifact Seal的MAC输入域前缀（以NUL结尾）。两个域前缀不同，
# Artifact的Seal与Store身份/检查点的Seal即使声明字段相同也不能互相冒充。
_ARTIFACT_DOMAIN = b"harnessix.artifact-publication/v1\x00"


def unproven() -> KernelError:
    """构造“历史缺少匹配的来源认证”错误。

    各条认证失败路径都用它，有意不区分失败在哪一步。

    Returns:
        新的`KernelError`，错误码`publication_history_unproven`；由调用方`raise`。
    """
    return KernelError("publication_history_unproven", "Session历史缺少匹配的来源认证")


def original_bytes(value: object, maximum: int) -> bytes:
    """把数据库读出的文本值转成UTF-8原字节，先按字符数、再按字节数限制长度。

    读取SQL已按“上限加一个字符”截断，所以超过上限的值在这里一定被发现；
    先比较字符数可以在编码前就拒绝超长文本。

    Args:
        value: 数据库列的原值；必须恰好是`str`，不接受隐式类型转换（例如SQLite返回的`bytes`或整数
            ）。
        maximum: 允许的最大长度，同时作为Unicode字符数与UTF-8字节数的上限。

    Returns:
        `value`的UTF-8编码。

    Raises:
        KernelError: `publication_history_unproven`——`value`不是`str`，或字符数、
            字节数超过`maximum`。
    """
    if type(value) is not str or len(value) > maximum:
        raise unproven()
    body = value.encode("utf-8")
    if len(body) > maximum:
        raise unproven()
    return body


# 投影内容版本说明：投影JSON里没有内嵌版本号，
# 版本记在`agent_threads.projection_version`列和检查点Seal里。当前程序写入的版本总是22；
# 读取时接受1到22。
# `_REJECTION_FACTS_VERSION`：从v21起投影可以含工具调用拒绝事实（`ToolCallRejectionContent`）与非v1
# 格式的Fork快照。
_REJECTION_FACTS_VERSION = 21
# 从v22起投影可以含使用工作集视图的模型历史检查记录（`ModelHistoryInspectionV3`）。
_WORKING_SET_VIEW_VERSION = 22
# 本程序认识的最高投影内容版本；更高的版本由`require_projection_content_version`拒绝。
_LATEST_PROJECTION_CONTENT_VERSION = 22


def require_projection_content_version(thread: Thread, version: int) -> None:
    """核对投影内容没有超出它声明的投影版本所允许的范围。

    投影JSON里没有内嵌版本，版本由投影行与检查点声明；旧版本的声明不得容纳v21的拒绝事实或v22的工作集
    视图（包括Fork继承来的历史），否则可能是把新内容伪装成旧版本。

    流程：
    1. `version`必须是1到22的整数；
    2. 版本低于22时，任一Turn都不得有使用工作集视图（v3模型历史检查记录）的记录；
    3. 版本低于21时，投影与继承来的Fork历史里都不得有工具调用拒绝，Fork快照也必须是v1格式。

    Args:
        thread: 已解析出的投影。
        version: 投影行或检查点声明的投影版本。

    Raises:
        KernelError: 任一条件不成立时抛出`publication_history_unproven`。
    """
    if type(version) is not int or not 1 <= version <= _LATEST_PROJECTION_CONTENT_VERSION:
        raise unproven()
    if version < _WORKING_SET_VIEW_VERSION and _uses_working_set_view(thread):
        raise unproven()
    if version < _REJECTION_FACTS_VERSION and _uses_rejection_facts(thread):
        raise unproven()


def _uses_rejection_facts(thread: Thread) -> bool:
    """判断投影是否用到了v21引入的内容。

    Args:
        thread: 已解析出的投影。

    Returns:
        Fork快照不是`harnessix.thread-fork/v1`格式、本Thread任一Turn含工具调用拒绝、
        或Fork快照继承的Item里含工具调用拒绝时返回真；否则返回假。
    """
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
    """判断投影是否用到了v22引入的工作集视图。

    Args:
        thread: 已解析出的投影。

    Returns:
        任一Turn的模型历史检查记录是`ModelHistoryInspectionV3`时返回真；否则返回假。
    """
    return any(
        isinstance(inspection, ModelHistoryInspectionV3)
        for turn in thread.turns
        for inspection in turn.model_history_inspections
    )


def extend_prefix(previous: str, encoded_event_seal: bytes) -> str:
    """把一条事件的Seal接到事件链前缀上，得到到这条事件为止的新前缀。

    新前缀 = SHA-256（上一个前缀的32字节原值 + 这条Seal字节的SHA-256原值），以十六进制表示。
    这个摘要不带密钥，任何人都能重算；
    它只因被签名检查点（`ProjectionPublicationSeal.prefix_sha256`）签名才可信，
    单独存储的值不构成证明。

    Args:
        previous: 上一条事件为止的前缀（64位十六进制）；第一条事件传`EMPTY_PREFIX`。
        encoded_event_seal: 这条事件入库的Seal字节。

    Returns:
        新的前缀，64位小写十六进制。

    Raises:
        ValueError: `previous`不是合法的十六进制文本。
    """
    return hashlib.sha256(
        bytes.fromhex(previous) + hashlib.sha256(encoded_event_seal).digest()
    ).hexdigest()


# 各类Seal的公共部分：格式版本、用途、签发它的Store与Key身份，以及对其余全部字段的HMAC（`tag`）。
# 由`SessionPublicationBinding`及其Artifact签发方构造和验证，序列化成JSON字节后与被认证的事实同事务
# 入库（`agent_publication_store`、`agent_projection_publications`、`agent_artifacts`）；严格模式、
# 拒绝未知字段、不可变。
class _Identity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    # Seal格式版本，目前只有1。
    version: Annotated[int, Field(ge=1, le=1)] = 1
    # Seal用途，由子类固定为一个字面值，防止一种Seal被当作另一种使用。
    purpose: str
    # 签发它的逻辑Store身份；验证时必须等于本Binding的`store_id`。
    store_id: UUID
    # 签发所用密钥的身份；验证时必须等于本Binding的`key_id`。
    key_id: UUID
    # 对除`tag`外全部字段（加域前缀）计算的HMAC-SHA256，64位小写十六进制；
    # 签发前用`EMPTY_PREFIX`占位。
    tag: Digest


class StoreIdentitySeal(_Identity):
    """认证逻辑Store身份；不代表物理文件、Tenant或不可回滚目录。"""

    # 固定为"store_identity"。
    purpose: Literal["store_identity"] = "store_identity"


class ProjectionPublicationSeal(_Identity):
    """可信Reducer的原投影字节与已认证事件前缀；不重扫聚合并补签旧材料。"""

    # 固定为"derived_projection"。
    purpose: Literal["derived_projection"] = "derived_projection"
    # 检查点所属的Thread。
    thread_id: UUID
    # 检查点覆盖到的事件序号，即投影的`sequence`；1到`MAX_HISTORY_EVENTS`。
    sequence: Annotated[int, Field(ge=1, le=MAX_HISTORY_EVENTS)]
    # 到`sequence`为止事件原字节与Seal的累计字节数；1到`MAX_HISTORY_BYTES`。
    history_bytes: Annotated[int, Field(ge=1, le=MAX_HISTORY_BYTES)]
    # 检查点声明的投影内容版本，20到22。缺省值保持20，使早期不带这个字段的检查点仍按v20读取；
    # 新检查点签发时显式写22。
    projection_version: Annotated[int, Field(ge=20, le=22)] = 20
    # 到`sequence`为止的事件链前缀（见`extend_prefix`）。
    prefix_sha256: Digest
    # 投影原文UTF-8字节的SHA-256。
    snapshot_sha256: Digest


class ArtifactPublicationSeal(_Identity):
    """认证原始Artifact行身份、正文和Manifest；不授予当前公开读取权限。"""

    # 固定为"artifact_body"。
    purpose: Literal["artifact_body"] = "artifact_body"
    # Artifact身份。
    artifact_id: UUID
    # 产生该Artifact的Thread。
    thread_id: UUID
    # 产生该Artifact的Turn。
    turn_id: UUID
    # 产生该Artifact的工具调用。
    call_id: UUID
    # Artifact所属Workspace范围的摘要，64位小写十六进制；读取时据此确认Artifact属于当前Workspace。
    workspace_scope: Digest
    # Artifact的用途：tool_result工具结果，batch_plan整组修改计划，batch_effect整组修改效果，
    # process_output进程输出，action_review Trusted Action审阅材料，
    # action_output Trusted Action输出。
    artifact_purpose: Literal[
        "tool_result",
        "batch_plan",
        "batch_effect",
        "process_output",
        "action_review",
        "action_output",
    ]
    # 写入该Artifact的发布者实例的Epoch（每个发布者实例启动时随机生成的UUID）。
    publication_epoch: UUID
    # 发布时使用的公开输出保护策略，目前只有"harnessix.public-output-protection/v1"。
    publication_policy: Literal["harnessix.public-output-protection/v1"]
    # 签发当时Session冻结保护Scope的摘要；由`ArtifactPublicationAuthority.issue`填写，
    # 验证时不参与逐字段比较。
    scope_sha256: Digest
    # Artifact Manifest原文（`manifest_json`列）UTF-8字节的SHA-256。
    manifest_sha256: Digest
    # Artifact正文原字节的SHA-256。
    body_sha256: Digest
    # 正文字节数，0到1048576（1 MiB）。
    size_bytes: Annotated[int, Field(ge=0, le=1024 * 1024)]
    # Artifact行里记录的过期时间原文（ISO 8601文本，1到64字符）。
    expires_at: Annotated[str, Field(min_length=1, max_length=64)]
    # Artifact行里记录的创建时间原文（ISO 8601文本，1到64字符）。
    created_at: Annotated[str, Field(min_length=1, max_length=64)]


def _claims(value: _Identity, domain: bytes = _DOMAIN) -> bytes:
    """构造Seal的MAC输入：域前缀加上除`tag`外全部字段的规范JSON（键排序、紧凑分隔符、不转义非ASCII、
    拒绝非有限数值）。

    Args:
        value: 待签发或待验证的Seal声明。
        domain: 域前缀；Store身份与检查点用`_DOMAIN`，Artifact用`_ARTIFACT_DOMAIN`。

    Returns:
        MAC输入字节；相同的声明总得到相同的字节。
    """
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
    """计算声明的HMAC-SHA256并填入`tag`，返回可以直接入库的Seal字节。

    Args:
        value: 待签发的声明；其中`tag`的值不参与计算，会被替换。
        key: Binding持有的HMAC密钥副本。
        domain: 域前缀，见`_claims`。

    Returns:
        填好`tag`的声明按JSON序列化后的UTF-8字节。
    """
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
    """解析并验证一份入库的Seal。

    流程：
    1. `body`必须是1到4096字节的`bytes`；
    2. 按`kind`严格解析JSON，结构不合法即失败；
    3. Seal里的Store与Key身份必须等于期望值；
    4. 重算MAC并以常数时间与`tag`比较。
    任何一步失败都抛`publication_history_unproven`，不区分是哪一步。

    Args:
        kind: 期望的Seal类型。
        body: 数据库读出的Seal原值（读取SQL按4097字节截断）。
        key: Binding持有的HMAC密钥副本。
        store_id: 期望的Store身份。
        key_id: 期望的Key身份。
        domain: 域前缀，见`_claims`。

    Returns:
        验证通过的Seal声明。

    Raises:
        KernelError: `publication_history_unproven`——任一步不成立。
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
        """绑定所属的`SessionPublicationBinding`；不复制密钥，Binding关闭后本对象的签发与验证随之失
        败。

        Args:
            binding: 拥有密钥与Store身份的Binding。
        """
        self._binding = binding

    def identity(self) -> tuple[UUID, UUID]:
        """返回所属Binding的`(store_id, key_id)`；调用方把这两个身份写进待签发的Artifact声明。

        Returns:
            （逻辑Store身份，密钥身份）。

        Raises:
            KernelError: `publication_key_unavailable`——Binding已关闭。
        """
        self._binding._ensure_open()
        return self._binding._store_id, self._binding._key_id

    def scope_digest(self, protection: PublicOutputProtection) -> str:
        """返回Session冻结保护Scope的摘要。

        `protection`必须就是签发事件所用的那个对象，且其Scope元数据未变，
        否则按`publication_scope_changed`失败：Artifact不能由另一个保护对象代为签发。

        Args:
            protection: 本次发布使用的公开输出保护对象。

        Returns:
            保护Scope的摘要，64位小写十六进制。

        Raises:
            KernelError: `publication_key_unavailable`——Binding已关闭；
                `publication_scope_changed`——保护对象不是签发事件所用的对象或其Scope已变。
        """
        self._binding._ensure_open()
        return original_artifact_scope_digest(self._binding._events, protection)

    def issue(self, claims: ArtifactPublicationSeal, protection: PublicOutputProtection) -> bytes:
        """为Artifact声明签发Seal并返回其字节，由调用方与正文同一行、同一事务入库。

        声明里的Store与Key身份必须属于本Binding；`scope_sha256`由这里按当前Scope填写，
        调用方给出的值被覆盖。

        Args:
            claims: 由Artifact原行构造的声明（见`artifacts.publication.artifact_claims`）。
            protection: 本次发布使用的公开输出保护对象，必须是签发事件所用的那个对象。

        Returns:
            Artifact Seal的JSON字节。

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

        Args:
            body: 数据库读出的Seal原值。
            claims: 由当前Artifact行重新构造的声明。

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
    """一个逻辑Store的来源认证上下文：持有宿主提供的Store身份、密钥身份与独立密钥，
    签发并验证Store身份Seal、事件Seal、投影检查点与Artifact Seal。

    宿主创建它并交给`SQLiteSessionStore`与Artifact存储；Store只负责把Seal与事实同事务写入，
    本身不持有模型凭据，也不关闭Binding。生命周期由宿主管理：
    `close`之后全部签发与验证都以`publication_key_unavailable`失败。实例只在一个事件循环里使用。

    Attributes:
        artifact: 共用本Binding密钥的Artifact签发与验证方。
    """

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
        """要求Binding尚未关闭。

        Raises:
            KernelError: `publication_key_unavailable`——已调用过`close`。
        """
        if self._closed:
            raise KernelError("publication_key_unavailable", "Session认证密钥不可用")

    def header(self) -> bytes:
        """签发本Store的身份Seal；`verify_store`在初始化全空的库时把它写入
        `agent_publication_store`。

        Returns:
            Store身份Seal的JSON字节。

        Raises:
            KernelError: `publication_key_unavailable`——Binding已关闭。
        """
        self._ensure_open()
        return _signed(
            StoreIdentitySeal(store_id=self._store_id, key_id=self._key_id, tag=EMPTY_PREFIX),
            self._key,
        )

    def verify_header(self, body: object) -> None:
        """验证库中的身份Seal由本Binding的Store与密钥签发。

        Args:
            body: `agent_publication_store.seal`列的原值。

        Raises:
            KernelError: `publication_history_unproven`——Seal不合法或不属于本Store与密钥；
                `publication_key_unavailable`——Binding已关闭。
        """
        self._ensure_open()
        _verified(StoreIdentitySeal, body, self._key, self._store_id, self._key_id)

    async def issue_event(self, event: AgentEvent) -> tuple[bytes, bytes]:
        """保护并签发一条新事件，返回`(事件原字节, Seal字节)`；两者须在同一事务内入库。

        入库的必须是这里返回的原字节：Seal绑定的是它的摘要，重新序列化事件得到的字节不保证相同。

        Args:
            event: 已分配序号的新事件。

        Returns:
            （事件原文的UTF-8字节，事件Seal的JSON字节）。

        Raises:
            KernelError: `publication_key_unavailable`——Binding已关闭；
                以及事件保护与签发拒绝该事件时的错误码（见
                `publication_seal.EventPublicationAuthority.issue_new_event`）。
        """
        self._ensure_open()
        body, seal = await self._events.issue_new_event(self._store_id, event, CancelToken())
        return body, seal.model_dump_json().encode()

    def verify_event(
        self, seal: object, body: bytes, event_id: UUID, thread_id: UUID, sequence: int
    ) -> AgentEvent:
        """验证事件Seal与原字节属于本Store的这个Thread、事件与序号，返回解析出的事件。

        Args:
            seal: `agent_event_publications.seal`列的原值；不是`bytes`时直接失败。
            body: 事件原文的UTF-8字节。
            event_id: 事件行索引里的事件身份。
            thread_id: 事件行索引里的Thread身份。
            sequence: 事件行索引里的序号。

        Returns:
            MAC与正文摘要都通过后解析出的事件。

        Raises:
            KernelError: `publication_history_unproven`——Seal或原字节不成立；
                `publication_key_unavailable`——Binding已关闭。
        """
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
        """为Thread投影签发检查点Seal并返回其字节；检查点声明的投影版本固定为22。

        Args:
            thread: 已归约出的Thread；提供身份与序号，并须满足拒绝闭合。
            encoded: 即将入库的投影原文；Seal绑定它的SHA-256，原文不得超过`MAX_PROJECTION_BYTES`。
            prefix: 到`thread.sequence`为止的事件链前缀摘要。
            history_bytes: 到该序号为止事件原字节与Seal的累计字节数。

        Returns:
            检查点Seal的JSON字节。

        Raises:
            KernelError: `publication_key_unavailable`——Binding已关闭；
                `publication_history_unproven`——投影原文超限；
                以及`require_closed_rejections`拒绝未闭合的工具调用拒绝时的错误码。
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
        """验证检查点Seal并确认它属于`thread_id`，返回其中的声明。

        Args:
            body: `agent_projection_publications.seal`列的原值。
            thread_id: 期望的Thread身份。

        Returns:
            验证通过的检查点声明。

        Raises:
            KernelError: `publication_history_unproven`——Seal不成立或属于另一个Thread；
                `publication_key_unavailable`——Binding已关闭。
        """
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
