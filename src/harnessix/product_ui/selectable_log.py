"""可以用鼠标拖选、按Ctrl+C复制的对话历史区。

Textual接管了鼠标，终端自带的拖选复制不再起作用；文字选择改由Textual完成，但RichLog没有实现：
它绘制的行不带“这一格是第几个字”的位置信息，也不提供选中的文字，拖动没有任何反应。
这里补上这两样，并把选中的范围按Textual的选择样式高亮。复制由Textual的Ctrl+C完成
（终端转发剪贴板，macOS自带“终端”不支持）。
"""

from __future__ import annotations

from collections.abc import Callable

from rich.segment import Segment
from rich.style import Style
from textual.color import Color
from textual.selection import Selection
from textual.strip import Strip
from textual.style import Style as VisualStyle
from textual.widgets import RichLog

# 把一段文字原来的样式变成“选中”样式的函数。
Paint = Callable[[Style | None], Style]


class SelectableLog(RichLog):
    """可拖选的RichLog：选中的是各行的纯文字，不带颜色与排版标记。"""

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        """Textual取选中文字时调用：返回所选范围内的纯文字与行分隔符。

        Args:
            selection: Textual给出的选择范围（行与字的位置）。

        Returns:
            （选中的纯文字，行分隔符`\\n`）；各行去掉行尾空格后再截取。
        """
        # Markdown等按整行宽度补空格绘制；复制时去掉行尾空格，前面各字的位置不变。
        text = "\n".join(line.text.rstrip() for line in self.lines)
        return selection.extract(text), "\n"

    def selection_updated(self, selection: Selection | None) -> None:
        """Textual在选择范围变化时调用：重绘以更新高亮。

        Args:
            selection: 新的选择范围；None表示取消选择。这里不使用，重绘时从`text_selection`读取。
        """
        self.refresh()

    def render_line(self, y: int) -> Strip:
        """Textual绘制每一行时调用：在基类结果上叠加选中高亮，并附上供鼠标定位的位置信息。

        Args:
            y: 可见区域内的行号，从0开始；加上纵向滚动量得到内容行号。

        Returns:
            这一行的绘制结果，带有内容行号与横向偏移的位置信息。
        """
        scroll_x, scroll_y = self.scroll_offset
        index = scroll_y + y
        strip = super().render_line(y)
        selection = self.text_selection
        if selection is not None and index < len(self.lines):
            span = selection.get_span(index)
            if span is not None:
                selected = self.screen.get_component_styles("screen--selection")
                paint = selection_painter(
                    VisualStyle.from_styles(selected), self.background_colors[1]
                )
                strip = highlight_characters(strip, span[0] - scroll_x, span[1], paint)
        # 位置信息让Textual把鼠标落点换算成第几行第几个字。
        return strip.apply_offsets(scroll_x, index)


def selection_painter(selection: VisualStyle, background: Color) -> Paint:
    """选中部分的样式，与Textual自带组件一致：半透明的选择背景叠在原背景上，透明的选择前景保留原来的字色。

    不能直接用选择样式的Rich形式：默认主题的选择前景是透明的，换算后字色等于背景色，
    选中的字全部看不见（0.10.0b30～b31，负责人2026-11-13截图）。

    Args:
        selection: 屏幕的`screen--selection`样式。
        background: 组件的背景色，作为没有背景的文字段的底色。

    Returns:
        把一段文字原来的样式换成选中样式的函数：背景为“原背景叠加选择背景”；选择前景透明时
        保留原字色，否则换成叠加后的字色。
    """

    keeps_color = selection.foreground is None or selection.foreground.a == 0

    def paint(original: Style | None) -> Style:
        """把一段文字的原样式换成选中样式。

        Args:
            original: 原样式；None表示没有样式。

        Returns:
            原样式加上选中的背景（与必要时的字色）。
        """
        original = original or Style()
        under = VisualStyle(background=background) + VisualStyle.from_rich_style(original)
        colors = (under + selection).rich_style
        color = None if keeps_color else colors.color
        return original + Style(color=color, bgcolor=colors.bgcolor)

    return paint


def highlight_characters(strip: Strip, start: int, end: int, paint: Paint) -> Strip:
    """把一行里第start到end个字（end为-1表示到行尾）换成选中的样式，其余原样。

    位置按字符计（`len(text)`），跨段时逐段切开；控制段原样保留。

    Args:
        strip: 一行的绘制结果。
        start: 选中起点（含），从0开始；小于0按0计。
        end: 选中终点（不含）；-1表示到行尾。
        paint: 把原样式换成选中样式的函数。

    Returns:
        新的一行，单元格宽度与原来相同。
    """

    segments: list[Segment] = []
    position = 0
    for text, segment_style, control in strip:
        following = position + len(text)
        first = max(start - position, 0)
        last = len(text) if end == -1 else min(end - position, len(text))
        if control or first >= last:
            segments.append(Segment(text, segment_style, control))
        else:
            combined = paint(segment_style)
            pieces = (
                (text[:first], segment_style),
                (text[first:last], combined),
                (text[last:], segment_style),
            )
            segments.extend(Segment(piece, piece_style) for piece, piece_style in pieces if piece)
        position = following
    return Strip(segments, strip.cell_length)
