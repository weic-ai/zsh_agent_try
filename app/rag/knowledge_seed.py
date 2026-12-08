"""示例多模态技术知识库种子数据（包含长篇 Markdown 文档与带视觉描述的图像资产）.

说明：
后续你可以随时把自己的 PDF/Markdown 笔记或本地图片通过 `SemanticChunker` 灌入这套检索引擎！
"""

from __future__ import annotations

from app.rag.chunker import DocumentChunk, SemanticChunker


def build_seed_chunks(chunker: SemanticChunker | None = None) -> list[DocumentChunk]:
    ck = chunker or SemanticChunker(chunk_size=260, chunk_overlap=50)
    docs = [
        (
            "DOC-201",
            "高并发向量检索与 HNSW 故障排查手册",
            """
## HNSW 索引参数调优
在大规模图像与文本向量检索中，HNSW 图索引通过 `M`（每个节点最大连接数）和 `efConstruction` 控制建库质量。
线上检索阶段，若发现高维特征召回率偏低，应优先将查询参数 `efSearch` 从默认值 32 提升至 128，可在 P99 延迟增加不到 4ms 的前提下提升 9% 召回率。

## 常见线上故障码排查
当检索网关抛出 `ERR-HNSW-4029` 异常码时，代表内存映射页（mmap）锁定失败且候选队列溢出。
标准处置方案：下调单批次并发 `batch_query_limit` 至 16，并在容器启动参数中解除 `ulimit -l` 内存锁上限。
""",
            {"category": "infra"},
        ),
        (
            "DOC-202",
            "Agent 状态机编排与防失控设计规范",
            """
## 为什么放弃黑盒死循环
无约束的自主智能体在遇到模糊工具报错时，极易陷入重复传递相同错误参数的无限重试风暴，在几分钟内烧光大量 Token。

## 熔断与收敛机制
生产环境必须在状态机层引入 `max_iterations=6` 硬熔断阈值，同时维护已执行动作指纹集合（Action Fingerprint Deduplication）；
一旦检测到连续两次调用同一工具且参数哈希完全一致，立即拦截并强制路由至总结收敛节点。
""",
            {"category": "agent"},
        ),
        (
            "DOC-203",
            "混合 RAG 架构与 RRF 倒数秩融合算法",
            """
## 单路检索的致命短板
纯稠密向量模型将句子压缩为定长浮点数组，虽然擅长捕捉跨表述的语义相似性，但会模糊低频专有编号、函数签名与精确型号。

## 双路召回与 RRF 融合
将 Okapi BM25 稀疏检索与 1024 维稠密向量检索并行召回，采用倒数秩融合公式 `score = sum(1 / (60 + rank))` 合并位次。
相比线性加权，RRF 免去了跨量纲分数归一化难题，在技术问答基准上平均提升 Recall@5 达 15.4%。
""",
            {"category": "rag"},
        ),
    ]

    all_chunks: list[DocumentChunk] = []
    for doc_id, title, body, meta in docs:
        all_chunks.extend(ck.chunk_document(doc_id=doc_id, title=title, raw_text=body, base_metadata=meta))

    # 多模态图像资产分块（联动你原有的图像识别与检索项目：类别标签 + 视觉语义描述联合索引）
    image_assets = [
        DocumentChunk(
            chunk_id="IMG-9001",
            doc_id="IMG-9001",
            title="Hybrid RAG 双路召回与 RRF 重排架构图",
            content="【图像资产 | architecture】展示用户 Query 同时进入 BM25 倒排索引与 1024 维向量库，经 RRF (k=60) 融合后送入 Critic 幻觉校验节点的完整数据流图。",
            modality="image",
            metadata={"category": "architecture", "path": "/assets/hybrid_rag_rrf.png"},
        ),
        DocumentChunk(
            chunk_id="IMG-9002",
            doc_id="IMG-9002",
            title="HNSW 多层跳表近邻图拓扑示意图",
            content="【图像资产 | infra】展示 HNSW Layer-0 至 Layer-3 分层稀疏图导航路径，直观解释 efSearch 参数如何影响近邻搜索视野与耗时。",
            modality="image",
            metadata={"category": "infra", "path": "/assets/hnsw_layers.png"},
        ),
        DocumentChunk(
            chunk_id="IMG-9003",
            doc_id="IMG-9003",
            title="工业相机电路板缺陷检测样本图",
            content="【图像资产 | hardware】PCB 电路板焊点虚焊与元件偏移高清灰度预处理对比样本，用于传统视觉去噪与目标分类测试。",
            modality="image",
            metadata={"category": "hardware", "path": "/assets/pcb_defect_sample.png"},
        ),
    ]
    all_chunks.extend(image_assets)
    return all_chunks
