"""工具调用参数的生成进度：适配器按累计UTF-8字节数上报，只有数字和工具名，没有内容。

模型整段生成写文件的参数时，流里几十秒到几分钟没有正文也没有思考，界面看起来像卡住。
适配器每收到一批参数片段就上报一次累计字节数；第一批立即上报，之后每满一段才再报，避免事件过密。
工具调用开始、参数还是空的时候先报一次0字节与工具名：有的服务把数组、对象参数写完才整段发出
（实测vLLM、百炼的Qwen工具解析；Anthropic按完整键值发出），界面据此立即切到“正在生成修改内容”。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from harnessix.models.contracts import ProviderEvent, ToolArgumentsProgress

# 首次上报之后，参数每再增加这么多字节才上报一次，避免进度事件过密。
PROGRESS_STEP_BYTES: Final = 256


@dataclass(slots=True)
class ArgumentProgress:
    """一次响应里全部工具调用参数的累计UTF-8字节数与已上报的位置。

    两个流状态机每个尝试各建一个，所有工具调用共用同一个累计值。

    Attributes:
        received: 已收到的参数片段的累计UTF-8字节数。
        reported: 最近一次上报时的累计字节数；0 表示还没有上报过非零进度。
        announced: 是否已经通告过 0 字节（工具调用开始、参数还是空的时候）。
    """

    received: int = 0
    reported: int = 0
    announced: bool = False

    def add(self, fragment: str, tool: str | None) -> list[ProviderEvent]:
        """累计一段参数片段，到了上报点时返回一条进度事件，否则返回空列表。

        首批非空片段立即上报，之后每满PROGRESS_STEP_BYTES再报；空片段只在还没收到任何字节时通告一次0字节。

        Args:
            fragment: 新到的参数文本片段；空串表示工具调用开始但还没有参数。字节数按UTF-8编码计，
                无法编码的字符（孤立代理）按 1 个字节（替换为`?`）计。
            tool: 片段所属调用的原工具名；None表示未知或不在目录里。

        Returns:
            零或一条`ToolArgumentsProgress`，其中`utf8_bytes`是新的累计值。
        """
        size = len(fragment.encode("utf-8", "replace"))
        self.received += size
        if not size:
            if self.received or self.announced:
                return []
            self.announced = True
            return [ToolArgumentsProgress(utf8_bytes=0, tool=tool)]
        due = self.received - self.reported >= PROGRESS_STEP_BYTES or not self.reported
        if not due:
            return []
        self.reported = self.received
        return [ToolArgumentsProgress(utf8_bytes=self.received, tool=tool)]
