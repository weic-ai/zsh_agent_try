"""手写多模态混合检索引擎：Okapi BM25 稀疏索引 + 1024 维稠密向量索引 + RRF 倒数秩融合.

核心检索原理：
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

import asyncio
import heapq
import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

try:
    import numpy as np

    _HAS_NUMPY = True
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]
    _HAS_NUMPY = False

from app.core.llm_client import AsyncLLMClient
from app.core.trace import TraceCollector
from app.rag.chunker import DocumentChunk

_ASCII_COMPOUND_RE = re.compile(r"[a-z0-9_]+(?:[-./][a-z0-9_]+)*")
_ASCII_SUBPART_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_CJK_STOP_SINGLETONS = frozenset("的了是在和与或及对为中有就都而并把被请吗呢吧啊")


def _chunk_searchable_text(chunk: DocumentChunk) -> str:
    """统一拼接文档/图片标题与正文内容，确保 BM25 与稠密向量索引均能命中文件名与标题语义."""
    if chunk.title and chunk.title not in chunk.content:
        return f"{chunk.title}\n{chunk.content}"
    return chunk.content


def mixed_tokenize(text: str) -> list[str]:
    """零编译依赖的中英混合分词器：保留完整复合标识符（如 ERR-HNSW-8820）并同步拆分字词子项，提取中文单字与二元词组."""
    lowered = text.lower()
    ascii_tokens = _ASCII_COMPOUND_RE.findall(lowered)
    sub_tokens: list[str] = []
    for tok in ascii_tokens:
        if "-" in tok or "." in tok or "/" in tok:
            sub_tokens.extend(_ASCII_SUBPART_RE.findall(tok))

    cjk_chars = _CJK_CHAR_RE.findall(lowered)
    cjk_bigrams = [cjk_chars[i] + cjk_chars[i + 1] for i in range(len(cjk_chars) - 1)]
    cjk_unigrams = [ch for ch in cjk_chars if ch not in _CJK_STOP_SINGLETONS]
    return ascii_tokens + sub_tokens + cjk_unigrams + cjk_bigrams


@dataclass
class ScoredChunk:
    chunk: DocumentChunk
    score: float
    bm25_rank: int | None = None
    vector_rank: int | None = None


class BM25Index:
    """基于预计算倒排表 (Inverted Posting Lists) 的高性能 Okapi BM25 稀疏检索引擎 (k1=1.5, b=0.75)."""

    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self._n_docs: int = 0
        self._avgdl: float = 1.0
        self._idf: dict[str, float] = {}
        # term -> [(doc_idx, precomputed_bm25_term_weight), ...]
        self._postings: dict[str, list[tuple[int, float]]] = {}

    def build(self, chunks: list[DocumentChunk]) -> None:
        n_docs = len(chunks)
        self._n_docs = n_docs
        self._postings = {}
        self._idf = {}
        if n_docs == 0:
            self._avgdl = 1.0
            return

        doc_tfs: list[Counter[str]] = []
        doc_lens: list[int] = []
        df: Counter[str] = Counter()

        for chunk in chunks:
            tokens = mixed_tokenize(_chunk_searchable_text(chunk))
            tf = Counter(tokens)
            doc_tfs.append(tf)
            doc_lens.append(len(tokens))
            for term in tf.keys():
                df[term] += 1

        avgdl = (sum(doc_lens) / n_docs) or 1.0
        self._avgdl = avgdl
        k1 = self.k1
        b = self.b

        # Lucene 改进版非负 IDF 公式: ln(1 + (N - df + 0.5) / (df + 0.5))
        idf_map = {
            term: math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5))
            for term, freq in df.items()
        }
        self._idf = idf_map

        postings: dict[str, list[tuple[int, float]]] = {term: [] for term in idf_map}
        for doc_idx, tf in enumerate(doc_tfs):
            norm_k = k1 * (1.0 - b + b * (doc_lens[doc_idx] / avgdl))
            for term, freq in tf.items():
                w = idf_map[term] * (freq * (k1 + 1.0)) / (freq + norm_k)
                if w > 0.0:
                    postings[term].append((doc_idx, w))
        self._postings = postings

    def search(
        self,
        query: str,
        top_k: int = 10,
        allowed_indices: set[int] | None = None,
    ) -> list[tuple[int, float]]:
        if self._n_docs == 0 or top_k <= 0:
            return []
        q_counts = Counter(mixed_tokenize(query))
        if not q_counts:
            return []

        use_filter = allowed_indices is not None and len(allowed_indices) < self._n_docs
        if use_filter and not allowed_indices:
            return []

        acc: dict[int, float] = {}
        postings_map = self._postings
        if use_filter and allowed_indices is not None:
            for term, q_mult in q_counts.items():
                plist = postings_map.get(term)
                if not plist:
                    continue
                if q_mult == 1:
                    for doc_idx, w in plist:
                        if doc_idx in allowed_indices:
                            acc[doc_idx] = acc.get(doc_idx, 0.0) + w
                else:
                    qf = float(q_mult)
                    for doc_idx, w in plist:
                        if doc_idx in allowed_indices:
                            acc[doc_idx] = acc.get(doc_idx, 0.0) + w * qf
        else:
            for term, q_mult in q_counts.items():
                plist = postings_map.get(term)
                if not plist:
                    continue
                if q_mult == 1:
                    for doc_idx, w in plist:
                        acc[doc_idx] = acc.get(doc_idx, 0.0) + w
                else:
                    qf = float(q_mult)
                    for doc_idx, w in plist:
                        acc[doc_idx] = acc.get(doc_idx, 0.0) + w * qf

        if not acc:
            return []
        if len(acc) <= top_k:
            return sorted(acc.items(), key=lambda item: item[1], reverse=True)
        return heapq.nlargest(top_k, acc.items(), key=lambda item: item[1])


class DenseVectorIndex:
    """支持 float32 矩阵加速（NumPy 可用时自动启用，纯 Python 兜底）的 L2 归一化余弦向量索引."""

    def __init__(self) -> None:
        self._vectors: list[list[float]] = []
        self._matrix: Any = None  # np.ndarray[float32] of shape (N, D) when numpy is available

    @staticmethod
    def _normalize(vec: list[float]) -> list[float]:
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def build(self, vectors: list[list[float]]) -> None:
        if not vectors:
            self._vectors = []
            self._matrix = None
            return
        if _HAS_NUMPY and np is not None:
            mat = np.asarray(vectors, dtype=np.float32)
            norms = np.linalg.norm(mat, axis=1, keepdims=True)
            norms[norms == 0.0] = 1.0
            self._matrix = mat / norms
            self._vectors = []
        else:
            self._matrix = None
            self._vectors = [self._normalize(v) for v in vectors]

    def search(
        self,
        query_vec: list[float],
        top_k: int = 10,
        allowed_indices: set[int] | None = None,
    ) -> list[tuple[int, float]]:
        if top_k <= 0:
            return []

        if _HAS_NUMPY and np is not None and self._matrix is not None:
            n_docs = int(self._matrix.shape[0])
            if n_docs == 0:
                return []
            q = np.asarray(query_vec, dtype=np.float32)
            q_norm = float(np.linalg.norm(q)) or 1.0
            q = q / q_norm

            if allowed_indices is not None and len(allowed_indices) < n_docs:
                if not allowed_indices:
                    return []
                idx_arr = np.fromiter(allowed_indices, dtype=np.int32, count=len(allowed_indices))
                sims = self._matrix[idx_arr] @ q
                k = min(top_k, len(sims))
                if len(sims) > k:
                    top_local = np.argpartition(sims, -k)[-k:]
                    top_local = top_local[np.argsort(sims[top_local])[::-1]]
                else:
                    top_local = np.argsort(sims)[::-1]
                return [(int(idx_arr[i]), float(sims[i])) for i in top_local]

            sims = self._matrix @ q
            k = min(top_k, n_docs)
            if n_docs > k:
                top_idx = np.argpartition(sims, -k)[-k:]
                top_idx = top_idx[np.argsort(sims[top_idx])[::-1]]
            else:
                top_idx = np.argsort(sims)[::-1]
            return [(int(i), float(sims[i])) for i in top_idx]

        if not self._vectors:
            return []
        q_list = self._normalize(query_vec)
        scored: list[tuple[int, float]] = []
        for idx, doc_vec in enumerate(self._vectors):
            if allowed_indices is not None and idx not in allowed_indices:
                continue
            cos_sim = sum(a * b for a, b in zip(q_list, doc_vec))
            scored.append((idx, cos_sim))
        if len(scored) <= top_k:
            scored.sort(key=lambda item: item[1], reverse=True)
            return scored
        return heapq.nlargest(top_k, scored, key=lambda item: item[1])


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
        """构建 BM25 倒排与稠密向量双索引（CPU 密集步骤卸载至工作线程，不阻塞事件循环）."""
        self.chunks = list(chunks)
        await asyncio.to_thread(self.bm25.build, self.chunks)
        embeddings = await self.llm_client.embed(
            [_chunk_searchable_text(c) for c in self.chunks], tracer=tracer
        )
        await asyncio.to_thread(self.vector.build, embeddings)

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
                mismatch = False
                for k, v in metadata_filters.items():
                    if v is None:
                        continue
                    actual = chunk.metadata.get(k)
                    if k == "kb_scope" and not actual:
                        actual = "admin_private"
                    if actual != v:
                        mismatch = True
                        break
                if mismatch:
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
        query_vector: list[float] | None = None,
        tracer: TraceCollector | None = None,
    ) -> list[ScoredChunk]:
        allowed = self._filter_candidates(modality=modality, metadata_filters=metadata_filters)
        if not allowed:
            return []

        recall_depth = max(top_k * 3, 10)
        bm25_hits: list[tuple[int, float]] = []
        vec_hits: list[tuple[int, float]] = []

        if mode in ("hybrid", "bm25"):
            if len(self.chunks) >= 800:
                bm25_hits = await asyncio.to_thread(
                    self.bm25.search, query, recall_depth, allowed
                )
            else:
                bm25_hits = self.bm25.search(query, top_k=recall_depth, allowed_indices=allowed)

        if mode in ("hybrid", "vector"):
            q_vec = query_vector if query_vector is not None else (await self.llm_client.embed([query], tracer=tracer))[0]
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
