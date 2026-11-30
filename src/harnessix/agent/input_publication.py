"""用户可控持久输入的纯保护边界；复用同一原材料，保持输入错误命名空间。"""

from __future__ import annotations

from pydantic import JsonValue

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.publication import PublicOutputProtection, protect_json

# 公开保护的输出侧错误码到输入侧错误码的映射。用户输入与公开输出复用同一保护实现，
# 但拒绝用户输入时报告`public_input_*`，调用方据此区分“用户提交的内容被拒绝”与
# “宿主要发出的内容被拒绝”。不在表中的输出侧错误码一律映射为`public_input_protection_failed`。
# `app_server/frame_publication.py`用本表的值集合判断协议入站错误码是否原样回报。
INPUT_FAILURE_CODES = {
    "public_output_secret_leak": "public_input_secret_leak",
    "public_output_secret_unavailable": "public_input_secret_unavailable",
    "public_output_limit": "public_input_limit",
    "public_output_timeout": "public_input_timeout",
    "public_output_protection_failed": "public_input_protection_failed",
}


async def protect_input(
    protection: PublicOutputProtection | None, value: JsonValue, cancel: CancelToken
) -> None:
    """检查一份用户可控的输入可以公开，未通过时以输入侧错误码拒绝。

    本函数不替换原输入，也不改写输入的身份；调用方必须在写入Claim、开启Session事务或产生
    审批副作用之前调用，保证被拒绝的输入不会留下任何持久事实。

    流程：
    1. 调用`protect_json`检查`value`；`protection`为None时不检查，直接返回；
    2. 检查抛出`KernelError`时，按`INPUT_FAILURE_CODES`换成输入侧错误码重新抛出，
       不保留原异常链（`from None`），避免输出侧的错误细节随输入错误外传。

    Args:
        protection: 宿主注入的公开保护对象；为None表示宿主未配置保护，输入不做检查。
        value: 要检查的用户输入，已解析为JSON值（例如`{"answer": ...}`或整条协议消息）。
        cancel: 检查期间观察的取消令牌；`AgentRuntime.validate_public_input`每次传入新建的
            令牌，使入站检查不受其他活跃Turn取消的影响。

    Raises:
        KernelError: 检查未通过或没有做完，错误码是`INPUT_FAILURE_CODES`中的输入侧错误码；
            输出侧错误码不在表中时为`public_input_protection_failed`。
        TurnCancelled: `cancel`在检查期间被置位，由`protect_json`原样传出。
    """
    try:
        await protect_json(protection, value, cancel)
    except KernelError as error:
        code = INPUT_FAILURE_CODES.get(error.code, "public_input_protection_failed")
        raise KernelError(code, "输入未通过公开数据保护校验") from None
