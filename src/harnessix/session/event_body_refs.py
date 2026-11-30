"""同次完整认证读取保留的原正文定位；普通事实，不是认证或执行能力。"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class EventBodyRef:
    """一条事件原文的定位：绑定原事件身份与原UTF-8字节的摘要，不保存正文、Seal、Key或Store。

    由`sqlite_publication._build_body_ref`在同一次完整认证读取里、刚完成MAC核验之后创建，
    放进`AuthenticatedThreadHistory.body_refs`；它是普通事实，不是认证凭据或执行能力。不可变。

    Attributes:
        thread_id: 事件所属的Thread。
        event_id: 事件身份。
        sequence: 事件在Thread里的序号，从1开始。
        body_sha256: 事件原文UTF-8字节的SHA-256，64位小写十六进制。
    """

    thread_id: UUID
    event_id: UUID
    sequence: int
    body_sha256: str
