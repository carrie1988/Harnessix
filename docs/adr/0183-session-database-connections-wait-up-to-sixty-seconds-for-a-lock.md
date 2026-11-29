---
doc_type: adr
status: reviewing
version: 1
code_revision: 721ef2ab71c6ad09248162a7a28d92bee5e9df5c
owners: [core]
modules: [session, protocol]
related_adrs:
  - docs/adr/0010-session-store-and-recovery.md
  - docs/adr/0021-session-wal-initialization.md
  - docs/adr/0177-internal-checks-retry-after-a-host-stall.md
related_tests:
  - tests/session/test_lock_wait.py
  - tests/agent/test_wal_initialization.py
supersedes: []
---

# ADR 0183 sessions.db上的连接等锁最多60秒

- 状态：评审中
- 日期：2026-11-29
- 修订：Session Store与协议命令账本的连接把SQLite等锁上限从5秒提高到60秒；超过上限
  仍以`storage_busy`结束，不引入自动重试；WAL切换的5秒窗口（ADR 0021）与其他数据库文件不变

## 背景

`sessions.db`由Session Store和协议命令账本共用，Artifact等表也经`session._connection()`写在同一个文件
里。每次操作各开一个连接，写操作以`BEGIN IMMEDIATE`取写锁，提交按`synchronous=FULL`落盘。另一个连接正
在提交时，后来的连接等锁，等满`busy_timeout`（原为5000毫秒）就以`storage_busy`失败。

0.10.0b61的正式评测（2026-11-28至29，Multilingual第一轮40个试次）里有2个试次这样结束。评测方给出的
事实只到机制层面：

- 两个试次的状态库都在同一块机械盘上，当时盘上另有作业在高强度读写；每个试次的`sessions.db`只有该试次的
  产品进程访问，所以争用来自产品自己的多个连接。
- 试次A：正常时事件之间是毫秒级，这一段的中位间隔是1.76秒，最长一次成功写入用了21.1秒；随后一次请求以
  `storage_busy`失败，库里的Turn停在`calling_model`，没有终态。
- 试次B：模型流式输出期间最后一次成功写入的13.7秒之后，本次模型尝试与Turn以`storage_busy`失败并落库；
  同一试次里成功的写入有用到11.5秒的。
- 两例都不是立刻失败：一次提交在磁盘繁忙时可以拖到十几秒，另一个连接等满5秒就放弃了。

本机用脚本Provider加一个占住写锁的连接可以稳定复现（修复前）：

| 写锁被占的时间 | 结果 |
|---|---|
| 2秒 | Turn等待后正常完成 |
| 7秒（从模型请求开始时） | Turn以`failed`/`storage_busy`落库；用同一请求ID再发，返回的仍是这条失败Turn，不再调用模型 |
| 12秒 | `run_turn`抛出`storage_busy`；库里的Turn停在`calling_model`，同一请求再发也不前进 |

所以对用户来说，磁盘卡住几秒（机械盘高负载、网络盘、杀毒软件扫描）就会丢掉一轮任务，无人值守运行直接以
失败结束。

另外量到一个相关事实：每次操作关闭的都是这个库上唯一的连接，SQLite因此每次都做检查点并删除WAL文件（本机
连续40个脚本Turn，每个Turn结束时WAL文件都不存在）。这增加了每次操作的落盘次数，也可能是只读请求同样会
遇到`storage_busy`的原因；后一点没有在评测现场证实。

## 候选方案

1. **把同库连接的等锁上限提高到60秒（本决策）。** 评测里的失败都是等锁超时，等锁正是SQLite忙等待处理的位置；
   只改一个数值，操作的事务边界、幂等规则与错误码都不变。
2. **应用层捕获`storage_busy`后整次操作重试。** 同库的操作分布在Session Store、Artifact各Store、协议账本和
   维护命令三十多处，每处都要包一层并论证重复执行的安全性；它解决的仍是“多等一会儿”，而等待本来就发生在
   取锁那一句上。ADR 0021“不引入通用数据库自动重试”继续有效。
3. **保留一个常开连接，避免每次关闭都做检查点。** 本机40个脚本Turn从每个35至39毫秒降到26至28毫秒，落盘
   次数和独占锁的窗口都会减少；但它改变WAL文件的生命周期，涉及备份恢复、Windows上状态目录的清理和三平台
   验证，也消除不了两个写连接之间的等待。作为后续候选单独评估，不在本决策内。
4. **把`synchronous`降为`NORMAL`。** 提交会变快，但断电后可能丢掉已经报告为提交的事件，削弱Session“提交即
   落盘”的现有保证。不采纳。

## 决策

1. `session/sqlite.py`定义`SESSION_LOCK_WAIT_MILLISECONDS = 60_000`，`_session_connection`（Session Store及
   经它访问同库的各Store）用它设置`busy_timeout`。协议命令账本的连接用相同的值：Protocol包不依赖Session包
   （可读性门禁不允许新增一级包依赖边），所以账本保留自己的常量，由测试核对两个值相等。
2. 等满上限仍以可重试的`storage_busy`结束；Runtime不重试，Turn的失败与恢复语义不变。
3. 初始化时WAL切换的协作式重试窗口仍是5秒（ADR 0021）。
4. 其他数据库文件（执行计划、审计、工作区租约、产品配置、MCP、Skill、Hook等）仍是5秒：它们各自只有一个
   长生命周期连接，进程内不会自己与自己争锁，这次也没有出现失败。

取60秒的依据：评测中观察到的最长一次成功写入是21.1秒，等锁的一方要等得过持锁方的提交，还可能排在别的
等待者后面；60秒约为它的三倍。再久说明磁盘实际上不可用，这时报错是对的。

## 用户看到的变化

- **此前：** 磁盘卡住超过5秒，正在运行的任务以“Session 存储忙”失败；卡得更久时任务停在“正在调用模型”，
  要重启才能恢复。`harnessix exec`直接以失败退出。
- **现在：** 任务等到锁之后照常继续，最长多等60秒。等待期间终端界面的运行指示（转动的图标与已运行
  时间）由界面自己的定时器驱动，照常更新；文字仍是上一个阶段的说明，没有专门的“等待存储”提示。超过
  60秒仍拿不到锁时，与此前一样报“Session 存储忙”。
- 磁盘卡住期间发出的操作（包括取消）同样要等到拿到锁或等满上限；此前是5秒后报存储忙。

## 后果与限制

- 真的等满60秒时，后果与此前等满5秒相同：Turn以失败落库（同一请求ID返回这条失败），或者连失败记录也写
  不进去而停在非终态，等下次恢复处理。本决策只让这种情况少发生，不改变它。
- 协议命令账本仍不把SQLite异常映射为稳定错误（Protocol模块文档第16节的既有限制）。
- 同一进程里两个连接互相等待的编码错误，会从5秒后失败变成60秒后失败。
- 每次操作关闭连接都做检查点的开销还在（候选方案3）。

## 验证

- `tests/session/test_lock_wait.py`：
  - Session Store的读写连接、只读连接与协议账本连接的`busy_timeout`都等于Session的常量，常量为60000；
  - 写锁被占0.8秒时，Turn与协议命令认领都等到锁并正常完成；
  - 把上限临时改小、写锁一直不放时，`run_turn`以可重试的`storage_busy`结束。
- 复现脚本（脚本Provider，占锁7秒与12秒）：修复前分别是Turn失败与停在`calling_model`，修复后都等到锁并
  正常完成，各调用模型一次。
