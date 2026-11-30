"""对话区：定稿行追加进历史区，尚未定稿的行在下方实时区显示。"""

from __future__ import annotations

from typing import Final
from uuid import UUID

from rich.console import Group, RenderableType
from rich.markdown import Markdown
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Static

from harnessix.product_ui.rendering import TranscriptLine
from harnessix.product_ui.selectable_log import SelectableLog

# 对话为空（没有选中会话或会话里没有可显示的行）时实时区显示的提示。
EMPTY_HINT: Final = "输入任务并按 Enter 开始；Ctrl+N 可另开新会话。"
# 角色标签到Rich样式；不在表里、也不属于弱化角色的标签用粗体。
_ROLE_STYLES: Final = {
    "你": "bold cyan",
    "Harnessix": "bold green",
    "Harnessix（生成中）": "green",
    "审批": "yellow",
    "提问": "bold yellow",
    "回答": "cyan",
    "计划": "magenta",
    "错误": "bold red",
}
# 操作过程只作背景信息，整行弱化显示。
_MUTED_ROLES: Final = frozenset(
    {"操作", "结果", "工具调用拒绝", "进程", "上下文", "推理摘要", "提示", "思考"}
)


def line_renderable(line: TranscriptLine) -> RenderableType:
    """把对话行转成终端可绘制的对象：角色着色，Agent回复按Markdown排版。

    Args:
        line: 一行对话。

    Returns:
        Agent回复为角色行加Markdown正文；弱化角色为整行暗色文字；其余为着色的“角色：”加原文
        （不解析markup）。
    """

    if line.role == "Harnessix":
        return Group(Text(line.role, style=_ROLE_STYLES[line.role]), Markdown(line.text))
    if line.role in _MUTED_ROLES:
        return Text(f"{line.role}：{line.text}", style="dim")
    return Text.assemble((f"{line.role}：", _ROLE_STYLES.get(line.role, "bold")), line.text)


def _settled_count(lines: tuple[TranscriptLine, ...]) -> int:
    """数出开头连续定稿的行数；之后的行仍可能变化。

    Args:
        lines: 全部对话行。

    Returns:
        第一个未定稿行的下标；全部定稿时为行数。
    """

    return next((index for index, line in enumerate(lines) if not line.final), len(lines))


class TranscriptPane(Vertical):
    """定稿的对话只追加不重绘：长会话每次刷新全部重绘会让界面卡顿。

    由`ProductMainView`创建；上面的历史区（`SelectableLog`，最多保留1万行）只追加定稿行，下面的
    实时区每次整体替换。
    """

    # 历史区占满剩余高度；实时区高度随内容，最多占一半。
    DEFAULT_CSS = """
    TranscriptPane { width: 1fr; }
    #transcript { height: 1fr; padding: 0 1; }
    #live { height: auto; max-height: 50%; padding: 0 1; }
    """

    def __init__(self) -> None:
        """创建历史区与实时区；组件id为`conversation`。"""
        super().__init__(id="conversation")
        self._log = SelectableLog(id="transcript", wrap=True, markup=False, max_lines=10_000)
        self._live = Static("", id="live")
        # 已写进历史区的定稿行，用来判断这次只需追加还是要整体重绘。
        self._history: tuple[TranscriptLine, ...] = ()
        # 历史区当前显示的会话；切换会话时整体重绘。
        self._thread: UUID | None = None

    def compose(self) -> ComposeResult:
        """Textual在挂载时调用：上面是只追加的历史区，下面是实时区。

        Yields:
            历史区与实时区。
        """
        yield self._log
        yield self._live

    def show(
        self, lines: tuple[TranscriptLine, ...], thread: UUID | None, *, rewrap: bool = False
    ) -> None:
        """切换会话、需要重新折行或历史不一致时整体重绘，否则只追加新定稿的行。

        流程：
        1. 开头连续的定稿行归历史区，其余归实时区；
        2. 要求重新折行、换了会话、或已写入的历史与新历史的开头不一致时清空历史区；
        3. 把还没写入的定稿行追加进历史区；
        4. 实时区整体替换为未定稿的行；没有任何行时显示`EMPTY_HINT`。

        Args:
            lines: 当前全部对话行。
            thread: 这些行所属的会话；None表示没有选中会话。
            rewrap: 为真时强制整体重绘（终端尺寸变化后按新宽度折行）。
        """

        settled = _settled_count(lines)
        history, live = lines[:settled], lines[settled:]
        known = len(self._history)
        if rewrap or thread != self._thread or history[:known] != self._history:
            self._log.clear()
            known = 0
        for line in history[known:]:
            self._log.write(line_renderable(line))
        self._history, self._thread = history, thread
        if not lines:
            self._live.update(Text(EMPTY_HINT, style="dim"))
        else:
            self._live.update(Group(*(line_renderable(line) for line in live)))
