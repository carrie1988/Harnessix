"""校验内置Patch、MCP与Skill执行器的成功输出：必须符合闭合的公开合同，且属于本次计划。

由`public_outcomes`在公开成功结果之前调用。校验失败抛出`ValueError`或`ValidationError`，
调用方据此拒绝公开该输出；本模块不修改输出，也不给任意JSON授予公开权限。
"""

from __future__ import annotations

import json
from typing import Literal

from pydantic import JsonValue

from harnessix.execution.contracts import canonical_digest
from harnessix.execution.public_tool_contracts import (
    McpToolCallOutput,
    PublicWorkspacePatchOutputV2,
    PublicWorkspacePatchOutputV3,
    SkillContent,
    SkillResourceContent,
    workspace_patch_notes,
)
from harnessix.trusted_actions.contracts import ActionRoutePlan


def skill_name_resource_identifier(
    catalog_sha256: str, name: object, path: object = None
) -> dict[str, object]:
    """构造Skill资源的标识：模型入口只给名称时，规划阶段用它冻结目录身份。

    `skills/actions.py`规划时用它算资源的`identifier_sha256`，`_skill_content_is_planned`校验
    输出时用同一函数重算，两处必须一致。

    Args:
        catalog_sha256: Skill目录的摘要。
        name: 模型给出的Skill名称。
        path: Skill资源路径；None表示加载Skill正文本身，不写入标识。

    Returns:
        标识对象：`catalog`与`name`，有路径时另含`path`。
    """
    identifier: dict[str, object] = {"catalog": catalog_sha256, "name": name}
    if path is not None:
        identifier["path"] = path
    return identifier


def validate_builtin_success(
    plan: ActionRoutePlan,
    family: Literal["patch", "mcp", "skill"],
    output: JsonValue,
) -> None:
    """校验一个成功输出符合该来源族的公开合同且属于本次计划；输出须已通过有界预检。

    只做校验，不把合同解码出的对象（含默认字段）写回输出；审计摘要仍按原JSON计算。

    流程按来源族分支：
    - `patch`：见`_validate_patch_summary`；
    - `mcp`：按`McpToolCallOutput`解码，`is_error`为真时拒绝；
    - `skill`：`skill.load`按`SkillContent`解码，其余按`SkillResourceContent`解码且路径须等于参数
      `path`；再要求内容属于规划时的目录与清单，且限定名与参数`name`相符（`name`含`/`时全名
      相等，否则最后一段相等）。

    Args:
        plan: 本次Route计划。
        family: 来源族，`patch`、`mcp`或`skill`。
        output: 执行器的成功输出。

    Raises:
        ValueError: 输出不属于本次计划，或MCP成功结果带错误标记。
        pydantic.ValidationError: 输出不符合对应的公开合同（它也是`ValueError`的子类）。
    """

    encoded = json.dumps(output, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    arguments = plan.invocation.arguments
    if family == "patch":
        _validate_patch_summary(plan, output, encoded)
    elif family == "mcp":
        result = McpToolCallOutput.model_validate_json(encoded)
        if result.is_error:
            raise ValueError("成功MCP结果不能携带错误终态")
    else:
        content: SkillContent | SkillResourceContent
        if plan.binding.tool == "skill.load":
            content = SkillContent.model_validate_json(encoded)
        else:
            content = SkillResourceContent.model_validate_json(encoded)
            if content.path != arguments.get("path"):
                raise ValueError("公开Skill资源不属于当前请求路径")
        name = arguments.get("name")
        qualified = content.qualified_name
        if (
            not _skill_content_is_planned(plan, content)
            or type(name) is not str
            or (qualified != name if "/" in name else qualified.rsplit("/", 1)[-1] != name)
        ):
            raise ValueError("公开Skill正文不属于当前目录及清单")


def _skill_content_is_planned(
    plan: ActionRoutePlan, content: SkillContent | SkillResourceContent
) -> bool:
    """判断Skill内容是否属于规划时绑定的目录与清单。

    显式调用（参数带`catalog_sha256`）时，内容的目录摘要与清单摘要必须等于参数里的值；模型入口
    只给名称时，按内容的目录摘要重算资源标识，必须等于计划里某个资源的标识摘要。

    Args:
        plan: 本次Route计划。
        content: 已解码的Skill正文或资源内容。

    Returns:
        属于规划时的目录与清单时为True。
    """
    arguments = plan.invocation.arguments
    if "catalog_sha256" in arguments:
        return content.catalog_sha256 == arguments.get(
            "catalog_sha256"
        ) and content.manifest_sha256 == arguments.get("expected_manifest_sha256")
    planned = canonical_digest(
        skill_name_resource_identifier(
            content.catalog_sha256, arguments.get("name"), arguments.get("path")
        )
    )
    return any(item.identifier_sha256 == planned for item in plan.resources)


def _validate_patch_summary(plan: ActionRoutePlan, output: JsonValue, encoded: str) -> None:
    """按spec_version选择闭合v2/v3合同；每个文件路径须正好对应计划的一个Workspace写资源。

    说明（v3的notes）必须等于由本计划参数算出的说明：有说明的计划只接受v3，没有说明的只接受v2。
    此外事务ID必须等于计划ID，文件数必须等于`_count_planned_files`的结果。

    Args:
        plan: 本次Route计划（补丁或回滚）。
        output: 执行器的成功输出。
        encoded: `output`的紧凑JSON文本。

    Raises:
        ValueError: 输出没有v2或v3的`spec_version`；说明、事务ID、文件数或文件路径不属于本次计划。
        pydantic.ValidationError: 输出不符合所选版本的公开合同。
    """

    patch = _decode_patch_output(output, encoded)
    notes = patch.notes if isinstance(patch, PublicWorkspacePatchOutputV3) else ()
    if notes != workspace_patch_notes(plan.invocation.arguments):
        raise ValueError("公开Patch说明不属于当前计划")
    # 计划里全部Workspace写资源的标识摘要，排好序后与输出逐一比较。
    written = sorted(
        resource.identifier_sha256
        for resource in plan.resources
        if resource.kind == "workspace" and resource.access == "write"
    )
    if patch.transaction_id != plan.execution.plan_id or patch.files != _count_planned_files(
        plan, written
    ):
        raise ValueError("公开Patch摘要不属于当前计划")
    if written != sorted(
        canonical_digest({"location": "workspace", "path": change.path}) for change in patch.changes
    ):
        raise ValueError("公开Patch文件不属于当前计划")


def _decode_patch_output(output: JsonValue, encoded: str) -> PublicWorkspacePatchOutputV2:
    """按输出声明的`spec_version`选用闭合的v3或v2合同解码。

    执行器只写v2（没有说明）或v3（有说明）。没有`spec_version`的五字段v1输出自2026-11-08停写，
    不再接受（ADR 0200）；未声明或声明其他版本的输出一律拒绝，不按字段形状猜测版本。

    Args:
        output: 执行器的成功输出，用于读取`spec_version`。
        encoded: `output`的紧凑JSON文本，用于严格解码。

    Returns:
        解码出的v2或v3公开Patch输出（v3是v2的子类）。

    Raises:
        ValueError: 输出不是对象，或`spec_version`不是v2或v3。
        pydantic.ValidationError: 不符合所选版本的合同。
    """
    version = output.get("spec_version") if isinstance(output, dict) else None
    if version == "harnessix.workspace-patch-output/v3":
        return PublicWorkspacePatchOutputV3.model_validate_json(encoded)
    if version == "harnessix.workspace-patch-output/v2":
        return PublicWorkspacePatchOutputV2.model_validate_json(encoded)
    raise ValueError("公开Patch输出没有已登记的spec_version")


def _count_planned_files(plan: ActionRoutePlan, written: list[str]) -> int | None:
    """计划会改动的文件数：回滚按计划的Workspace写资源计，补丁按参数里的文件列表计。

    补丁参数的`files`不是列表时返回None：公开摘要的`files`是整数，与None比较必然不等，
    摘要校验因此失败。

    Args:
        plan: 本次Route计划。
        written: 计划里Workspace写资源的标识摘要列表。

    Returns:
        回滚返回`written`的长度；补丁返回参数`files`列表的长度，不是列表时为None。
    """
    if plan.binding.tool == "rollback_workspace_patch":
        return len(written)
    files = plan.invocation.arguments.get("files")
    return len(files) if type(files) is list else None
