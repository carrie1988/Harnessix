"""产品Skill装配：发现已存在的本机与工作区Root，把两个只读工具交给工具网关的直接层（ADR 0210）。"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from harnessix.context.contracts import ContextFragment, ContextFragmentKind
from harnessix.domain.errors import KernelError
from harnessix.skills import SkillCatalogSnapshot, SkillRegistry, SkillSource, SQLiteSkillStore
from harnessix.skills.agent_tools import SkillAgentTools, build_skill_agent_tools
from harnessix.skills.prompt import render_skill_listing

# 产品Skill目录的标识。
PRODUCT_SKILL_CATALOG_ID = "harnessix.product"
# Skill清单Context片段的`source`（版本号）；清单正文变化时升版本。
_SKILL_LISTING_SOURCE = "harnessix.skill-catalog/v1"
# Skill目录相对用户主目录与工作区根的位置。
_SKILL_DIRECTORY = (".harnessix", "skills")

# 本模块的日志记录器；Skill Root被忽略或发现失败时记一条警告（只含种类与错误码）。
_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ProductSkills:
    """一次启动冻结的Skill目录与其模型工具。

    由`open_product_skills`创建，只在它的上下文内有效：退出上下文时快照库随临时目录删除。

    Attributes:
        catalog: 启动时发现的Skill目录快照，至少含一个Skill。
        tools: 两个只读Skill工具的直接层来源，与编码工具一起交给工具网关的直接层。
    """

    catalog: SkillCatalogSnapshot
    tools: SkillAgentTools


def product_skill_roots(
    workspace_root: Path, *, home: Path | None = None
) -> tuple[tuple[Literal["user", "workspace"], Path], ...]:
    """产品读取Skill的两个位置；都在受保护的`.harnessix`下，Agent自身不能写入。

    Args:
        workspace_root: 工作区根。
        home: 用户主目录；`None`表示取`Path.home()`。

    Returns:
        （`user`，`~/.harnessix/skills`）与（`workspace`，`<工作区>/.harnessix/skills`），顺序固定；
        不检查目录是否存在。
    """

    return (
        ("user", (home or Path.home()).joinpath(*_SKILL_DIRECTORY)),
        ("workspace", workspace_root.joinpath(*_SKILL_DIRECTORY)),
    )


@dataclass(frozen=True, slots=True)
class RejectedSkillRoot:
    """一个存在、但没有被采用为来源的Skill Root。

    由`partition_product_skill_roots`创建，供`harnessix skills list`向用户说明原因；不可变。

    Attributes:
        kind: Root的种类，`user`或`workspace`。
        root: Root的路径。
        code: `SkillSource`拒绝该Root时的错误码：`skill_source_invalid`（符号链接、Windows
            Junction或不是目录）或`skill_source_unavailable`（无法读取目录状态）。
    """

    kind: Literal["user", "workspace"]
    root: Path
    code: str


def partition_product_skill_roots(
    workspace_root: Path, *, home: Path | None = None
) -> tuple[tuple[SkillSource, ...], tuple[RejectedSkillRoot, ...]]:
    """把已存在的Root分成可用来源与被拒绝的Root；不创建目录，也不写日志。

    路径存在（含悬空的符号链接）才尝试建立来源；`SkillSource`拒绝的Root连同错误码一起返回。

    Args:
        workspace_root: 工作区根。
        home: 用户主目录；`None`表示取`Path.home()`。

    Returns:
        二元组：可用的Skill来源；被拒绝的Root。两者的顺序都同`product_skill_roots`，没有时为空元组。
    """

    sources: list[SkillSource] = []
    rejected: list[RejectedSkillRoot] = []
    for kind, root in product_skill_roots(workspace_root, home=home):
        if not os.path.lexists(root):
            continue
        try:
            sources.append(SkillSource(kind, kind, root))
        except KernelError as error:
            rejected.append(RejectedSkillRoot(kind, root, error.code))
    return tuple(sources), tuple(rejected)


def product_skill_sources(
    workspace_root: Path, *, home: Path | None = None
) -> tuple[SkillSource, ...]:
    """只收录已存在的Root，不创建目录；没有Root时产品行为与未装配Skill相同。

    被`SkillSource`拒绝的Root记一条警告并跳过；`harnessix skills list`会列出它们与原因。

    Args:
        workspace_root: 工作区根。
        home: 用户主目录；`None`表示取`Path.home()`。

    Returns:
        可用的Skill来源，顺序同`product_skill_roots`；没有时为空元组。
    """

    sources, rejected = partition_product_skill_roots(workspace_root, home=home)
    for item in rejected:
        _logger.warning("skill root ignored: kind=%s code=%s", item.kind, item.code)
    return sources


@contextmanager
def open_product_skills(sources: tuple[SkillSource, ...]) -> Iterator[ProductSkills | None]:
    """目录快照只活在本进程：备份只接受固定清单，Skill调用的持久记录是会话里的调用与结果。

    发现全部来源里的Skill，交出目录与两个只读工具；退出时删除临时目录里的快照库（含Skill
    运行时自己的访问记录）。没有来源、发现失败或一个可用Skill都没有时交出None。

    Args:
        sources: `product_skill_sources`给出的来源。

    Yields:
        Skill目录与工具；没有来源、发现失败或没有可用Skill时为`None`。
    """

    if not sources:
        yield None
        return
    with (
        TemporaryDirectory(prefix="harnessix-skills-") as directory,
        SQLiteSkillStore(Path(directory) / "skills.db") as store,
    ):
        registry = SkillRegistry(catalog_id=PRODUCT_SKILL_CATALOG_ID, sources=sources, store=store)
        try:
            catalog = registry.discover()
        except KernelError as error:
            # 坏的Skill目录不应让Agent无法启动；`harnessix skills list`可看到同一错误。
            _logger.warning("skill discovery failed: code=%s", error.code)
            yield None
            return
        if not catalog.skills:
            yield None
            return
        yield ProductSkills(catalog, build_skill_agent_tools(registry, catalog))


def skill_context_fragments(
    skills: ProductSkills | None, *, tools_visible: bool = True
) -> tuple[ContextFragment, ...]:
    """Skill元数据不受信，按项目指令优先级进入Context；工作流视图隐藏工具时不宣告。

    Args:
        skills: 本次启动的Skill；`None`表示没有。
        tools_visible: Skill工具是否会展示给模型；为假时不生成清单。

    Returns:
        一个种类为项目指令的Skill清单片段；没有Skill、工具不可见或清单为空时为空元组。
    """

    listing = None if skills is None or not tools_visible else render_skill_listing(skills.catalog)
    if listing is None:
        return ()
    return (
        ContextFragment(
            kind=ContextFragmentKind.PROJECT_INSTRUCTION,
            source=_SKILL_LISTING_SOURCE,
            content=listing,
        ),
    )
