"""自动给模型的提示的固定开头。提示是英文，写给模型；界面按开头决定要不要向用户交代。"""

from __future__ import annotations

from typing import Final

# 全部提示的开头。
HOST_NOTICE: Final = "[Harnessix host notice] "
# 模型没有做完就停下时，请它继续的提示的开头。
STOPPED_EARLY: Final = f"{HOST_NOTICE}Your last response"
