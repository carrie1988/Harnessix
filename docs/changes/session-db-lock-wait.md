---
doc_type: change-design
status: current
version: 1
code_revision: 721ef2ab71c6ad09248162a7a28d92bee5e9df5c
owners:
  - core
modules:
  - session
  - protocol
related_adrs:
  - docs/adr/0183-session-database-connections-wait-up-to-sixty-seconds-for-a-lock.md
  - docs/adr/0021-session-wal-initialization.md
related_tests:
  - tests/session/test_lock_wait.py
supersedes: []
---

# sessions.db上的连接等锁最多60秒

## 1. 文档摘要

磁盘繁忙时，`sessions.db`上的一次提交可以拖到十几秒；同库的另一个连接等满5秒就以`storage_busy`失败，正在
运行的Turn随之失败或停在非终态。本次把Session Store与协议命令账本连接的等锁上限从5秒提高到60秒。决策与
候选方案见[ADR 0183](../adr/0183-session-database-connections-wait-up-to-sixty-seconds-for-a-lock.md)。

## 2. 需求背景

0.10.0b61正式评测（Multilingual第一轮40个试次）有2个试次以`storage_busy`结束，都发生在状态库所在的机械盘
被另一作业高强度读写的时段：一个试次的Turn失败并落库，另一个停在`calling_model`。评测方确认两例都不是
立刻失败，同一时段成功的写入最长用了21.1秒。本机用脚本Provider加一个占住写锁的连接可以稳定复现。

对用户的影响相同：机械盘高负载、网络盘、杀毒软件扫描时，磁盘卡住几秒就丢掉一轮任务。

## 3. 设计目标与非目标

- 目标：一次慢提交不再让同库的其他操作在5秒后失败；真的长时间拿不到锁时，错误码与语义不变。
- 非目标：
  - 不引入应用层自动重试（ADR 0021的边界继续有效）；
  - 不改变每次操作独立开关连接的做法，也不改`synchronous=FULL`；
  - 不改其他数据库文件的等锁上限：它们各自只有一个长生命周期连接；
  - 不改Turn在`storage_busy`之后的失败与恢复语义。

## 4. 总体架构

`sessions.db`上有两类连接，都按操作打开、用完关闭：

- Session Store的`_session_connection`：Session自己的操作，以及Artifact各Store、维护命令经
  `session._connection()`进行的操作；
- 协议命令账本`SQLiteProtocolRequestStore._connection`：每条带账本的协议命令在执行前后各写一次。

两类连接都在打开后设置`busy_timeout`。改动只在这两处。

## 5. 接口设计与数据结构

- `session/sqlite.py`新增`SESSION_LOCK_WAIT_MILLISECONDS = 60_000`，`_session_connection`用它设置
  `busy_timeout`。
- `protocol/requests.py`新增`_LOCK_WAIT_MILLISECONDS = 60_000`，账本连接用它设置`busy_timeout`。Protocol包
  不依赖Session包，所以这里是独立的常量；两个值的一致由测试核对。
- 没有新增或变化的公共合同、Schema、事件、错误码与配置项。

## 6. 流程与数据流

写操作以`BEGIN IMMEDIATE`取写锁。另一个连接正持有写锁（正在提交）时，SQLite的忙等待处理让本连接等待，直到
拿到锁或等满`busy_timeout`。此前5秒后放弃，现在60秒后放弃。拿到锁之后的事务与提交不变。

## 7. 失败、恢复、取消与超时

- 等满60秒：`sqlite3`报忙，`storage_errors`映射为可重试的`storage_busy`，与此前相同。
- Turn运行中遇到`storage_busy`：Runtime不重试。Turn以失败落库；连失败记录也写不进去时停在非终态，由下次
  恢复处理。这两种结果都是既有行为，本次只让它们少发生。
- 等锁发生在`aiosqlite`的工作线程里，等待期间的操作（包括取消，它也要写库）要到拿到锁或等满上限才继续。
- 初始化时WAL切换的协作式重试窗口仍是5秒。

## 8. 持久化与数据流程

数据库文件、表、Migration、事务边界与落盘方式都不变。

## 9. 安全与信任边界

不涉及：没有新的输入、权限或跨边界数据。

## 10. 可观测与错误分类

错误码仍是`storage_busy`（category storage，retryable）。没有新增事件或日志；等待本身不产生事件，表现为
相邻事件之间的间隔变长。终端界面的运行指示由界面自己的定时器驱动，等待期间照常更新，文字仍是上一个
阶段的说明。

## 11. 部署、兼容与回退

- 不需要迁移；新旧版本可以交替打开同一个状态目录。
- 回退：把两个常量改回5000即可。

## 12. 限制与风险

- 同一进程里两个连接互相等待的编码错误，会从5秒后失败变成60秒后失败。
- 每次操作关闭的都是库上唯一的连接，SQLite每次都做检查点并删除WAL文件；这部分落盘开销与独占锁窗口还在
  （ADR 0183候选方案3，后续单独评估）。
- 协议命令账本仍不把SQLite异常映射为稳定错误（Protocol模块文档的既有限制）。
- 60秒来自一次评测中观察到的最长成功写入（21.1秒）的约三倍，样本只有这一次现场。

## 13. 验证

- `tests/session/test_lock_wait.py`三项：三类连接的`busy_timeout`相同且为60000；写锁被占0.8秒时Turn与协议
  命令认领都正常完成；把上限临时改小、写锁不放时`run_turn`以可重试的`storage_busy`结束。
- 复现脚本（脚本Provider）修复前后对比：

| 写锁被占的时间 | 修复前 | 修复后 |
|---|---|---|
| 7秒 | Turn以`failed`/`storage_busy`落库，同一请求再发返回同一失败 | 等待7.1秒后正常完成，调用模型一次 |
| 12秒 | `run_turn`抛出`storage_busy`，Turn停在`calling_model` | 等待12.1秒后正常完成，调用模型一次 |

- 没有在机械盘加写入负载的真实环境里验证；评测机的使用窗口开放后补做。

## 14. 源码与测试映射

| 内容 | 源码 | 测试 |
|---|---|---|
| Session连接的等锁上限 | `src/harnessix/session/sqlite.py` | `tests/session/test_lock_wait.py` |
| 协议命令账本连接的等锁上限 | `src/harnessix/protocol/requests.py` | `tests/session/test_lock_wait.py` |
