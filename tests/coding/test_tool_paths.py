"""文件工具不接受盘符开头的路径，交给它之前换一种写法，之后能换回来。"""

import ntpath
from pathlib import PurePosixPath, PureWindowsPath

import pytest
from deepagents.backends.utils import validate_path

from harnessix.coding.tool_paths import from_tool_path, to_tool_path

_WORKSPACE = PureWindowsPath("C:\\Users\\me\\my work")


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("src/a.py", "C:\\Users\\me\\my work\\src\\a.py"),
        ("src\\a.py", "C:\\Users\\me\\my work\\src\\a.py"),
        ("D:\\other\\a.py", "D:\\other\\a.py"),
        ("/D:/other/a.py", "D:\\other\\a.py"),
        ("/Users/me/a.py", "C:\\Users\\me\\a.py"),
        ("\\\\server\\share\\a.py", "\\\\server\\share\\a.py"),
    ],
)
def test_windows_paths_survive_the_file_tools(
    monkeypatch: pytest.MonkeyPatch, given: str, expected: str
) -> None:
    monkeypatch.setattr("deepagents.backends.utils.os.path", ntpath)
    accepted = validate_path(to_tool_path(_WORKSPACE / from_tool_path(given)))
    assert PureWindowsPath(from_tool_path(accepted)) == PureWindowsPath(expected)


def test_other_systems_are_unaffected() -> None:
    path = PurePosixPath("/home/me/C:/a.py")
    assert from_tool_path(to_tool_path(path)) == str(path)
