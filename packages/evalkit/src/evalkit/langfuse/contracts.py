"""Langfuse导出载体与读回收据；都不携带服务凭据。"""

from __future__ import annotations

from typing import Literal

from pydantic import AwareDatetime, Field, JsonValue

from evalkit.contracts import Contract, Digest


class LangfuseExport(Contract):
    """一份运行报告的完整投影；身份由报告摘要和槽位派生，重发幂等。"""

    # 合同版本，固定为`evalkit.langfuse-export/v1`。
    spec_version: Literal["evalkit.langfuse-export/v1"] = "evalkit.langfuse-export/v1"
    # 被投影的运行报告的内容摘要；实验、Trace、Span与评分的身份都由它派生。
    source_report_digest: Digest
    # 运行报告绑定的计划摘要。
    plan_digest: Digest
    # 计划的内容级别，原样复制：`metadata`时步骤不含正文，`full`时含正文。
    content_policy: Literal["metadata", "full"]
    # 恰好一个OTLP`resourceSpans`对象：资源属性`service.name=evalkit`，其下唯一的
    # `scopeSpans`（scope名`evalkit.langfuse`）按报告槽位顺序包含每个试次的根Span及其步骤Span。
    resource_spans: tuple[dict[str, JsonValue], ...] = Field(min_length=1, max_length=1)
    # 全部评分，1～500000 个；每个是score-create事件的正文加`timestamp`（`id`、`traceId`、
    # `observationId`、`name`、`dataType`、`value`、`timestamp`、`environment`）。
    scores: tuple[dict[str, JsonValue], ...] = Field(min_length=1, max_length=500_000)


class LangfuseReadback(Contract):
    """经公开API读回并逐项核对后的收据；只有全部槽位和分数一致才生成。"""

    # 合同版本，固定为`evalkit.langfuse-readback/v1`。
    spec_version: Literal["evalkit.langfuse-readback/v1"] = "evalkit.langfuse-readback/v1"
    # 被核对的投影所对应的运行报告摘要。
    source_report_digest: Digest
    # 核对通过的Langfuse实验数，即报告的组别数，至少为 1。
    experiments: int = Field(ge=1)
    # 核对通过的试次（根Observation）数，即报告的槽位总数，至少为 1。
    verified_trials: int = Field(ge=1)
    # 核对通过的评分数，等于投影中的评分总数，至少为 1。
    verified_scores: int = Field(ge=1)
    # 核对通过的步骤Observation数；投影不含逐步记录时为 0。
    verified_steps: int = Field(default=0, ge=0)
    # 全部核对通过的时间（UTC）。
    verified_at: AwareDatetime
