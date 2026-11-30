"""独立Session密钥闭合二进制格式；不借用Provider凭据或公开配置正文。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from harnessix.domain.errors import KernelError

# 载荷（69字节）：PAYLOAD_MAGIC(5) + store_id(16) + key_id(16) + 密钥(32)。
PAYLOAD_MAGIC = b"HXSK\x01"
# POSIX密钥文件：POSIX_MAGIC + 载荷原文；保密依靠私有目录与0600权限。
POSIX_MAGIC = b"HXKP\x01"
# Windows密钥文件：WINDOWS_MAGIC + 4字节小端长度 + 经DPAPI保护的载荷。
WINDOWS_MAGIC = b"HXKW\x01"
# 密钥文件与DPAPI输入输出的字节上限；读取时超过即拒绝。
MAX_KEY_FILE_BYTES = 8192


def unavailable() -> KernelError:
    """构造密钥不可用的统一错误（`publication_key_unavailable`）。

    缺失、权限不符、格式错误、解密失败都用这一个错误，消息固定，不说明具体原因。
    """
    return KernelError("publication_key_unavailable", "Session独立持久密钥不可用")


@dataclass(slots=True)
class OwnedSessionKey:
    """自有可变Key副本；清零不承诺擦除OS、Codec及调用方的所有副本。"""

    store_id: UUID
    key_id: UUID
    key: bytearray = field(repr=False)

    def close(self) -> None:
        """把密钥原地改写为全零；可重复调用。"""
        self.key[:] = b"\0" * len(self.key)


def create_payload() -> bytes:
    """生成一份新的载荷：随机的`store_id`、`key_id`和32字节密钥（取自`os.urandom`）。

    返回的是不可变`bytes`，无法清零；调用方应尽快写入密钥文件并丢弃引用。
    """
    return PAYLOAD_MAGIC + uuid4().bytes + uuid4().bytes + os.urandom(32)


def decode_payload(body: bytes) -> OwnedSessionKey:
    """把载荷解析成`OwnedSessionKey`；返回值归调用方所有，用完必须`close()`。

    Raises:
        KernelError: `publication_key_unavailable`，长度或魔数不符。
    """
    if type(body) is not bytes or len(body) != 69 or not body.startswith(PAYLOAD_MAGIC):
        raise unavailable()
    return OwnedSessionKey(UUID(bytes=body[5:21]), UUID(bytes=body[21:37]), bytearray(body[37:]))
