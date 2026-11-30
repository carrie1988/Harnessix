"""Workspace Diff身份门面；唯一内容算法由纯编码器共享，旧表示与字段保持。"""

from __future__ import annotations

from harnessix.delivery.contracts import WorkspaceDiffDocument, WorkspaceTransactionPlan
from harnessix.delivery.diff_content import build_diff_content
from harnessix.delivery.parent_directories import planned_new_directories
from harnessix.delivery.preserved_mode_contracts import (
    WorkspaceDiffDocumentV2,
    preserves_file_modes,
)
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore


def _checkpoint() -> None:
    """空检查点：旧同步门面没有取消参数，不检查取消与期限；产品调用边界仍由原宿主结算。"""


def build_workspace_diff(
    plan: WorkspaceTransactionPlan,
    store: SQLiteWorkspaceTransactionStore,
) -> WorkspaceDiffDocument:
    """为一份事务计划生成完整的审阅Diff文档，正文由Store里的前后像生成。

    文档绑定事务ID与计划指纹，代际随计划（保留权限代际的计划得到v2文档）。发布时会补建的父目录
    列在文件段之前；密钥与证书文件只显示前后摘要。

    这里不给正文设字节上限（`max_utf8_bytes=None`），由`WorkspaceDiffDocument`的合同限制在
    64 MiB 以内。

    Args:
        plan: 已保存的事务计划。
        store: 事务账本，提供前后像与父目录历史Blob。

    Returns:
        绑定事务ID与计划指纹的完整Diff文档（v1，或保留权限代际的v2）。

    Raises:
        KernelError: `delivery_blob_corrupt`或`delivery_blob_invalid`，Store里某个前后像Blob
            缺失或损坏；`workspace_closure_corrupt`父目录历史损坏。
        pydantic.ValidationError: Diff正文超过 64 MiB。
    """

    content = build_diff_content(
        plan.mutations,
        store.blob,
        max_utf8_bytes=None,
        checkpoint=_checkpoint,
        missing_newline_markers=False,
        new_directories=planned_new_directories(plan, store.blob),
        # Patch与回滚的审批、结果预览共用这份Diff：密钥与证书文件只显示摘要（ADR 0172）。
        hide_key_files=True,
    )
    document_type: type[WorkspaceDiffDocument] = (
        WorkspaceDiffDocumentV2 if preserves_file_modes(plan) else WorkspaceDiffDocument
    )
    return document_type(
        transaction_id=plan.transaction_id,
        plan_fingerprint=plan.fingerprint,
        entries=content.entries,
        text=content.text,
        utf8_bytes=content.utf8_bytes,
        sha256=content.sha256,
    )
