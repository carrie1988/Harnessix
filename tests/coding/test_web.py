"""联网工具不能访问本机与内网，网址可能来自网页或仓库中的恶意内容。"""

import json

import pytest

from harnessix.coding.tools import web_tools


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/",
        "http://10.0.0.8/",
        "http://192.168.1.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        # 不同的解析方式会得出不同的主机。
        "http://127.0.0.1\\@example.com/",
        "file:///etc/passwd",
    ],
)
async def test_private_addresses_are_refused(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("不应发出请求")

    monkeypatch.setattr("requests.Session.send", refuse)
    (fetch, *_) = web_tools()
    done = await fetch.ainvoke(
        {"type": "tool_call", "id": "1", "name": fetch.name, "args": {"url": url}}
    )
    assert json.loads(done.content)["error"].startswith("Fetch URL error")
