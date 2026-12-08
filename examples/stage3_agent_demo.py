"""Stage 3 & 4 验证脚本：手写有向图状态机 (StateGraph) + 四节点防幻觉深度研究闭环."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.deep_research import DeepResearchAgent
from app.core.llm_client import AsyncLLMClient
from app.core.trace import TraceCollector
from app.rag.hybrid_retriever import HybridMultimodalRetriever
from app.rag.knowledge_seed import build_seed_chunks


async def main() -> None:
    tracer = TraceCollector()
    client = AsyncLLMClient()
    retriever = HybridMultimodalRetriever(llm_client=client, rrf_k=60)
    await retriever.index_chunks(build_seed_chunks(), tracer=tracer)

    agent = DeepResearchAgent(llm_client=client, retriever=retriever, max_iterations=2)
    question = "线上报 ERR-HNSW-4029 怎么处理？同时如何防止 Agent 状态机死循环把 Token 烧光？"

    print(f"=== 研究课题: {question} ===\n")
    final_state = None
    async for event, state in agent.research_stream(question, retrieval_mode="hybrid", tracer=tracer):
        final_state = state
        if event.event == "node_start":
            print(f"-> [Step {event.step_index}] 进入节点 [{event.node.upper()}] ...")
        elif event.event == "node_end":
            print(f"   [完成 {event.node.upper()}] 耗时 {event.duration_ms}ms | 输出摘要: {json.dumps(event.detail, ensure_ascii=False)}")

    assert final_state is not None
    print("\n" + "=" * 68)
    print(final_state.report_markdown)
    print("=" * 68)
    print(f"已核验真实引用: {final_state.verified_citations}")
    print(f"拦截幻觉引用  : {final_state.hallucinated_citations}")
    print(f"Tracing 汇总  : Span数={len(tracer.spans)}, 总耗时={tracer.summary()['total_duration_ms']}ms")


if __name__ == "__main__":
    asyncio.run(main())
