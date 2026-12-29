"""由代码中的合同生成 `spec/` 下的 JSON Schema，或检查已提交的文件与代码是否一致。

`spec/` 只放当前代码读取或写出的格式（ADR 0200）：合同删除后，对应的文件也要删除。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from harnessix.product_config.action_contracts import (
    ProductActionConfigSnapshot,
    ProductActionConfigV1,
    ProductProcessProfile,
)
from harnessix.product_config.contracts import (
    ConfigurationDiagnosticReport,
    ProductConfigSnapshot,
    ProductConfigV2,
    ProfileSelection,
)
from harnessix.product_config.product_contracts import (
    ConfigurationDraft,
    ConfigurationWriteReceipt,
    ProductPreflightReport,
)
from harnessix.protocol import contracts as protocol
from harnessix.smoke.contracts import SmokeConfig, SmokeReport

if __package__ or __spec__ is not None:
    from scripts.cli_console import configure_utf8_console
else:
    from cli_console import configure_utf8_console

# 文件名（不含扩展名）与合同。文件名带有格式的版本号，不兼容的修改要使用新的版本号。
CONTRACTS: dict[str, Any] = {
    "agent-protocol-command-params-v1": protocol.AgentCommandParams,
    "agent-protocol-event-v2": protocol.PublicEvent,
    "agent-protocol-initialize-params-v2": protocol.InitializeParams,
    "agent-protocol-initialize-result-v2": protocol.InitializeResult,
    "agent-protocol-item-v2": protocol.PublicItem,
    "agent-protocol-jsonrpc-error-v1": protocol.JsonRpcErrorResponse,
    "agent-protocol-jsonrpc-notification-v1": protocol.JsonRpcNotification,
    "agent-protocol-jsonrpc-request-v1": protocol.JsonRpcRequest,
    "agent-protocol-jsonrpc-success-v1": protocol.JsonRpcSuccessResponse,
    "agent-protocol-next-result-v2": protocol.EventsNextResult,
    "agent-protocol-query-params-v1": protocol.AgentQueryParams,
    "agent-protocol-replay-result-v2": protocol.EventsReplayResult,
    "agent-protocol-thread-v1": protocol.ThreadView,
    "agent-protocol-turn-v1": protocol.TurnView,
    "configuration-diagnostic-v1": ConfigurationDiagnosticReport,
    "configuration-draft-v1": ConfigurationDraft,
    "configuration-write-receipt-v1": ConfigurationWriteReceipt,
    "model-smoke-config-v1": SmokeConfig,
    "model-smoke-report-v1": SmokeReport,
    "product-action-config-snapshot-v1": ProductActionConfigSnapshot,
    "product-action-config-v1": ProductActionConfigV1,
    "product-config-snapshot-v1": ProductConfigSnapshot,
    "product-config-v2": ProductConfigV2,
    "product-preflight-v1": ProductPreflightReport,
    "product-process-profile-v1": ProductProcessProfile,
    "profile-selection-v1": ProfileSelection,
}


def rendered_specs() -> dict[str, str]:
    """生成全部 Schema。

    Returns:
        文件名与内容。
    """
    return {
        f"{name}.schema.json": json.dumps(
            TypeAdapter(contract).json_schema(), ensure_ascii=False, indent=2
        )
        + "\n"
        for name, contract in CONTRACTS.items()
    }


def check_specs(folder: Path) -> list[str]:
    """比较目录中的文件与当前合同。

    Args:
        folder: 已提交的目录，通常是仓库的 `spec/`。

    Returns:
        每处不一致的说明，按文件名排序；一致时为空。
    """
    expected = rendered_specs()
    present = {
        path.relative_to(folder).as_posix(): path.read_bytes().decode("utf-8")
        for path in folder.rglob("*")
        if path.is_file()
    }
    findings = []
    for name in sorted({*expected, *present}):
        if name not in present:
            findings.append(f"已提交合同缺少生成文件：{name}")
        elif name not in expected:
            findings.append(f"已提交合同多出未生成文件：{name}")
        elif present[name] != expected[name]:
            findings.append(f"已提交合同内容漂移：{name}")
    return findings


def main(argv: list[str] | None = None) -> int:
    """命令行入口。

    Args:
        argv: 参数；None 表示使用进程的参数。

    Returns:
        退出码，不一致时为 1。
    """
    configure_utf8_console()
    parser = argparse.ArgumentParser(description="生成或检查公开格式的 JSON Schema")
    parser.add_argument("--output", type=Path, default=Path("spec"), help="保存的目录")
    parser.add_argument("--check", action="store_true", help="只检查，不写文件")
    arguments = parser.parse_args(argv)
    if arguments.check:
        findings = check_specs(arguments.output)
        print("\n".join(findings) or "合同一致性检查通过")
        return 1 if findings else 0
    arguments.output.mkdir(parents=True, exist_ok=True)
    for name, text in rendered_specs().items():
        # 在所有平台都使用 LF，与 .gitattributes 一致。
        (arguments.output / name).write_text(text, encoding="utf-8", newline="\n")
    print(f"已更新 {len(CONTRACTS)} 个 Schema")
    return 0


if __name__ == "__main__":
    sys.exit(main())
