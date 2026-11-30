"""模型线协议上的工具结果正文：常见只读与命令结果渲染为紧凑文本，其余保持规范JSON。

持久历史、Artifact、审计与回放仍使用结构化结果；这里只决定发给模型的那份文本，
由结果内容唯一确定。搜索与读取结果里的扫描统计、逐行JSON对象和重复摘要占了大部分字节，
却不帮助模型定位代码；渲染保留模型后续要用的字段名（content_sha256、revision、
next_line、artifact_id），形状不符合预期时一律退回JSON，不猜测字段含义。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

# 文本渲染格式的版本标识；渲染规则改变时应换新版本。目前仓库里没有任何代码引用它。
TOOL_RESULT_TEXT_VERSION = "harnessix.tool-result-text/v1"

# 工具结果发给模型的公开字段；出现其他字段时不渲染，整体按JSON发送。
_PUBLIC_FIELDS = {"outcome", "output", "error", "diff_artifact"}
# 搜索统计`stats`里表示“跳过了哪类文件”的计数字段，按这个顺序写进附注；计数为 0 的不写。
_GAP_FIELDS = (
    "unreadable_entries",
    "oversized_files",
    "invalid_utf8_files",
    "binary_files",
    "long_lines",
)
# glob与grep结果（或其预览）都必须有的字段；glob另有`paths`，grep另有`matches`。
_SEARCH_FIELDS = {"path", "stats", "scan_complete", "truncated", "truncation_reason"}
# 存储已满（ADR 0163）或完整正文太大、保护检查做不完（ADR 0174）时结果不带存档，
# 截断处按artifact_omitted的原因告诉模型完整正文没有保存、不能再读取。
_NOT_SAVED = {
    "storage_full": "not saved (artifact storage full)",
    "protection_limit": "not saved (too large to check for protected values); narrow the request "
    "to see the rest",
}
# read_file结果的字段集合（必须恰好相等才渲染）。
_READ_FIELDS = {
    "path",
    "text",
    "start_line",
    "end_line",
    "utf8_bytes",
    "revision",
    "truncated",
    "truncation_reason",
    "next_line",
}
# 带快照身份的read_file结果的字段集合：另有格式版本、文件字节数、内容摘要与摘要状态。
_READ_SNAPSHOT_FIELDS = _READ_FIELDS | {
    "spec_version",
    "file_bytes",
    "content_sha256",
    "digest_status",
}


def encode_json(value: object) -> str:
    """紧凑、保留非ASCII、拒绝NaN的JSON编码；线上消息与工具结果正文都用它。

    分隔符不带空格，非ASCII字符原样输出；键保持插入顺序，不排序。

    Args:
        value: 可JSON序列化的值。

    Returns:
        JSON文本。

    Raises:
        ValueError: 值里有NaN或无穷大。
        TypeError: 值里有不可序列化的对象。
    """
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def tool_result_text(public: Mapping[str, Any]) -> str:
    """公开结果字段（outcome/output/error/diff_artifact）对应的模型正文。

    认得出的成功结果渲染为紧凑文本（见`_render`），其余情况退回规范JSON。

    Args:
        public: 工具结果发给模型的公开字段（`_history._public_result`的结果）。

    Returns:
        发给模型的工具结果正文。
    """
    rendered = _render(public)
    return encode_json(dict(public)) if rendered is None else rendered


def _render(public: Mapping[str, Any]) -> str | None:
    """依次尝试各种渲染；只渲染无错误、无差异引用的成功结果，形状不符或任何字段缺失时返回None。

    Args:
        public: Tool Result发给模型的公开字段。

    Returns:
        第一个认出这种输出的渲染器给出的文本；都认不出或形状不符时为None。
    """
    # 只渲染成功、无错误、无差异引用、且只有公开字段的结果。
    if (
        set(public) - _PUBLIC_FIELDS
        or public.get("outcome") != "succeeded"
        or public.get("error") is not None
        or public.get("diff_artifact") is not None
    ):
        return None
    output = public.get("output")
    if not isinstance(output, dict):
        return None
    # 依次尝试各渲染器；形状不符抛出的异常一律退回JSON，不猜测字段含义。
    renderers: tuple[Callable[[dict[str, Any]], str | None], ...] = (
        _render_search_output,
        _render_read_file_output,
        _render_process_output,
        _render_patch_output,
    )
    for renderer in renderers:
        try:
            text = renderer(output)
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
        if text is not None:
            return text
    return None


def _archive_note(output: dict[str, Any], what: str) -> str:
    """截断时说明完整正文去哪里读；没有存档时说明没有保存及原因（ADR 0163、0174）。

    Args:
        output: 带`artifact`或`artifact_omitted`字段的工具输出。
        what: 完整内容的叫法，写进英文说明（`results`或`output`）。

    Returns:
        以`; `开头的英文附注：有存档时给出`read_artifact artifact_id=…`，没有存档且原因是
        `_NOT_SAVED`里的一种时说明未保存；都不是时为空串。
    """
    artifact = output.get("artifact")
    if isinstance(artifact, dict):
        return f"; full {what}: read_artifact artifact_id={artifact['artifact_id']}"
    reason = output.get("artifact_omitted")
    note = _NOT_SAVED.get(reason) if isinstance(reason, str) else None
    return "" if note is None else f"; full {what} {note}"


def _render_search_output(output: dict[str, Any]) -> str | None:
    """渲染glob或grep结果（可以是带存档的预览）；字段集合不是这两种时返回None。

    Args:
        output: Tool Result的输出对象。

    Returns:
        渲染后的文本；不是这种输出时为None。
    """
    preview, archive = output, ""
    if isinstance(output.get("preview"), dict) and len(output) == 2:
        if {"artifact", "artifact_omitted"} & set(output):
            preview, archive = output["preview"], _archive_note(output, "results")
    keys = set(preview)
    if not _SEARCH_FIELDS <= keys:
        return None
    extra = keys - _SEARCH_FIELDS
    if extra == {"paths"}:
        return _glob(preview, archive)
    if extra <= {"matches", "spec_version", "literal_fallback"} and "matches" in extra:
        return _grep(preview, archive)
    return None


def _scan_note(preview: dict[str, Any], archive: str) -> str:
    """搜索结果的附注：截断原因与存档位置、跳过的文件类别，或扫描未完成。

    依次写出：截断时的原因与存档附注；`_GAP_FIELDS`里计数不为 0 的跳过类别；前两项都没有而扫描
    未完成时写`scan incomplete`。

    Args:
        preview: glob或grep的结果（预览）。
        archive: `_archive_note`给出的存档附注；没有存档时为空串。

    Returns:
        每项以`; `开头拼接的英文附注；没有任何附注时为空串。
    """
    notes = []
    if preview["truncated"]:
        notes.append(f"truncated ({preview['truncation_reason']}){archive}")
    gaps = [f"{preview['stats'][name]} {name}" for name in _GAP_FIELDS if preview["stats"][name]]
    if gaps:
        notes.append("skipped " + ", ".join(gaps))
    if not preview["scan_complete"] and not notes:
        notes.append("scan incomplete")
    return "".join(f"; {note}" for note in notes)


def _count(number: int, one: str, many: str) -> str:
    """写出“数量 名词”，数量为 1 时用单数，否则用复数。

    Args:
        number: 数量。
        one: 单数形式。
        many: 复数形式。

    Returns:
        例如`1 file`、`3 files`。
    """
    return f"{number} {one if number == 1 else many}"


def _glob(preview: dict[str, Any], archive: str) -> str:
    """渲染glob结果：首行是搜索路径、匹配数与附注，其后每行一个路径。

    Args:
        preview: glob的结果（预览）。
        archive: `_archive_note`给出的存档附注；没有存档时为空串。

    Returns:
        渲染后的文本。

    Raises:
        TypeError: `paths`不是字符串列表。
    """
    paths = preview["paths"]
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise TypeError("glob paths")
    count = _count(len(paths), "path", "paths")
    head = f"glob {preview['path']}: {count}{_scan_note(preview, archive)}"
    return "\n".join([head, *paths])


def _grep(preview: dict[str, Any], archive: str) -> str:
    """按文件分组渲染grep命中：每个文件一行标识（revision，快照另带内容摘要与大小），其下是带行号的行。

    首行是搜索路径、命中数与附注；正则没有命中而改用字面匹配时附注里说明；没有命中时只有一行，
    写明搜索了多少个文件。文件按第一次出现的顺序分组，标识取该文件第一个命中的字段。

    Args:
        preview: grep的结果（预览）。
        archive: `_archive_note`给出的存档附注；没有存档时为空串。

    Returns:
        渲染后的文本。

    Raises:
        TypeError: `matches`不是列表。
        KeyError: 命中缺少必需字段（调用方据此退回JSON）。
    """
    matches = preview["matches"]
    if not isinstance(matches, list):
        raise TypeError("grep matches")
    note = _scan_note(preview, archive)
    if preview.get("literal_fallback"):
        note += "; the regex matched nothing, these are literal matches of the query"
    # 没有命中时只写一行，并给出搜索过的文件数。
    if not matches:
        searched = preview["stats"]["files_read"]
        return f"grep {preview['path']}: no matches ({searched} files searched){note}"
    lines = [f"grep {preview['path']}: {_count(len(matches), 'match', 'matches')}{note}"]
    # 按文件分组（保持第一次出现的顺序），每组先写文件标识行，再写合并后的行。
    files: dict[str, list[dict[str, Any]]] = {}
    for match in matches:
        files.setdefault(match["path"], []).append(match)
    for path, hits in files.items():
        first = hits[0]
        header = f"== {path} revision={first['revision']}"
        if "content_sha256" in first:
            header = (
                f"== {path} content_sha256={first['content_sha256']} "
                f"revision={first['revision']} ({first['file_bytes']} bytes)"
            )
        lines.append(header)
        lines.extend(_grep_lines(hits))
    return "\n".join(lines)


def _grep_lines(hits: list[dict[str, Any]]) -> list[str]:
    """同一文件的命中与上下文按行号合并去重；不连续处以“--”分隔（同grep -n）。

    命中行写成`行号:正文`，上下文行写成`行号-正文`；一行既是某个命中的上下文、又是另一个命中时
    按命中行写。正文被截断的行末尾加`[line truncated]`。

    Args:
        hits: 同一文件的命中，每个带`line`、`text`、`text_truncated`，可选`context`。

    Returns:
        按行号排序的渲染行。
    """
    numbered: dict[int, tuple[str, bool, bool]] = {}
    for hit in hits:
        context = hit.get("context")
        if context is not None:
            for offset, line in enumerate(context["lines"]):
                number = context["start_line"] + offset
                previous = numbered.get(number)
                is_match = number == hit["line"] or (previous is not None and previous[2])
                numbered[number] = (line["text"], line["text_truncated"], is_match)
        numbered[hit["line"]] = (hit["text"], hit["text_truncated"], True)
    rendered: list[str] = []
    previous_number = None
    for number in sorted(numbered):
        text, truncated, is_match = numbered[number]
        if previous_number is not None and number != previous_number + 1:
            rendered.append("--")
        marker = ":" if is_match else "-"
        rendered.append(f"{number}{marker}{text}{' [line truncated]' if truncated else ''}")
        previous_number = number
    return rendered


def _render_read_file_output(output: dict[str, Any]) -> str | None:
    """渲染read_file结果：范围与续读位置、revision（快照另带内容摘要），再接正文。

    第一行是路径与行范围（没有行时写起始行）、快照的文件字节数、截断原因与`next_line`或“到文件
    末尾”；第二行是`revision`，快照另在前面加`content_sha256`（摘要状态不是`complete`时写明省略）；
    然后是一行`----`与正文。

    Args:
        output: Tool Result的输出对象；字段集合必须恰好是`_READ_FIELDS`或`_READ_SNAPSHOT_FIELDS`。

    Returns:
        渲染后的文本；不是这种输出时为None。

    Raises:
        TypeError: `text`不是字符串（调用方据此退回JSON）。
    """
    keys = set(output)
    if keys not in (_READ_FIELDS, _READ_SNAPSHOT_FIELDS):
        return None
    if not isinstance(output["text"], str):
        raise TypeError("read_file text")
    # 第一行：路径与行范围、文件大小、截断与续读位置。
    if output["end_line"] is None:
        span = f"{output['path']}: no lines from line {output['start_line']}"
    else:
        span = f"{output['path']} lines {output['start_line']}-{output['end_line']}"
    if "file_bytes" in output:
        span += f" of a {output['file_bytes']}-byte file"
    if output["truncated"]:
        span += f"; truncated ({output['truncation_reason']}), next_line={output['next_line']}"
    else:
        span += "; to end of file"
    # 第二行：版本身份；快照另带内容摘要。
    identity = f"revision={output['revision']}"
    if "digest_status" in output:
        digest = (
            f"content_sha256={output['content_sha256']}"
            if output["digest_status"] == "complete"
            else "content_sha256 omitted (file too large)"
        )
        identity = f"{digest} {identity}"
    return f"{span}\n{identity}\n----\n{output['text']}"


def _render_process_output(output: dict[str, Any]) -> str | None:
    """渲染可信命令输出：退出码或停止原因、两路输出的字节数与预览，截断时注明存档位置。

    首行依次是退出码（或状态与停止原因）、stdout与stderr的字节数，任一路预览被截断时加上存档
    说明，输出不完整时注明；其后是各路的预览段落（见`_stream_section`）。

    Args:
        output: Tool Result的输出；`version`以`trusted-process-output/`开头时才按命令输出渲染。

    Returns:
        渲染后的文本；不是可信命令输出时返回None，由调用方尝试其他格式。

    Raises:
        TypeError: 预览不是对象，或某一路的预览文本既不是字符串也不是None。
    """
    version = output.get("version")
    if not isinstance(version, str) or not version.startswith("trusted-process-output/"):
        return None
    preview = output["diagnostic_preview"]
    if not isinstance(preview, dict):
        raise TypeError("process preview")
    # 首行：退出码（或状态与停止原因），然后是两路输出的字节数。
    if output["state"] == "exited":
        head = f"exit {output['returncode']}"
    else:
        head = f"{output['state']} ({output['stop_reason']})"
    shown = []
    for stream in ("stdout", "stderr"):
        observed = output[stream]["observed_bytes"]
        head += f"; {stream} {observed} bytes"
        section = _stream_section(stream, observed, preview[stream])
        if section is not None:
            shown.append(section)
    if any(preview[stream]["truncated"] for stream in ("stdout", "stderr")):
        head += _archive_note(output, "output")
    if output.get("complete") is False:
        head += "; output incomplete"
    return "\n".join([head, *shown])


def _stream_section(stream: str, observed: int, stream_preview: dict[str, Any]) -> str | None:
    """渲染一路输出的预览段落：方括号标签行加预览正文。

    - 预览文本为None（二进制或控制字符）时，只有确实有输出才给出“not shown”说明；
    - 预览为空且没有截断时不给段落；
    - 截断时标签注明预览是末尾（带`offset`的v3/v4预览）还是开头（v2预览）的多少字节；去除了终端
      转义序列时也在标签里注明。

    Args:
        stream: `stdout`或`stderr`。
        observed: 这一路实际产生的字节数。
        stream_preview: 这一路的预览对象。

    Returns:
        段落文本；这一路不需要展示时返回None。

    Raises:
        TypeError: 预览文本既不是字符串也不是None。
    """
    text = stream_preview["text"]
    if text is None:
        return f"[{stream}: not shown, binary or control characters]" if observed else None
    if not isinstance(text, str):
        raise TypeError("process stream text")
    if not text and not stream_preview["truncated"]:
        return None
    notes = []
    if stream_preview["truncated"]:
        # v3/v4预览是流的末尾（带offset），v2是开头。
        part = "last" if "offset" in stream_preview else "first"
        notes.append(f"{part} {stream_preview['size_bytes']} of {observed} bytes")
    if stream_preview.get("removed_escape_bytes"):
        # v4去除了颜色等终端转义序列；注明正文不是逐字节原样输出。
        notes.append("terminal escape sequences removed")
    label = f"{stream}: {'; '.join(notes)}" if notes else stream
    return f"[{label}]\n{text}"


# 认得的工作区补丁结果格式版本；其他版本不渲染，退回JSON。
_PATCH_OUTPUT_VERSIONS = frozenset(
    {"harnessix.workspace-patch-output/v2", "harnessix.workspace-patch-output/v3"}
)


def _render_patch_output(output: dict[str, Any]) -> str | None:
    """渲染工作区补丁结果：状态、事务ID、各文件的新内容摘要、未生效编辑的说明与Diff预览。

    Args:
        output: Tool Result的输出对象；`spec_version`必须在`_PATCH_OUTPUT_VERSIONS`里。

    Returns:
        渲染后的文本；不是这种输出时为None。

    Raises:
        TypeError: `notes`不是字符串列表。
        KeyError: 缺少必需字段（调用方据此退回JSON）。
    """
    if output.get("spec_version") not in _PATCH_OUTPUT_VERSIONS:
        return None
    lines = [
        f"patch {output['state']}: {_count(output['files'], 'file', 'files')}; "
        f"transaction_id={output['transaction_id']}"
    ]
    for change in output["changes"]:
        digest = change["content_sha256"]
        state = "deleted" if digest is None else f"content_sha256={digest}"
        lines.append(f"{change['path']} {state}")
    # v3的说明排在Diff之前：Diff可能很长，模型先读到哪些编辑没有生效（ADR 0179）。
    notes = output.get("notes", [])
    if not isinstance(notes, list) or not all(isinstance(note, str) for note in notes):
        raise TypeError("patch notes")
    lines.extend(f"note: {note}" for note in notes)
    preview = output["diff_preview"]
    if preview["truncated"]:
        lines.append(f"[diff: first part of {preview['total_bytes']} bytes]")
    else:
        lines.append("[diff]")
    text: str = preview["text"]
    return "\n".join(lines) + "\n" + text
