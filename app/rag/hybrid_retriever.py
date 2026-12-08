"""手写多模态混合检索引擎：Okapi BM25 稀疏索引 + 1024 维稠密向量索引 + RRF 倒数秩融合.

面试高频必考原理（务必吃透这三点）：
1. 为什么做双路混合检索 (Hybrid Search)？
   - 稠密向量 (Dense Embedding) 擅长“语义同义改写”（如搜“防止智能体死循环”能命中“max_iterations 硬熔断”），
     但对罕见报错码、芯片型号、精确函数名（如 `ERR-4029`、`efSearch=128`）极度迟钝；
   - BM25 稀疏检索基于词频 (TF) 饱和与逆文档频率 (IDF)，专治精确专有名词匹配；两者天然互补！
2. 为什么融合用 RRF (Reciprocal Rank Fusion) 而不是 `0.5 * bm25_score + 0.5 * cosine_score`？
   - BM25 分数无上界（可能是 1.2 也可能是 18.7），而余弦相似度在 [-1, 1] 之间，量纲和分布完全不同，直接加权极不稳定；
   - RRF 只利用**排名位次**：`RRF_score(d) = Σ 1 / (k + rank_i(d))`（工业界标准常数 `k = 60`），无需调参归一化！
3. 元数据前置过滤下推 (Pre-filtering Pushdown)：
   - 结合图像资产的 `modality` / `category` 标签在算分前先过滤候选集，避免 Top-K 后置裁剪导致“召回塌陷”。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

from app.core.llm_client import AsyncLLMClient
from app.core.trace import TraceCollector
from app.rag.chunker import DocumentChunk

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_]+(?:-[a-z0-9_]+)*")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def mixed_tokenize(text: str) -> list[str]:
    """零第三方编译依赖的中英混合分词器：保留完整英文术语/错误码，同时提取中文单字与二元词组 (Bigram)."""
    lowered = text.lower()
    ascii_tokens = _ASCII_TOKEN_RE.findall(lowered)
    cjk_chars = _CJK_CHAR_RE.findall(lowered)
    cjk_bigrams = [cjk_chars[i] + cjk_chars[i + 1] for i in range(len(cjk_chars) - 1)]
    return ascii_tokens + cjk_chars + cjk_bigrams


@dataclass
class ScoredChunk:
    chunk: DocumentChunk
    score: float
    bm25_rank: int | None = None
    vector_rank: int | None = None


class BM25Index:
    """手写标准 Okapi BM25 稀疏倒排评分器 (k1=1.5, b=0.75)."""

    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self._chunks: list[DocumentChunk] = []
        self._doc_tfs: list[Counter[str]] = []
        self._doc_lens: list[int] = []
        self._avgdl: float = 1.0
        self._idf: dict[str, float] = {}

    def build(self, chunks: list[DocumentChunk]) -> None:
        self._chunks = list(chunks)
        self._doc_tfs = []
        self._doc_lens = []
        df: Counter[str] = Counter()

        for chunk in self._chunks:
            tokens = mixed_tokenize(chunk.content)
            tf = Counter(tokens)
            self._doc_tfs.append(tf)
            self._doc_lens.append(len(tokens))
            for term in tf.keys():
                df[term] += 1

        n_docs = len(self._chunks)
        self._avgdl = (sum(self._doc_lens) / n_docs) if n_docs else 1.0
        # Lucene 改进版非负 IDF 公式: ln(1 + (N - df + 0.5) / (df + 0.5))
        self._idf = {
            term: math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5))
            for term, freq in df.items()
        }

    def search(
        self,
        query: str,
        top_k: int = 10,
        allowed_indices: set[int] | None = None,
    ) -> list[tuple[int, float]]:
        q_terms = mixed_tokenize(query)
        scored: list[tuple[int, float]] = []

        for idx, tf in enumerate(self._doc_tfs):
            if allowed_indices is not None and idx not in allowed_indices:
                continue
            dl = self._doc_lens[idx]
            score = 0.0
            for term in q_terms:
                freq = tf.get(term, 0)
                if freq == 0:
                    continue
                idf = self._idf.get(term, 0.0)
                denom = freq + self.k1 * (1.0 - self.b + self.b * (dl / self._avgdl))
                score += idf * (freq * (self.k1 + 1.0)) / denom
            if score > 0.0:
                scored.append((idx, score))

        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:top_k]


class DenseVectorIndex:
    """支持 L2 归一化余弦相似度计算与前置过滤的稠密向量索引."""

    def __init__(self) -> None:
        self._vectors: list[list[float]] = []

    @staticmethod
    def _normalize(vec: list[float]) -> list[float]:
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def build(self, vectors: list[list[float]]) -> None:
        self._vectors = [self._normalize(v) for v in vectors]

    def search(
        self,
        query_vec: list[float],
        top_k: int = 10,
        allowed_indices: set[int] | None = None,
    ) -> list[tuple[int, float]]:
        q = self._normalize(query_vec)
        scored: list[tuple[int, float]] = []
        for idx, doc_vec in enumerate(self._vectors):
            if allowed_indices is not None and idx not in allowed_indices:
                continue
            # 单位向量点积等价于余弦相似度 Cosine Similarity
            cos_sim = sum(a * b for a, b in zip(q, doc_vec))
            scored.append((idx, cos_sim))

        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:top_k]


class HybridMultimodalRetriever:
    """统一管理文本分块与图像资产的双路召回 + RRF 融合检索引擎."""

    def __init__(self, llm_client: AsyncLLMClient, rrf_k: int = 60) -> None:
        self.llm_client = llm_client
        self.rrf_k = rrf_k
        self.chunks: list[DocumentChunk] = []
        self.bm25 = BM25Index()
        self.vector = DenseVectorIndex()

    async def index_chunks(
        self,
        chunks: list[DocumentChunk],
        tracer: TraceCollector | None = None,
    ) -> None:
        """构建 BM25 倒排与稠密向量双索引."""
        self.chunks = list(chunks)
        self.bm25.build(self.chunks)
        embeddings = await self.llm_client.embed([c.content for c in self.chunks], tracer=tracer)
        self.vector.build(embeddings)

    def _filter_candidates(
        self,
        modality: str | None = None,
        metadata_filters: dict[str, Any] | None = None,
    ) -> set[int]:
        allowed: set[int] = set()
        for idx, chunk in enumerate(self.chunks):
            if modality and chunk.modality != modality:
                continue
            if metadata_filters:
                if any(chunk.metadata.get(k) != v for k, v in metadata_filters.items() if v is not None):
                    continue
            allowed.add(idx)
        return allowed

    async def retrieve(
        self,
        query: str,
        top_k: int = 5,
        mode: str = "hybrid",  # "hybrid" | "bm25" | "vector"（支持消融对比实验！）
        modality: str | None = None,
        metadata_filters: dict[str, Any] | None = None,
        tracer: TraceCollector | None = None,
    ) -> list[ScoredChunk]:
        allowed = self._filter_candidates(modality=modality, metadata_filters=metadata_filters)
        if not allowed:
            return []

        recall_depth = max(top_k * 3, 10)
        bm25_hits: list[tuple[int, float]] = []
        vec_hits: list[tuple[int, float]] = []

        if mode in ("hybrid", "bm25"):
            bm25_hits = self.bm25.search(query, top_k=recall_depth, allowed_indices=allowed)

        if mode in ("hybrid", "vector"):
            q_vec = (await self.llm_client.embed([query], tracer=tracer))[0]
            vec_hits = self.vector.search(q_vec, top_k=recall_depth, allowed_indices=allowed)

        if mode == "bm25":
            return [
                ScoredChunk(chunk=self.chunks[idx], score=round(score, 4), bm25_rank=rank)
                for rank, (idx, score) in enumerate(bm25_hits[:top_k], start=1)
            ]

        if mode == "vector":
            return [
                ScoredChunk(chunk=self.chunks[idx], score=round(score, 4), vector_rank=rank)
                for rank, (idx, score) in enumerate(vec_hits[:top_k], start=1)
            ]

        # RRF 倒数秩融合核心计算: score(d) = Σ 1 / (rrf_k + rank)
        rrf_scores: dict[int, float] = {}
        bm25_ranks: dict[int, int] = {}
        vec_ranks: dict[int, int] = {}

        for rank, (idx, _) in enumerate(bm25_hits, start=1):
            bm25_ranks[idx] = rank
            rrf_scores[idx] = rrf_scores.get(idx, 0.0) + 1.0 / (self.rrf_k + rank)

        for rank, (idx, _) in enumerate(vec_hits, start=1):
            vec_ranks[idx] = rank
            rrf_scores[idx] = rrf_scores.get(idx, 0.0) + 1.0 / (self.rrf_k + rank)

        ranked_indices = sorted(rrf_scores.keys(), key=lambda i: rrf_scores[i], reverse=True)[:top_k]
        return [
            ScoredChunk(
                chunk=self.chunks[idx],
                score=round(rrf_scores[idx], 6),
                bm25_rank=bm25_ranks.get(idx),
                vector_rank=vec_ranks.get(idx),
            )
            for idx in ranked_indices
        ]
