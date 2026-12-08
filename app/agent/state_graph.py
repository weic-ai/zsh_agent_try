"""从零手写轻量级有向图状态机编排引擎 (StateGraph).

面试考点提示：
为什么不用死板的 `while True` 循环，而是手写有向图状态机（类似 LangGraph 内核）？
1. 显式控制流：把 Agent 拆为职责单一的节点（Planner / Executor / Critic / Reporter），
   节点之间通过确定性边 (Edge) 或条件边 (Conditional Edge) 流转，方便单测与故障隔离；
2. 硬熔断防死循环：引擎层内置 `max_steps` 步数上限，彻底杜绝无限递归把 Token 额度烧光；
3. 原生流式可观测性：`run_stream()` 每经过一个节点实时产出 `GraphStepEvent`，
   前端网页可通过 SSE 实时点亮当前正在思考的节点动画。
"""

from __future__ import annotations

import inspect
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Generic, TypeVar

from app.core.trace import TraceCollector

StateT = TypeVar("StateT")
END = "__END__"

NodeHandler = Callable[[StateT, TraceCollector | None], Awaitable[dict[str, Any] | None] | dict[str, Any] | None]
RouterFn = Callable[[StateT], str]


@dataclass
class GraphStepEvent:
    """状态机节点流转事件，用于前端 SSE 实时渲染动画与时间轴."""

    event: str  # "node_start" | "node_end" | "graph_done"
    node: str
    step_index: int
    duration_ms: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)


class StateGraph(Generic[StateT]):
    """支持同步/异步节点、条件路由、硬熔断与流式事件推送的有向图状态机."""

    def __init__(self, max_steps: int = 12) -> None:
        self.max_steps = max_steps
        self._nodes: dict[str, NodeHandler[StateT]] = {}
        self._edges: dict[str, str] = {}
        self._conditional_edges: dict[str, RouterFn[StateT]] = {}
        self._entry_point: str | None = None

    def add_node(self, name: str, handler: NodeHandler[StateT]) -> None:
        if name == END:
            raise ValueError(f"节点名称不能使用保留字 {END}")
        self._nodes[name] = handler

    def set_entry_point(self, name: str) -> None:
        self._entry_point = name

    def add_edge(self, source: str, target: str) -> None:
        self._edges[source] = target

    def add_conditional_edges(self, source: str, router: RouterFn[StateT]) -> None:
        self._conditional_edges[source] = router

    def _next_node(self, current: str, state: StateT) -> str:
        if current in self._conditional_edges:
            return self._conditional_edges[current](state)
        if current in self._edges:
            return self._edges[current]
        return END

    async def run_stream(
        self,
        state: StateT,
        tracer: TraceCollector | None = None,
    ) -> AsyncIterator[GraphStepEvent]:
        """流式执行状态机，逐步 yield 节点开始与完成事件."""
        if not self._entry_point or self._entry_point not in self._nodes:
            raise RuntimeError("StateGraph 尚未设置合法的 entry_point")

        current = self._entry_point
        step_idx = 0

        while current != END:
            step_idx += 1
            if step_idx > self.max_steps:
                raise RuntimeError(f"StateGraph 触发 max_steps={self.max_steps} 硬熔断，已强制终止防死循环")

            handler = self._nodes.get(current)
            if handler is None:
                raise RuntimeError(f"StateGraph 路由到了未注册的节点: '{current}'")

            yield GraphStepEvent(event="node_start", node=current, step_index=step_idx)
            t0 = time.perf_counter() * 1000.0

            if tracer is not None:
                with tracer.start_span(name=f"node:{current}", kind="node", step=step_idx):
                    detail = await self._invoke_handler(handler, state, tracer)
            else:
                detail = await self._invoke_handler(handler, state, None)

            elapsed = round(max(0.0, time.perf_counter() * 1000.0 - t0), 2)
            next_target = self._next_node(current, state)
            payload = dict(detail or {})
            payload["next_node"] = next_target

            yield GraphStepEvent(
                event="node_end",
                node=current,
                step_index=step_idx,
                duration_ms=elapsed,
                detail=payload,
            )
            current = next_target

        yield GraphStepEvent(event="graph_done", node=END, step_index=step_idx)

    async def run(self, state: StateT, tracer: TraceCollector | None = None) -> StateT:
        """完整运行状态机并返回最终状态对象."""
        async for _ in self.run_stream(state, tracer=tracer):
            pass
        return state

    @staticmethod
    async def _invoke_handler(
        handler: NodeHandler[StateT],
        state: StateT,
        tracer: TraceCollector | None,
    ) -> dict[str, Any] | None:
        res = handler(state, tracer)
        if inspect.isawaitable(res):
            return await res
        return res
