---
doc_type: deployment-design
status: current
version: 3
code_revision: 829fb0dcbd03f87f0349fd76227b4f5e0912c442
owners:
  - core
modules:
  - coding
  - product_config
related_adrs:
  - docs/adr/0127-host-stdio-mcp-with-per-server-trust.md
  - docs/adr/0214-agent-core-is-dcode-on-the-agentweft-runtime.md
related_tests:
  - tests/product_runtime/test_server.py
  - tests/coding/test_mcp.py
  - tests/product_ui/test_mcp_notice.py
supersedes: []
---

# 使用 MCP

MCP Server 是给 Agent 提供额外工具的小程序，例如操作 GitHub、查询数据库。Harnessix 在你的电脑上直接启动它，经标准输入输出与它通信。

**先读这一句：** 添加一个 MCP Server，等于以你本人的权限在本机运行一个第三方程序。它能读写你能访问的文件、访问网络。只添加来源可信的 Server。

## 配置

在 `~/.harnessix/mcp.json` 里声明。Claude Desktop、Claude Code、Cursor 的 MCP 配置可以原样复制过来；Cline 的写法要先删掉 `disabled`、`autoApprove`、`timeout` 等多出的字段，VS Code 的写法要把最外层的 `servers` 改成 `mcpServers`。每个 Server 只认 `command`、`args`、`env`、`type` 四个字段，多出别的字段时 `mcp list` 显示它不可用：

```json
{
  "mcpServers": {
    "my-server": {
      "command": "npx",
      "args": ["-y", "<包名>@<固定版本>"],
      "env": { "API_TOKEN": "${MY_TOKEN}" }
    }
  }
}
```

- `command` 写命令名或绝对路径，不支持相对路径。
- `env` 里的 `${NAME}` 在会话启动时从你的环境变量读取，不会写进任何文件。Key 请这样传入，不要把明文写在配置里。
- Server 进程只拿到少数环境变量：`PATH`、`HOME`、`USER` 等基本变量（Windows 上还有 `TEMP`、`APPDATA` 等），语言与临时目录变量（`LANG`、`LANGUAGE`、`LC_ALL`、`LC_CTYPE`、`TMPDIR`），代理变量（`HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY`，大小写两种写法），以及你在 `env` 里写的变量。终端里能用的代理，Server 里也能用；代理地址里的用户名和密码会从工具结果里抹去。模型的 API Key 和其他变量都不会传过去，Server 需要的其他变量请写在 `env` 里。
- `npx`、`uvx` 会在启动时下载包。请像上例一样在参数里固定版本，否则包更新后运行的就是另一份代码。所需的变量名以各 Server 的说明为准。

请先运行一次 `harnessix code configure`，再创建这个文件。

`command` 与 `args` 中也可以写 `${NAME}`，同样在启动时替换。每个字段的取值规则、文件不合规时的问题码，以及信任记录文件
`~/.harnessix/mcp-trust.json` 的格式，见[配置参考](configuration.md)第 13、14 节。

## 信任

配置里的 Server 默认不会启动，需要逐个信任：

```bash
harnessix mcp list               # 查看每个 Server 的状态
harnessix mcp trust my-server    # 显示命令、参数和环境变量名，然后记录信任
harnessix mcp untrust my-server  # 撤销
```

信任绑定当时的定义：命令、参数、环境变量名和值的摘要，以及命令文件本身。其中任何一项变化，`mcp list` 会显示“定义已变化”，需要重新信任。

命令是解释器时（例如 `python server.py`、`node index.js`），信任绑定的是解释器和参数的文字，不包括 `server.py` 这类脚本文件的内容：脚本改了，`mcp list` 仍显示“已信任”，下次会话照常运行改过的脚本。这种写法只用于你自己能控制改动的脚本。`npx`、`uvx` 下载的包也不在信任范围内，所以要固定版本。

## 使用

- 已信任的 Server 在每次会话开始时一起启动，会话结束时退出。每个 Server 最多等 120 秒。某个 Server 启动失败不影响会话，只是没有它的工具；界面底部会提示哪个 Server 没有启动（例如“MCP github 没有启动（F1）”），按 F1 看原因和处理办法。
- 工具的名称是 `<Server 名称>_<工具名>`，例如 `github_create_issue`。
- MCP 工具的参数定义不会一开始就全部发给模型：模型先用 `search_tools` 按需要查找，找到后再调用，对话记录里显示“查找 MCP 工具：…”。所以接了工具很多的 Server 也不会占满上下文，代价是每次用到新工具要多走一步。模型没有想到去找时，直接告诉它工具名或 Server 名称即可。
- 每次调用 MCP 工具都要你批准，Server 自称“只读”也一样。审批时显示的是实际要调用的工具和参数。选“批准并在本会话允许相同操作”后，本会话里只有工具和参数都完全相同的调用会自动通过。
- `harnessix exec` 不会自动批准 MCP 调用，任何 `--approval-mode` 都一样。在终端里直接运行时，它在命令行列出要调用的工具和参数，等你输入 `y` 批准；在脚本或 CI 里运行（标准输入不是终端）时，遇到 MCP 调用会取消本轮，以退出码 2 结束。
- Harnessix 把每个 MCP 工具都当作可能有副作用。调用发出后，如果你取消了本轮，或 Harnessix 中途退出，结果按“未知”处理：对话里显示“结果无法确认，这次操作可能已经执行”，Harnessix 不会自动重做。它的效果在工作区之外，`git status` 看不到，请到对应的服务里核对，再告诉 Agent 当前情况。
- 工具返回错误（例如参数不对、文件不存在）或中途断开连接时，错误内容交给 Agent，本轮继续，对话里显示“失败：MCP 工具返回了错误：<错误文字>”，Agent 通常会改参数再试。Server 可能做了一部分才报错，所以 Agent 原样重试同一个调用时，即使你之前选了“本会话允许”，也要再批准一次。
- `env` 里引用的密钥和带用户名密码的代理地址会从工具结果里抹去，再交给模型和写入记录。

## 不支持

仓库内的 MCP 配置、远端（HTTP）MCP、MCP 的 resources、prompts 和 sampling 暂不支持。

## 常见问题

| 现象 | 处理 |
|---|---|
| `mcp list` 显示“找不到命令” | 确认命令在 `PATH` 里，或改用绝对路径 |
| 显示“环境变量 X 未设置” | 在启动 Harnessix 的终端里设置该变量 |
| 显示“定义已变化，需重新信任” | 核对改动后运行 `harnessix mcp trust <名称>` |
| 第一次打开时某个 Server 没起来，再开一次正常 | `npx`、`uvx` 第一次运行要先下载包。每个 Server 最多等 120 秒；网络很慢时可以先在终端里单独运行一次那条命令，让它下载好 |
| 界面底部提示“MCP X 没有启动” | 按 F1 看原因。常见的是第一次运行 `npx`、`uvx` 要下载包、需要代理、命令报错退出；在终端里单独运行那条命令可以看到具体报错 |
| 对话里显示“MCP 工具返回了错误” | Server 报告了错误，错误内容已交给 Agent，它通常会改参数再试。原样重试要你再批准一次，因为 Server 可能做了一部分才报错；批准前可以先到对应的服务里看一下 |
| 会话里没有出现 MCP 工具 | 先看界面底部有没有“MCP X 没有启动”的提示，有就按 F1 看原因：Server 手动运行正常，也可能因为需要代理或启动超时而没有启用。没有提示时，运行 `harnessix code doctor` 查看配置、命令和信任状态（doctor 不会试运行 Server） |
| 模型说没有某个 MCP 工具 | MCP 工具要先查找才能调用。直接告诉模型 Server 名称或工具名，让它先查找；对话记录里出现“查找 MCP 工具：…”之后就能调用 |
