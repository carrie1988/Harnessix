"""Doctor与启动界面的可读文字。

预检报告只含稳定标识（docs/operations/diagnostics.md），文字在渲染时查表，不进入报告合同。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from harnessix.product_config.product_contracts import ProductPreflightReport
from harnessix.product_runtime.preflight.actions import NATIVE_SANDBOX_CHECK_ID

# 预检修复标识到可照做的中文说明，按配置、运行环境、Action配置、本机沙箱分组；没有登记的标识
# 只显示标识本身。
_REMEDIATION_TEXT: Final[Mapping[str, str]] = {
    # 配置与Profile
    "run_configure": "运行 harnessix code configure 生成配置文件",
    "retry_config_read": (
        "配置文件存在，但这次没能读取（例如另一个 Harnessix 进程正在写入同一目录）；"
        "稍等片刻重新运行即可，不需要重新配置。仍然失败时运行 harnessix code doctor 查看原因码"
    ),
    "migrate_or_configure": "配置文件内容无效或版本过旧；重新运行 harnessix code configure",
    "regenerate_config": (
        "这个配置文件由其他版本的 Harnessix 写入，当前版本只读取 harnessix.product-config/v2 格式；"
        "运行 harnessix code configure 重新生成"
        "（会先询问是否替换；API Key 保存在环境变量里，不受影响）"
    ),
    "select_profile": "用 --profile 选择配置文件里存在的Profile",
    "install_provider_extra": (
        "模型服务的依赖随 Harnessix 一起安装，缺少时重新安装即可，"
        "例如 uv tool install --reinstall harnessix"
    ),
    "set_environment_secret": "在环境变量里设置配置文件声明的密钥后重新启动",
    "use_long_self_hosted_key": (
        "本地模型的占位Key太短，会被当作机密拦截正常内容；"
        "改成至少16位的随机值，例如 export MODEL_API_KEY=$(openssl rand -hex 16)"
    ),
    # 运行环境
    "use_supported_platform": "该能力只支持macOS与Linux",
    "install_tui_extra": (
        "终端界面依赖（Textual）随 Harnessix 一起安装，缺少时重新安装即可，"
        "例如 uv tool install --reinstall harnessix"
    ),
    "inspect_workspace": "确认工作区目录存在且可读写，或在命令后指定其他工作区目录",
    "choose_state_directory": "用 --state-directory 指定一个可写的状态目录",
    "use_private_state_directory": (
        "这个状态目录的所有者或访问权限不是 Harnessix 设定的，常见原因是目录从别处复制过来"
        "（复制得到的目录沿用新位置上级目录的权限）。请改用原来的状态目录，"
        "或者用 --state-directory 指定一个还不存在的新目录，Harnessix 会自动创建"
    ),
    "export_and_delete_old_state": (
        "这些数据由较早的 Harnessix 版本写入，当前版本不能读取，也不能导出，原数据没有被改动。"
        "需要保留时，先用写入它们的旧版本运行 harnessix data export 导出；"
        "然后运行 harnessix data delete 清理这个工作区的数据，"
        "或者用 --state-directory 改用另一个状态目录"
    ),
    "omit_or_install_git": (
        "安装Git，或用 --git-executable 指定git程序的绝对路径"
        "（Windows 上用 Git 安装目录下的 bin\\git.exe）"
    ),
    # Action配置与能力
    "fix_action_config": "检查 --action-config 指定的文件能否读取、格式是否正确",
    "inspect_action_capabilities": "先修复上面失败的配置检查，再重新运行 harnessix code doctor",
    "inspect_action_capability": "运行 harnessix code doctor --json 查看该能力的原因码",
    "enable_action_capability": "该能力在Action配置里被关闭；需要时在配置中开启",
    "install_supported_container_engine": "安装受支持的容器引擎（Docker）",
    "start_container_engine": "启动容器引擎（Docker）后重新运行",
    "install_pinned_container_image": "拉取Action配置里固定版本的容器镜像",
    "fix_action_profile_limits": "本机无法执行Profile声明的资源限制；调低或删除这些限制",
    "repair_process_owner": (
        "本机无法启动受管子进程；确认在普通用户终端里运行，且Python可创建子进程"
    ),
    "fix_action_secret_target": "Action配置里的密钥注入目标无效；按文档修正",
    "update_action_secret_version": "密钥版本已变化；更新Action配置里的密钥版本",
    "inspect_action_profile": "Profile自检失败；运行 harnessix code doctor --json 查看原因码",
    # 本机沙箱（ADR 0111、ADR 0113）
    "specify_workspace": "在命令后指定工作区目录，沙箱需要它确定可写范围",
    "run_outside_sandboxed_parent": (
        "Harnessix运行在另一个macOS沙箱里（例如其他工具提供的沙箱终端），macOS不允许嵌套；"
        "请在系统自带的“终端”里直接运行"
    ),
    "inspect_seatbelt_policy": (
        "macOS拒绝了沙箱规则；请附上 harnessix code doctor --json 的输出反馈问题"
    ),
    "install_bubblewrap": (
        "安装bubblewrap（Debian/Ubuntu：sudo apt install bubblewrap；"
        "Fedora：sudo dnf install bubblewrap），然后重新启动"
    ),
    "enable_unprivileged_user_namespaces": (
        "系统禁止普通用户创建隔离环境；请管理员允许非特权用户命名空间"
        "（如 sysctl kernel.unprivileged_userns_clone=1，"
        "Ubuntu 24.04起还需为bwrap配置AppArmor例外）；"
        "在容器里运行时改到宿主机上运行"
    ),
    "inspect_bubblewrap": "bubblewrap无法运行测试命令；运行 bwrap --ro-bind / / /bin/true 查看报错",
    "move_workspace_out_of_protected_paths": (
        "工作区与受保护目录（如 ~/.ssh、~/.aws）重叠；把项目移到普通目录"
    ),
    "reduce_sandbox_write_roots": "沙箱规则过长；减少Profile的write_roots或工作区里的.env文件",
    "fix_sandbox_paths": "Profile里的路径必须是存在的绝对路径",
}

# 沙箱检查通过时的结果码到后端的显示名；没有登记的结果码原样显示。
_SANDBOX_BACKEND_NAMES: Final[Mapping[str, str]] = {
    "native_sandbox_seatbelt": "macOS Seatbelt",
    "native_sandbox_bubblewrap": "bubblewrap",
}


def remediation_text(remediation_id: str) -> str | None:
    """查出修复标识对应的可照做说明；未登记的标识返回None，调用方只显示标识。

    Args:
        remediation_id: 预检项给出的修复标识，例如`run_configure`。

    Returns:
        中文说明，或None。
    """

    return _REMEDIATION_TEXT.get(remediation_id)


def sandbox_status_line(report: ProductPreflightReport) -> str | None:
    """生成零配置时的一行沙箱状态；未请求零配置（如显式Action配置）时返回None。

    Args:
        report: 启动预检报告。

    Returns:
        报告里没有本机沙箱检查时为None；检查通过时为“沙箱：已启用（<后端名>）”；否则为“沙箱：
        不可用，命令逐条审批（…）”。
    """

    check = next((item for item in report.checks if item.check_id == NATIVE_SANDBOX_CHECK_ID), None)
    if check is None:
        return None
    if check.status == "passed":
        return f"沙箱：已启用（{_SANDBOX_BACKEND_NAMES.get(check.code, check.code)}）"
    return "沙箱：不可用，命令逐条审批（运行 harnessix code doctor 查看原因）"
