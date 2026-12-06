"""任务运行时与启动连接期间的动态指示：转动的符号与已用时间，让用户知道Harnessix仍在工作。

模型思考或整段生成写文件内容时，流中可能几十秒没有可显示的正文（百炼qwen3.8实测13～27秒），
界面此前只有静止的“思考中”，看起来像卡住。指示器只在Agent自己在跑时转动；等待用户审批或回答时
不显示，因为那时是在等人。启动时连接Agent Server可能要几十秒（它要先逐个启动MCP Server），
这段时间同样显示转动的符号、在等什么和已等待的时间。定时器只刷新这一行，不重绘对话。
"""

from __future__ import annotations

from time import monotonic
from typing import Final
from uuid import UUID

from textual.widgets import Static

from harnessix.product_ui.controller import ControllerPhase, ProductControllerState
from harnessix.product_ui.generation_estimate import (
    InFlightRequest,
    RequestRetry,
    compacting,
    in_flight_request,
    request_retry,
)
from harnessix.product_ui.projection import ProductViewState, TurnProjection
from harnessix.product_ui.rendering import turn_status_label

# 转动符号与计时的刷新间隔，单位秒。
TICK_SECONDS: Final = 0.12
# 模型服务这么久（单位秒）没有返回新内容时，运行提示改为说明等了多久，而不是停在一个不动的
# 数字上。
SILENCE_NOTICE_SECONDS: Final = 5.0
# 转动符号的各帧，按顺序循环，每次刷新前进一帧。
_FRAMES: Final = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
# Agent自己在运行的Turn状态；等待用户审批或回答的状态不在其中。
_RUNNING: Final = frozenset(
    {
        "accepted",
        "preparing_context",
        "calling_model",
        "executing_tools",
        "finalizing",
        "cancelling",
    }
)


def activity_text(
    status: str,
    elapsed_seconds: float,
    frame: int,
    *,
    streaming: bool,
    generation: InFlightRequest | None = None,
    silent_seconds: float = 0.0,
    phase_seconds: float = 0.0,
    retry: RequestRetry | None = None,
    compaction: bool = False,
) -> str:
    """一行运行提示，例如“⠹ 思考中 · 已运行 23 秒”。

    有生成进度时写明模型正在做什么、已经生成了多少：
    “⠹ 正在生成修改内容 · 约 3,400 tokens · 已运行 2 分 05 秒”。
    进度有一阵没有变化时改为说明等了多久：“⠹ 正在生成修改内容 · 模型服务 18 秒未返回新内容 · …”。
    工具调用已开始、服务端在攒参数（只到了开头几个字节）时，这是正常情况，改为说明这一阶段已用时
    （phase_seconds从进入这一阶段算起，ADR 0166）：
    “⠹ 正在生成修改内容 · 已用时 48 秒，模型服务写完才会返回 · …”。
    为继续长任务压缩较早的对话时（ADR 0167），写明在做什么、这一阶段已用时：
    “⠹ 正在压缩较早的对话 · 已用时 40 秒 · …”。
    请求发出后还没有收到任何内容（等首帧，或读超时后正在重试）时同样说明：
    “⠹ 等待模型服务响应 · 已等待 3 分 01 秒 · …”。
    silent_seconds从最近一次有新内容、或这一步开始调用模型算起。请求失败后正在重试时立即说明：
    “⠹ 等待模型服务响应 · 第 2 次尝试，上次网络中断或超时 · 已等待 15 秒 · …”。

    Args:
        status: 当前Turn的状态值。
        elapsed_seconds: 本轮已运行的秒数（从界面第一次看到这一轮算起）。
        frame: 转动符号的帧序号，按`_FRAMES`的长度取模。
        streaming: 正在调用模型的步骤是否已有回复正文在流式输出。
        generation: 进行中请求的估算；None表示没有生成进度。
        silent_seconds: 距最近一次有新内容（或进入当前状态）的秒数。
        phase_seconds: 距进入当前生成阶段（或进入、离开压缩）的秒数。
        retry: 正在重试时的尝试信息；None表示不是重试。
        compaction: 是否正在压缩较早的对话。

    Returns:
        “<符号> <活动说明> · 已运行 <时长>”。
    """

    # 提示按下列顺序取第一条成立的：压缩较早的对话；请求发出后还没有任何内容（静默超过
    # `SILENCE_NOTICE_SECONDS`秒或正在重试）；有生成进度；正在流式输出回复；其余按Turn状态显示。
    is_silent = silent_seconds >= SILENCE_NOTICE_SECONDS
    is_calling_model = status == "calling_model"
    if compaction and status == "preparing_context":
        label = f"正在压缩较早的对话 · 已用时 {_duration(phase_seconds)}"
    elif is_calling_model and generation is None and not streaming and (is_silent or retry):
        label = _awaiting_response_label(retry, silent_seconds)
    elif generation is not None and is_calling_model:
        label = _generation_label(generation, is_silent, silent_seconds, phase_seconds)
    elif streaming and is_calling_model:
        label = "生成回复中"
    else:
        label = turn_status_label(status)
    return f"{_FRAMES[frame % len(_FRAMES)]} {label} · 已运行 {_duration(elapsed_seconds)}"


def connecting_text(waiting_for: str | None, elapsed_seconds: float, frame: int) -> str:
    """启动时连接Agent Server期间的一行提示，例如“⠹ 正在连接 · 已等待 3 秒”。

    连接要等某件具体的事时写明它：“⠹ 正在启动 2 个 MCP Server（git、time） · 已等待 12 秒”。

    Args:
        waiting_for: 连接在等什么的一句话；None表示没有特别要等的事，写“正在连接”。
        elapsed_seconds: 开始连接以来的秒数。
        frame: 转动符号的帧序号，按`_FRAMES`的长度取模。

    Returns:
        “<符号> <在等什么> · 已等待 <时长>”。
    """
    label = waiting_for or "正在连接"
    return f"{_FRAMES[frame % len(_FRAMES)]} {label} · 已等待 {_duration(elapsed_seconds)}"


def _awaiting_response_label(retry: RequestRetry | None, silent_seconds: float) -> str:
    """生成请求发出后还没有收到任何内容时的提示：正在重试时写明第几次尝试，并写明已等待多久。

    Args:
        retry: 重试信息；None表示第一次尝试。
        silent_seconds: 已等待的秒数。

    Returns:
        “等待模型服务响应[ · 第 N 次尝试，上次…] · 已等待 <时长>”。
    """
    attempt = "" if retry is None else f" · {retry.text}"
    return f"等待模型服务响应{attempt} · 已等待 {_duration(silent_seconds)}"


def _generation_label(
    generation: InFlightRequest, is_silent: bool, silent_seconds: float, phase_seconds: float
) -> str:
    """有生成进度时的提示。

    进度还在变化时显示进度本身（阶段与估算的Token数）。进度静默超过`SILENCE_NOTICE_SECONDS`秒时：
    若工具参数被服务端攒着（只到了开头几个字节），写明这一阶段已用时、写完才会返回；否则写明
    模型服务已有多少秒（取整）没有返回新内容。

    Args:
        generation: 进行中请求的估算。
        is_silent: 进度是否已静默超过`SILENCE_NOTICE_SECONDS`秒。
        silent_seconds: 静默的秒数。
        phase_seconds: 进入当前生成阶段的秒数。

    Returns:
        提示文字（不含转动符号与已运行时间）。
    """
    if not is_silent:
        return generation.label
    if generation.arguments_held_back:
        elapsed_text = _duration(phase_seconds)
        return f"{generation.phase_label} · 已用时 {elapsed_text}，模型服务写完才会返回"
    return f"{generation.phase_label} · 模型服务 {int(silent_seconds)} 秒未返回新内容"


def _phase(generation: InFlightRequest | None) -> str | None:
    """返回进行中请求所处的生成阶段；没有进行中的请求时返回None。

    Args:
        generation: 进行中请求的估算；None表示没有。

    Returns:
        生成阶段，或None。
    """
    return None if generation is None else generation.phase


def _duration(seconds: float) -> str:
    """把秒数（负数按0计，小数舍去）写成“N 秒”，满 60 秒时写成“M 分 SS 秒”。

    Args:
        seconds: 时长，单位秒。

    Returns:
        时长文字，例如“23 秒”“2 分 05 秒”。
    """
    whole = max(0, int(seconds))
    if whole < 60:
        return f"{whole} 秒"
    return f"{whole // 60} 分 {whole % 60:02d} 秒"


def _has_reply_stream(view: ProductViewState, turn: TurnProjection) -> bool:
    """判断当前Turn正在调用模型的步骤是否已经有回复正文在流式输出。

    `turn.model_step`是已结算用量的步数，正在调用模型的步骤号比它大；思考预览与生成进度不算
    回复正文，没有文字的流也不算。

    Args:
        view: 当前Thread视图。
        turn: 当前Turn的摘要。

    Returns:
        有符合条件的回复正文流时为True。
    """
    return any(
        stream.text
        and not (stream.reasoning or stream.progress)
        and stream.turn_id == turn.turn_id
        and stream.model_step > turn.model_step
        for stream in view.streams
    )


class ActivityIndicator(Static):
    """在Turn运行时、以及启动时连接Agent Server期间显示。

    Turn的计时从界面第一次看到这一轮开始，等待审批或回答的时间也计入；连接的计时从界面第一次
    看到`STARTING`阶段开始。

    由`ProductMainView`创建，每次渲染快照时经`follow`更新，自己的定时器每`TICK_SECONDS`秒只重画
    这一行。所有时刻都取单调时钟，只在Textual的事件循环里调用。
    """

    # 一行高、左右各留1列、强调色。
    DEFAULT_CSS = """
    ActivityIndicator { height: 1; padding: 0 1; color: $accent; }
    """

    def __init__(self, connecting_note: str | None = None) -> None:
        """创建指示器；初始隐藏，组件id为`activity`，不解析markup。

        Args:
            connecting_note: 启动时连接在等什么的一句话，连接期间显示；None时显示“正在连接”。
        """
        super().__init__("", id="activity", markup=False)
        self.display = False
        # 界面第一次看到控制器在连接（`STARTING`）的单调时钟读数（秒）；不在连接时为None。
        self._connecting_since: float | None = None
        # 连接在等什么的一句话；None表示没有特别要等的事。
        self._waiting_for = connecting_note
        # 正在计时的Turn；没有当前Turn时为None（此时定时器不重画）。
        self._turn: UUID | None = None
        # 界面第一次看到这一轮的单调时钟读数（秒），“已运行”从这里算起。
        self._since = 0.0
        # 最近一次看到的Turn状态；空串表示这一轮还没有记录过状态。
        self._status = ""
        # 正在调用模型的步骤是否已有回复正文在流式输出。
        self._streaming = False
        # 最近一次的生成进度估算；None表示没有。
        self._generation: InFlightRequest | None = None
        # 是否正在压缩较早的对话。
        self._compaction = False
        # 最近一次的重试信息；None表示不是重试。
        self._retry: RequestRetry | None = None
        # 最近一次有新内容（生成进度变化），或进入当前状态的时刻；等待提示从这里算起。
        self._generation_at = 0.0
        # 进入当前生成阶段（思考、生成修改内容……）的时刻；攒参数时的“已用时”从这里算起。
        self._phase_at = 0.0
        # 转动符号的帧序号，每次定时刷新加一。
        self._frame = 0

    def on_mount(self) -> None:
        """Textual在挂载后调用：启动只刷新这一行的定时器。"""
        self.set_interval(TICK_SECONDS, self._tick)

    def follow(self, state: ProductControllerState) -> None:
        """随Controller状态切换显示；同一轮内只更新状态，不重置计时。

        控制器正在连接（`STARTING`）时显示连接提示，计时从第一次看到这一阶段算起。其余未就绪的
        阶段、没有Turn或Turn不在`_RUNNING`状态时隐藏（没有Turn时同时忘掉计时起点）；否则记下
        Turn、回复流与进度，显示并重画。

        Args:
            state: Controller最近发布的快照。
        """

        if state.phase is ControllerPhase.STARTING:
            if self._connecting_since is None:
                self._connecting_since = monotonic()
            self.display = True
            self._render_line()
            return
        self._connecting_since = None
        view = state.thread_view
        turn = None if view is None else view.current_turn
        if state.phase is not ControllerPhase.READY or turn is None or turn.status not in _RUNNING:
            # 等待用户时只隐藏、保留这一轮的起点：沙箱命令的自动批准也会短暂经过等待审批，
            # 在这里清零会让“已运行”变成“距上一条命令的时间”。
            if turn is None:
                self._turn = None
            self.display = False
            return
        self._follow_turn(turn)
        self._streaming = view is not None and _has_reply_stream(view, turn)
        self._follow_progress(view)
        self.display = True
        self._render_line()

    def _follow_turn(self, turn: TurnProjection) -> None:
        """记下当前Turn与状态：换了Turn时从现在起重新计时；状态变化时等待提示从现在起重新计算。

        Args:
            turn: 当前Turn的摘要。
        """
        if turn.turn_id != self._turn:
            self._turn, self._since = turn.turn_id, monotonic()
            self._status = ""
        if turn.status != self._status:
            self._generation_at = monotonic()
        self._status = turn.status

    def _follow_progress(self, view: ProductViewState | None) -> None:
        """记下压缩状态、生成进度与重试信息，并在它们变化时重置对应的计时起点。

        进入或离开压缩时，阶段用时从现在算起；生成进度或重试信息变化时，等待提示从现在算起，
        其中生成阶段也变了时，阶段用时同样从现在算起。

        Args:
            view: 当前Thread视图。
        """
        generation, retry = in_flight_request(view), request_retry(view)
        if compacting(view) != self._compaction:
            self._compaction = not self._compaction
            self._phase_at = monotonic()
        if (generation, retry) != (self._generation, self._retry):
            if _phase(generation) != _phase(self._generation):
                self._phase_at = monotonic()
            self._generation, self._retry = generation, retry
            self._generation_at = monotonic()

    def _tick(self) -> None:
        """定时器回调：显示中且正在连接或有Turn时，转动符号前进一帧并重画；否则什么也不做。"""
        if not self.display or (self._turn is None and self._connecting_since is None):
            return
        self._frame += 1
        self._render_line()

    def _render_line(self) -> None:
        """按当前状态与各个计时起点重画这一行：正在连接时是连接提示，否则是Turn的运行提示。"""
        if self._connecting_since is not None:
            elapsed = monotonic() - self._connecting_since
            self.update(connecting_text(self._waiting_for, elapsed, self._frame))
            return
        self.update(
            activity_text(
                self._status,
                monotonic() - self._since,
                self._frame,
                streaming=self._streaming,
                generation=self._generation,
                silent_seconds=monotonic() - self._generation_at,
                phase_seconds=monotonic() - self._phase_at,
                retry=self._retry,
                compaction=self._compaction,
            )
        )
