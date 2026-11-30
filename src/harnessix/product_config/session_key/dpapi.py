"""Windows当前用户非交互DPAPI；认证失败不降级，OS输出释放前清零。"""

from __future__ import annotations

import ctypes
import os
from typing import Any

from harnessix.product_config.session_key.codec import MAX_KEY_FILE_BYTES, unavailable


class _Blob(ctypes.Structure):
    """Win32的`DATA_BLOB`：字节数与数据指针。"""

    # ctypes结构布局：`size`是数据的字节数（32 位无符号），`data`是数据指针。
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _api() -> tuple[Any, Any]:
    """加载`crypt32`与`kernel32`并声明所用函数的签名；非Windows平台直接拒绝。

    Returns:
        二元组：`crypt32`库句柄（已声明`CryptProtectData`与`CryptUnprotectData`），`kernel32`
        库句柄（已声明`LocalFree`）。

    Raises:
        KernelError: `publication_key_unavailable`，当前不是Windows。
    """
    if os.name != "nt":
        raise unavailable()
    crypt = ctypes.__dict__["WinDLL"]("crypt32", use_last_error=True)
    kernel = ctypes.__dict__["WinDLL"]("kernel32", use_last_error=True)
    pointer = ctypes.c_void_p
    for name in ("CryptProtectData", "CryptUnprotectData"):
        function = getattr(crypt, name)
        function.argtypes = [
            ctypes.POINTER(_Blob),
            pointer,
            ctypes.POINTER(_Blob),
            pointer,
            pointer,
            ctypes.c_uint32,
            ctypes.POINTER(_Blob),
        ]
        function.restype = ctypes.c_int
    kernel.LocalFree.argtypes = [pointer]
    kernel.LocalFree.restype = pointer
    return crypt, kernel


def transform(body: bytes, *, unprotect: bool) -> bytes:
    """固定应用用途熵不是额外Secret；只使用用户作用域与UI_FORBIDDEN。

    用DPAPI保护（`unprotect=False`）或解除保护（`unprotect=True`）一段字节。输入的工作副本
    和系统返回的缓冲区在函数返回前清零；返回值是不可变`bytes`，无法清零，由调用方尽快丢弃。

    Args:
        body: 待处理的字节，长度1到`MAX_KEY_FILE_BYTES`。
        unprotect: 方向。

    Returns:
        保护后的密文，或解除保护后的原文。

    Raises:
        KernelError: `publication_key_unavailable`，输入不合法、不在Windows上，或系统调用
            失败（例如密文无法解除保护）。失败后不换用其他身份或明文重试。
    """
    if type(body) is not bytes or not 1 <= len(body) <= MAX_KEY_FILE_BYTES:
        raise unavailable()
    crypt, kernel = _api()
    buffer = ctypes.create_string_buffer(body, len(body))
    entropy = ctypes.create_string_buffer(b"harnessix.session-key/v1\x00")
    source = _Blob(len(body), ctypes.cast(buffer, ctypes.c_void_p))
    extra = _Blob(len(entropy) - 1, ctypes.cast(entropy, ctypes.c_void_p))
    result = _Blob()
    try:
        function = crypt.CryptUnprotectData if unprotect else crypt.CryptProtectData
        # 不使用LOCAL_MACHINE，不提供PromptStruct，也不为失败重试其他身份或明文。
        # 标志`0x4`是`CRYPTPROTECT_UI_FORBIDDEN`：需要界面交互时直接失败，不弹窗。
        if not function(
            ctypes.byref(source), None, ctypes.byref(extra), None, None, 0x4, ctypes.byref(result)
        ):
            raise unavailable()
        if not result.data or not 1 <= result.size <= MAX_KEY_FILE_BYTES:
            raise unavailable()
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(ctypes.addressof(buffer), 0, len(buffer))
        if result.data:
            if result.size <= MAX_KEY_FILE_BYTES:
                ctypes.memset(result.data, 0, result.size)
            kernel.LocalFree(result.data)
