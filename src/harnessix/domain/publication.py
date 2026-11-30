"""公开结果保护的端口与调用封装：防止受保护的值随事件、Artifact、协议响应或模型请求离开宿主。

这里定义保护能力的Protocol（产品里的实现是`secrets.publication.SecretPublicationScope`），以及
调用这些能力的`protect_*`协程。协程统一负责四件事：`protection`为None时跳过检查；给每次同步
扫描一个独立的`PUBLIC_PROTECTION_TIMEOUT_SECONDS`期限；响应Turn取消与父Task取消；把实现抛出的任何
错误收敛为固定的错误码，不透传实现的错误细节。

检查只有通过与拒绝两种结果，不修改被检查的内容。拒绝时抛出的`KernelError`只有以下错误码：

- `public_output_secret_leak`：内容里发现了受保护的值；
- `public_output_secret_unavailable`：保护所需的材料不可用（例如作用域已经关闭）；
- `public_output_limit`、`public_output_timeout`：内容超过扫描的资源上限或期限，检查没有做完；
- `public_output_binary_capability_missing`、`public_output_stream_capability_missing`：宿主提供的
  保护对象缺少所需的可选能力；
- `public_output_protection_failed`：其余任何失败。

本模块不依赖Secrets实现或Action运行时。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from time import monotonic
from typing import Protocol, cast

from pydantic import JsonValue

from harnessix.domain.cancellation import CancelToken, TurnCancelled, parent_cancel_checkpointer
from harnessix.domain.errors import KernelError
from harnessix.domain.review_text import review_text_for_protection

# 保护策略的版本标识：随事件的来源认证封印和Artifact的发布记录一起保存。
PUBLIC_PROTECTION_POLICY = "harnessix.public-output-protection/v1"
# 一次同步检查的期限，单位秒：10 秒，从扫描开始时计起；超过后以`public_output_timeout`拒绝。
PUBLIC_PROTECTION_TIMEOUT_SECONDS = 10.0
# 检查没有做完（资源上限或期限），而不是发现了Secret：正文不公开，只有这一次调用受影响（ADR 0174）。
PROTECTION_LIMIT_FAILURES = frozenset({"public_output_limit", "public_output_timeout"})

# 从JSONL原字节解出其中承载的二进制流（例如进程的stdout与stderr）；第二个参数是检查点。
BinaryStreamDecoder = Callable[[bytes, Callable[[], None]], tuple[bytes, ...]]


async def protect_review_jsonl(
    protection: PublicOutputProtection | None, body: bytes, cancel: CancelToken
) -> None:
    """检查一份审阅Artifact（JSONL）可以公开：先查原字节，再查从中重建出的完整diff原文。

    审阅记录把diff切成多条`text`记录保存，逐行检查JSON看不到跨在两条记录之间的值，所以对已知
    版本的完整审阅再把原文拼回去检查一次；其他格式只做JSONL检查。两步共用同一个期限。
    `protection`为None时不检查。

    Args:
        protection: 公开保护对象；为`None`表示宿主没有开启公开保护，直接返回。
        body: 审阅Artifact的完整JSONL原字节。
        cancel: 当前Turn的取消令牌；检查期间置位时抛出`TurnCancelled`。

    Raises:
        TurnCancelled: 检查期间Turn被取消。
        KernelError: 检查未通过或没有做完，错误码见模块说明。
    """
    if protection is None:
        return

    def check(checkpoint: Callable[[], None]) -> None:
        protection.assert_public_jsonl(body, checkpoint=checkpoint)
        text = review_text_for_protection(body, checkpoint=checkpoint)
        if text is not None:
            protection.assert_public_json(text, checkpoint=checkpoint)

    await _protect(check, cancel)


class PublicOutputProtection(Protocol):
    """公开保护的基本能力：判断一份JSON值或一段JSONL原字节能否公开。

    两个方法都是同步的，只检查不修改：通过时返回None，拒绝时抛出异常。实现应在循环里周期性调用
    `checkpoint`；它在取消或超过期限时抛出异常，实现不得吞掉。调用方不直接调用这些方法，而是经
    本模块的`protect_*`协程，由它们统一期限与错误码。
    """

    def assert_public_json(self, value: JsonValue, *, checkpoint: Callable[[], None]) -> None:
        """检查一份已解析的JSON值（含全部键与标量）可以公开；不能公开时抛出异常。

        Args:
            value: 待检查的JSON值。
            checkpoint: 取消与期限检查点，实现应周期性调用，不得吞掉它抛出的异常。
        """
        ...

    def assert_public_jsonl(self, body: bytes, *, checkpoint: Callable[[], None]) -> None:
        """检查一段完整的JSONL原字节可以公开；不能公开时抛出异常。

        Args:
            body: 完整的JSONL原字节。
            checkpoint: 取消与期限检查点。
        """
        ...


class PublicBinaryOutputProtection(Protocol):
    """原JSONL和正式解码双流共享同一预算；解码器由受信Artifact层提供。

    可选能力：`protect_binary_jsonl`要求保护对象提供它，缺少时拒绝公开。
    """

    def assert_public_binary_jsonl(
        self, body: bytes, decoder: BinaryStreamDecoder, *, checkpoint: Callable[[], None]
    ) -> None:
        """检查原JSONL，再用`decoder`解出其中的二进制流逐一检查；不能公开时抛出异常。

        Args:
            body: 完整的JSONL原字节。
            decoder: 从原字节解出二进制流的函数，由受信Artifact层提供。
            checkpoint: 取消与期限检查点。
        """
        ...


class PublicTextStep(Protocol):
    """一个模型步骤共享资源预算；仅返回原文安全前缀，不替换正文。

    由`PublicTextOutputProtection.begin_public_text_step`创建，经本模块的`protect_text`与
    `close_text_step`使用；一个模型步骤内的全部文本块共用同一个实例。
    """

    def feed(self, content_id: str, text: str, *, checkpoint: Callable[[], None]) -> str:
        """给`content_id`文本块追加一段增量，返回此刻可以安全公开的原文前缀（可能为空串）。

        Args:
            content_id: 文本块标识。
            text: 追加的增量文本。
            checkpoint: 取消与期限检查点。

        Returns:
            新增的可公开原文；末尾可能是某个受保护值开头的部分会被保留，暂不返回。
        """
        ...

    def finish(self, content_id: str, *, checkpoint: Callable[[], None]) -> str:
        """结束`content_id`文本块并返回此前保留的尾部；该文本块之后不能再追加。

        Args:
            content_id: 文本块标识。
            checkpoint: 取消与期限检查点。

        Returns:
            此前保留、现在确认可以公开的尾部；没有保留内容时为空串。
        """
        ...

    def close(self) -> None:
        """释放本步骤保留的全部内容；关闭后不得再调用`feed`或`finish`。"""
        ...


class PublicTextOutputProtection(Protocol):
    """可选流式能力；开启公开保护的模型宿主必须提供此工厂。

    `begin_text_step`在保护对象缺少该能力时以`public_output_stream_capability_missing`拒绝。
    """

    def begin_public_text_step(self, *, checkpoint: Callable[[], None]) -> PublicTextStep:
        """为一个模型步骤创建流式文本保护；返回的步骤由调用方关闭。

        Args:
            checkpoint: 取消与期限检查点。

        Returns:
            新的流式文本保护步骤。
        """
        ...


class PublicRequestProtection(Protocol):
    """可选的模型请求扫描能力：请求随历史增长，节点数只受累计字节上限约束。

    `protect_request_json`在保护对象有这个方法时使用它，否则退回`assert_public_json`。
    """

    def assert_public_request(self, value: JsonValue, *, checkpoint: Callable[[], None]) -> None:
        """检查一份发往模型的请求可以公开；与`assert_public_json`相比只放宽节点数预算。

        Args:
            value: 发往模型的请求JSON。
            checkpoint: 取消与期限检查点。
        """
        ...


async def _protect[T](check: Callable[[Callable[[], None]], T], cancel: CancelToken) -> T:
    """在统一的期限、取消与错误边界内运行一次同步检查`check`，返回它的结果。

    交给`check`的检查点同时观察三件事：Turn取消（`cancel`）、本次期限和父Task取消。扫描是同步的，
    期间不让出事件循环，所以前后各让出一次，使已经排队的取消能够送达。

    流程：
    1. 让出一次事件循环，交付已排队的父取消；之后才开始计时（期限 = 现在 +
       `PUBLIC_PROTECTION_TIMEOUT_SECONDS`）；
    2. 调用检查点，运行`check`，再调用一次检查点；
    3. 再让出一次事件循环，只检查取消（不检查期限），然后返回结果；
    4. 任何失败按下面的规则转换：实现抛出的`TimeoutError`不代表本期限耗尽，归为
       `public_output_protection_failed`；`KernelError`按映射表换成公开错误码，表外的归为
       `public_output_protection_failed`；其他`Exception`同样归为`public_output_protection_failed`。

    Args:
        check: 同步检查函数，参数是检查点。
        cancel: 当前Turn的取消令牌。

    Returns:
        `check`的返回值。

    Raises:
        TurnCancelled: `cancel`已置位，原样传播。
        asyncio.CancelledError: 父Task被取消，原样传播。
        KernelError: 其余任何失败；错误码只取模块说明列出的那几个。
    """
    # 先交付已有父取消。调度等待不是同步扫描工作，不能消耗尚未开始的扫描期限。
    await asyncio.sleep(0)
    deadline = monotonic() + PUBLIC_PROTECTION_TIMEOUT_SECONDS

    def check_budget() -> None:
        """检查Turn取消与本次期限；超过期限时抛出`public_output_timeout`。"""
        cancel.checkpoint()
        if monotonic() >= deadline:
            raise KernelError("public_output_timeout", "公开结果保护超时")

    checkpoint = parent_cancel_checkpointer(check_budget)
    cancel_checkpoint = parent_cancel_checkpointer(cancel.checkpoint)
    try:
        checkpoint()
        result = check(checkpoint)
        checkpoint()
        # 扫描完成后仍交付其间排队的取消，但其他Task占用的时间不算扫描超限。
        await asyncio.sleep(0)
        cancel_checkpoint()
        return result
    except TurnCancelled:
        raise
    except TimeoutError:
        # 同步扫描的时限由前后检查点核对；端口自报TimeoutError不证明本期限耗尽。
        raise KernelError("public_output_protection_failed", "公开结果未通过保护校验") from None
    except KernelError as error:
        code = {
            "trusted_action_secret_leak": "public_output_secret_leak",
            "trusted_action_secret_unavailable": "public_output_secret_unavailable",
            "trusted_action_output_limit": "public_output_limit",
            "public_output_timeout": "public_output_timeout",
            "public_output_binary_capability_missing": "public_output_binary_capability_missing",
            "public_output_stream_capability_missing": "public_output_stream_capability_missing",
        }.get(error.code, "public_output_protection_failed")
        raise KernelError(code, "公开结果未通过保护校验") from None
    except Exception:
        raise KernelError("public_output_protection_failed", "公开结果未通过保护校验") from None


async def protect_json(
    protection: PublicOutputProtection | None, value: JsonValue, cancel: CancelToken
) -> None:
    """检查一份JSON值可以公开；`protection`为None时不检查。

    Args:
        protection: 公开保护对象；为`None`时直接返回。
        value: 待检查的JSON值。
        cancel: 当前Turn的取消令牌；检查期间置位时抛出`TurnCancelled`。

    Raises:
        TurnCancelled: 检查期间Turn被取消。
        KernelError: 检查未通过或没有做完，错误码见模块说明。
    """
    if protection is not None:
        await _protect(
            lambda checkpoint: protection.assert_public_json(value, checkpoint=checkpoint), cancel
        )


async def protect_request_json(
    protection: PublicOutputProtection | None, value: JsonValue, cancel: CancelToken
) -> None:
    """检查一份发往模型的请求可以公开；`protection`为None时不检查。

    保护对象实现了`PublicRequestProtection`时使用请求预算（请求随历史增长，节点数更多）；
    没有该能力的宿主沿用`assert_public_json`的预算，只会更严格而不会放宽。

    Args:
        protection: 公开保护对象；为`None`时直接返回。
        value: 发往模型的请求JSON。
        cancel: 当前Turn的取消令牌；检查期间置位时抛出`TurnCancelled`。

    Raises:
        TurnCancelled: 检查期间Turn被取消。
        KernelError: 检查未通过或没有做完，错误码见模块说明。
    """
    if protection is None:
        return

    def check(checkpoint: Callable[[], None]) -> None:
        method = getattr(protection, "assert_public_request", None)
        if callable(method):
            method(value, checkpoint=checkpoint)
        else:
            protection.assert_public_json(value, checkpoint=checkpoint)

    await _protect(check, cancel)


async def protect_jsonl(
    protection: PublicOutputProtection | None, body: bytes, cancel: CancelToken
) -> None:
    """检查一段完整的JSONL原字节（协议帧或Artifact正文）可以公开；`protection`为None时不检查。

    Args:
        protection: 公开保护对象；为`None`时直接返回。
        body: 完整的JSONL原字节。
        cancel: 当前Turn的取消令牌；检查期间置位时抛出`TurnCancelled`。

    Raises:
        TurnCancelled: 检查期间Turn被取消。
        KernelError: 检查未通过或没有做完，错误码见模块说明。
    """
    if protection is not None:
        await _protect(
            lambda checkpoint: protection.assert_public_jsonl(body, checkpoint=checkpoint), cancel
        )


async def protect_binary_jsonl(
    protection: PublicOutputProtection | None,
    body: bytes,
    decoder: BinaryStreamDecoder,
    cancel: CancelToken,
) -> None:
    """检查承载二进制流的JSONL（进程输出类Artifact）可以公开：原JSONL与解出的各个流都要检查。

    保护对象必须实现`PublicBinaryOutputProtection`；缺少该能力时以
    `public_output_binary_capability_missing`拒绝，不静默降级为只扫描JSON文本。
    `protection`为None时不检查。

    Args:
        protection: 公开保护对象；为`None`时直接返回。
        body: 完整的JSONL原字节。
        decoder: 从原字节解出二进制流的函数。
        cancel: 当前Turn的取消令牌；检查期间置位时抛出`TurnCancelled`。

    Raises:
        TurnCancelled: 检查期间Turn被取消。
        KernelError: 检查未通过、没有做完或缺少能力，错误码见模块说明。
    """
    if protection is not None:

        def check(checkpoint: Callable[[], None]) -> None:
            method = getattr(protection, "assert_public_binary_jsonl", None)
            if not callable(method):
                raise KernelError(
                    "public_output_binary_capability_missing", "公开结果缺少二进制保护能力"
                )
            method(body, decoder, checkpoint=checkpoint)

        await _protect(check, cancel)


async def begin_text_step(
    protection: PublicOutputProtection | None, cancel: CancelToken
) -> PublicTextStep | None:
    """为一个模型步骤开启流式文本保护；`protection`为None时返回None，表示不保护。

    返回的步骤归调用方所有，必须用`close_text_step`关闭。创建过程中的任何失败都会先关闭已经
    得到的步骤，再抛出。

    Args:
        protection: 公开保护对象；为`None`时返回`None`。
        cancel: 当前Turn的取消令牌；检查期间置位时抛出`TurnCancelled`。

    Returns:
        新的流式文本保护步骤；`protection`为`None`时为`None`。

    Raises:
        TurnCancelled: Turn被取消。
        KernelError: 保护对象没有流式能力，或它返回的步骤缺少`feed`、`finish`、`close`
            （`public_output_stream_capability_missing`）；其余失败的错误码见模块说明。
    """
    if protection is None:
        return None

    step: PublicTextStep | None = None

    def begin(checkpoint: Callable[[], None]) -> PublicTextStep:
        nonlocal step
        factory = getattr(protection, "begin_public_text_step", None)
        if not callable(factory):
            raise KernelError("public_output_stream_capability_missing", "公开文本缺少流式保护能力")
        step = cast(PublicTextStep, factory(checkpoint=checkpoint))
        if not all(callable(getattr(step, name, None)) for name in ("feed", "finish", "close")):
            raise KernelError("public_output_stream_capability_missing", "公开文本缺少流式保护能力")
        return step

    try:
        return await _protect(begin, cancel)
    except BaseException:
        close_text_step(step, failed=True)
        raise


async def protect_text(
    step: PublicTextStep | None, content_id: str, text: str | None, cancel: CancelToken
) -> str:
    """把一段流式文本交给保护步骤，返回此刻可以安全公开的原文前缀。

    返回值可能比输入短，甚至是空串：步骤会保留末尾一段，直到确认它不是某个受保护值的开头。
    每次调用有独立的期限；整个步骤累计的工作量预算由步骤自己维护。

    Args:
        step: `begin_text_step`返回的步骤；None表示未开启保护，此时原样返回`text`。
        content_id: 文本块的标识；同一步骤里的不同文本块各自保留尾部。
        text: 要追加的增量；None表示结束该文本块并取回保留的尾部。
        cancel: 当前Turn的取消令牌。

    Returns:
        此刻可以安全公开的原文；`step`为`None`时是`text`本身（`text`为`None`时是空串）。

    Raises:
        TurnCancelled: Turn被取消。
        KernelError: 检查未通过或没有做完，错误码见模块说明；步骤返回的不是字符串时是
            `public_output_protection_failed`。
    """
    if step is None:
        return text or ""

    def check(checkpoint: Callable[[], None]) -> str:
        result = (
            step.finish(content_id, checkpoint=checkpoint)
            if text is None
            else step.feed(content_id, text, checkpoint=checkpoint)
        )
        if type(result) is not str:
            raise KernelError("public_output_protection_failed", "公开文本保护返回类型无效")
        return result

    return await _protect(check, cancel)


def close_text_step(step: PublicTextStep | None, *, failed: bool) -> None:
    """关闭流式文本保护步骤，释放它保留的内容；`step`为None时什么也不做。

    Args:
        step: `begin_text_step`返回的步骤。
        failed: 调用方是否正在处理另一个失败或取消。为True时关闭过程中的异常被吞掉，以免掩盖
            原来的原因；为False时转为`KernelError("public_output_protection_failed")`，不带
            实现的错误细节。
    """
    if step is not None:
        try:
            step.close()
        except Exception:
            if not failed:
                raise KernelError(
                    "public_output_protection_failed", "公开文本保护关闭失败"
                ) from None
