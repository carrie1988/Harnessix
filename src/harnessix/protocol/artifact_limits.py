"""客户端为审批读取完整差异时的界限。"""

from typing import Final

# 每页请求的记录数，单位为行。
ARTIFACT_PAGE_LIMIT: Final = 200
# 最多读取的页数，仍未读完时放弃。
MAX_ARTIFACT_PAGES: Final = 50
# 读完全部内容的期限，单位为秒。
ARTIFACT_READ_TIMEOUT_SECONDS: Final = 5.0
