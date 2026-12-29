"""全部测试共享的收集规则与临时目录约定。"""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
from pathlib import Path

# 测试不能读写真实的用户目录。dcode 在导入时确定数据的位置，因此必须最先设置。目录名要短：
# 数据库的套接字位于其中，路径长度有上限。
# 只读的 uv 缓存除外：离线构建发行物的测试要用其中的构建依赖。
if os.name == "posix":
    os.environ.setdefault("UV_CACHE_DIR", str(Path.home() / ".cache" / "uv"))
_HOME = tempfile.TemporaryDirectory(prefix="hx-", dir="/tmp" if os.name == "posix" else None)
# Windows 用后一个变量确定用户目录。
os.environ["HOME"] = os.environ["USERPROFILE"] = _HOME.name

import pytest  # noqa: E402

_UUID_TEXT = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


_MAX_ID_CHARS = 200

if os.name == "nt":
    # 评测在 Linux 容器中运行，这些工具只用于 Linux 与 macOS。
    collect_ignore = ["evalkit", "integrations"]

    def pytest_asyncio_loop_factories(item: pytest.Item) -> dict[str, object]:
        """与产品一致：使用数据库的一方用 Selector 循环，启动服务进程的一方用默认循环。"""
        hosting = "postgres" in item.fixturenames or item.get_closest_marker("embedded_database")
        return {"loop": asyncio.SelectorEventLoop if hosting else asyncio.new_event_loop}


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "embedded_database: 测试进程自己启动产品的数据库")


def pytest_make_parametrize_id(config: pytest.Config, val: object, argname: str) -> str | None:
    """UUID文本与超长文本参数用固定ID；参数值不变。

    - 部分用例在参数里现生成uuid4；pytest-xdist要求每个worker进程收集到完全相同的用例ID，
      否则整轮拒绝运行。
    - pytest把用例ID写入环境变量PYTEST_CURRENT_TEST，Windows的环境变量上限是32767字符；
      边界用例的参数常有几万到几百万字符，直接当ID会让用例在setup阶段报错。
    """

    if isinstance(val, str) and _UUID_TEXT.fullmatch(val):
        return "uuid"
    if isinstance(val, str | bytes) and len(val) > _MAX_ID_CHARS:
        return f"{argname}-{len(val)}-{'bytes' if isinstance(val, bytes) else 'chars'}"
    return None
