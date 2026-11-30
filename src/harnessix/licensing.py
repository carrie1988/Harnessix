"""输出项目许可证与商业授权边界。"""

from __future__ import annotations

# 社区版许可证的SPDX表达式。
LICENSE_EXPRESSION = "AGPL-3.0-only"
# 版权声明原文，原样输出。
COPYRIGHT_NOTICE = "Copyright © 2026 Zhang Jinhui"
# 源代码仓库地址，在许可说明里告诉用户到哪里取得源代码。
SOURCE_URL = "https://github.com/carrie1988/Harnessix"
# 商业许可说明文档的地址，位于源代码仓库主分支。
COMMERCIAL_LICENSE_URL = f"{SOURCE_URL}/blob/main/COMMERCIAL_LICENSE.md"


def render_license_notice() -> str:
    """返回`harnessix license`输出的文本：产品名、版权声明、社区许可证、源代码与商业许可地址。

    Returns:
        五行文本，以换行连接，末尾没有换行符。
    """
    return "\n".join(
        (
            "Harnessix Code",
            COPYRIGHT_NOTICE,
            f"社区许可证：{LICENSE_EXPRESSION}",
            f"源代码：{SOURCE_URL}",
            f"商业许可：{COMMERCIAL_LICENSE_URL}",
        )
    )
