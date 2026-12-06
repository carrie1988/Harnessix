"""生成Skill诊断清单：Agent启动时可用的Skill，以及未被采用的文件和原因。"""

from __future__ import annotations

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import canonical_digest
from harnessix.product_actions.skill_composition import (
    PRODUCT_SKILL_CATALOG_ID,
    RejectedSkillRoot,
    partition_product_skill_roots,
    product_skill_roots,
)
from harnessix.skills import SkillCatalogSnapshot, SkillRegistry, SQLiteSkillStore

# 问题码到写给用户的原因与改法。清单里显示为“未采用：<位置>：<原因>（<问题码>）”；没有登记的
# 问题码只显示问题码。数值与`harnessix.skills.runtime`里的上限一致（由测试核对）。
_REASONS = {
    "skill_frontmatter_missing": (
        "文件第一行必须是 ---，接着写 name 和 description，再用单独一行 --- 结束"
    ),
    "skill_frontmatter_invalid": (
        "两行 --- 之间的内容不是有效的 YAML 键值，或前 256 行内没有结束的 --- 行"
    ),
    "skill_frontmatter_limit": "两行 --- 之间的内容超过上限（16 KiB，或键、层级、数组项过多）",
    "skill_manifest_invalid": (
        "name、description 或 version 不符合要求：description 必填；name 以小写字母或数字开头，"
        "只含小写字母、数字和 . _ -，最长 64 个字符，省略时取所在目录名"
    ),
    "skill_manifest_name_case": "文件名必须是大写的 SKILL.md，请把这个文件改名",
    "skill_invalid_utf8": "文件不是 UTF-8 编码，请另存为 UTF-8",
    "skill_content_empty": "结束的 --- 行之后没有正文",
    "skill_content_limit": "文件超过 256 KiB",
    "skill_duplicate_qualified_name": (
        "这个 Skill 目录里有多个 name 相同的 Skill，它们都不采用；请改成不同的 name"
    ),
    "skill_discovery_depth": "目录超过 6 层，没有继续查找其中的 Skill",
    "skill_path_denied": (
        "是符号链接或特殊文件；Skill 目录里只接受普通文件和目录，请把内容复制进来"
    ),
    "skill_source_invalid": "这个目录是符号链接、Junction，或不是目录；请改成普通目录",
    "skill_source_unavailable": "这个目录无法读取，请检查权限",
    "skill_catalog_limit": "目录、文件或 Skill 的数量超过上限",
}
# Skill目录里不提供给Agent的成员对应的问题码与说明。凭据类文件或目录不是“没有被采用的Skill”：
# 同一目录里的Skill照常可用，因此清单写作“已跳过”。符号链接不在这里：用符号链接放进来的整个
# Skill目录确实没有被采用，按`_REASONS`写作“未采用”。
_SKIPPED_ENTRY_REASONS = {
    "skill_sensitive_path_denied": "凭据类文件或目录，不提供给 Agent",
}


def _issue_path(root: Path, path_sha256: str) -> str:
    """Issue只保存路径摘要；展示时在用户自己的Root里反查相对路径。

    遍历Root下的全部目录与文件，返回第一个相对路径摘要等于`path_sha256`的成员。

    Args:
        root: Skill Root目录。
        path_sha256: Issue记录的相对路径（POSIX写法）的规范摘要。

    Returns:
        匹配成员相对于Root的POSIX路径；找不到时为`未知路径`。
    """
    for directory, subdirectories, files in os.walk(root):
        for name in (*subdirectories, *files):
            relative = (Path(directory) / name).relative_to(root).as_posix()
            if canonical_digest(relative) == path_sha256:
                return relative
    return "未知路径"


def _issue_line(location: str, code: str) -> str:
    """把一个问题写成清单里的一行：说明哪里、为什么、怎么改，并在末尾附问题码。

    Args:
        location: 问题所在的位置，例如`user/review/SKILL.md`或`workspace 的 Skill 目录 <路径>`。
        code: 问题码。

    Returns:
        `_SKIPPED_ENTRY_REASONS`里的问题码写作“已跳过：<位置>：<说明>（<问题码>）”；其余写作
        “未采用：<位置>：<原因>（<问题码>）”，`_REASONS`没有登记时省略原因。
    """
    skipped = _SKIPPED_ENTRY_REASONS.get(code)
    if skipped is not None:
        return f"已跳过：{location}：{skipped}（{code}）"
    reason = _REASONS.get(code)
    detail = "" if reason is None else f"：{reason}"
    return f"未采用：{location}{detail}（{code}）"


def _rejected_root_lines(rejected: tuple[RejectedSkillRoot, ...]) -> list[str]:
    """把没有被采用的Skill目录各写成一行。

    Args:
        rejected: `partition_product_skill_roots`返回的被拒绝的Root。

    Returns:
        每个Root一行，形如“未采用：workspace 的 Skill 目录 <路径>：<原因>（<错误码>）”。
    """
    return [_issue_line(f"{item.kind} 的 Skill 目录 {item.root}", item.code) for item in rejected]


def _render(catalog: SkillCatalogSnapshot, roots: dict[str, Path]) -> list[str]:
    """把目录快照写成清单：可用的Skill（重名时用限定名）、名称冲突，以及未采用或跳过的路径与原因。

    Args:
        catalog: Skill目录快照。
        roots: 来源标识到Root目录，用于反查Issue的路径。

    Returns:
        清单各行，依次是可用Skill（没有时一行`没有可用的 Skill。`）、名称冲突、未采用或跳过的路径
        （格式见`_issue_line`）。
    """
    conflicted = {item.name for item in catalog.conflicts}
    lines = []
    for skill in catalog.skills:
        name = skill.qualified_name if skill.name in conflicted else skill.name
        lines.append(f"{name}  [{skill.source_kind}]  {' '.join(skill.description.split())}")
    if not lines:
        lines.append("没有可用的 Skill。")
    for conflict in catalog.conflicts:
        lines.append(f"名称冲突：{conflict.name}，请使用 {'、'.join(conflict.qualified_names)}")
    for issue in catalog.issues:
        path = _issue_path(roots[issue.source_id], issue.path_sha256)
        lines.append(_issue_line(f"{issue.source_id}/{path}", issue.code))
    return lines


def list_product_skills(workspace: Path, *, home: Path | None = None) -> list[str]:
    """用与Agent启动相同的来源和解析规则生成清单；快照写入临时目录，不碰状态库。

    Args:
        workspace: 工作区根，会解析为绝对路径。
        home: 用户主目录；`None`表示取`Path.home()`。

    Returns:
        先列出两个Skill目录的位置，再列出清单，最后列出没有被采用的Skill目录（符号链接、Junction
        等）与原因；没有来源时清单只有一行`没有可用的 Skill。`，发现失败时清单是一行带原因与
        错误码的说明。
    """
    resolved = workspace.resolve()
    guidance = [f"Skill 目录：{root}" for _, root in product_skill_roots(resolved, home=home)]
    sources, rejected = partition_product_skill_roots(resolved, home=home)
    ignored_roots = _rejected_root_lines(rejected)
    if not sources:
        return [*guidance, "没有可用的 Skill。", *ignored_roots]
    with (
        TemporaryDirectory(prefix="harnessix-skills-") as directory,
        SQLiteSkillStore(Path(directory) / "skills.db") as store,
    ):
        try:
            catalog = SkillRegistry(
                catalog_id=PRODUCT_SKILL_CATALOG_ID, sources=sources, store=store
            ).discover()
        except KernelError as error:
            reason = _REASONS.get(error.code)
            detail = error.code if reason is None else f"{reason}（{error.code}）"
            return [*guidance, f"Skill 发现失败：{detail}", *ignored_roots]
    listing = _render(catalog, {item.source_id: item.root for item in sources})
    return [*guidance, *listing, *ignored_roots]
