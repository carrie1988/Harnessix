"""产品动作：把配置里的命令、进程、补丁与扩展能力装配成受控的Trusted Action并执行。

本包不定义Action配置的合同、解码与存储（见`harnessix.product_config`的`action_contracts`、
`action_codec`、`action_store`），不负责状态目录的锁、备份与恢复（见`harnessix.product_state`），
不启动Agent与stdio服务（见`harnessix.product_runtime`）。四个产品包的依赖是单向的：
`product_runtime → product_actions → product_state → product_config`；本包只导入后两个包，
`product_runtime`可以导入本包，本包不导入它（ADR 0203）。

文件角色（按推荐阅读顺序）：

- `action_runtime`、`action_owner`、`action_runtime_types`、`action_recovery`：Trusted
  Action的Store、Process Owner与能力组合的统一生命周期，以及启动时的恢复扫描；
- `action_composition`、`action_catalog`、`action_diagnostics`：由同一份能力事实构造工具目录、
  Router与Agent Gateway；不创建运行状态的能力诊断；
- `process_action`、`process_tool`、`process_command`、`process_profile`、`task_dependencies`：
  固定容器Process Profile的工具合同、执行器、能力探测与任务依赖目录；
- `native_process`、`native_process_text`、`native_sandbox`、`host_process_action`、
  `sandbox_approval`、`command_rules`：原生命令Profile、本机沙箱证明、宿主直接执行、
  沙箱内命令的自动批准与沙箱外命令的免询问规则；
- `workspace_patch_review`、`workspace_patch_source`、`workspace_patch_source_contracts`、
  `workspace_rollback`：补丁的审批Review、成功补丁的归属核对与回滚；
- `extension_composition`、`skill_composition`、`skill_diagnostics`、`mcp_composition`：
  Skill与本机MCP接入统一的Action入口。
"""
