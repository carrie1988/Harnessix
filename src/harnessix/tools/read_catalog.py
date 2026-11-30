"""组装Workspace只读工具的版本化合同与目录，不开启文件或执行工具。"""

from __future__ import annotations

from dataclasses import dataclass

from harnessix.artifacts.contracts import ArtifactPage, ReadArtifactInput
from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.domain.digests import digest
from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, RiskLevel, ToolDescriptor
from harnessix.tools import git
from harnessix.tools.contracts import (
    MAX_DIRECTORY_ENTRIES,
    MAX_LINE_BYTES,
    MAX_RESULT_BYTES,
    MAX_SCAN_BYTES,
    MAX_TEXT_BYTES,
    READ_TIMEOUT_SECONDS,
    ListFilesInput,
    ListFilesOutput,
    ReadContract,
    ReadFileInput,
    ReadFileInputV3,
    ReadFileOutput,
    ReadFileSnapshotOutput,
)
from harnessix.tools.git_contracts import (
    GitDiffInput,
    GitDiffOutput,
    GitReviewInput,
    GitReviewOutput,
    GitStatusInput,
    GitStatusOutput,
)
from harnessix.tools.patterns import GREP_INCLUDE_RULE
from harnessix.tools.search_contracts import (
    ArchivedGlobOutput,
    ArchivedGrepOutput,
    ArchivedGrepSnapshotOutput,
    ArchivedWholeRepositoryGlobOutput,
    GlobInput,
    GlobOutput,
    GrepInput,
    GrepOutput,
    GrepSnapshotOutput,
    RegexGrepInput,
    SearchInput,
    WholeRepositoryGlobInput,
    WholeRepositoryGlobOutput,
)
from harnessix.tools.search_execution_contract import (
    execution_contract as search_execution_contract,
)


@dataclass(frozen=True)
class _ReadBinding:
    """一个只读工具的绑定：工具名、写给模型的说明，以及输入与输出合同。

    `description`与输入合同的JSON Schema原样发给模型；输出合同只用于核验结果和计算版本。

    Attributes:
        name: 工具名，模型按它调用，同一目录内唯一。
        description: 写给模型的工具说明（简体中文），原样放进 Tool 定义。
        input_model: 输入合同类型，其 JSON Schema 即 `input_schema`。
        output_model: 输出合同类型，运行时用它复核结果，并进入版本摘要。
    """

    name: str
    description: str
    input_model: (
        type[ListFilesInput]
        | type[ReadFileInput]
        | type[GlobInput]
        | type[GrepInput]
        | type[GitStatusInput]
        | type[GitDiffInput]
        | type[GitReviewInput]
    )
    output_model: (
        type[ListFilesOutput]
        | type[ReadFileOutput]
        | type[GlobOutput]
        | type[GrepOutput]
        | type[GitStatusOutput]
        | type[GitDiffOutput]
        | type[GitReviewOutput]
    )


# 默认（字面量搜索）模式下的四个文件读取工具。
_BINDINGS = (
    _ReadBinding(
        "list_files",
        "分页列出目录；不递归、不跟随链接",
        ListFilesInput,
        ListFilesOutput,
    ),
    _ReadBinding(
        "read_file",
        "读取UTF-8文本范围；已知文件可用唯一字面anchor及lines_before定位并取得完整摘要，"
        "无需先grep猜行号；不唯一时明确失败。也可直接指定start_line；"
        "expected_revision绑定先前观察。"
        "digest_status=complete时，content_sha256是完整"
        "文件摘要，可作Patch expected_sha256；max_utf8_bytes限制本页文本，整行分页；不跟随链接",
        ReadFileInputV3,
        ReadFileSnapshotOutput,
    ),
    _ReadBinding(
        "glob",
        "在文件或目录起点定位文件；支持 * ? [] 和 ** 路径段，显式报告截断",
        GlobInput,
        GlobOutput,
    ),
    _ReadBinding(
        "grep",
        "在文件或目录起点按大小写敏感字面量查找行，不支持正则；返回片段和revision。"
        "可用context_lines=1～3同时观察符号附近代码，减少搜索后宽窗口读取；默认0",
        GrepInput,
        GrepOutput,
    ),
)

# ADR 0162：读取时限到了而已有命中时返回这些命中。
# 只附在正则搜索模式的grep说明之后。
_TIME_LIMIT_NOTE = (
    "读取时限内没搜完时返回已找到的命中，truncation_reason为time_limit："
    "其余文件没有搜过，需要完整结果时缩小path或收窄include再搜"
)


# 正则搜索模式下的 grep：输入为 `RegexGrepInput`，输出为带完整文件摘要的快照结果。
_REGEX_GREP_BINDING = _ReadBinding(
    "grep",
    "逐行搜索，match_mode默认regex：query是原样RE2表达式，不隐式修正；"
    "可显式用literal查找大小写敏感字面量。支持交替、可选空白、转义元字符和Unicode，"
    "不支持反向引用或前后查找断言；无效模式会明确失败。"
    "正则无命中且查询含元字符时自动按字面量重搜，结果标记literal_fallback。"
    "默认前后各2行（最多20行）、最多10项；每行仅返回首个命中片段，不跨行、不归一化文本。"
    "include不含“/”时按文件名匹配任意深度（如*.py），含“/”时按起点相对路径匹配。"
    "每项content_sha256来自同次完整原始读取，可作Patch expected_sha256；"
    "revision不是内容SHA，证据不足仍用read_file扩读。" + _TIME_LIMIT_NOTE,
    RegexGrepInput,
    GrepSnapshotOutput,
)

# ADR 0165：正则搜索模式下的 glob，与快照 Grep 用同一组整仓库上限，只进入可能有命中的目录。
_WHOLE_REPOSITORY_GLOB_BINDING = _ReadBinding(
    "glob",
    "在文件或目录起点定位文件；支持 * ? [] 和 ** 路径段，显式报告截断。"
    "只进入可能有命中的目录：模式开头的固定目录（如tests/format/**/*.ts）直接限定遍历范围",
    WholeRepositoryGlobInput,
    WholeRepositoryGlobOutput,
)


def _read_bindings(enable_regex_search: bool = False) -> tuple[_ReadBinding, ...]:
    """选出文件读取工具的绑定；正则搜索只替换Glob与Grep绑定，其他只读工具和默认合同保持不变。

    Args:
        enable_regex_search: 为 True 时 glob 与 grep 换成整仓库与正则版本；必须是 `bool`。

    Returns:
        四个绑定，顺序为 list_files、read_file、glob、grep。

    Raises:
        KernelError: `tool_regex_policy_invalid`，开关不是 `bool`。
    """
    if type(enable_regex_search) is not bool:
        raise KernelError("tool_regex_policy_invalid", "正则搜索开关必须显式为布尔值")
    if not enable_regex_search:
        return _BINDINGS
    replacements = {"glob": _WHOLE_REPOSITORY_GLOB_BINDING, "grep": _REGEX_GREP_BINDING}
    return tuple(replacements.get(b.name) or b for b in _BINDINGS)


# 宿主绑定了Git可执行文件时追加的三个Git只读工具。
_GIT_BINDINGS = (
    _ReadBinding(
        "git_status",
        "读取分支和结构化变更状态；不刷新索引或执行Hook",
        GitStatusInput,
        GitStatusOutput,
    ),
    _ReadBinding(
        "git_diff",
        "读取有界工作区或暂存区差异；禁用外部Diff和textconv",
        GitDiffInput,
        GitDiffOutput,
    ),
    _ReadBinding(
        "git_review",
        "顺序聚合结构化Git状态与有界工作区差异；两次只读观察不保证原子一致",
        GitReviewInput,
        GitReviewOutput,
    ),
)


def _descriptor(
    binding: _ReadBinding,
    contract: str,
    *,
    require_approval: bool,
) -> ToolDescriptor:
    """生成一个只读工具的定义，版本为“主版本.规则摘要”。

    主版本按合同代际固定：正则搜索的grep为4，带完整摘要的read_file与默认grep为2，其余为1。

    Args:
        binding: 工具绑定。
        contract: 该工具全部规则的摘要（64 位十六进制），作为版本的后半段。
        require_approval: 定义是否要求审批。

    Returns:
        只读、低风险、可并行、无需幂等与对账的 Tool 定义。
    """
    major = 1
    if binding.input_model is RegexGrepInput:
        major = 4
    elif binding.output_model in {ReadFileSnapshotOutput, GrepOutput}:
        major = 2
    return ToolDescriptor(
        name=binding.name,
        version=f"{major}.{contract}",
        description=binding.description,
        input_schema=binding.input_model.model_json_schema(),
        effect_class=EffectClass.READ_ONLY,
        risk_level=RiskLevel.LOW,
        requires_idempotency=False,
        requires_approval=require_approval,
        supports_reconciliation=False,
        supports_parallel_calls=True,
    )


def _binding_rules(
    binding: _ReadBinding,
    *,
    implementation: str,
    scope: str,
    max_concurrent_reads: int,
    artifacts: SQLiteArtifactStore | None,
    git_runtime: git.GitReadRuntime | None,
    read_timeout_seconds: int = READ_TIMEOUT_SECONDS,
) -> dict[str, object]:
    """汇总决定一个工具行为的全部规则：实现、范围、输入输出合同、并发、上限与时限。

    规则的摘要成为Tool版本的后半段，所以其中任何一项改变都会让之前记录的调用不再匹配当前定义
    （`tool_contract_changed`）。绑定了Artifact存储时，glob与grep的输出合同换成带存档字段的版本。
    字典的键顺序进入摘要，追加新规则只能加在末尾，否则已有工具的版本全部改变。

    Args:
        binding: 工具绑定。
        implementation: 读取后端的实现标识（`coding-read/v1` 或 `coding-read/windows-v1`）。
        scope: 工作区读取能力的摘要。
        max_concurrent_reads: 运行时的读取并发上限。
        artifacts: 绑定的 Artifact 存储；None 表示没有绑定。
        git_runtime: Git 读取端口；只有 Git 工具使用，Git 工具存在时不为 None。
        read_timeout_seconds: 每次读取的时限，单位秒。

    Returns:
        规则字典，交给 `digest` 计算版本摘要。
    """
    rules: dict[str, object] = {
        "implementation": implementation,
        "scope": scope,
        "input": binding.input_model.model_json_schema(),
        "output": binding.output_model.model_json_schema(),
        "concurrency": "parallel_read",
        "max_concurrent_reads": max_concurrent_reads,
        "max_text_bytes": MAX_TEXT_BYTES,
        "max_line_bytes": MAX_LINE_BYTES,
        "max_scan_bytes": MAX_SCAN_BYTES,
        "max_directory_entries": MAX_DIRECTORY_ENTRIES,
        "max_result_bytes": MAX_RESULT_BYTES,
        "timeout": read_timeout_seconds,
    }
    if issubclass(binding.output_model, ReadFileSnapshotOutput):
        rules.update(_build_read_file_snapshot_rules())
    if issubclass(binding.input_model, SearchInput):
        # 新键追加在末尾；`output`已存在，绑定了Artifact存储时只替换它的值，位置不变。
        rules.update(_build_search_rules(binding, artifacts))
    if binding in _GIT_BINDINGS:
        assert git_runtime is not None
        rules.update(
            implementation=git_runtime.contract()["implementation"], git=git_runtime.contract()
        )
    return rules


def _build_read_file_snapshot_rules() -> dict[str, object]:
    """快照式read_file的附加规则：随机访问的含义与整文件摘要的算法、输入和上限。

    Returns:
        新建的规则字典，键为 `random_access` 与 `snapshot`。
    """
    return {
        "random_access": "start_line_without_revision_is_a_fresh_observation",
        "snapshot": {
            "spec_version": "harnessix.read-file-snapshot/v1",
            "algorithm": "sha256",
            "digest_input": "complete_raw_file",
            "max_digest_bytes": MAX_SCAN_BYTES,
            "oversize": "omitted_limit_or_platform_limit_exceeded",
        },
    }


def _build_search_rules(
    binding: _ReadBinding, artifacts: SQLiteArtifactStore | None
) -> dict[str, object]:
    """glob与grep的附加规则，按键的顺序依次是：

    - `search`：搜索执行合同（是否启用正则、是否整仓Glob）；
    - `grep_include`：grep的include写法规则，仅grep；
    - `snapshot`：快照Grep的摘要算法与输入，仅快照Grep；
    - `artifacts`与`output`：绑定了Artifact存储时，存储合同以及换成带存档字段的输出合同。

    Args:
        binding: glob 或 grep 的绑定。
        artifacts: 绑定的 Artifact 存储；None 表示没有绑定。

    Returns:
        新建的规则字典，按上述顺序。
    """
    rules: dict[str, object] = {
        "search": search_execution_contract(
            enable_regex_search=binding.input_model is RegexGrepInput,
            whole_repository_glob=binding.input_model is WholeRepositoryGlobInput,
        )
    }
    if issubclass(binding.input_model, GrepInput):
        rules["grep_include"] = GREP_INCLUDE_RULE
    if binding.output_model is GrepSnapshotOutput:
        rules["snapshot"] = {
            "spec_version": "harnessix.grep-snapshot/v1",
            "algorithm": "sha256",
            "digest_input": "complete_same_observation_raw_file",
        }
    if artifacts is not None:
        rules["artifacts"] = artifacts.contract()
        rules["output"] = _select_archived_output_model(binding).model_json_schema()
    return rules


def _select_archived_output_model(binding: _ReadBinding) -> type[ReadContract]:
    """绑定了Artifact存储时搜索工具使用的输出合同：在原输出之上增加存档字段的版本。

    Args:
        binding: glob 或 grep 的绑定。

    Returns:
        整仓库 glob 为 `ArchivedWholeRepositoryGlobOutput`，原 glob 为 `ArchivedGlobOutput`，
        快照与正则 grep 为 `ArchivedGrepSnapshotOutput`，原 grep 为 `ArchivedGrepOutput`。
    """
    if binding.output_model is WholeRepositoryGlobOutput:
        return ArchivedWholeRepositoryGlobOutput
    if binding.name == "glob":
        return ArchivedGlobOutput
    if binding.output_model is GrepSnapshotOutput:
        return ArchivedGrepSnapshotOutput
    return ArchivedGrepOutput


def _artifact_descriptor(
    scope: str,
    artifacts: SQLiteArtifactStore,
    max_concurrent_reads: int,
    *,
    require_approval: bool,
) -> ToolDescriptor:
    """生成read_artifact的定义；版本同样由范围、存储合同与输入输出合同的摘要决定。

    Args:
        scope: 工作区读取能力的摘要。
        artifacts: 绑定的 Artifact 存储。
        max_concurrent_reads: 运行时的读取并发上限。
        require_approval: 定义是否要求审批。

    Returns:
        read_artifact 的 Tool 定义，主版本为 1。
    """
    contract = digest(
        {
            "scope": scope,
            "artifacts": artifacts.contract(),
            "input": ReadArtifactInput.model_json_schema(),
            "output": ArtifactPage.model_json_schema(),
            "concurrency": "parallel_read",
            "max_concurrent_reads": max_concurrent_reads,
        }
    )
    return ToolDescriptor(
        name="read_artifact",
        version=f"1.{contract}",
        description="分页读取当前会话/工作区JSONL Artifact；过期或损坏失败",
        input_schema=ReadArtifactInput.model_json_schema(),
        effect_class=EffectClass.READ_ONLY,
        risk_level=RiskLevel.LOW,
        requires_idempotency=False,
        requires_approval=require_approval,
        supports_reconciliation=False,
        supports_parallel_calls=True,
    )


def _build_definitions(
    *,
    scope: str,
    implementation: str,
    max_concurrent_reads: int,
    require_approval: bool,
    artifacts: SQLiteArtifactStore | None,
    git_runtime: git.GitReadRuntime | None,
    read_bindings: tuple[_ReadBinding, ...] = _BINDINGS,
    read_timeout_seconds: int = READ_TIMEOUT_SECONDS,
) -> dict[str, ToolDescriptor]:
    """按工具名返回全部只读工具的定义：文件读取工具，绑定Git时加Git工具，绑定存储时加read_artifact。

    Args:
        scope: 工作区读取能力的摘要。
        implementation: 读取后端的实现标识。
        max_concurrent_reads: 运行时的读取并发上限。
        require_approval: 全部定义是否要求审批。
        artifacts: 绑定的 Artifact 存储；None 表示不提供 read_artifact。
        git_runtime: Git 读取端口；None 表示不提供 Git 工具。
        read_bindings: 文件读取工具的绑定，见 `_read_bindings`。
        read_timeout_seconds: 每次读取的时限，单位秒。

    Returns:
        工具名到 Tool 定义的字典，按插入顺序：文件读取工具、Git 工具、read_artifact。
    """
    bindings = (*read_bindings, *(_GIT_BINDINGS if git_runtime is not None else ()))
    definitions = {
        binding.name: _descriptor(
            binding,
            digest(
                _binding_rules(
                    binding,
                    implementation=implementation,
                    scope=scope,
                    max_concurrent_reads=max_concurrent_reads,
                    artifacts=artifacts,
                    git_runtime=git_runtime,
                    read_timeout_seconds=read_timeout_seconds,
                )
            ),
            require_approval=require_approval,
        )
        for binding in bindings
    }
    if artifacts is not None:
        definitions["read_artifact"] = _artifact_descriptor(
            scope,
            artifacts,
            max_concurrent_reads,
            require_approval=require_approval,
        )
    return definitions
