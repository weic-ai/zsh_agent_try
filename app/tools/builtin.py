"""内置工具集：支持 Stage 1 独立演示，也支持绑定真实的 Stage 2 HybridMultimodalRetriever."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Annotated

from pydantic import Field

from app.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from app.rag.hybrid_retriever import HybridMultimodalRetriever

default_registry = ToolRegistry()


@default_registry.register()
async def search_knowledge_base(
    query: Annotated[str, Field(description="需要检索的技术概念或子问题关键词")],
    top_k: Annotated[int, Field(description="返回最相关的文档片段数量", ge=1, le=10)] = 3,
) -> list[dict[str, str]]:
    """在本地深度技术知识库中检索与 query 最相关的文档片段及文档编号 (doc_id)."""
    await asyncio.sleep(0.02)
    corpus = [
        {
            "doc_id": "DOC-101",
            "title": "混合检索 (Hybrid RAG) 架构设计实践",
            "snippet": "单一稠密向量检索在专有名词、型号代码上容易漏召回；结合 BM25 稀疏检索并通过 RRF (k=60) 倒数秩融合，通常可将 Recall@5 提升 12%~18%。",
        },
        {
            "doc_id": "DOC-102",
            "title": "CLIP 多模态图文跨模态检索原理",
            "snippet": "通过对比学习将图像与自然语言映射到同一归一化特征空间，支持余弦相似度检索，配合 MySQL 元数据过滤可实现毫秒级混合以文搜图。",
        },
        {
            "doc_id": "DOC-103",
            "title": "Agent 状态机防死循环与幻觉抑制",
            "snippet": "生产级 Agent 需设置 max_iterations 硬熔断，并引入 Critic 节点核验每个结论是否绑定真实 doc_id 引用。",
        },
    ]
    matched = [doc for doc in corpus if any(tok.lower() in (doc["title"] + doc["snippet"]).lower() for tok in query.split())]
    results = matched if matched else corpus
    return results[:top_k]


@default_registry.register()
def search_image_assets(
    semantic_query: Annotated[str, Field(description="描述目标画面内容或物品特征的自然语言描述")],
    category_filter: Annotated[str | None, Field(description="可选的物品类别过滤标签，例如 architecture / infra / hardware")] = None,
) -> list[dict[str, str]]:
    """基于语义与类别标签在多模态图像库中检索匹配图片（联动图像识别与检索子系统）."""
    assets = [
        {
            "img_id": "IMG-8801",
            "category": "architecture",
            "caption": "Hybrid RAG 双路召回与 RRF 重排系统流程图",
            "path": "/assets/rag_rrf_pipeline.png",
        },
        {
            "img_id": "IMG-8802",
            "category": "architecture",
            "caption": "CLIP 图文共享向量空间对比学习示意图",
            "path": "/assets/clip_embedding_space.png",
        },
    ]
    if category_filter:
        assets = [a for a in assets if a["category"] == category_filter]
    return assets


def create_hybrid_rag_registry(retriever: HybridMultimodalRetriever) -> ToolRegistry:
    """工厂函数：将真实的 Stage 2 双路混合检索引擎封装为供 Agent 状态机调用的强类型工具集."""
    reg = ToolRegistry()

    @reg.register()
    async def hybrid_search_docs(
        query: Annotated[str, Field(description="需要检索的技术问题、报错码或架构关键词")],
        top_k: Annotated[int, Field(description="返回高置信度分块数量", ge=1, le=8)] = 3,
    ) -> list[dict[str, object]]:
        """使用 BM25 + 1024维稠密向量 + RRF 融合检索技术文档库，返回带 chunk_id 的权威证据片段."""
        hits = await retriever.retrieve(query=query, top_k=top_k, mode="hybrid", modality="text")
        return [
            {
                "chunk_id": h.chunk.chunk_id,
                "doc_id": h.chunk.doc_id,
                "title": h.chunk.title,
                "rrf_score": h.score,
                "bm25_rank": h.bm25_rank,
                "vector_rank": h.vector_rank,
                "content": h.chunk.content,
            }
            for h in hits
        ]

    @reg.register()
    async def hybrid_search_images(
        semantic_query: Annotated[str, Field(description="目标架构图或样本图片的视觉语义描述")],
        category: Annotated[
            str | None,
            Field(description="可选前置过滤类别标签: architecture / infra / hardware"),
        ] = None,
        top_k: Annotated[int, Field(description="返回匹配图像数量", ge=1, le=5)] = 2,
    ) -> list[dict[str, object]]:
        """使用元数据前置过滤 + 跨模态混合检索查找匹配的图像资产."""
        filters = {"category": category} if category else None
        hits = await retriever.retrieve(
            query=semantic_query,
            top_k=top_k,
            mode="hybrid",
            modality="image",
            metadata_filters=filters,
        )
        return [
            {
                "img_id": h.chunk.chunk_id,
                "title": h.chunk.title,
                "category": h.chunk.metadata.get("category"),
                "path": h.chunk.metadata.get("path"),
                "description": h.chunk.content,
                "rrf_score": h.score,
            }
            for h in hits
        ]

    return reg

