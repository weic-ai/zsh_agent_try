"""全链路可观测性 (Observability & Tracing) 基础组件.

面试考点提示：
为什么手写 Tracing 很加分？
Agent 一次问答往往包含 5~15 次内部调用（规划、多次检索、工具执行、幻觉校验）。
线上出问题（回答慢、Token 暴涨、工具报错）时，没有 Span 级追踪根本无法定位瓶颈。
这里用 Python contextvars + 上下文管理器实现轻量级 OpenTelemetry 风格的链路追踪。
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
    """收集单次 Agent 研究任务的完整调用链，用于统计总耗时与 Token 成本."""

    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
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
        total_prompt = sum(s.prompt_tokens for s in self.spans)
        total_completion = sum(s.completion_tokens for s in self.spans)
        total_duration = round(sum(s.duration_ms for s in self.spans), 2)
        return {
            "trace_id": self.trace_id,
            "span_count": len(self.spans),
            "total_duration_ms": total_duration,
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
