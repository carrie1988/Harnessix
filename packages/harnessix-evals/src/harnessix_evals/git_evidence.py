"""通过既有固定 Git 读取端口采集 Eval 工作区证据。"""

from __future__ import annotations

from pathlib import Path

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.tools.git import GitReadRuntime
from harnessix.tools.git_contracts import (
    GitDiffInput,
    GitDiffOutput,
    GitStatusInput,
    GitStatusOutput,
)
from harnessix_evals.contracts import EvalGitEvidence


async def collect_git_evidence(
    root: Path,
    git_executable: Path,
    *,
    baseline_revision: str,
    baseline_tree_sha256: str,
    cancel: CancelToken | None = None,
) -> EvalGitEvidence:
    """读取完整状态和工作区 Diff 摘要；状态超过上限时拒绝评分。

    经产品的 Git 只读端口采集，不另起 Git 进程，也不保存 Diff 正文。

    流程：
    1. 执行`git_status`（最多 200 条）与工作区相对索引的`git_diff`（3 行上下文）；
    2. 端口返回类型不符、状态被截断或条目数与总数不等、HEAD 不存在时抛错，不评分；
    3. 把每条状态记录的路径（重命名时含原路径）归入变更、暂存、未跟踪与非普通变更四类；
    4. 组装证据，各路径集合排序后写入。

    Args:
        root: Run 的 Workspace 目录，即物化出的 Git 仓库根目录。
        git_executable: Git 可执行文件的路径。
        baseline_revision: 物化清单记录的基线提交 ID，原样写入证据。
        baseline_tree_sha256: 物化清单记录的基线树摘要，原样写入证据。
        cancel: 取消令牌；为`None`时使用一个不会被取消的新令牌。

    Returns:
        Trial 结束时 Workspace 的 Git 证据。

    Raises:
        KernelError: 端口返回了错误类型时错误码为`eval_git_evidence_invalid`；状态超过 200 条
            或被截断时为`eval_git_status_incomplete`；仓库没有 HEAD 提交时为
            `eval_git_head_missing`。Git 端口自身的错误与取消原样向上传出。
    """

    # 1. 经产品 Git 只读端口读取状态与工作区 Diff。
    runtime = GitReadRuntime(root, git_executable)
    token = cancel or CancelToken()
    status = await runtime.execute(GitStatusInput(limit=200), token)
    diff = await runtime.execute(GitDiffInput(target="worktree", context_lines=3), token)
    # 2. 证据不完整时拒绝评分，不用部分状态得出结论。
    if not isinstance(status, GitStatusOutput) or not isinstance(diff, GitDiffOutput):
        raise KernelError("eval_git_evidence_invalid", "Git 证据端口返回了错误类型")
    if status.truncated or len(status.entries) != status.total_entries:
        raise KernelError("eval_git_status_incomplete", "Git 变更超过 Eval 可评分上限")
    if status.head_oid is None:
        raise KernelError("eval_git_head_missing", "Eval 仓库缺少已提交基线")

    # 3. 按状态记录归类路径：暂存是索引状态不是`.`或`?`，非普通变更是重命名、未合并或未跟踪。
    changed: set[str] = set()
    staged: set[str] = set()
    untracked: set[str] = set()
    unsupported: set[str] = set()
    for entry in status.entries:
        paths = {entry.path}
        if entry.original_path is not None:
            paths.add(entry.original_path)
        changed.update(paths)
        if entry.index_status not in {".", "?"}:
            staged.update(paths)
        if entry.kind == "untracked":
            untracked.update(paths)
        if entry.kind != "ordinary":
            unsupported.update(paths)
    return EvalGitEvidence(
        baseline_revision=baseline_revision,
        baseline_tree_sha256=baseline_tree_sha256,
        head_revision=status.head_oid,
        changed_paths=tuple(sorted(changed)),
        staged_paths=tuple(sorted(staged)),
        untracked_paths=tuple(sorted(untracked)),
        unsupported_change_paths=tuple(sorted(unsupported)),
        status_sha256=status.revision,
        diff_sha256=diff.observed_sha256,
        diff_observed_bytes=diff.observed_bytes,
    )
