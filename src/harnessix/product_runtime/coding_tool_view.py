"""编码阶段的工具视图：按本轮已完成的工具调用与结果，决定下一步向模型公开哪些工具。

只在目录符合“单个测试Profile（或没有）、恰好一个补丁工具、具备Git评审工具、没有其他写工具”时
收敛工具；否则原样公开全部工具。收敛后的阶段：
- 没有测试Profile：查看源码 → 补丁 → Git评审 → 复读改过的文件（都复读过后可以再补丁）；
- 有测试Profile：查看源码并运行测试 → 依据失败证据补丁 → 再次运行测试 → 通过后Git评审，
  评审完成后不再提供工具。
补丁失败时先要求重读涉及的文件；基础设施故障或测试Profile未正常结束时不再提供任何工具，
交由模型说明情况。

判断只依据Turn里已完成的调用与结果，不读取工作区，也不保存状态，同一Turn总得到同一选择。
本模块不负责：执行或审批工具调用（选择只是提示，不授予权限）、收尾阶段的工具关闭（见
`product_runtime.wrap_up`）。
"""

from __future__ import annotations

from dataclasses import dataclass

from harnessix.agent.ports import ModelToolSelection
from harnessix.delivery.rollback_action import WORKSPACE_ROLLBACK_TOOL
from harnessix.delivery.trusted_action import WORKSPACE_PATCH_TOOL
from harnessix.domain.models import EffectClass, ToolDescriptor
from harnessix.thread.models import (
    ItemStatus,
    ToolCallContent,
    ToolResultContent,
    Turn,
)

# 视作“补丁工具”的工具名；目录里必须恰好有其中一个才收敛。
_PATCH_TOOLS = frozenset({"apply_patch", WORKSPACE_PATCH_TOOL})
# 分开的两个Git评审工具；目录里没有`git_review`时，两者都成功调用过才算评审完成。
_GIT_REVIEW_TOOLS = frozenset({"git_status", "git_diff"})
# 合并的Git评审工具；目录里有它时只要求调用它一次。
_GIT_REVIEW_TOOL = "git_review"
# 全部Git评审工具名，用于从开放的工具集合里排除或识别评审调用。
_ALL_GIT_REVIEW_TOOLS = _GIT_REVIEW_TOOLS | {_GIT_REVIEW_TOOL}
# 查看源码的只读工具；补丁之前与诊断测试失败时开放。
_SOURCE_INSPECTION_TOOLS = frozenset({"read_file", "grep", "glob"})
# 目录里允许存在、但收敛后从不主动公开的写工具。
_HIDDEN_WORKFLOW_ACTIONS = frozenset({WORKSPACE_ROLLBACK_TOOL})
# 没有测试Profile时，成功查看源码达到这个次数即强制调用补丁工具。
_MAX_NO_PROFILE_INSPECTIONS = 4


@dataclass(frozen=True, slots=True)
class _Observation:
    """一次已完成的工具调用及其结果；`index`是结果在Turn条目中的位置，用来比较先后。

    由`_observations`从Turn生成，只在一次`select`调用内使用。

    Attributes:
        index: 结果Item在`turn.items`中的下标（从 0 开始）；越大越晚。
        call: 与结果`call_id`相同的已完成调用。
        result: 已完成的工具结果。
    """

    index: int
    call: ToolCallContent
    result: ToolResultContent

    @property
    def tool(self) -> str:
        """被调用的工具名。"""
        return self.call.tool


def _observations(turn: Turn) -> tuple[_Observation, ...]:
    """按结果出现的顺序配对本轮已完成的调用与结果；没有对应调用的结果不计入。

    只看状态为`COMPLETED`的Item；调用必须出现在结果之前才能配对。

    Args:
        turn: 当前Turn。

    Returns:
        按结果在Turn中的位置排列的观察记录；没有已完成的结果时为空元组。
    """
    # 已见过的调用，按`call_id`索引。
    calls: dict[object, ToolCallContent] = {}
    observations: list[_Observation] = []
    for index, item in enumerate(turn.items):
        if item.status != ItemStatus.COMPLETED:
            continue
        if isinstance(item.content, ToolCallContent):
            calls[item.content.call_id] = item.content
        elif isinstance(item.content, ToolResultContent):
            call = calls.get(item.content.call_id)
            if call is not None:
                observations.append(_Observation(index, call, item.content))
    return tuple(observations)


def _diagnostic_is_complete(result: ToolResultContent) -> bool:
    """命令结果的诊断预览是否完整（stdout与stderr都未截断）；完整时不必再用read_artifact。

    Args:
        result: 测试Profile的工具结果。

    Returns:
        输出里有`diagnostic_preview`，且其中`stdout`与`stderr`都是`truncated`为`False`的对象时
        返回真；字段缺失或形状不对时返回假。
    """
    output = result.output
    if not isinstance(output, dict):
        return False
    preview = output.get("diagnostic_preview")
    if not isinstance(preview, dict):
        return False
    streams = (preview.get("stdout"), preview.get("stderr"))
    return all(isinstance(stream, dict) and stream.get("truncated") is False for stream in streams)


def _successful_reads_after(observations: tuple[_Observation, ...], index: int) -> frozenset[str]:
    """位置`index`之后成功read_file过的路径。

    Args:
        observations: 本轮的观察记录。
        index: 起点位置（不含）；传 -1 表示从头算起。

    Returns:
        成功的`read_file`结果输出里`path`字段的集合；没有时为空集合。
    """
    paths: set[str] = set()
    for observation in observations:
        if (
            observation.index <= index
            or observation.tool != "read_file"
            or observation.result.outcome != "succeeded"
            or not isinstance(observation.result.output, dict)
        ):
            continue
        path = observation.result.output.get("path")
        if isinstance(path, str):
            paths.add(path)
    return frozenset(paths)


def _patched_paths_requiring_reread(
    observations: tuple[_Observation, ...],
    patch_index: int,
    *,
    include_created: bool = True,
) -> frozenset[str]:
    """位置`patch_index`的补丁调用涉及、需要重读才能继续的路径。

    删除的文件不算；`include_created`为False时新建的文件也不算（补丁失败时它们还不存在）。

    `apply_patch`取参数`path`；工作区Patch工具取参数`files`里每项的`path`。

    Args:
        observations: 本轮的观察记录，必须含位置为`patch_index`的那一条。
        patch_index: 补丁结果的位置。
        include_created: 是否把`operation`为`create`的文件也算进来；默认算。

    Returns:
        需要重读的路径集合；参数形状不对时为空集合。

    Raises:
        StopIteration: `observations`里没有位置为`patch_index`的记录（调用方保证不会发生）。
    """
    observation = next(item for item in observations if item.index == patch_index)
    arguments = observation.call.arguments
    if observation.tool == "apply_patch":
        path = arguments.get("path")
        return frozenset({path}) if isinstance(path, str) else frozenset()
    files = arguments.get("files")
    if not isinstance(files, list):
        return frozenset()
    return frozenset(
        path
        for item in files
        if isinstance(item, dict)
        and item.get("operation") != "delete"
        and (include_created or item.get("operation") != "create")
        and isinstance((path := item.get("path")), str)
    )


def _selection(
    definitions: tuple[ToolDescriptor, ...],
    names: set[str],
    *,
    forced_tool: str | None = None,
) -> ModelToolSelection:
    """公开`names`中在目录里存在的工具；有工具时要求模型必须调用其一。

    Args:
        definitions: 完整工具目录。
        names: 要公开的工具名；目录里没有的名字被忽略。
        forced_tool: 要求模型必须调用的那一个工具名；`None`表示不指定。

    Returns:
        工具按目录顺序排列；至少有一个工具时`choice`为`required`，否则为`auto`。
    """
    tools = tuple(item for item in definitions if item.name in names)
    return ModelToolSelection(
        tools,
        "required" if tools else "auto",
        forced_tool,
    )


def _is_code_test_failure(result: ToolResultContent) -> bool:
    """命令正常运行完但以非零状态退出，即测试本身失败（而不是测试没能运行）。

    Args:
        result: 工具结果。

    Returns:
        结果为`failed`且错误码是`process_nonzero_exit`时返回真，否则返回假。
    """
    return (
        result.outcome == "failed"
        and result.error is not None
        and result.error.code == "process_nonzero_exit"
    )


def _is_infrastructure_failure(result: ToolResultContent) -> bool:
    """取消、结果未知，或非零退出以外的进程层失败：问题不在代码，修补代码无济于事。

    Args:
        result: 工具结果。

    Returns:
        结果为`cancelled`或`unknown`，或错误码以`process_`开头且不是`process_nonzero_exit`时
        返回真，否则返回假。
    """
    return result.outcome in {"cancelled", "unknown"} or (
        result.error is not None
        and result.error.code.startswith("process_")
        and result.error.code != "process_nonzero_exit"
    )


def _failed_patch_selection(
    definitions: tuple[ToolDescriptor, ...],
    observations: tuple[_Observation, ...],
    failed_patch: _Observation,
) -> ModelToolSelection:
    """补丁失败之后的选择。

    基础设施故障或结果不是确定的失败时不提供工具；参数不合法，或涉及的文件在失败后都已重读，
    强制重新调用补丁工具；否则强制先read_file。

    Args:
        definitions: 完整工具目录。
        observations: 本轮的观察记录。
        failed_patch: 最后一次未成功的补丁结果。

    Returns:
        空选择、强制补丁工具的选择，或强制`read_file`的选择。
    """
    if (
        _is_infrastructure_failure(failed_patch.result)
        or failed_patch.result.outcome != "failed"
        or failed_patch.result.error is None
    ):
        return ModelToolSelection(())
    patch = failed_patch.tool
    patched_paths = _patched_paths_requiring_reread(
        observations,
        failed_patch.index,
        include_created=False,
    )
    if (
        failed_patch.result.error.code == "tool_invalid_arguments"
        or patched_paths <= _successful_reads_after(observations, failed_patch.index)
    ):
        return _selection(definitions, {patch}, forced_tool=patch)
    return _selection(definitions, {"read_file"}, forced_tool="read_file")


def _pre_patch_selection(
    definitions: tuple[ToolDescriptor, ...],
    observations: tuple[_Observation, ...],
    patch: str,
    patch_results: tuple[_Observation, ...],
) -> ModelToolSelection:
    """还没有成功补丁时的选择：查看源码的工具加补丁工具。

    已有失败的补丁时按`_failed_patch_selection`处理；成功查看达到上限时强制补丁；有查看失败时
    允许模型不调用工具，否则要求调用。

    Args:
        definitions: 完整工具目录。
        observations: 本轮的观察记录。
        patch: 目录里的补丁工具名。
        patch_results: 本轮补丁工具的全部结果（都未成功）；为空表示还没调用过补丁工具。

    Returns:
        见上述规则；成功查看的上限是`_MAX_NO_PROFILE_INSPECTIONS`次。
    """
    if patch_results:
        return _failed_patch_selection(definitions, observations, patch_results[-1])
    source_inspections = tuple(
        item for item in observations if item.tool in _SOURCE_INSPECTION_TOOLS
    )
    successful_inspections = sum(item.result.outcome == "succeeded" for item in source_inspections)
    if successful_inspections >= _MAX_NO_PROFILE_INSPECTIONS:
        return _selection(definitions, {patch}, forced_tool=patch)
    tools = tuple(item for item in definitions if item.name in {*_SOURCE_INSPECTION_TOOLS, patch})
    if any(item.result.outcome != "succeeded" for item in source_inspections):
        return ModelToolSelection(tools)
    return ModelToolSelection(tools, "required")


def _git_review_selection(
    definitions: tuple[ToolDescriptor, ...],
    observations: tuple[_Observation, ...],
    after_index: int,
) -> ModelToolSelection:
    """位置`after_index`之后的Git评审要求。

    目录有git_review时：之后还没调用过就强制调用，调用过则返回空选择。没有时：强制或要求调用
    尚未成功的git_status、git_diff；两者都已成功时返回空选择。调用方据空选择判断评审已完成。

    Args:
        definitions: 完整工具目录。
        observations: 本轮的观察记录。
        after_index: 起点位置（不含），通常是最后一次成功补丁或最后一次测试的位置。

    Returns:
        评审工具的选择；评审已完成时是空选择。只差一个分开的评审工具时强制调用它，两个都差时
        只要求调用其一。
    """
    if any(item.name == _GIT_REVIEW_TOOL for item in definitions):
        aggregate_observed = any(
            item.index > after_index and item.tool == _GIT_REVIEW_TOOL for item in observations
        )
        return (
            ModelToolSelection(())
            if aggregate_observed
            else _selection(definitions, {_GIT_REVIEW_TOOL}, forced_tool=_GIT_REVIEW_TOOL)
        )
    reviewed = {
        item.tool
        for item in observations
        if item.index > after_index
        and item.tool in _GIT_REVIEW_TOOLS
        and item.result.outcome == "succeeded"
    }
    missing_review = set(_GIT_REVIEW_TOOLS) - reviewed
    forced_review = None
    if len(missing_review) == 1:
        forced_review = next(iter(missing_review))
    return _selection(definitions, missing_review, forced_tool=forced_review)


def _workflow_is_supported(
    definitions: tuple[ToolDescriptor, ...],
    profiles: tuple[str, ...],
    patches: tuple[str, ...],
) -> bool:
    """判断工具目录是否符合可以收敛的编码流程；不符合时调用方原样公开完整目录。

    要求同时满足：测试Profile工具不超过一个；补丁工具恰好一个；有`git_review`，或
    `git_status`与`git_diff`都有；除测试Profile、补丁工具与隐藏的流程Action外没有其他非只读工具。

    Args:
        definitions: 完整工具目录。
        profiles: 目录里的测试Profile工具名。
        patches: 目录里的补丁工具名。

    Returns:
        全部要求满足时返回真，否则返回假。
    """
    names = {definition.name for definition in definitions}
    if len(profiles) > 1 or len(patches) != 1:
        return False
    if not (_GIT_REVIEW_TOOL in names or _GIT_REVIEW_TOOLS <= names):
        return False
    allowed_writes = {*profiles, *patches, *_HIDDEN_WORKFLOW_ACTIONS}
    return not any(
        definition.effect_class != EffectClass.READ_ONLY and definition.name not in allowed_writes
        for definition in definitions
    )


def _workflow_failed(observations: tuple[_Observation, ...]) -> bool:
    """只接受确定的测试非零退出；基础设施或未闭合Profile不能进入修复。

    Args:
        observations: 本轮的观察记录。

    Returns:
        任一结果是基础设施故障，或任一`run_profile.*`结果既未成功也不是确定的测试失败时返回真
        （此时不再提供工具）；否则返回假。
    """
    return any(_is_infrastructure_failure(item.result) for item in observations) or any(
        item.tool.startswith("run_profile.")
        and item.result.outcome != "succeeded"
        and not _is_code_test_failure(item.result)
        for item in observations
    )


@dataclass(frozen=True, slots=True)
class CodingWorkflowToolView:
    """只公开当前编码阶段（单个测试Profile）有效的工具；无状态，可在多个Turn间共用。"""

    def select(
        self,
        turn: Turn,
        definitions: tuple[ToolDescriptor, ...],
    ) -> ModelToolSelection:
        """实现`ModelToolView.select`：按本轮已有的调用事实给出下一步的工具选择。

        已出现基础设施故障或测试Profile未正常结束时返回空选择；目录不符合支持的流程时原样返回
        全部定义；否则按有无测试Profile分别进入两条流程，见模块说明。

        Args:
            turn: 当前Turn，只读，不修改也不保留。
            definitions: 本步可用的完整工具目录。

        Returns:
            下一步向模型公开的工具及调用要求；空选择表示不再提供工具。
        """
        observations = _observations(turn)
        if _workflow_failed(observations):
            return ModelToolSelection(())

        profiles, patches = _workflow_tool_names(definitions)
        if not _workflow_is_supported(definitions, profiles, patches):
            return ModelToolSelection(definitions)

        profile = profiles[0] if profiles else None
        patch = patches[0]
        patch_results, last_patch = _patch_history(observations, patch)
        if profile is None:
            return _without_profile_selection(
                definitions, observations, patch, patch_results, last_patch
            )
        return _with_profile_selection(
            definitions,
            observations,
            profile,
            patch,
            patch_results,
            last_patch,
        )


def _workflow_tool_names(
    definitions: tuple[ToolDescriptor, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """从工具目录里找出测试Profile工具（`run_profile.*`）与Patch工具，按目录顺序、名字去重。

    Args:
        definitions: 完整工具目录。

    Returns:
        （测试Profile工具名，补丁工具名），两者都按目录中首次出现的顺序排列。
    """
    names = tuple({definition.name: definition for definition in definitions})
    profiles = tuple(name for name in names if name.startswith("run_profile."))
    patches = tuple(name for name in names if name in _PATCH_TOOLS)
    return profiles, patches


def _patch_history(
    observations: tuple[_Observation, ...], patch: str
) -> tuple[tuple[_Observation, ...], int]:
    """本Turn里Patch工具的全部结果，以及最后一次成功Patch的调用序号（还没有成功时为 -1）。

    Args:
        observations: 本轮的观察记录。
        patch: 目录里的补丁工具名。

    Returns:
        （该补丁工具的全部结果，最后一次成功结果的位置；没有成功时为 -1）。
    """
    patch_results = tuple(item for item in observations if item.tool == patch)
    successful_patches = tuple(
        item.index for item in patch_results if item.result.outcome == "succeeded"
    )
    last_patch = successful_patches[-1] if successful_patches else -1
    return patch_results, last_patch


def _has_reread_patched_paths(
    observations: tuple[_Observation, ...], last_patch: int, after_index: int
) -> bool:
    """判断最后一次成功Patch改过、需要重读的路径，是否在`after_index`之后都已成功读过。

    调用方只在都重读过时才重新开放Patch工具（见模块说明）。

    Args:
        observations: 本轮的观察记录。
        last_patch: 最后一次成功补丁的位置。
        after_index: 重读必须发生在这个位置之后（不含）。

    Returns:
        需要重读的路径都在`after_index`之后成功读过时返回真（没有需要重读的路径时也为真）。
    """
    patched_paths = _patched_paths_requiring_reread(observations, last_patch)
    return patched_paths <= _successful_reads_after(observations, after_index)


def _without_profile_selection(
    definitions: tuple[ToolDescriptor, ...],
    observations: tuple[_Observation, ...],
    patch: str,
    patch_results: tuple[_Observation, ...],
    last_patch: int,
) -> ModelToolSelection:
    """无Profile流程只使用原读取、Patch与Review事实。

    步骤：
    1. 还没有成功Patch时交给`_pre_patch_selection`；
    2. 最后一次成功Patch之后的Review还没做完时，返回Review工具的选择；
    3. Patch之后有任何一次Review调用没有成功时，返回空选择（不再开放工具）；
    4. Review都成功后只开放`read_file`；Patch改过的路径在最后一次成功Review之后都已重读时，
       再开放Patch工具。

    Args:
        definitions: 完整工具目录。
        observations: 本轮的观察记录。
        patch: 目录里的补丁工具名。
        patch_results: 本轮补丁工具的全部结果。
        last_patch: 最后一次成功补丁的位置；还没有成功时为 -1。

    Returns:
        本步的工具选择；第 4 步的选择不要求模型必须调用工具。
    """
    if last_patch < 0:
        return _pre_patch_selection(
            definitions,
            observations,
            patch,
            patch_results,
        )
    review = _git_review_selection(definitions, observations, last_patch)
    if review.tools:
        return review
    review_index = _last_review_index(observations, last_patch)
    if review_index is None:
        return ModelToolSelection(())
    names = {"read_file"}
    if _has_reread_patched_paths(observations, last_patch, review_index):
        names.add(patch)
    return ModelToolSelection(tuple(item for item in definitions if item.name in names))


def _with_profile_selection(
    definitions: tuple[ToolDescriptor, ...],
    observations: tuple[_Observation, ...],
    profile: str,
    patch: str,
    patch_results: tuple[_Observation, ...],
    last_patch: int,
) -> ModelToolSelection:
    """有Profile流程强制测试；只有确定代码失败才能进入修复。

    按最后一次成功Patch（`last_patch`，还没有时为 -1）之后的事实依次判断：
    1. 之后有失败的Patch：交给`_failed_patch_selection`，按最后一次失败给出修正用的工具；
    2. 之后还没有运行测试Profile：交给`_selection_before_validation`；
    3. 最后一次测试通过且已有成功Patch：进入Review（`_git_review_selection`）；
    4. 最后一次测试确定是代码失败，或还没有Patch时测试就通过了：进入诊断
       （`_validation_diagnosis_selection`）；
    5. 其余情况（测试因基础设施等原因未正常结束）返回空选择。

    Args:
        definitions: 完整工具目录。
        observations: 本轮的观察记录。
        profile: 目录里唯一的测试Profile工具名。
        patch: 目录里的补丁工具名。
        patch_results: 本轮补丁工具的全部结果。
        last_patch: 最后一次成功补丁的位置；还没有成功时为 -1。

    Returns:
        本步的工具选择。
    """
    unsuccessful_patch_results = tuple(
        item
        for item in _results_after(patch_results, last_patch)
        if item.result.outcome != "succeeded"
    )
    if unsuccessful_patch_results:
        return _failed_patch_selection(
            definitions,
            observations,
            unsuccessful_patch_results[-1],
        )
    profile_results = tuple(
        item for item in _results_after(observations, last_patch) if item.tool == profile
    )
    if not profile_results:
        return _selection_before_validation(definitions, profile, patch, last_patch)

    validation = profile_results[-1]
    has_patched = last_patch >= 0
    has_passed = validation.result.outcome == "succeeded"
    if has_passed and has_patched:
        return _git_review_selection(definitions, observations, validation.index)
    if _is_code_test_failure(validation.result) or (has_passed and not has_patched):
        return _validation_diagnosis_selection(
            definitions, observations, validation, profile, patch, last_patch
        )
    return ModelToolSelection(())


def _results_after(
    observations: tuple[_Observation, ...], after_index: int
) -> tuple[_Observation, ...]:
    """返回调用序号大于`after_index`的结果，保持原顺序。

    Args:
        observations: 观察记录。
        after_index: 起点位置（不含）；-1 表示全部。

    Returns:
        位置大于`after_index`的观察记录。
    """
    return tuple(item for item in observations if item.index > after_index)


def _last_review_index(observations: tuple[_Observation, ...], last_patch: int) -> int | None:
    """返回最后一次成功Patch之后最后一次成功Review的调用序号。

    这段时间里有任何一次Review调用没有成功时返回`None`。

    Args:
        observations: 本轮的观察记录。
        last_patch: 最后一次成功补丁的位置。

    Returns:
        最后一次成功评审结果的位置；有未成功的评审时返回`None`。

    Raises:
        ValueError: 补丁之后没有任何评审调用时由`max`抛出；调用方只在评审已完成后调用，
            此时至少有一次评审。
    """
    reviews_after_patch = tuple(
        item
        for item in _results_after(observations, last_patch)
        if item.tool in _ALL_GIT_REVIEW_TOOLS
    )
    if any(item.result.outcome != "succeeded" for item in reviews_after_patch):
        return None
    return max(item.index for item in reviews_after_patch if item.result.outcome == "succeeded")


def _selection_before_validation(
    definitions: tuple[ToolDescriptor, ...], profile: str, patch: str, last_patch: int
) -> ModelToolSelection:
    """最后一次成功Patch之后还没有运行测试Profile时的工具选择。

    已有成功Patch时只开放测试Profile并强制调用它。还没有Patch时开放其余全部工具，但不含Review
    工具、隐藏的流程Action、Patch工具与`read_artifact`：先查看源码并运行测试，再依据失败证据补丁
    （见模块说明）。

    Args:
        definitions: 完整工具目录。
        profile: 测试Profile工具名。
        patch: 补丁工具名。
        last_patch: 最后一次成功补丁的位置；还没有成功时为 -1。

    Returns:
        要求模型必须调用其一的工具选择。
    """
    if last_patch >= 0:
        return _selection(definitions, {profile}, forced_tool=profile)
    names = (
        {tool.name for tool in definitions}
        - _ALL_GIT_REVIEW_TOOLS
        - _HIDDEN_WORKFLOW_ACTIONS
        - {patch}
        - {"read_artifact"}
    )
    return _selection(definitions, names)


def _validation_diagnosis_selection(
    definitions: tuple[ToolDescriptor, ...],
    observations: tuple[_Observation, ...],
    validation: _Observation,
    profile: str,
    patch: str,
    last_patch: int,
) -> ModelToolSelection:
    """非零退出不等于测试通过；读取故障证据后才重新开放Patch。

    两种情况：
    1. 已有成功补丁（补丁后测试失败）：开放查看源码的工具与同一测试Profile；诊断预览不完整时
       另开放`read_artifact`；补丁改过的路径在这次测试之后都已重读时才开放补丁工具；
    2. 还没有补丁（首次测试失败，或首次测试就已通过）：开放除评审工具外的全部只读工具与补丁
       工具；诊断预览完整时去掉`read_artifact`。

    Args:
        definitions: 完整工具目录。
        observations: 本轮的观察记录。
        validation: 最后一次测试Profile的结果。
        profile: 测试Profile工具名。
        patch: 补丁工具名。
        last_patch: 最后一次成功补丁的位置；还没有成功时为 -1。

    Returns:
        要求模型必须调用其一的工具选择。
    """
    if last_patch >= 0:
        # 故障可能来自代码或测试目标；保留原只读工具和同一受控Profile。
        names = {*_SOURCE_INSPECTION_TOOLS, profile}
        if not _diagnostic_is_complete(validation.result):
            names.add("read_artifact")
        if _has_reread_patched_paths(observations, last_patch, validation.index):
            names.add(patch)
        return _selection(definitions, names)
    names = {
        item.name
        for item in definitions
        if item.effect_class == EffectClass.READ_ONLY and item.name not in _ALL_GIT_REVIEW_TOOLS
    }
    if _diagnostic_is_complete(validation.result):
        names.discard("read_artifact")
    names.add(patch)
    return _selection(definitions, names)
