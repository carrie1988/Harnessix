"""能粘贴多行文本的单行输入框（Beta Issue #19）。

Textual的单行Input收到粘贴时只插入第一行，其余静默丢弃：把Issue标题和正文整段粘贴进来，只剩标题。
这里把多行粘贴显示为一个标记（例如“[粘贴的文本 #1：12 行]”），提交时还原成粘贴的原文，换行保留；
单行粘贴照旧直接插入。删掉标记就等于不要这段粘贴。三个平台的终端都是同一行为。
"""

from __future__ import annotations

from textual import events
from textual.widgets import Input


class PasteAwareInput(Input):
    """多行粘贴以标记显示、提交时还原原文；读取提交内容用full_value，提交后调用clear_pastes。"""

    def __init__(self, *args: object, **kwargs: object) -> None:
        """创建输入框；参数原样交给Textual的`Input`。

        Args:
            *args: `Input`的位置参数。
            **kwargs: `Input`的关键字参数，例如`placeholder`、`id`、`max_length`。
        """
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        # 粘贴标记到粘贴原文（换行已统一为LF）；提交后由`clear_pastes`清空。
        self._pastes: dict[str, str] = {}

    @property
    def full_value(self) -> str:
        """当前内容，其中仍在的粘贴标记换回粘贴的原文。"""

        value = self.value
        for token, text in self._pastes.items():
            value = value.replace(token, text)
        return value

    def clear_pastes(self) -> None:
        """忘掉已经记下的粘贴原文；内容提交之后调用。"""
        self._pastes.clear()

    def _on_paste(self, event: events.Paste) -> None:
        """Textual的粘贴事件处理器：多行粘贴换成一个标记并记下原文；单行粘贴留给基类处理。

        CRLF与CR先统一为LF；去掉首尾换行后仍含换行才算多行。标记插在光标处，有选中内容时替换选中
        部分；标记序号在本次提交前递增。

        Args:
            event: 粘贴事件，`text`是粘贴的原文。
        """
        text = event.text.replace("\r\n", "\n").replace("\r", "\n")
        if "\n" not in text.strip("\n"):
            return  # 单行：交给Input自己的处理（Textual随后调用基类的同名处理器）。
        lines = len(text.strip("\n").split("\n"))
        token = f"[粘贴的文本 #{len(self._pastes) + 1}：{lines} 行]"
        self._pastes[token] = text
        if self.selection.is_empty:
            self.insert_text_at_cursor(token)
        else:
            self.replace(token, *self.selection)
        # 基类的处理器只插入第一行，不能再执行。
        event.prevent_default()
        event.stop()


def submitted_text(event: Input.Submitted) -> str:
    """取出提交的完整内容：多行粘贴的标记还原成原文。

    Args:
        event: 输入框的提交事件。

    Returns:
        输入框是`PasteAwareInput`时为`full_value`，否则为事件里的值。
    """

    widget = event.input
    return widget.full_value if isinstance(widget, PasteAwareInput) else event.value


def clear_input(widget: Input) -> None:
    """提交后清空输入框，连同记下的粘贴原文。

    Args:
        widget: 要清空的输入框；不是`PasteAwareInput`时只清空内容。
    """

    widget.value = ""
    if isinstance(widget, PasteAwareInput):
        widget.clear_pastes()
