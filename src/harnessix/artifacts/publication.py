"""Artifact正文保护与持久来源认证；当前Scope仍须独立重验。"""

from __future__ import annotations

import hashlib
from uuid import UUID, uuid4

import aiosqlite

from harnessix.artifacts.binary_projection import decode_process_artifact
from harnessix.artifacts.contracts import MAX_ARTIFACT_BYTES
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.publication import (
    PUBLIC_PROTECTION_POLICY,
    PublicOutputProtection,
    protect_binary_jsonl,
    protect_jsonl,
    protect_review_jsonl,
)
from harnessix.session.store_publication import (
    EMPTY_PREFIX,
    ArtifactPublicationSeal,
    SessionPublicationBinding,
)


class ArtifactPublicationGuard:
    """一个Artifact存储实例的发布保护：写入前检查正文可以公开，读取前要求行带有匹配的证明。

    证明分两级。带`binding`（认证Session）时，每行有HMAC Seal，绑定行身份、Manifest与正文摘要，
    重开进程后仍可验证。只有`protection`时，行内只记本实例的发布Epoch与保护策略，证明只在本实例
    存续期间成立，换一个实例后旧行不可读。两者都没有时不做任何检查。

    Attributes:
        protection: 公开输出保护；`None`表示未启用。
        binding: Session的来源认证Binding。
        epoch: 本实例的发布Epoch（UUID字符串）；未启用保护时为`None`。
    """

    def __init__(
        self,
        protection: PublicOutputProtection | None,
        binding: SessionPublicationBinding | None = None,
    ) -> None:
        """给出`binding`时必须同时给出`protection`，否则按`publication_scope_unavailable`失败。

        启用保护时为本实例生成新的发布Epoch（随机UUID），因此只靠Epoch证明的行换一个实例就读不出。

        Args:
            protection: 公开输出保护；None表示不检查正文。
            binding: Session的来源认证Binding；None表示不签发持久Seal。

        Raises:
            KernelError: `publication_scope_unavailable`，给出`binding`却没有`protection`。
        """
        if binding is not None and protection is None:
            raise KernelError("publication_scope_unavailable", "Artifact认证发布缺少保护作用域")
        self.protection = protection
        self.binding = binding
        self.epoch = str(uuid4()) if protection is not None else None

    @property
    def policy(self) -> str | None:
        """写入行内的保护策略版本；未启用保护时为`None`。"""
        return PUBLIC_PROTECTION_POLICY if self.protection is not None else None

    async def check_body(self, body: bytes, *, purpose: str = "tool_result") -> None:
        """确认正文可以公开；未通过时抛出保护层的`KernelError`，未启用保护时不检查。

        扫描方式随用途而定：Process与Action输出先按正式合同解码出各输出流的原字节再扫描，审批
        Review另外重建原文扫描，其余按JSONL扫描。带`binding`时扫描前后各确认一次Session的保护
        Scope没有被更换。

        写入前与每次读取都调用：保护材料变化后，当初可以公开的旧正文可能不再可读。

        Args:
            body: 待检查的正文字节；空正文用于只确认保护仍然有效（批量核对开始时）。
            purpose: 正文用途，决定扫描方式；缺省`tool_result`。

        Raises:
            KernelError: 保护层拒绝正文时的错误码（例如发现Secret、超出资源上限或期限），或
                Session的保护Scope已被更换或关闭。
        """
        if self.binding is not None:
            assert self.protection is not None
            self.binding.artifact.scope_digest(self.protection)
        if purpose in {"action_output", "process_output"}:
            await protect_binary_jsonl(
                self.protection,
                body,
                lambda data, checkpoint: decode_process_artifact(data, purpose, checkpoint),
                CancelToken(),
            )
        elif purpose == "action_review":
            await protect_review_jsonl(self.protection, body, CancelToken())
        else:
            await protect_jsonl(self.protection, body, CancelToken())
        if self.binding is not None:
            assert self.protection is not None
            self.binding.artifact.scope_digest(self.protection)

    def require_proof(self, row: aiosqlite.Row) -> None:
        """要求Artifact行带有与本实例匹配的证明，否则按`artifact_publication_unproven`失败。

        带`binding`时验证行内Seal与当前行逐字段相符（已过期的行没有正文，直接通过）；否则在启用
        保护时要求行的Epoch与策略等于本实例的。未启用保护时任何行都通过。

        Args:
            row: 存档行（`ARTIFACT_READ_SELECT`的列）。

        Raises:
            KernelError: `artifact_publication_unproven`，证明缺失、Seal不符或行超限。
        """
        if self.binding is not None:
            if row["state"] == "expired":
                return
            try:
                claims = artifact_claims(row, self.binding)
                self.binding.artifact.verify(row["publication_seal"], claims)
            except (KeyError, TypeError, ValueError, KernelError):
                raise KernelError(
                    "artifact_publication_unproven", "Artifact缺少匹配的持久来源认证"
                ) from None
            return
        if self.protection is not None and (
            row["publication_epoch"] != self.epoch or row["publication_policy"] != self.policy
        ):
            raise KernelError("artifact_publication_unproven", "Artifact缺少当前运行保护证明")

    def issue_proof(self, row: aiosqlite.Row) -> bytes | None:
        """对刚插入、已通过正文保护检查的原行签发Seal；调用者在同一事务内写回`publication_seal`列。

        Args:
            row: 刚插入的原行（全部列）。

        Returns:
            Seal字节；没有`binding`时为None（不签发）。

        Raises:
            KernelError: `artifact_publication_unproven`，原行超限或状态不是`published`。
            ValueError: 行内的身份列不是规范UUID文本。
        """
        if self.binding is None:
            return None
        assert self.protection is not None
        return self.binding.artifact.issue(artifact_claims(row, self.binding), self.protection)


def artifact_claims(
    row: aiosqlite.Row, binding: SessionPublicationBinding
) -> ArtifactPublicationSeal:
    """从有界原行构造待签/待验声明；不得规范化旧Manifest后再签。

    要求：正文是不超过1 MiB的字节串；Manifest是字符数与UTF-8字节数都不超过8192的字符串；
    `size_bytes`等于正文长度；状态为`published`；身份列是规范UUID文本。Manifest与正文只以
    SHA-256进入声明。

    Args:
        row: 存档行。
        binding: Session的来源认证Binding，提供Store与密钥身份。

    Returns:
        绑定行身份、归属、用途、发布Epoch与策略、Manifest与正文摘要、大小与时间的声明。

    Raises:
        KernelError: `artifact_publication_unproven`，行超限或状态不符。
        ValueError: 身份列不是规范UUID文本。
    """
    body, manifest = row["body"], row["manifest_json"]
    if (
        type(body) is not bytes
        or len(body) > MAX_ARTIFACT_BYTES
        or type(manifest) is not str
        or len(manifest) > 8192
        or len(manifest.encode()) > 8192
        or type(row["size_bytes"]) is not int
        or row["size_bytes"] != len(body)
        or row["state"] != "published"
    ):
        raise KernelError("artifact_publication_unproven", "Artifact原行超限或状态不匹配")

    def identity(name: str) -> UUID:
        """读出一个身份列并要求它是规范的UUID文本（小写、带连字符）。

        Args:
            name: 列名。

        Returns:
            解析出的UUID。

        Raises:
            ValueError: 列值不是字符串或不是规范形式。
        """
        raw = row[name]
        value = UUID(raw)
        if type(raw) is not str or str(value) != raw:
            raise ValueError("Artifact身份不规范")
        return value

    store_id, key_id = binding.artifact.identity()
    return ArtifactPublicationSeal(
        store_id=store_id,
        key_id=key_id,
        tag=EMPTY_PREFIX,
        artifact_id=identity("artifact_id"),
        thread_id=identity("thread_id"),
        turn_id=identity("turn_id"),
        call_id=identity("call_id"),
        workspace_scope=row["workspace_scope"],
        artifact_purpose=row["purpose"],
        publication_epoch=identity("publication_epoch"),
        publication_policy=row["publication_policy"],
        scope_sha256=EMPTY_PREFIX,
        manifest_sha256=hashlib.sha256(manifest.encode()).hexdigest(),
        body_sha256=hashlib.sha256(body).hexdigest(),
        size_bytes=row["size_bytes"],
        expires_at=row["expires_at"],
        created_at=row["created_at"],
    )
