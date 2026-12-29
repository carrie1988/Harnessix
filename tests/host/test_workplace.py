"""由执行配置得出本机环境：代理端口与解释命令的程序。"""

import subprocess
import sys

import pytest

from harnessix.host import workplace

_SETTINGS = """<dictionary> {
  HTTPEnable : 1
  HTTPPort : 7890
  HTTPProxy : 127.0.0.1
  HTTPSEnable : 1
  HTTPSPort : 8443
  HTTPSProxy : 10.0.0.1
  SOCKSEnable : 0
  SOCKSPort : 7891
  SOCKSProxy : 127.0.0.1
}
"""


@pytest.fixture(autouse=True)
def no_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    """去掉本机环境中的代理设置。"""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setattr(workplace, "_system_proxies", list)


@pytest.mark.parametrize(
    ("address", "ports"),
    [
        ("http://127.0.0.1:7890", (7890,)),
        ("localhost:7890", (7890,)),
        ("socks5h://[::1]", (1080,)),
        ("http://10.0.0.1:7890", ()),
        ("http://127.0.0.1:not-a-port", ()),
        ("", ()),
    ],
)
def test_only_proxies_on_this_machine_are_blocked(
    monkeypatch: pytest.MonkeyPatch, address: str, ports: tuple[int, ...]
) -> None:
    monkeypatch.setenv("https_proxy", address)
    monkeypatch.setenv("NO_PROXY", "http://127.0.0.1:9999")
    assert workplace._proxy_ports() == ports


@pytest.mark.skipif(sys.platform != "darwin", reason="只有 macOS 有系统代理设置")
def test_proxies_in_the_system_settings_are_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()
    done = subprocess.CompletedProcess([], 0, stdout=_SETTINGS)
    monkeypatch.setattr(subprocess, "run", lambda *_, **__: done)
    assert workplace._system_proxies() == ["http://127.0.0.1:7890", "http://10.0.0.1:8443"]
