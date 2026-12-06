"""产品扩展装配：Skill（ADR 0125）与本机MCP（ADR 0127）一起接入统一Action入口。

组合根只持有这一个扩展资源；没有Skill目录、也没有已信任的MCP Server时产品行为不变。
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from harnessix.agent.ports import TrustedActionGateway
from harnessix.product_actions.action_composition import FixedProductActionEnvironment
from harnessix.product_actions.mcp_composition import ProductMcp, open_product_mcp
from harnessix.product_actions.skill_composition import (
    ProductSkills,
    open_product_skills,
    product_skill_sources,
)
from harnessix.product_config.mcp_config import ResolvedMcpServer
from harnessix.product_config.mcp_status import trusted_mcp_servers
from harnessix.skills import SkillSource
from harnessix.trusted_actions.router import TrustedActionRouter


@dataclass(frozen=True, slots=True)
class ProductExtensionSources:
    """启动前确定的扩展来源：已存在的Skill目录、已信任且可启动的MCP Server。

    Attributes:
        skills: 已存在的Skill目录；空元组表示没有Skill。
        mcp_servers: 已信任且命令可解析的MCP Server；空元组表示不连接任何Server。
    """

    skills: tuple[SkillSource, ...] = ()
    mcp_servers: tuple[ResolvedMcpServer, ...] = ()


# 没有任何扩展来源；`action_runtime`在调用方没有给出扩展来源时以它为默认值。
NO_EXTENSIONS = ProductExtensionSources()


@dataclass(frozen=True, slots=True)
class ProductExtensions:
    """一次启动里已打开的扩展；某一类没有来源或没有可用工具时对应字段为None。

    两个字段的资源都由`open_product_extensions`持有，本对象只是它交出的只读视图。

    Attributes:
        skills: 已打开的Skill入口；没有Skill来源时为None。
        mcp: MCP Server的连接结果（连上的工具入口与没连上的Server及原因）；没有来源时为None。
    """

    skills: ProductSkills | None = None
    mcp: ProductMcp | None = None

    def gateways(self) -> tuple[TrustedActionGateway, ...]:
        """列出扩展提供给Agent的工具入口：Skill在前，随后是每个已连接MCP Server各一个。

        Returns:
            工具入口元组；没有任何扩展时为空元组。
        """
        skill = () if self.skills is None else (self.skills.gateway,)
        return (*skill, *(() if self.mcp is None else self.mcp.gateways))


def product_extension_sources(
    workspace_root: Path, environ: Mapping[str, str] = os.environ
) -> ProductExtensionSources:
    """启动前确定本次会话的扩展来源：已存在的Skill目录，以及已信任且可启动的MCP Server。

    只读取用户目录与工作区（Skill目录、`mcp.json`、信任记录、命令文件），不创建任何目录，
    也不启动Server；连接发生在`open_product_extensions`里。

    Args:
        workspace_root: 工作区根目录，决定工作区级Skill目录的位置。
        environ: 解析MCP命令与`${NAME}`引用所用的环境。

    Returns:
        本次会话的扩展来源。
    """
    return ProductExtensionSources(
        skills=product_skill_sources(workspace_root),
        mcp_servers=trusted_mcp_servers(environ),
    )


@asynccontextmanager
async def open_product_extensions(
    router: TrustedActionRouter,
    environment: FixedProductActionEnvironment,
    workspace_root: Path,
    sources: ProductExtensionSources,
) -> AsyncIterator[ProductExtensions]:
    """打开Skill与MCP扩展，把它们的工具注册到Router，并在退出时全部关闭。

    Skill发现失败或单个MCP Server连不上都不会抛出：对应扩展缺席，会话照常启动。
    退出时先断开MCP连接（Server进程随之结束），再关闭Skill入口。

    Args:
        router: 接收扩展工具注册的Action Router。
        environment: 为扩展调用提供规划Context的固定产品环境。
        workspace_root: MCP Server进程的工作目录。
        sources: `product_extension_sources`在启动前确定的来源。

    Yields:
        已打开的扩展，只在上下文内有效。
    """
    with open_product_skills(router, environment, sources.skills) as skills:
        async with open_product_mcp(
            router, environment, workspace_root, sources.mcp_servers
        ) as mcp:
            yield ProductExtensions(skills, mcp)
