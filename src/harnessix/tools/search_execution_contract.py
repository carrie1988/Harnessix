"""有界搜索的执行合同：Glob与各类Grep的版本、上限与超时行为（从search拆出，内容不变）。"""

from __future__ import annotations

from harnessix.tools.grep_matcher import execution_contract as regex_execution_contract
from harnessix.tools.search_contracts import (
    IGNORED_DIRECTORIES,
    MAX_GREP_CONTEXT_LINES,
    MAX_MATCH_BYTES,
    MAX_SEARCH_DEPTH,
    MAX_SEARCH_ENTRIES,
    MAX_SEARCH_FILE_BYTES,
    MAX_SEARCH_NAMES_BYTES,
    MAX_SEARCH_RECORD_BYTES,
    MAX_SEARCH_TOTAL_BYTES,
    MAX_SNAPSHOT_GREP_CONTEXT_LINES,
    MAX_SNAPSHOT_SEARCH_ENTRIES,
    MAX_SNAPSHOT_SEARCH_NAMES_BYTES,
    MAX_SNAPSHOT_SEARCH_RECORD_BYTES,
    MAX_SNAPSHOT_SEARCH_TOTAL_BYTES,
)


def execution_contract(
    *,
    enable_regex_search: bool = False,
    whole_repository_glob: bool = False,
) -> dict[str, object]:
    """原字面量Grep与Glob合同不变；正则Grep另有整仓库上限、文件名include与更宽上下文。

    v8（正则）：整仓库上限放宽到四倍；整份文本不命中的文件不再逐行扫描，
    超长行只在可能命中的文件里计数（ADR 0145）。此前是v6。
    v10（正则）：读取时限到了而已有命中时返回这些命中，标为time_limit（ADR 0162）。
    v11（同一模式下的Glob）：整仓库条目与名称上限，只进入可能有命中的目录（ADR 0165）。

    返回的字典交给 `read_catalog` 计算 glob 与 grep 的 Tool 版本摘要；任何一项取值或键顺序变化都会
    改变版本。原字面量合同为 `bounded-search/v3`。

    Args:
        enable_regex_search: 为 True 时描述正则 grep（版本 v10），追加超时行为、快照 Grep 上限与
            当前解释器的正则引擎合同。
        whole_repository_glob: 为 True 时描述整仓库 glob（版本 v11），追加整仓库上限与剪枝规则。

    Returns:
        新建的执行合同字典。两个开关不会同时为 True（调用方按工具分别传入）。
    """
    # 原字面量合同的基础规则；其余两种合同在此之上替换 `version` 并追加键。
    rules: dict[str, object] = {
        "version": "bounded-search/v3",
        "start_path": "regular-file-or-directory",
        "pattern": "case-sensitive-segments-and-globstar",
        "grep": "case-sensitive-literal-lines",
        "ignored_directories": IGNORED_DIRECTORIES,
        "max_entries": MAX_SEARCH_ENTRIES,
        "max_names_bytes": MAX_SEARCH_NAMES_BYTES,
        "max_depth": MAX_SEARCH_DEPTH,
        "max_file_bytes": MAX_SEARCH_FILE_BYTES,
        "max_total_bytes": MAX_SEARCH_TOTAL_BYTES,
        "max_record_bytes": MAX_SEARCH_RECORD_BYTES,
        "max_match_bytes": MAX_MATCH_BYTES,
        "max_grep_context_lines": MAX_GREP_CONTEXT_LINES,
    }
    if whole_repository_glob:
        rules.update(
            version="bounded-search/v11",
            glob={
                "max_entries": MAX_SNAPSHOT_SEARCH_ENTRIES,
                "max_names_bytes": MAX_SNAPSHOT_SEARCH_NAMES_BYTES,
                "walk": "only-directories-that-can-contain-a-match",
            },
        )
    if enable_regex_search:
        rules.update(
            version="bounded-search/v10",
            on_timeout="return-matches-found-so-far-as-time_limit",
            snapshot_grep={
                "include": "basename-at-any-depth-without-slash-else-segments-and-globstar",
                "max_entries": MAX_SNAPSHOT_SEARCH_ENTRIES,
                "max_names_bytes": MAX_SNAPSHOT_SEARCH_NAMES_BYTES,
                "max_total_bytes": MAX_SNAPSHOT_SEARCH_TOTAL_BYTES,
                "max_record_bytes": MAX_SNAPSHOT_SEARCH_RECORD_BYTES,
                "max_context_lines": MAX_SNAPSHOT_GREP_CONTEXT_LINES,
            },
            grep="case-sensitive-re2-or-explicit-literal-lines",
            regex=regex_execution_contract(),
        )
    return rules
