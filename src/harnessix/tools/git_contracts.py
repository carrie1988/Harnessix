"""模型可见Git只读工具的严格、有界契约。"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, model_validator

from harnessix.tools.contracts import ReadContract, Revision

# 一次状态结果最多列出的条目数，也是输入limit的上限。
MAX_GIT_STATUS_ENTRIES = 200
# 差异结果最多返回的文本字节数；超出部分不返回，只以observed_bytes与摘要描述完整输出。
MAX_GIT_DIFF_TEXT_BYTES = 48 * 1024


# git_status的输入：最多返回limit条变更。
class GitStatusInput(ReadContract):
    limit: int = Field(default=100, ge=1, le=MAX_GIT_STATUS_ENTRIES)


# 一条变更记录，取自porcelain v2输出。kind为renamed时original_path是原路径；index_status与
# worktree_status是XY两个状态字符；submodule是4字符的子模块状态字段，未跟踪文件为None。
class GitStatusEntry(ReadContract):
    path: str = Field(min_length=1, max_length=4096)
    original_path: str | None = Field(default=None, min_length=1, max_length=4096)
    kind: Literal["ordinary", "renamed", "unmerged", "untracked"]
    index_status: str = Field(min_length=1, max_length=1)
    worktree_status: str = Field(min_length=1, max_length=1)
    submodule: str | None = Field(default=None, min_length=4, max_length=4)

    @model_validator(mode="after")
    def consistent_kind(self) -> Self:
        """当且仅当记录是重命名时携带original_path。"""
        if (self.kind == "renamed") != (self.original_path is not None):
            raise ValueError("Git重命名记录必须携带唯一原路径")
        return self


# git_status的结果。branch为None表示分离HEAD，head_oid为None表示还没有提交；ahead与behind
# 只在有上游时成对出现。revision是完整原始状态输出的SHA-256，truncated表示entries少于total_entries。
class GitStatusOutput(ReadContract):
    branch: str | None = Field(default=None, max_length=4096)
    head_oid: str | None = Field(default=None, max_length=64)
    upstream: str | None = Field(default=None, max_length=4096)
    ahead: int | None = Field(default=None, ge=0)
    behind: int | None = Field(default=None, ge=0)
    entries: tuple[GitStatusEntry, ...] = Field(max_length=MAX_GIT_STATUS_ENTRIES)
    total_entries: int = Field(ge=0)
    truncated: bool
    revision: Revision

    @model_validator(mode="after")
    def consistent_page(self) -> Self:
        """条目数不超过total_entries且截断标记与之相符；ahead与behind同时存在或同时缺省。"""
        if self.total_entries < len(self.entries) or self.truncated != (
            self.total_entries > len(self.entries)
        ):
            raise ValueError("Git状态数量与截断标记不一致")
        if (self.ahead is None) != (self.behind is None):
            raise ValueError("Git上下游差异必须成对出现")
        return self


# git_diff的输入：比较工作区与索引（worktree），或索引与HEAD（staged）；context_lines是上下文行数。
class GitDiffInput(ReadContract):
    target: Literal["worktree", "staged"] = "worktree"
    context_lines: int = Field(default=3, ge=0, le=20)


# git_diff的结果：text是完整输出的UTF-8前缀；observed_bytes与observed_sha256描述完整输出，
# 可用来判断两次观察的差异是否相同。
class GitDiffOutput(ReadContract):
    target: Literal["worktree", "staged"]
    text: str
    utf8_bytes: int = Field(ge=0, le=MAX_GIT_DIFF_TEXT_BYTES)
    observed_bytes: int = Field(ge=0)
    observed_sha256: Revision
    truncated: bool

    @model_validator(mode="after")
    def consistent_prefix(self) -> Self:
        """utf8_bytes等于text的字节数，不超过完整输出，且截断标记与二者是否相等一致。"""
        size = len(self.text.encode("utf-8"))
        if (
            size != self.utf8_bytes
            or self.observed_bytes < size
            or self.truncated != (self.observed_bytes > size)
        ):
            raise ValueError("Git差异文本、观察字节数与截断标记不一致")
        return self


# git_review的输入：状态部分最多limit条，差异部分用context_lines行上下文。
class GitReviewInput(ReadContract):
    limit: int = Field(default=100, ge=1, le=MAX_GIT_STATUS_ENTRIES)
    context_lines: int = Field(default=3, ge=0, le=20)


class GitReviewOutput(ReadContract):
    """两次顺序Git观察的版本化聚合，不表示原子仓库快照。"""

    spec_version: Literal["harnessix.git-review/v1"] = "harnessix.git-review/v1"
    observation_mode: Literal["sequential_non_atomic"] = "sequential_non_atomic"
    status: GitStatusOutput
    diff: GitDiffOutput

    @model_validator(mode="after")
    def worktree_diff_only(self) -> Self:
        """聚合里的差异只能是工作区差异。"""
        if self.diff.target != "worktree":
            raise ValueError("Git评审仅聚合工作区差异")
        return self
