"""Stage 2 实战对比实验：直观验证「BM25 vs 1024 维稠密向量 vs Hybrid RRF 混合检索」的互补威力.

运行方式：
    PYTHONPATH=. python3 examples/stage2_rag_demo.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.llm_client import AsyncLLMClient
from app.core.trace import TraceCollector
from app.rag.hybrid_retriever import HybridMultimodalRetriever
from app.rag.knowledge_seed import build_seed_chunks


async def main() -> None:
    tracer = TraceCollector()
    client = AsyncLLMClient()
    retriever = HybridMultimodalRetriever(llm_client=client, rrf_k=60)

    chunks = build_seed_chunks()
    print(f"=== [1] 结构化语义分块完成：共生成 {len(chunks)} 个图文知识块（含标题面包屑注入）===")
    for c in chunks:
        print(f"  - [{c.chunk_id}] ({c.modality}) {c.content.splitlines()[0]}")

    print(f"\n=== [2] 正在调用 {client.config.embedding_model} 构建 1024 维向量索引与 BM25 倒排索引 ===")
    await retriever.index_chunks(chunks, tracer=tracer)

    test_queries = [
        ("场景 A（精确故障码查询）", "线上报 ERR-HNSW-4029 怎么处理？"),
        ("场景 B（零关键词重合的纯语义同义提问）", "怎么避免智能体一直重复调接口把额度烧光？"),
    ]

    for label, q in test_queries:
        print(f"\n================ {label} ================")
        print(f"Query: {q}")
        for mode in ("bm25", "vector", "hybrid"):
            hits = await retriever.retrieve(q, top_k=2, mode=mode, modality="text", tracer=tracer)
            summary = [
                f"{h.chunk.chunk_id}(score={h.score}, bm25_r={h.bm25_rank}, vec_r={h.vector_rank})"
                for h in hits
            ]
            print(f"  [{mode.upper():6s}] Top-2 -> {summary}")
            if mode == "hybrid" and hits:
                print(f"           命中首条正文: {hits[0].chunk.content[:95]}...")

    print("\n================ 场景 C（跨模态图像检索 + 元数据过滤下推） ================")
    img_hits = await retriever.retrieve(
        "解释近邻图分层搜索视野与参数关系的示意图",
        top_k=2,
        mode="hybrid",
        modality="image",
        metadata_filters={"category": "infra"},
        tracer=tracer,
    )
    for h in img_hits:
        print(f"  命中图片 [{h.chunk.chunk_id}] path={h.chunk.metadata['path']} | {h.chunk.title}")

    print("\n=== [3] Stage 2 检索链路 Tracing 统计 ===")
    print(json.dumps(tracer.summary(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
