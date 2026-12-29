"""编程 Agent：提示词、工具与模型循环使用 dcode，本包只补充审批、记录与执行边界。

dcode 在导入时就读取环境变量并确定数据目录，因此必须先于它设置，并放在本包的最前面。
"""

import os
from pathlib import Path

import langsmith

# 用户数据目录。放在 Harnessix 自己的目录下，不与用户单独安装的 dcode 混用。
HOME = Path.home() / ".harnessix" / "dcode"

# 等待一个 MCP 服务启动的最长时间。`npx`、`uvx` 第一次运行要先下载包，dcode 默认的 30 秒往往不够。
MCP_STARTUP_SECONDS = 120

os.environ["DEEPAGENTS_HOME"] = str(HOME)
# 不把工作区的 `.env` 读入本进程：其中可能有凭据，也可能改变本进程的行为。
os.environ["DEEPAGENTS_CODE_READ_PROJECT_DOTENV"] = "0"
# 不在后台联网更新价格表。
os.environ["DEEPAGENTS_CODE_PRICES_AUTO_UPDATE"] = "0"
# dcode 为自己的界面保存每一轮的系统指令，本应用用不到，不写入磁盘。
os.environ["DEEPAGENTS_CODE_SERVER_DB_PATH"] = ":memory:"
os.environ["DEEPAGENTS_CODE_MCP_STARTUP_TIMEOUT"] = str(MCP_STARTUP_SECONDS)
# 用户为自己的项目打开 LangSmith 时，不能把这里的对话与代码也发送过去。
langsmith.configure(enabled=False)
