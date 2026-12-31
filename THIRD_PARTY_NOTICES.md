# 第三方依赖与通知

Harnessix Code依赖第三方开源组件。各组件仍由各自权利人所有，并适用其自己的许可证；Harnessix Code的`AGPL-3.0-only`不会替换第三方许可证。

## 直接运行依赖

| 组件 | 主要用途 | 上游许可证 | 上游项目 |
|---|---|---|---|
| AgentWeft | 运行底座：可恢复任务、审批、观测与编程Agent | Apache-2.0 | [carrie1988/wenyu-ai](https://github.com/carrie1988/wenyu-ai) |
| pixeltable-pgserver | 本机数据库，随包自带PostgreSQL可执行文件（PostgreSQL License） | Apache-2.0 | [pixeltable/pixeltable-pgserver](https://github.com/pixeltable/pixeltable-pgserver) |
| psutil | 结束超时命令启动的全部进程 | BSD-3-Clause | [giampaolo/psutil](https://github.com/giampaolo/psutil) |
| Pydantic | 数据模型与校验 | MIT | [pydantic/pydantic](https://github.com/pydantic/pydantic) |
| Textual | 终端界面 | MIT | [Textualize/textual](https://github.com/Textualize/textual) |

## 主要间接依赖

由AgentWeft带入，版本由它决定。

| 组件 | 主要用途 | 上游许可证 | 上游项目 |
|---|---|---|---|
| dcode（deepagents-code）、Deep Agents | 编程Agent核心 | MIT | [langchain-ai/deepagents](https://github.com/langchain-ai/deepagents) |
| LangGraph、LangChain | Agent运行时与模型接口 | MIT | [langchain-ai/langgraph](https://github.com/langchain-ai/langgraph)、[langchain-ai/langchain](https://github.com/langchain-ai/langchain) |
| MCP Python SDK | Model Context Protocol客户端与服务端 | MIT | [modelcontextprotocol/python-sdk](https://github.com/modelcontextprotocol/python-sdk) |
| OpenAI Python | OpenAI兼容接口的模型调用 | Apache-2.0 | [openai/openai-python](https://github.com/openai/openai-python) |
| Anthropic Python | Anthropic接口的模型调用 | MIT | [anthropics/anthropic-sdk-python](https://github.com/anthropics/anthropic-sdk-python) |
| OpenTelemetry Python | Trace与Metrics | Apache-2.0 | [open-telemetry/opentelemetry-python](https://github.com/open-telemetry/opentelemetry-python) |
| psycopg | 连接PostgreSQL | LGPL-3.0-only | [psycopg/psycopg](https://github.com/psycopg/psycopg) |
| bsdiff4 | 压缩解释器快照 | BSD-2-Clause与BSD Protection License | [ilanschnell/bsdiff4](https://github.com/ilanschnell/bsdiff4) |

## 构建校验Schema

[`governance/schemas/cyclonedx-1.5`](governance/schemas/cyclonedx-1.5/PROVENANCE.json)保存
CycloneDX官方规范仓库Revision `c320fc0f0b46873864927d9d5684eea7ba439728`的三个未修改JSON Schema，
仅用于离线验证pre-build依赖库存。来源为[官方规范仓库](https://github.com/CycloneDX/specification/tree/c320fc0f0b46873864927d9d5684eea7ba439728/schema)，
许可证为Apache-2.0，完整许可证随[Schema目录](governance/schemas/cyclonedx-1.5/LICENSE)保存；
来源路径与逐文件摘要记录在`PROVENANCE.json`。这些Schema不属于运行时依赖，也不随Agent Wheel装配。

## 内置Eval数据

`harnessix-engineering/v1`包含三个只用于离线Coding Eval的最小派生Benchmark Archive。每个Archive均携带对应
完整`LICENSE`和`PROVENANCE.md`，Manifest固定上游Revision、来源链接、版权通知和许可证摘要；这些数据不是
Harnessix生产实现依赖，也不代表上游项目当前行为。

| 数据来源 | Benchmark用途 | 上游许可证 | 固定来源 |
|---|---|---|---|
| OpenAI Agents Python | Agent工具名、序列化、载荷与日志脱敏任务 | MIT | [Revision 8dfac2a](https://github.com/openai/openai-agents-python/tree/8dfac2aeec56f9f833b316e66f075bd888930646/src/agents/util) |
| OpenCode | 跨平台路径、重试与终端URL任务 | MIT | [Revision 69c172e](https://github.com/anomalyco/opencode/tree/69c172e8a7c0086887b1f93ed5a162f14b6aa0c5/packages/core/src/util) |
| LangChain | 字符串化、存储清洗与批处理任务 | MIT | [Revision 54a9556](https://github.com/langchain-ai/langchain/tree/54a9556f5c89dc734f906aa084426e8a238691ac/libs/core/langchain_core/utils) |

版本解析以`uv.lock`和实际发行物为准。依赖表不替代各组件发行包中的完整许可证与版权通知，也不代表已经完成全部传递依赖审计。0.9发布门禁将生成机器可读SBOM、传递依赖许可证报告和发行物内通知集合；发现不兼容、未知或缺失许可证时必须阻断1.0发布。

Git、系统Shell、搜索工具、Container Runtime、WSL2和Docker Desktop等外部程序不由Harnessix Code发行包捆绑，其安装、使用和许可证由对应平台与用户环境管理。

## 精确发行物原字节证据与例外

[`license-evidence-v2/index.json`](governance/license-evidence-v2/index.json)登记165个锁定第三方组件的996份发行件，
对应METADATA/PKG-INFO、声明许可证和候选通知原字节保存在同目录blobs中，完整版权与许可文本未改写。
[报告v2](governance/license-scan-v2.json)提供每件身份及策略结果，不替代实际发行内容和完整义务审查。

下列组件的许可证限制较多，只按精确发行件放行，换版本须重新核对。它们由依赖带入，Harnessix不修改、不随包分发，
用户安装时从PyPI获取。以后若把依赖打进镜像或安装包一起分发，须重新评估这些义务。

| 组件 | 限制较多的部分 | 放行理由 |
|---|---|---|
| psycopg、psycopg-binary、psycopg-pool | LGPL-3.0-only | 以普通导入方式使用，用户可以自行替换版本 |
| bsdiff4 | 核心代码为BSD Protection License：修改后公开源码的，整体须沿用该许可证 | 没有修改它 |
| pywin32（仅Windows） | 附带的adodbapi为LGPL-2.1 | mcp只调用其他模块，没有使用adodbapi |
| pillow（Windows件） | 附带的FreeType在FTL与GPL-2.0-or-later之间任选其一 | 可以选FTL |
| zstandard（源码包） | 附带的zstd在BSD-3-Clause与GPL-2.0-only之间任选其一 | 可以选BSD-3-Clause |
| numpy | 附带GCC运行库，GPL-3.0带运行库例外条款 | 例外条款允许分发；它只是开发依赖，用户不会安装 |
