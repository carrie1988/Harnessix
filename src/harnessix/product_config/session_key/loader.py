"""按真实宿主选择密钥后端；错误、未知平台和失效均不得降级明文。"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from harnessix.product_config.session_key.codec import OwnedSessionKey, decode_payload, unavailable


def load_session_key(root: Path, *, fault: Callable[[str], None] | None = None) -> OwnedSessionKey:
    """读取状态目录`root`的Session密钥；目录里还没有任何Session库时首次创建它。

    同步阻塞（文件IO与文件锁），在事件循环里应放到线程中调用。创建与读取都在
    `session-auth/.lock`的独占锁内进行，锁被占用时不等待。已有Session库却没有密钥时拒绝，
    不生成替代的身份。

    Args:
        root: 产品状态目录，必须已存在；POSIX上还必须属于当前用户且权限为0700。
        fault: 故障注入钩子，在创建与发布的各个步骤后以步骤名调用；仅测试使用。

    Returns:
        归调用方所有的密钥；用完必须`close()`清零。

    Raises:
        KernelError: `publication_key_unavailable`，密钥缺失、目录或文件的权限与身份不符、
            内容无效，或平台不受支持；`publication_key_busy`，另一个进程正在初始化密钥。
    """
    trigger = fault or (lambda _: None)
    try:
        if os.name == "posix":
            from harnessix.product_config.session_key.posix import load_posix_key

            body = load_posix_key(root, trigger)
        elif os.name == "nt":
            from harnessix.product_config.session_key.windows import load_windows_key

            body = load_windows_key(root, trigger)
        else:
            raise unavailable()
    except OSError:
        raise unavailable() from None
    return decode_payload(body)
