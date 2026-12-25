"""全链路可观测性 (Observability & Tracing) 基础组件.

设计说明：
Agent 一次问答往往包含 5~15 次内部调用（规划、多次检索、工具执行、幻觉校验）。
线上出现延迟飙升、Token 异常或工具报错时，需要 Span 级追踪来快速定位瓶颈。
本模块基于上下文管理器实现轻量级 OpenTelemetry 风格的链路追踪。
"""

from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator


@dataclass
class TraceSpan:
    """记录单步操作（如一次 LLM 请求或一次工具执行）的耗时与元数据."""

    span_id: str
    name: str
    kind: str  # "llm" | "tool" | "rag" | "node"
    start_ms: float
    end_ms: float = 0.0
    status: str = "ok"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def duration_ms(self) -> float:
        return round(max(0.0, self.end_ms - self.start_ms), 2)


@dataclass
class TraceCollector:
    """收集单次 Agent 研究任务的完整调用链，用于统计真实端到端总耗时与 Token 成本."""

    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    started_ms: float = field(default_factory=lambda: time.perf_counter() * 1000.0)
    spans: list[TraceSpan] = field(default_factory=list)

    @contextmanager
    def start_span(self, name: str, kind: str, **metadata: Any) -> Iterator[TraceSpan]:
        span = TraceSpan(
            span_id=uuid.uuid4().hex[:8],
            name=name,
            kind=kind,
            start_ms=time.perf_counter() * 1000.0,
            metadata=dict(metadata),
        )
        self.spans.append(span)
        try:
            yield span
        except Exception as exc:
            span.status = f"error: {type(exc).__name__}: {exc}"
            raise
        finally:
            span.end_ms = time.perf_counter() * 1000.0

    def summary(self) -> dict[str, Any]:
        now_ms = time.perf_counter() * 1000.0
        total_prompt = sum(s.prompt_tokens for s in self.spans)
        total_completion = sum(s.completion_tokens for s in self.spans)
        span_sum_duration = round(sum(s.duration_ms for s in self.spans), 2)
        if self.spans:
            min_start = min(s.start_ms for s in self.spans)
            max_end = max((s.end_ms if s.end_ms > 0 else now_ms) for s in self.spans)
            wall_duration = round(max(0.0, now_ms - self.started_ms, max_end - min_start), 2)
        else:
            wall_duration = round(max(0.0, now_ms - self.started_ms), 2)
        return {
            "trace_id": self.trace_id,
            "span_count": len(self.spans),
            "total_duration_ms": wall_duration,
            "wall_duration_ms": wall_duration,
            "span_sum_duration_ms": span_sum_duration,
            "total_prompt_tokens": total_prompt,
            "total_completion_tokens": total_completion,
            "total_tokens": total_prompt + total_completion,
            "timeline": [
                {
                    "name": s.name,
                    "kind": s.kind,
                    "duration_ms": s.duration_ms,
                    "status": s.status,
                    "tokens": s.prompt_tokens + s.completion_tokens,
                    "meta": s.metadata,
                }
                for s in self.spans
            ],
        }
