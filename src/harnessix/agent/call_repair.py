"""提案阶段的确定性调用修复：把模型常见的错误调用改写为等价的正式调用。

只在调用形成前改写，依据是评测中被拒调用的实际分布；改写后的规范调用才进入审批、审计与执行，
不放宽任何校验。无法唯一确定意图的调用原样保留，由工具原有的严格校验照旧拒绝并给出提示：
- read_file只携带存档编号与分页参数时改为read_artifact；带着grep的query且全部字段都属于
  grep合同时改为grep（用错工具名的搜索）；
- read_artifact的offset与limit接受纯数字字符串，页大小超过上限时截到上限。存档分页核验按
  调用记录中的参数重算，所以这一修复必须在调用形成前完成，不能像工作区读工具那样留到执行时；
- apply_patch_batch（Workspace Patch合同）的结构修复：外层的单文件字段并入files；文件项上的
  old_text/new_text包成edits；只有edits（或operation误写为replace而没有content）时取edit；
  值为null的未知字段、文本"null"的mode视为未给出；create缺mode取默认0644，edit与delete去掉
  默认mode，delete另去掉多带的content与任意mode；同一路径的多个edit项并成一项。带值的未知字段、
  edit同时给出content、delete带edits等意图不明的写法不改；old_text与new_text相同的编辑也不改，
  由规划跳过并在成功结果里点名（ADR 0179）；
- 前置条件补全只用宿主已掌握的事实，规划与执行前仍按补上的值核对：
  edit的expected_sha256缺失或过期、而每段old_text都在当前文件中唯一出现（逐字，或只差CRLF/LF
  换行）时，补当前文件的SHA-256（唯一锚定已证明模型看到的是要改的当前内容）；replace与delete缺expected_sha256时，
  补本线程历史中模型最近一次得到的该文件完整摘要（文件此后变化则照常因SHA不符被拒）；
  缺path而expected_sha256恰好是历史中唯一一个文件的最近摘要时补该路径；
  replace缺mode时沿用现有文件的可执行位。模型给出的replace/delete SHA不改写。
"""

from __future__ import annotations

import hashlib
import stat
from collections.abc import Container, Mapping, Sequence
from typing import Any, Protocol

from pydantic import JsonValue

from harnessix.agent.file_observations import observed_file_digests
from harnessix.artifacts.contracts import ReadArtifactInput
from harnessix.domain.models import ToolDescriptor
from harnessix.models.contracts import ToolCallCompleted, ToolCallRejected
from harnessix.thread.models import Item
from harnessix.tools.argument_repair import (
    ARTIFACT_ID,
    is_artifact_read,
    repair_read_arguments,
)

# 存档分页读取工具名；`read_file`携带存档编号时改道到它。
_ARTIFACT_TOOL = "read_artifact"
# `read_artifact`的分页字段；从`read_file`改道时只携带存档编号与这两个字段。
_ARTIFACT_PAGE_FIELDS = ("offset", "limit")
# Workspace Patch 工具名；结构修复与前置条件补全只作用于这个工具。
_PATCH_TOOL = "apply_patch_batch"
# Workspace Patch 合同中一个文件项的全部字段：出现在参数外层的同名字段被视为单文件字段并入
# `files`；文件项上不在其中、值为 null 的字段被去掉。
_PATCH_FILE_FIELDS = ("operation", "path", "expected_sha256", "content", "edits", "mode")
# `edits`中一段编辑的全部字段：要替换的原文与替换后的文本。
_PATCH_EDIT_FIELDS = ("old_text", "new_text")
# edit保留现有文件的真实权限（ADR 0068第2版）；模型附带的普通文件权限是噪声，可执行权限则意图不明。
_DEFAULT_FILE_MODE = 420  # 普通文件权限，十进制 420 即八进制 0644；create 缺 mode 时取它。
# 可执行文件权限，十进制 493 即八进制 0755；replace 缺 mode 且现有文件属主可执行时取它。
_EXECUTABLE_FILE_MODE = 493
# 模型把权限写成文本时可识别的写法（十进制或带前导零的八进制），映射到合同使用的十进制整数；
# 其他文本原样保留，交严格校验拒绝。
_FILE_MODE_TEXT = {"420": 420, "493": 493, "0644": 420, "0755": 493}
# 模型把“未给出”写成文本；只用于可为null的mode。
_NULL_TEXT = frozenset({"", "null", "none"})

# 一次工具调用的参数对象（JSON 对象）。
Arguments = dict[str, JsonValue]
# 一个调用提案：已完成解析的调用，或目录已拒绝的调用（后者原样透传，不修复）。
Proposal = ToolCallCompleted | ToolCallRejected


class WorkspaceFiles(Protocol):
    """补全前置条件所需的当前工作区事实；读不到时返回None，补全随之放弃。

    产品实现是`tools.runtime.CodingToolRuntime`：按已绑定的 Workspace 边界与扫描上限读取。
    只在`ModelSampler`修复提案时使用，只读，不签发授权。
    """

    async def read_workspace_file(self, path: str) -> bytes | None:
        """完整读取一个 Workspace 文件的原始字节。

        Args:
            path: 模型在补丁参数里给出的文件路径，由实现按 Workspace 边界解析。

        Returns:
            文件的全部字节；文件不存在、不可读或超过扫描上限时为 None。
        """
        ...

    async def workspace_file_mode(self, path: str) -> int | None:
        """读取一个 Workspace 普通文件的权限位。

        Args:
            path: 模型在补丁参数里给出的文件路径，由实现按 Workspace 边界解析。

        Returns:
            文件的权限位（POSIX 上是`stat.S_IMODE`的结果；Windows 上普通文件按 0644）；
            文件不存在或不可读时为 None。
        """
        ...


def repair_proposal(
    proposal: Proposal, definitions: Mapping[str, ToolDescriptor], *, reroute: bool
) -> Proposal:
    """返回结构修复后的提案；definitions是本步可执行的工具，reroute为False时不改工具名。

    流程：
    1. `reroute`为真时依次尝试两种改道：`read_file`携带存档编号时改为`read_artifact`
       （`reroute_artifact_read`）；`read_file`带着`grep`的`query`时改为`grep`
       （`reroute_grep_shaped_read`）；都不适用时工具名不变；
    2. 工具是本步可执行的`read_artifact`时修复分页参数（纯数字字符串换成整数、页大小截到上限）；
       工具是 Workspace Patch 时做结构修复（`repair_patch_arguments`）。

    Args:
        proposal: 一个调用提案；`ToolCallRejected`原样返回。
        definitions: 本步可执行的工具契约，键是工具名。
        reroute: 是否允许改工具名；请求强制选择某个工具时调用方传 False。

    Returns:
        工具名与参数都没有变化时返回`proposal`本身；否则返回替换了`tool`与`arguments`的副本。
    """
    if not isinstance(proposal, ToolCallCompleted):
        return proposal
    tool, arguments = proposal.tool, proposal.arguments
    if reroute:
        tool, arguments = (
            reroute_artifact_read(tool, arguments, definitions)
            or reroute_grep_shaped_read(tool, arguments, definitions)
            or (tool, arguments)
        )
    if tool == _ARTIFACT_TOOL and tool in definitions:
        arguments = repair_read_arguments(tool, arguments, ReadArtifactInput)
    elif _is_workspace_patch(tool, definitions):
        arguments = repair_patch_arguments(arguments)
    if (tool, arguments) == (proposal.tool, proposal.arguments):
        return proposal
    return proposal.model_copy(update={"tool": tool, "arguments": arguments})


async def fill_patch_preconditions(
    proposal: Proposal,
    definitions: Mapping[str, ToolDescriptor],
    workspace: WorkspaceFiles,
    history: Sequence[Item] = (),
) -> Proposal:
    """用当前文件与本线程历史补全缺失的前置条件；事实不足或不唯一时保持原值，交严格校验拒绝。

    流程（对`files`中的每个对象型文件项依次执行）：
    1. 缺`path`而给出`expected_sha256`，或 replace/delete 缺`expected_sha256`时，从历史中取各文件
       最近一次完整内容摘要（整个调用只扫描一次历史），按摘要补路径或按路径补摘要
       （`_with_observed_identity`）；
    2. 按当前 Workspace 事实补全（`_with_current_facts`）：edit 的每段`old_text`都在当前文件中
       唯一出现时补当前文件的 SHA-256；replace 缺`mode`时沿用现有文件属主的可执行位。

    Args:
        proposal: 一个调用提案；不是 Workspace Patch 的`ToolCallCompleted`时原样返回。
        definitions: 本步可执行的工具契约，键是工具名。
        workspace: 读取当前 Workspace 文件事实的端口。
        history: 本步发给模型的历史（`ModelRequest.history`）；默认空，表示没有历史观察可用。

    Returns:
        没有补全任何值、或`files`不是列表时返回`proposal`本身；否则返回只替换了`files`的副本。
    """
    if not isinstance(proposal, ToolCallCompleted) or not _is_workspace_patch(
        proposal.tool, definitions
    ):
        return proposal
    files = proposal.arguments.get("files")
    if not isinstance(files, list):
        return proposal
    observed: dict[str, str] | None = None
    filled: list[JsonValue] = []
    for entry in files:
        if isinstance(entry, dict):
            if _needs_observed_digest(entry):
                # 只在确有缺口时扫描历史：多数调用是SHA齐全的edit。
                observed = observed_file_digests(history) if observed is None else observed
                entry = _with_observed_identity(entry, observed)
            entry = await _with_current_facts(entry, workspace)
        filled.append(entry)
    if filled == files:
        return proposal
    return proposal.model_copy(update={"arguments": {**proposal.arguments, "files": filled}})


def _needs_observed_digest(entry: Mapping[str, JsonValue]) -> bool:
    """判断一个文件项是否需要用历史观察补路径或摘要。

    Args:
        entry: 补丁参数`files`中的一个文件项。

    Returns:
        缺`path`而给出了`expected_sha256`（可以按摘要反查路径）时为 True；或 operation 是
        replace/delete 且缺`expected_sha256`时为 True；其他情况为 False。
    """
    if entry.get("path") is None:
        return entry.get("expected_sha256") is not None
    return entry.get("operation") in ("replace", "delete") and entry.get("expected_sha256") is None


def _with_observed_identity(
    entry: dict[str, JsonValue], observed: Mapping[str, str]
) -> dict[str, JsonValue]:
    """按历史中的最近摘要补path或expected_sha256；摘要对应多个路径时不补。

    Args:
        entry: 需要补全的文件项（`_needs_observed_digest`为真）。
        observed: 历史中各文件最近一次完整内容摘要，路径到 SHA-256 十六进制串。

    Returns:
        缺`path`且摘要恰好对应一个路径时返回补上`path`的新文件项；有`path`且历史里有它的摘要时
        返回补上`expected_sha256`的新文件项；其余情况返回原文件项。
    """
    path, sha256 = entry.get("path"), entry.get("expected_sha256")
    if path is None:
        paths = [seen for seen, digest in observed.items() if digest == sha256]
        return {**entry, "path": paths[0]} if len(paths) == 1 else entry
    if isinstance(path, str) and path in observed:
        return {**entry, "expected_sha256": observed[path]}
    return entry


async def _with_current_facts(
    entry: dict[str, JsonValue], workspace: WorkspaceFiles
) -> dict[str, JsonValue]:
    """按当前 Workspace 文件事实补全一个文件项。

    edit：每段`old_text`都在当前文件中唯一出现时，把`expected_sha256`设为当前文件的 SHA-256
    （缺失或与之不同都会被替换；唯一锚定说明模型看到的就是要改的当前内容）。replace 且没有
    `mode`：读取现有文件权限，属主可执行时补`_EXECUTABLE_FILE_MODE`，否则补`_DEFAULT_FILE_MODE`。

    Args:
        entry: 补丁参数`files`中的一个文件项。
        workspace: 读取当前 Workspace 文件事实的端口。

    Returns:
        补全后的新文件项；条件不满足或读不到文件时返回原文件项。
    """
    operation, path = entry.get("operation"), entry.get("path")
    if operation == "edit":
        current = await _anchored_sha256(entry, workspace)
        if current is not None and entry.get("expected_sha256") != current:
            return {**entry, "expected_sha256": current}
    elif operation == "replace" and entry.get("mode") is None and isinstance(path, str):
        mode = await workspace.workspace_file_mode(path)
        if mode is not None:
            # 合同只表达0644与0755：沿用现有文件属主的可执行位，新内容不凭空改变可执行性。
            executable = bool(mode & stat.S_IXUSR)
            return {**entry, "mode": _EXECUTABLE_FILE_MODE if executable else _DEFAULT_FILE_MODE}
    return entry


def reroute_artifact_read(
    tool: str, arguments: Arguments, offered: Container[str]
) -> tuple[str, Arguments] | None:
    """read_file携带存档编号与分页参数时改为read_artifact；本步未开放read_artifact时不改道。

    path若是工作区路径（与存档编号不同）则意图不唯一，不改道；分页参数按read_artifact的修复
    规则换算（纯数字字符串、页大小截到上限）。

    Args:
        tool: 提案的工具名；不是`read_file`时不改道。
        arguments: 提案的参数。存档编号取`artifact_id`，没有时取`path`；必须是 UUID 文本，且
            除`artifact_id`、`path`、`offset`、`limit`之外没有其他字段。
        offered: 本步可执行的工具名集合；不含`read_artifact`时不改道。

    Returns:
        改道成功时返回（`"read_artifact"`，只含存档编号与分页字段且已修复的参数）；否则为 None。
    """
    if tool != "read_file" or _ARTIFACT_TOOL not in offered or not is_artifact_read(arguments):
        return None
    path = arguments.get("path")
    artifact_id = arguments.get("artifact_id", path)
    if (
        not isinstance(artifact_id, str)
        or ARTIFACT_ID.match(artifact_id) is None
        or (path is not None and path != artifact_id)
        or arguments.keys() - {"artifact_id", "path", *_ARTIFACT_PAGE_FIELDS}
    ):
        return None
    rerouted: Arguments = {"artifact_id": artifact_id}
    for field in _ARTIFACT_PAGE_FIELDS:
        if field in arguments:
            rerouted[field] = arguments[field]
    return _ARTIFACT_TOOL, repair_read_arguments(_ARTIFACT_TOOL, rerouted, ReadArtifactInput)


def reroute_grep_shaped_read(
    tool: str, arguments: Arguments, definitions: Mapping[str, ToolDescriptor]
) -> tuple[str, Arguments] | None:
    """read_file带着grep的query、且全部字段都属于本步grep合同时改为grep。

    read_file没有query字段，这样的调用只能是用错工具名的搜索；带有anchor、start_line等
    read_file专属字段时意图不唯一，不改道，交read_file原有校验。

    Args:
        tool: 提案的工具名；不是`read_file`时不改道。
        arguments: 提案的参数；必须含`query`，且全部字段都在`grep`的`input_schema.properties`里。
        definitions: 本步可执行的工具契约；没有`grep`时不改道。

    Returns:
        改道成功时返回（`"grep"`，参数的浅拷贝）；否则为 None。
    """
    grep = definitions.get("grep")
    if tool != "read_file" or grep is None or "query" not in arguments:
        return None
    properties = grep.input_schema.get("properties")
    if not isinstance(properties, Mapping) or arguments.keys() - properties.keys():
        return None
    return "grep", dict(arguments)


def repair_patch_arguments(arguments: Arguments) -> Arguments:
    """并入外层单文件字段、修整每个文件项并合并同一路径的edit项；冲突或多文件时不并入外层字段。

    流程：
    1. 外层的单文件字段并入`files`（`_merge_loose_file_fields`）；
    2. `files`不是列表时到此为止；否则逐个修整对象型文件项（`_repair_patch_file`）；
    3. 同一路径的多个 edit 项合并为一项（`_merge_same_path_edits`）。

    Args:
        arguments: Workspace Patch 调用的参数，不会被原地修改。

    Returns:
        修复后的新参数对象。
    """
    repaired = _merge_loose_file_fields(arguments)
    files = repaired.get("files")
    if not isinstance(files, list):
        return repaired
    entries: list[JsonValue] = [
        _repair_patch_file(entry) if isinstance(entry, dict) else entry for entry in files
    ]
    return {**repaired, "files": _merge_same_path_edits(entries)}


def _merge_loose_file_fields(arguments: Arguments) -> Arguments:
    """把写在参数外层的文件项字段（`_PATCH_FILE_FIELDS`）并入唯一的文件项。

    只在`files`缺失、为空列表或恰有一个对象型文件项时并入；文件项里同名字段已有不同的非 null
    值时视为意图不唯一，不并入。

    Args:
        arguments: Workspace Patch 调用的参数。

    Returns:
        外层没有文件项字段或不满足并入条件时返回原参数；否则返回去掉外层字段、`files`为
        单个合并后文件项的新参数对象（外层字段的值覆盖文件项中的 null）。
    """
    loose = {name: arguments[name] for name in _PATCH_FILE_FIELDS if name in arguments}
    if not loose:
        return arguments
    files = arguments.get("files", [])
    if not isinstance(files, list) or len(files) > 1:
        return arguments
    first = files[0] if files else {}
    if not isinstance(first, dict):
        return arguments
    entry = dict(first)
    # 文件项中的null视为未给出；同名字段取值冲突时意图不唯一。
    if any(entry.get(name) not in (None, value) for name, value in loose.items()):
        return arguments
    rest = {name: value for name, value in arguments.items() if name not in loose}
    return {**rest, "files": [{**entry, **loose}]}


def _repair_patch_file(entry: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """修整一个文件项的结构，使模型常见的等价写法变成合同形式。

    流程：
    1. `content_sha256`并入`expected_sha256`（`_rename_digest`）；去掉合同外值为 null 的字段；
       把单处编辑包成`edits`并清理每段编辑的 null 字段；把文本形式的`mode`换成整数或 null；
    2. 有`edits`、没有`content`且 operation 缺失或为 replace 时，operation 改为 edit；
    3. edit 与 delete：去掉缺省或等于 0644 的`mode`（可执行权限保留，交校验拒绝）与值为 null 的
       `content`；delete 另去掉值为 null 的`edits`，以及无论是否带值的`content`与`mode`；
    4. create 与 replace：去掉 null 或空列表的`edits`；create 缺`mode`时补 0644。

    Args:
        entry: 补丁参数`files`中的一个对象型文件项，不会被原地修改。

    Returns:
        修整后的新文件项。
    """
    repaired = dict(entry)
    _rename_digest(repaired)
    _drop_null_extras(repaired, _PATCH_FILE_FIELDS)
    _normalize_edits(repaired)
    _normalize_mode(repaired)
    # 有edits而没有content只能是精确编辑：operation缺失，或误写成需要完整content的replace。
    if (
        repaired.get("operation") in (None, "replace")
        and repaired.get("edits")
        and repaired.get("content") is None
    ):
        repaired["operation"] = "edit"
    operation = repaired.get("operation")
    if operation in ("edit", "delete"):
        if repaired.get("mode") in (None, _DEFAULT_FILE_MODE):
            repaired.pop("mode", None)
        for name in ("content", "edits") if operation == "delete" else ("content",):
            if name in repaired and repaired[name] is None:
                del repaired[name]
        if operation == "delete":
            # delete只凭路径与expected_sha256删除整个文件：content与mode对它没有含义，带值也去掉
            # （ADR 0179；模型常填"delete"之类的占位内容）。带值的edits不改：可能是想删掉文件里的
            # 一段，删除整个文件会丢数据，照常拒绝。
            for name in ("content", "mode"):
                repaired.pop(name, None)
    elif operation in ("create", "replace"):
        if repaired.get("edits") in (None, []):
            repaired.pop("edits", None)
        if operation == "create" and repaired.get("mode") is None:
            repaired["mode"] = _DEFAULT_FILE_MODE
    return repaired


def _drop_null_extras(record: dict[str, JsonValue], fields: Container[str]) -> None:
    """合同之外、值为null的字段不携带意图，去掉；带值的未知字段保留，照常被拒。

    Args:
        record: 要原地清理的文件项或编辑段。
        fields: 合同字段名；其中的字段即使值为 null 也保留。
    """
    for name in [name for name, value in record.items() if value is None and name not in fields]:
        del record[name]


def _normalize_edits(entry: dict[str, JsonValue]) -> None:
    """单处编辑直接写在文件项上（old_text/new_text）时包成edits；已有edits时不合并。

    `edits`缺失且`old_text`与`new_text`都是字符串时，把这两个字段移入一个单元素的`edits`；
    `edits`已是列表时，只去掉每段编辑上合同外、值为 null 的字段。

    Args:
        entry: 要原地修改的文件项。
    """
    edits = entry.get("edits")
    if edits is None and all(isinstance(entry.get(name), str) for name in _PATCH_EDIT_FIELDS):
        entry["edits"] = [{name: entry.pop(name) for name in _PATCH_EDIT_FIELDS}]
    elif isinstance(edits, list):
        entry["edits"] = [_without_null_extras(edit) for edit in edits]


def _without_null_extras(edit: JsonValue) -> JsonValue:
    """返回去掉合同外 null 字段的编辑段副本。

    Args:
        edit: `edits`列表中的一个元素。

    Returns:
        `edit`是对象时返回清理后的副本；否则原样返回。
    """
    if not isinstance(edit, dict):
        return edit
    cleaned = dict(edit)
    _drop_null_extras(cleaned, _PATCH_EDIT_FIELDS)
    return cleaned


def _normalize_mode(entry: dict[str, JsonValue]) -> None:
    """把文本形式的`mode`换成合同使用的整数，或在它表示“未给出”时换成 null。

    文本先去掉首尾空白并转为小写；在`_FILE_MODE_TEXT`里时换成对应整数，在`_NULL_TEXT`里时
    换成 None；其他文本与非文本值不变。

    Args:
        entry: 要原地修改的文件项。
    """
    mode = entry.get("mode")
    if not isinstance(mode, str):
        return
    text = mode.strip().lower()
    if text in _FILE_MODE_TEXT:
        entry["mode"] = _FILE_MODE_TEXT[text]
    elif text in _NULL_TEXT:
        entry["mode"] = None


def _merge_same_path_edits(files: list[JsonValue]) -> list[JsonValue]:
    """同一路径的多个edit项并成一项：合同要求一个文件的全部编辑写在同一项里。

    合并后的项放在该路径第一次出现的位置，其余项删除；能否合并由`_combined_edit`判定，
    不能合并时该路径的各项保持原样。`path`不是字符串的项不参与合并。

    Args:
        files: 已修整的文件项列表。

    Returns:
        新的文件项列表，其他项的相对顺序不变。
    """
    positions: dict[str, list[int]] = {}
    for index, entry in enumerate(files):
        if isinstance(entry, dict) and isinstance(entry.get("path"), str):
            positions.setdefault(str(entry["path"]), []).append(index)
    merged = list(files)
    absorbed: set[int] = set()
    for indexes in positions.values():
        combined = _combined_edit([files[index] for index in indexes])
        if combined is not None:
            merged[indexes[0]] = combined
            absorbed.update(indexes[1:])
    return [entry for index, entry in enumerate(merged) if index not in absorbed]


def _combined_edit(entries: Sequence[JsonValue]) -> dict[str, JsonValue] | None:
    """各项都是针对同一前镜像的edit（SHA相同或只有部分给出）才合并；编辑按出现顺序拼接。

    每一项都必须是对象、operation 为 edit、`edits`是列表，且只含`operation`、`path`、
    `expected_sha256`、`edits`四个字段；给出的`expected_sha256`必须彼此相同。

    Args:
        entries: 同一路径的全部文件项，按出现顺序排列。

    Returns:
        少于 2 项或任一项不满足条件时为 None；否则为合并后的文件项：`expected_sha256`取第一个
        给出的值，`edits`是各项编辑按出现顺序的拼接。
    """
    if len(entries) < 2:
        return None
    combined: dict[str, JsonValue] = {}
    edits: list[JsonValue] = []
    for entry in entries:
        own = entry.get("edits") if isinstance(entry, dict) else None
        if (
            not isinstance(entry, dict)
            or not isinstance(own, list)
            or entry.get("operation") != "edit"
            or entry.keys() - {"operation", "path", "expected_sha256", "edits"}
        ):
            return None
        digest = entry.get("expected_sha256")
        if digest is not None and combined.setdefault("expected_sha256", digest) != digest:
            return None
        combined = {**entry, **combined}
        edits.extend(own)
    return {**combined, "edits": edits}


def _rename_digest(entry: dict[str, JsonValue]) -> None:
    """read_file结果里的content_sha256即完整前镜像摘要；与expected_sha256相同或后者缺失时并入。

    两者都给出且不同时保持原样，交严格校验拒绝。

    Args:
        entry: 要原地修改的文件项。
    """
    if "content_sha256" not in entry:
        return
    if entry.get("expected_sha256") is None:
        entry["expected_sha256"] = entry.pop("content_sha256")
    elif entry["expected_sha256"] == entry["content_sha256"]:
        del entry["content_sha256"]


async def _anchored_sha256(entry: Mapping[str, JsonValue], workspace: WorkspaceFiles) -> str | None:
    """在每段`old_text`都唯一锚定当前文件时，返回当前文件的 SHA-256。

    流程：
    1. 要求`path`是字符串、`edits`是非空列表，且每段编辑都有非空字符串`old_text`；
    2. 读取当前文件并按 UTF-8 解码；读不到或解码失败时放弃；
    3. 每段`old_text`都恰好出现一次（`_anchors_once`）时，对文件原始字节计算 SHA-256。

    Args:
        entry: operation 为 edit 的文件项。
        workspace: 读取当前 Workspace 文件的端口。

    Returns:
        当前文件原始字节的 SHA-256 十六进制串；任一条件不满足时为 None。
    """
    path, edits = entry.get("path"), entry.get("edits")
    if not isinstance(path, str) or not isinstance(edits, list) or not edits:
        return None
    anchors = [edit.get("old_text") for edit in edits if isinstance(edit, dict)]
    texts = [anchor for anchor in anchors if isinstance(anchor, str) and anchor]
    if len(texts) != len(edits):
        return None
    body = await workspace.read_workspace_file(path)
    if body is None:
        return None
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not all(_anchors_once(text, anchor) for anchor in texts):
        return None
    return hashlib.sha256(body).hexdigest()


def _anchors_once(text: str, anchor: str) -> bool:
    """与编辑规划同一顺序：先逐字匹配；一处也没有时忽略CRLF/LF差异再匹配，都要求恰好一处。

    CRLF文件上模型发回的多行old_text常是LF换行（ADR 0141）；规划器仍是最终裁决。

    Args:
        text: 当前文件按 UTF-8 解码后的全文。
        anchor: 一段编辑的`old_text`，非空。

    Returns:
        逐字出现时只有恰好出现 1 次才为 True；逐字一次也没有出现时，两边都把 CRLF 换成 LF 后
        恰好出现 1 次才为 True；其他情况为 False。
    """
    exact = text.count(anchor)
    if exact:
        return exact == 1
    return text.replace("\r\n", "\n").count(anchor.replace("\r\n", "\n")) == 1


def _is_workspace_patch(tool: str, definitions: Mapping[str, ToolDescriptor]) -> bool:
    """只修复Workspace Patch合同（标准与紧凑Schema解码到同一模型）；字段不同的补丁工具原样保留。

    Args:
        tool: 提案的工具名。
        definitions: 本步可执行的工具契约。

    Returns:
        工具名是`apply_patch_batch`、本步可执行，且其 Schema 中`files`的元素声明了`operation`、
        `path`、`expected_sha256`、`edits`四个属性时为 True；否则为 False。
    """
    definition = definitions.get(tool)
    if tool != _PATCH_TOOL or definition is None:
        return False
    schema = definition.input_schema
    files = _resolve(schema.get("properties", {}).get("files"), schema)
    item = _resolve(files.get("items") if files else None, schema)
    properties = item.get("properties", {}) if item else {}
    return {"operation", "path", "expected_sha256", "edits"} <= properties.keys()


def _resolve(node: Any, schema: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """解析一跳本地`#/$defs/<名字>`引用，取得实际的 Schema 节点。

    Args:
        node: Schema 节点，可以是任意值。
        schema: 工具`input_schema`的根节点，`$defs`从这里读取。

    Returns:
        `node`不是对象时为 None；`node`是本地引用时返回目标定义（目标不存在或不是对象时为
        None）；否则返回`node`本身。只跟随一跳，引用指向的定义若仍是引用则原样返回。
    """
    if not isinstance(node, Mapping):
        return None
    reference = node.get("$ref")
    if isinstance(reference, str) and reference.startswith("#/$defs/"):
        resolved = schema.get("$defs", {}).get(reference.removeprefix("#/$defs/"))
        return resolved if isinstance(resolved, Mapping) else None
    return node
