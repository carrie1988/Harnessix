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
    # 结果页至多列出的条目数，1～200，默认 100；超出的条目只计入 `total_entries`。
    limit: int = Field(default=100, ge=1, le=MAX_GIT_STATUS_ENTRIES)


# 一条变更记录，取自porcelain v2输出。kind为renamed时original_path是原路径；index_status与
# worktree_status是XY两个状态字符；submodule是4字符的子模块状态字段，未跟踪文件为None。
class GitStatusEntry(ReadContract):
    # 条目路径，相对仓库根，1～4096 个字符；改名时是新路径。
    path: str = Field(min_length=1, max_length=4096)
    # 改名或复制前的路径；只有 `kind` 为 `renamed` 时出现，其余为 None。
    original_path: str | None = Field(default=None, min_length=1, max_length=4096)
    # 条目种类：`ordinary`（普通改动，`1` 记录）、`renamed`（改名或复制，`2` 记录）、
    # `unmerged`（未合并，`u` 记录）、`untracked`（未跟踪，`?` 记录）。
    kind: Literal["ordinary", "renamed", "unmerged", "untracked"]
    # 索引（暂存区）状态字符，取自 XY 的第一个字符；`.` 表示未改动，未跟踪条目为 `?`。
    index_status: str = Field(min_length=1, max_length=1)
    # 工作区状态字符，取自 XY 的第二个字符；`.` 表示未改动，未跟踪条目为 `?`。
    worktree_status: str = Field(min_length=1, max_length=1)
    # porcelain v2 的 4 字符子模块状态字段（不是子模块时为 `N...`）；未跟踪条目为 None。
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
    # 当前分支名，至多 4096 个字符；HEAD 分离或输出没有分支头时为 None。
    branch: str | None = Field(default=None, max_length=4096)
    # HEAD 的完整对象名（SHA-1 为 40 个、SHA-256 为 64 个十六进制字符）；还没有提交时为 None。
    head_oid: str | None = Field(default=None, max_length=64)
    # 上游分支名；没有上游时为 None。
    upstream: str | None = Field(default=None, max_length=4096)
    # 相对上游领先的提交数；没有上游时为 None，且与 `behind` 同时为 None。
    ahead: int | None = Field(default=None, ge=0)
    # 相对上游落后的提交数；没有上游时为 None。
    behind: int | None = Field(default=None, ge=0)
    # 本页列出的条目，按 Git 输出顺序，至多 200 条。
    entries: tuple[GitStatusEntry, ...] = Field(max_length=MAX_GIT_STATUS_ENTRIES)
    # 完整输出里的全部条目数（不含被忽略的文件）。
    total_entries: int = Field(ge=0)
    # `entries` 少于 `total_entries` 时为 True。
    truncated: bool
    # 完整原始状态输出的 SHA-256 十六进制串，与分页无关。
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
    # 差异对象：`worktree`（工作区相对索引，默认）或 `staged`（索引相对 HEAD，即 `--cached`）。
    target: Literal["worktree", "staged"] = "worktree"
    # 每处改动前后的上下文行数（`--unified`），0～20，默认 3。
    context_lines: int = Field(default=3, ge=0, le=20)


# git_diff的结果：text是完整输出的UTF-8前缀；observed_bytes与observed_sha256描述完整输出，
# 可用来判断两次观察的差异是否相同。
class GitDiffOutput(ReadContract):
    # 与输入相同的差异对象。
    target: Literal["worktree", "staged"]
    # 完整输出的前缀，切在 UTF-8 字符边界上，至多 48 KiB。
    text: str
    # `text` 的 UTF-8 字节数，0～49152。
    utf8_bytes: int = Field(ge=0, le=MAX_GIT_DIFF_TEXT_BYTES)
    # 进程层观察到的完整 stdout 字节数，不受 48 KiB 前缀与 1 MiB 捕获上限影响。
    observed_bytes: int = Field(ge=0)
    # 完整 stdout 的 SHA-256 十六进制串。
    observed_sha256: Revision
    # 完整输出长于 `text` 时为 True。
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
    # 状态部分至多列出的条目数，1～200，默认 100。
    limit: int = Field(default=100, ge=1, le=MAX_GIT_STATUS_ENTRIES)
    # 工作区差异的上下文行数，0～20，默认 3。
    context_lines: int = Field(default=3, ge=0, le=20)


class GitReviewOutput(ReadContract):
    """两次顺序Git观察的版本化聚合，不表示原子仓库快照。"""

    # 结果格式版本，固定为 `harnessix.git-review/v1`。
    spec_version: Literal["harnessix.git-review/v1"] = "harnessix.git-review/v1"
    # 观察方式，固定为 `sequential_non_atomic`：先读状态、再读差异，两次之间仓库可能变化。
    observation_mode: Literal["sequential_non_atomic"] = "sequential_non_atomic"
    # 状态部分。
    status: GitStatusOutput
    # 工作区差异部分，`target` 只能是 `worktree`。
    diff: GitDiffOutput

    @model_validator(mode="after")
    def worktree_diff_only(self) -> Self:
        """聚合里的差异只能是工作区差异。"""
        if self.diff.target != "worktree":
            raise ValueError("Git评审仅聚合工作区差异")
        return self
