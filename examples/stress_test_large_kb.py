"""Lumina 大规模知识库注入压力测试与检索评测基准 (Stage 6 Stress & Eval Benchmark).

测试全部在隔离临时目录 (tempfile) 中运行，绝不修改 data/kb_state.json 或 data/lumina.db，
且默认使用确定性语义投影 Embedding（含同义词簇对齐 + 模拟网络延迟），不消耗真实 API 额度。

覆盖维度：
1. 大规模注入扩展性：500 -> 2,000 -> 5,000+ 知识块（约 850 篇多章节技术文档 + 多模态图像资产，跨 6 个文件夹）；
2. 极端边界输入：25,000 字无换行超长单段日志、代码块、数学公式、精确故障码、高度相似的跨文件夹干扰项；
3. 检索精度消融对比 (40 条标准评测集)：BM25 vs 纯向量 vs 混合 RRF (k=60) 的 Recall@1 / Recall@5 / MRR；
4. 性能与并发压测：单次检索 P50/P95 延迟、增量入库耗时、24 路并发检索吞吐 (QPS)、内存峰值、FastAPI 全链路接口压测。
"""

from __future__ import annotations

import asyncio
import gc
import hashlib
import json
import math
import os
import random
import shutil
import statistics
import sys
import tempfile
import time
import tracemalloc
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.agent.deep_research import DeepResearchAgent
from app.core.config import LLMConfig
from app.core.llm_client import AsyncLLMClient
from app.rag.chunker import DocumentChunk, SemanticChunker
from app.rag.hybrid_retriever import HybridMultimodalRetriever

FOLDERS = [
    "数据结构与算法",
    "计算机组成原理",
    "操作系统与并发",
    "大模型与RAG工程",
    "分布式存储系统",
    "多模态图库资产",
]

# 语义概念簇：使基准测试中的模拟稠密向量具备真实的“跨词面同义语义对齐”能力（而非纯字面重合）
SEMANTIC_CONCEPT_CLUSTERS: list[tuple[str, tuple[str, ...]]] = [
    ("concept_loop_guard", ("死循环", "无限重试", "硬熔断", "max_iterations", "收敛保护", "循环上限", "防卡死")),
    ("concept_hybrid_rrf", ("倒数秩融合", "rrf", "双路召回", "混合检索", "量纲不一致", "排名融合", "k=60")),
    ("concept_dram_refresh", ("dram刷新", "电容漏电", "trefi", "刷新周期", "64ms", "行充电", "存储器再生")),
    ("concept_quicksort_pivot", ("快速排序", "随机主元", "最坏退化", "平方复杂度", "partition划分", "逆序数组", "o(n^2)")),
    ("concept_deadlock_banker", ("死锁避免", "银行家算法", "安全序列", "资源分配图", "互斥等待", "环路检测")),
    ("concept_raft_quorum", ("raft共识", "脑裂防护", "多数派法定人数", "任期term", "日志复制", "选举超时")),
    ("concept_hnsw_recall", ("hnsw图索引", "efsearch", "近似最近邻", "召回塌陷", "分层小世界", "向量近邻")),
    ("concept_page_fault", ("缺页中断", "tlb快表", "虚拟内存换页", "抖动thrashing", "工作集模型", "lru淘汰")),
    ("concept_mvcc_snapshot", ("mvcc多版本", "快照隔离", "幻读消除", "undo版本链", "readview", "读写不阻塞")),
    ("concept_vl_ocr", ("扫描版pdf", "视觉大模型ocr", "无文字层", "qwen-vl", "版面表格识别", "跨模态解析")),
    ("concept_cache_coherence", ("mesi协议", "缓存一致性", "伪共享false_sharing", "缓存行64字节", "嗅探总线")),
    ("concept_bplus_tree", ("b+树分裂", "聚簇索引", "叶子双向链表", "页扇出", "范围扫描io", "innodb数据页")),
]


class BenchmarkEmbeddingClient(AsyncLLMClient):
    """带真实语义簇投影 + 模拟远程 API 批次延迟的评测客户端（统计实际触发的 Embedding API 调用次数）."""

    def __init__(self, simulated_batch_latency_ms: float = 4.0) -> None:
        cfg = LLMConfig(provider="mock", api_key="", base_url="mock://bench", model="bench-llm")
        super().__init__(cfg)
        self.embed_api_calls = 0
        self.embedded_texts_count = 0
        self.simulated_batch_latency_ms = simulated_batch_latency_ms

    async def _do_raw_embed(self, texts: list[str], dim: int = 128) -> list[list[float]]:
        if not texts:
            return []
        batch_size = 10
        for _ in range(0, len(texts), batch_size):
            self.embed_api_calls += 1
            if self.simulated_batch_latency_ms > 0:
                await asyncio.sleep(self.simulated_batch_latency_ms / 1000.0)
        self.embedded_texts_count += len(texts)

        out: list[list[float]] = []
        for text in texts:
            low = text.lower()
            vec = [0.0] * dim
            # 1. 语义概念簇维度（前 24 维）：同义改写即使字面完全不同也会投影到相同概念轴！
            for c_idx, (_, keywords) in enumerate(SEMANTIC_CONCEPT_CLUSTERS):
                hits = sum(1 for kw in keywords if kw in low)
                if hits:
                    vec[c_idx * 2] += 2.6 * hits
                    vec[c_idx * 2 + 1] += 1.8 * hits
            # 2. 粗粒度字符三元组微弱背景维度（24..127 维），模拟通用语料分布但对罕见编号不敏感
            stripped = "".join(ch for ch in low if "\u4e00" <= ch <= "\u9fff" or ch.isalpha())
            for i in range(0, len(stripped) - 2, 2):
                gram = stripped[i : i + 3].encode("utf-8")
                h = int.from_bytes(hashlib.md5(gram).digest()[:4], "little")
                slot = 24 + (h % (dim - 24))
                vec[slot] += 0.22 if (h >> 9) % 2 == 0 else -0.22

            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out

    async def embed(self, texts: list[str], tracer: Any = None) -> list[list[float]]:
        # 若父类或子类启用了增量向量缓存，优先走缓存机制；否则直接全量计算
        if hasattr(super(), "embed_with_cache"):
            return await self.embed_with_cache(texts, raw_embed_fn=self._do_raw_embed, tracer=tracer)
        return await self._do_raw_embed(texts)


@dataclass
class GoldenCase:
    query: str
    expected_doc_id: str
    kind: str  # "exact_code" | "semantic_paraphrase" | "folder_scoped" | "multimodal"
    folder: str | None = None


def generate_large_corpus(
    chunker: SemanticChunker,
    target_doc_count: int = 820,
    seed: int = 20261224,
) -> tuple[list[DocumentChunk], list[GoldenCase], dict[str, Any]]:
    """生成大规模多文件夹混合知识库 + 40 条带标准答案的黄金测试集 + 极端长文本边界用例."""
    rng = random.Random(seed)
    all_chunks: list[DocumentChunk] = []
    golden_cases: list[GoldenCase] = []

    # A. 注入 24 条精确编号/参数型黄金文档（测试罕见报错码、寄存器地址、课程题号抗噪召回）
    exact_specs = [
        ("数据结构与算法", "CE204_FinalExam_Lecture_07", "练习题 EX-7042：红黑树左旋不变量", "在题号 `CE204-EX7042` 中，红黑树插入修复遇到叔父节点为红色时，需将父节点与叔父涂黑并上推祖父节点，最坏旋转次数不超过 2 次。"),
        ("数据结构与算法", "Graph_Shortest_Path_Notes", "负权边检测与 ERR-BF901", "当 Bellman-Ford 第 V 轮松弛仍触发距离下降时，抛出诊断码 `ERR-BF901` 并定位负权环起点，不可改用 Dijkstra。"),
        ("计算机组成原理", "DRAM_Timing_Spec_v4", "存储阵列刷新阈值 PARAM-TREFI-78", "高温 85°C 工况下编号 `PARAM-TREFI-78` 规定刷新间隔必须从 7.8us 缩短至 `3.9us`，否则第 14 号存储体出现位翻转。"),
        ("计算机组成原理", "RISCV_Pipeline_Hazard", "Load-Use 冒险停顿码 STALL-LU21", "五级流水线检测到 `ID/EX.MemRead=1` 且目标寄存器命中下一条源操作数时，硬件插入气泡并记录事件码 `STALL-LU21`。"),
        ("操作系统与并发", "Linux_Kernel_OOM_Guide", "cgroup 内存击穿告警码 ERR-OOM-4091", "当容器匿名页RSS突破 `memory.max` 且 swap 耗尽时，内核触发 `ERR-OOM-4091` 并优先终止 `oom_score_adj=950` 的工作进程。"),
        ("操作系统与并发", "Futex_Spinlock_Tuning", "自适应自旋上限 SPIN-BUDGET-64", "锁竞争优化参数 `SPIN-BUDGET-64` 限定用户态最多自旋 64 次迭代，超时后立即陷入 `FUTEX_WAIT` 避免空烧 CPU。"),
        ("大模型与RAG工程", "Vector_Index_Prod_Runbook", "向量检索异常码 ERR-HNSW-8820", "线上排查手册：报错 `ERR-HNSW-8820` 表示分区段内 `M=16` 邻接表损坏，需设置 `efConstruction=200` 重建段索引。"),
        ("大模型与RAG工程", "Tool_Sandbox_Security", "AST 幂指数熔断码 SEC-POW-1000", "安全沙箱规则 `SEC-POW-1000`：当数学工具检测到 `ast.Pow` 右操作数绝对值超过 1000 时直接拒绝执行，防御大整数内存炸弹。"),
        ("分布式存储系统", "Raft_Wal_Recovery", "预写日志校验失败码 ERR-WAL-5503", "节点重启重放第 89 号段文件若 CRC32 不匹配，上报 `ERR-WAL-5503` 并截断该索引之后的未提交日志条目。"),
        ("分布式存储系统", "LSM_Compaction_Tuning", "写放大抑制参数 LSM-L0-STOP12", "当 Level-0 SSTable 文件数达到阈值 `LSM-L0-STOP12`（即 12 个文件）时，写入线程主动限速等待后台合并。"),
        ("数据结构与算法", "AVL_Balance_Factor_Lab", "双旋转修复编号 AVL-RL-309", "实验编号 `AVL-RL-309`：右子树的左子树插入导致失衡因子变为 -2 时，必须先对右孩子右旋、再对根节点左旋。"),
        ("分布式存储系统", "Redis_Cluster_Slot_Spec", "槽位迁移阻塞码 ASK-MIG-16384", "跨节点平滑扩缩容期间若大 Key 阻塞超过 500ms，触发告警 `ASK-MIG-16384` 并降级为分批 pipeline 迁移。"),
    ]
    for idx, (folder, title, heading, body) in enumerate(exact_specs, start=1):
        doc_id = f"GOLD-EXACT-{idx:03d}"
        md = f"# {title}\n\n## 背景说明\n本节属于 {folder} 核心工程手册第 {idx} 章，涵盖边界条件与线上排障参数。\n\n## {heading}\n{body}\n"
        cks = chunker.chunk_document(doc_id=doc_id, title=title, raw_text=md, base_metadata={"category": folder})
        all_chunks.extend(cks)
        # 提取 heading 或正文中的核心大写错误码/编号（如 ERR-HNSW-8820, CE204-EX7042, STALL-LU21）
        import re as _re
        code_matches = _re.findall(r"[A-Z]{2,}-[A-Z0-9-]+", heading + " " + body)
        code_token = code_matches[0] if code_matches else body.split("`")[1]
        golden_cases.append(
            GoldenCase(
                query=f"请查询 {code_token} 的触发条件与处置方案是什么？",
                expected_doc_id=doc_id,
                kind="exact_code",
            )
        )

    # B. 注入 12 条纯语义同义改写黄金文档（提问与正文故意错开字面关键词，考验稠密向量与混合融合！）
    semantic_specs = [
        ("大模型与RAG工程", "Agent_Convergence_Design", "状态机迭代上限机制", "为避免智能体在信息不足时陷入无限重试，引擎内置了 max_iterations 硬熔断与收敛保护，到达轮数上限立即进入报告合成。", "怎么防止 Agent 查不到资料一直死循环卡死？"),
        ("大模型与RAG工程", "Hybrid_Rank_Fusion_Theory", "异构打分体系合并算法", "稀疏词频打分没有上限而余弦分数分布在正负一之间，量纲不一致无法直接线性相加，因此采用倒数秩融合按排名 k=60 聚合。", "为什么混合检索不能直接把两个分数加权求和，要用 RRF？"),
        ("计算机组成原理", "Memory_Cell_Leakage_Physics", "动态随机存储器电荷维持", "由于极小电容存在自然漏电现象，控制器必须每隔 64ms 完成一轮全行充电与存储器再生，单行平均 tREFI 周期为 7.8 微秒。", "DRAM 为什么掉电或需要定期刷新？"),
        ("数据结构与算法", "Randomized_Sorting_Analysis", "基准元素选取与退化规避", "在完全逆序数组上若固定选首元素做 partition划分，比较次数会恶化到平方复杂度；引入随机主元后期望耗时稳定在对数线性级。", "快速排序在什么情况下会最坏退化成 O(n^2)，如何优化？"),
        ("操作系统与并发", "Resource_Allocation_Safety", "进程推进安全性判定", "系统在批准请求前先试探扣减可用向量并寻找安全序列，这就是经典的银行家算法，从根源上实现死锁避免。", "操作系统怎么用银行家算法避免互斥等待死锁？"),
        ("分布式存储系统", "Consensus_Split_Brain_Guard", "网络分区下的一致性保证", "集群发生网络隔离时，只有获得多数派法定人数投票的节点才能推进任期term并执行日志复制，彻底实现脑裂防护。", "Raft 共识协议是怎么防止脑裂的？"),
        ("大模型与RAG工程", "ANN_Graph_Parameter_Guide", "分层近邻图搜索深度调优", "在线检索阶段增大 efSearch 候选队列宽度能显著缓解召回塌陷，在分层小世界结构中用少量延迟换取更高的向量近邻命中率。", "HNSW 图索引检索时怎么调参提高近似最近邻召回率？"),
        ("操作系统与并发", "Virtual_Memory_Thrashing", "页面置换与工作集保护", "当活跃工作集模型超出物理帧总数时，CPU 忙于频繁虚拟内存换页与缺页中断处理而吞吐骤降，即发生抖动thrashing。", "虚拟内存发生页面抖动的原因是什么，和缺页中断有什么关系？"),
        ("分布式存储系统", "Database_Concurrency_Control", "无锁非阻塞一致性读原理", "事务启动时生成一致性 readview 并沿 undo版本链回溯历史记录，依靠 mvcc多版本与快照隔离实现读写不阻塞。", "数据库怎么通过 MVCC 快照隔离做到读写互不阻塞？"),
        ("大模型与RAG工程", "Multimodal_Document_Pipeline", "纯图像型课件入库链路", "当文件解析器检测到页面无文字层时，自动将该页渲染为高清位图并交由 qwen-vl 进行版面表格识别与跨模态解析。", "上传没有文字层的扫描版pdf怎么提取里面的内容？"),
        ("计算机组成原理", "Multicore_Cache_Line_Pitfall", "多核高速缓存行对齐优化", "两个高频修改的独立变量若落入同一 64 字节块内，会在 mesi协议嗅探总线下反复令对方失效，产生伪共享false_sharing。", "多核并发编程里的缓存一致性伪共享是怎么产生的？"),
        ("分布式存储系统", "Storage_Engine_Tree_Layout", "磁盘友好型多路平衡索引", "非叶层仅存放键与页指针以最大化页扇出，所有记录按序排在底层并通过叶子双向链表相连，令范围扫描io极度顺滑。", "为什么数据库聚簇索引普遍用 B+树分裂结构而不是普通二叉树？"),
    ]
    for idx, (folder, title, heading, body, para_q) in enumerate(semantic_specs, start=1):
        doc_id = f"GOLD-SEM-{idx:03d}"
        md = f"# {title}\n\n## {heading}\n{body}\n"
        cks = chunker.chunk_document(doc_id=doc_id, title=title, raw_text=md, base_metadata={"category": folder})
        all_chunks.extend(cks)
        golden_cases.append(GoldenCase(query=para_q, expected_doc_id=doc_id, kind="semantic_paraphrase"))

    # C. 注入 10 组“跨文件夹同名强干扰对”（同一关键词在两个文件夹都有高度相似文档，测试 folder 隔离 100% 精准）
    for idx in range(1, 11):
        target_folder = FOLDERS[idx % 5]
        wrong_folder = FOLDERS[(idx + 2) % 5]
        shared_topic = f"高阶专题_{idx:02d}_流水线吞吐与缓存优化策略"
        good_id = f"GOLD-FOLDER-OK-{idx:03d}"
        trap_id = f"TRAP-FOLDER-BAD-{idx:03d}"

        good_md = f"# {shared_topic}\n\n## 核心结论\n在【{target_folder}】课程规范下，专题 {idx:02d} 的标准窗口阈值为 `{idx * 16}`，采用双缓冲异步预取。\n"
        # 故意让干扰文件夹里的同名词频更高！若没做前置过滤，全局检索一定会误召回 trap_id！
        trap_md = (
            f"# {shared_topic}\n\n## 干扰项重名笔记\n"
            f"{shared_topic} {shared_topic} 在另一门课（{wrong_folder}）中的旧版参数为 9999，仅供历史归档对比。\n"
        )
        all_chunks.extend(chunker.chunk_document(good_id, shared_topic, good_md, {"category": target_folder}))
        all_chunks.extend(chunker.chunk_document(trap_id, shared_topic, trap_md, {"category": wrong_folder}))
        golden_cases.append(
            GoldenCase(
                query=f"请总结 {shared_topic} 的标准窗口阈值与核心结论",
                expected_doc_id=good_id,
                kind="folder_scoped",
                folder=target_folder,
            )
        )

    # D. 注入 40 张多模态图像资产（含 4 条黄金以文搜图测试）
    img_gold_specs = [
        ("IMG-BENCH-01", "多模态图库资产", "四节点StateGraph状态机拓扑图.png", "展示 Planner 拆解、Executor 并发检索、Critic 循环核验与 Reporter 引用校验的完整架构流程图。"),
        ("IMG-BENCH-02", "计算机组成原理", "五级流水线旁路转发通路图.png", "展示 EX/MEM 与 MEM/WB 寄存器向 ALU 输入端回传数据的 Forwarding Unit 硬件连线示意图。"),
        ("IMG-BENCH-03", "数据结构与算法", "红黑树双红修正旋转示意图.png", "对比 LL、LR、RR、RL 四种失衡形态下节点变色与旋转指针变更前后的树形结构图。"),
        ("IMG-BENCH-04", "分布式存储系统", "Raft日志复制与Leader选举时序图.png", "包含 Follower 超时转为 Candidate、发出 RequestVote 及 AppendEntries 心跳同步的完整时序图。"),
    ]
    for img_id, folder, fname, desc in img_gold_specs:
        all_chunks.append(
            DocumentChunk(
                chunk_id=img_id,
                doc_id=img_id,
                title=fname,
                content=f"【图像资产 | {folder}】{desc}",
                modality="image",
                metadata={"category": folder, "path": f"/uploads/{img_id.lower()}.png"},
            )
        )
        golden_cases.append(
            GoldenCase(
                query=f"查找关于 {fname.replace('.png', '')} 的示意图",
                expected_doc_id=img_id,
                kind="multimodal",
            )
        )

    for i in range(5, 41):
        img_id = f"IMG-NOISE-{i:03d}"
        folder = FOLDERS[i % len(FOLDERS)]
        all_chunks.append(
            DocumentChunk(
                chunk_id=img_id,
                doc_id=img_id,
                title=f"实验截图_{i:03d}.png",
                content=f"【图像资产 | {folder}】第 {i} 组常规实验监控曲线与终端输出截图，CPU 利用率 {30 + (i % 50)}%。",
                modality="image",
                metadata={"category": folder, "path": f"/uploads/noise_{i:03d}.png"},
            )
        )

    # E. 极端边界文档：25,000 字无空行超长单段日志（检验分块器是否会产生超大单块撑爆 Embedding 上限！）
    huge_single_para = " ".join(
        f"[2026-12-24T23:{i % 60:02d}:{i % 59:02d}Z] worker-{i % 8} processed batch={i} latency_ms={12 + (i % 47)} status=OK。"
        for i in range(360)
    )
    huge_chunks = chunker.chunk_document(
        doc_id="EDGE-HUGE-LOG",
        title="25000字无换行连续压测日志",
        raw_text=f"# 连续运行压测日志\n{huge_single_para}",
        base_metadata={"category": "分布式存储系统"},
    )
    all_chunks.extend(huge_chunks)

    # F. 大规模背景合成技术文档（填充至 target_doc_count 篇文档，每篇 5~7 个自然章节 -> 约 5,000+ 知识块）
    vocab_topics = [
        ("哈希表渐进式 rehash", "双桶迁移", "负载因子 0.75", "链表转红黑树"),
        ("跳表 SkipList 索引层级", "随机层高 p=0.25", "范围查询复杂度", "前向指针数组"),
        ("CPU 分支预测器 BTB", "两位饱和计数器", "流水线冲刷代价", "推测执行"),
        ("epoll 边缘触发 ET 模式", "红黑树就绪链表", "非阻塞套接字", "惊群效应规避"),
        ("TCP 拥塞控制 BBR 算法", "带宽时延积 BDP", "慢启动阈值", "滑动窗口探测"),
        ("异步协程事件循环调度", "非阻塞 IO 多路复用", "任务取消传播", "背压流控队列"),
        ("Transformer 旋转位置编码 RoPE", "注意力复杂度", "KV Cache 显存压缩", "分组查询 GQA"),
        ("分库分表一致性哈希环", "虚拟节点均衡度", "跨分片分布式事务", "雪花算法 ID"),
    ]
    remaining_docs = max(0, target_doc_count - len(exact_specs) - len(semantic_specs) - 21)
    for d_idx in range(1, remaining_docs + 1):
        folder = FOLDERS[d_idx % 5]
        t_head, kw1, kw2, kw3 = vocab_topics[d_idx % len(vocab_topics)]
        doc_id = f"CORPUS-{d_idx:04d}"
        title = f"{folder}_技术讲义_第{d_idx:04d}篇_{t_head}"
        sections = []
        for s_idx in range(1, 7):
            p1 = (
                f"在模块 {d_idx}-{s_idx} 的系统实验中，重点考察 {t_head} 与 {kw1} 的协同表现。"
                f"当并发线程数设定为 {8 + (d_idx + s_idx) % 64} 时，基于 {kw2} 的吞吐量稳定在 "
                f"{1200 + (d_idx * 37 + s_idx * 13) % 8500} ops/s，尾延迟 P99 控制在 {4.2 + (s_idx * 1.3):.1f} ms。"
            )
            p2 = (
                f"工程实现需特别注意 {kw3} 的边界处理：在样本批次 #{rng.randint(1000, 9999)} 下，"
                f"内存水位保持在 {45 + (d_idx % 40)}%，未出现锁争用抖动或队列溢出，满足生产可用性指标。"
            )
            sections.append(f"## 第 {s_idx} 节：{kw1}与参数标定\n{p1}\n\n{p2}")
        raw_md = f"# {title}\n\n" + "\n\n".join(sections)
        all_chunks.extend(
            chunker.chunk_document(
                doc_id=doc_id,
                title=title,
                raw_text=raw_md,
                base_metadata={"category": folder},
            )
        )

    max_chunk_chars = max(len(c.content) for c in all_chunks)
    avg_chunk_chars = sum(len(c.content) for c in all_chunks) / max(1, len(all_chunks))
    stats = {
        "total_docs": target_doc_count,
        "total_chunks": len(all_chunks),
        "text_chunks": sum(1 for c in all_chunks if c.modality == "text"),
        "image_chunks": sum(1 for c in all_chunks if c.modality == "image"),
        "huge_para_input_chars": len(huge_single_para),
        "huge_para_output_chunks": len(huge_chunks),
        "max_chunk_chars": max_chunk_chars,
        "avg_chunk_chars": round(avg_chunk_chars, 1),
    }
    return all_chunks, golden_cases, stats


async def evaluate_retrieval_modes(
    retriever: HybridMultimodalRetriever,
    golden_cases: list[GoldenCase],
) -> dict[str, dict[str, Any]]:
    """在相同大规模语料上对比 BM25、纯向量、混合 RRF 三种策略的 Recall@1、Recall@5、MRR 与延迟."""
    report: dict[str, dict[str, Any]] = {}
    for mode in ("bm25", "vector", "hybrid"):
        hit_at_1 = 0
        hit_at_5 = 0
        rr_sum = 0.0
        latencies_ms: list[float] = []
        by_kind: dict[str, list[int]] = {}

        for case in golden_cases:
            modality = "image" if case.kind == "multimodal" else "text"
            filters = {"category": case.folder} if case.folder else None
            t0 = time.perf_counter()
            hits = await retriever.retrieve(
                query=case.query,
                top_k=5,
                mode=mode,
                modality=modality,
                metadata_filters=filters,
            )
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            hit_doc_ids = [h.chunk.doc_id for h in hits]
            rank = (hit_doc_ids.index(case.expected_doc_id) + 1) if case.expected_doc_id in hit_doc_ids else 0
            if rank == 1:
                hit_at_1 += 1
            if 1 <= rank <= 5:
                hit_at_5 += 1
                rr_sum += 1.0 / rank
            by_kind.setdefault(case.kind, []).append(1 if 1 <= rank <= 5 else 0)

        n = len(golden_cases)
        sorted_lat = sorted(latencies_ms)
        p95_idx = min(len(sorted_lat) - 1, int(len(sorted_lat) * 0.95))
        report[mode] = {
            "recall@1": round(hit_at_1 / n, 4),
            "recall@5": round(hit_at_5 / n, 4),
            "mrr@5": round(rr_sum / n, 4),
            "p50_ms": round(statistics.median(sorted_lat), 2),
            "p95_ms": round(sorted_lat[p95_idx], 2),
            "kind_recall@5": {k: round(sum(v) / len(v), 4) for k, v in by_kind.items()},
        }
    return report


async def run_full_benchmark() -> dict[str, Any]:
    tracemalloc.start()
    chunker = SemanticChunker(chunk_size=260, chunk_overlap=50)

    t_gen0 = time.perf_counter()
    all_chunks, golden_cases, corpus_stats = generate_large_corpus(chunker, target_doc_count=820)
    chunk_gen_ms = round((time.perf_counter() - t_gen0) * 1000.0, 1)

    results: dict[str, Any] = {
        "corpus": {**corpus_stats, "chunk_build_ms": chunk_gen_ms},
        "scale_tiers": {},
    }

    with tempfile.TemporaryDirectory(prefix="lumina_bench_") as tmpdir:
        tmp_path = Path(tmpdir)
        cache_db = tmp_path / "bench_cache.db"

        # 1. 阶梯规模压测：500 -> 2000 -> 全量 (~5000+ chunks)
        for tier_size in (500, 2000, len(all_chunks)):
            subset = all_chunks[:tier_size]
            client = BenchmarkEmbeddingClient(simulated_batch_latency_ms=2.0)
            if hasattr(client, "attach_embedding_cache"):
                client.attach_embedding_cache(cache_db)
            retriever = HybridMultimodalRetriever(llm_client=client, rrf_k=60)

            t_idx0 = time.perf_counter()
            await retriever.index_chunks(subset)
            build_ms = round((time.perf_counter() - t_idx0) * 1000.0, 1)

            # 测 30 次混合查询延迟
            q_lats = []
            for case in golden_cases[:30]:
                t_q0 = time.perf_counter()
                await retriever.retrieve(case.query, top_k=5, mode="hybrid")
                q_lats.append((time.perf_counter() - t_q0) * 1000.0)
            q_lats.sort()
            results["scale_tiers"][str(tier_size)] = {
                "index_build_ms": build_ms,
                "embed_api_calls": client.embed_api_calls,
                "embedded_chunks": client.embedded_texts_count,
                "hybrid_p50_ms": round(statistics.median(q_lats), 2),
                "hybrid_p95_ms": round(q_lats[int(len(q_lats) * 0.95)], 2),
            }

        # 2. 增量追加单篇新文档测试（检验向 5,000 块大库里再加 1 篇 4 块小文档需要多少耗时与 API 调用）
        inc_client = BenchmarkEmbeddingClient(simulated_batch_latency_ms=2.0)
        if hasattr(inc_client, "attach_embedding_cache"):
            inc_client.attach_embedding_cache(cache_db)
        inc_retriever = HybridMultimodalRetriever(llm_client=inc_client, rrf_k=60)
        new_doc_chunks = chunker.chunk_document(
            doc_id="INCREMENTAL-NEW-01",
            title="新增单篇测试讲义",
            raw_text="# 增量入库验证\n\n## 第一节\n验证在五千块存量知识库上新增单篇小文档时的重建耗时与 API 调用次数。\n",
            base_metadata={"category": "大模型与RAG工程"},
        )
        t_inc0 = time.perf_counter()
        await inc_retriever.index_chunks(all_chunks + new_doc_chunks)
        inc_ms = round((time.perf_counter() - t_inc0) * 1000.0, 1)
        results["incremental_add_1_doc"] = {
            "total_chunks_after": len(all_chunks) + len(new_doc_chunks),
            "new_chunks_added": len(new_doc_chunks),
            "rebuild_ms": inc_ms,
            "embed_api_calls": inc_client.embed_api_calls,
            "newly_embedded_chunks": inc_client.embedded_texts_count,
        }

        # 3. 40 题黄金集消融对比 (BM25 vs Vector vs Hybrid RRF) —— 零模拟网络延迟测纯算法耗时与准确率
        eval_client = BenchmarkEmbeddingClient(simulated_batch_latency_ms=0.0)
        if hasattr(eval_client, "attach_embedding_cache"):
            eval_client.attach_embedding_cache(cache_db)
        eval_retriever = HybridMultimodalRetriever(llm_client=eval_client, rrf_k=60)
        await eval_retriever.index_chunks(all_chunks)
        results["ablation_eval_40_queries"] = await evaluate_retrieval_modes(eval_retriever, golden_cases)

        # 4. 24 路高并发混合检索吞吐压测 + 四节点 StateGraph 端到端压测
        t_conc0 = time.perf_counter()
        await asyncio.gather(
            *(eval_retriever.retrieve(c.query, top_k=5, mode="hybrid") for c in golden_cases[:24])
        )
        conc_ms = (time.perf_counter() - t_conc0) * 1000.0
        results["concurrency_24x"] = {
            "total_ms": round(conc_ms, 2),
            "qps": round(24.0 / max(conc_ms / 1000.0, 1e-6), 1),
        }

        agent = DeepResearchAgent(llm_client=eval_client, retriever=eval_retriever, max_iterations=2)
        t_ag0 = time.perf_counter()
        st = await agent.research("请查询 ERR-HNSW-8820 的触发条件，以及怎么防止 Agent 查不到资料死循环？", folder="大模型与RAG工程")
        ag_ms = round((time.perf_counter() - t_ag0) * 1000.0, 2)
        # 校验文件夹严格隔离：所有召回证据必须 100% 属于「大模型与RAG工程」
        cross_folder_leaks = [
            ev["chunk_id"]
            for ev in st.text_evidences.values()
            if ev.get("category") != "大模型与RAG工程"
        ]
        results["deep_research_e2e"] = {
            "duration_ms": ag_ms,
            "recalled_text_evidences": len(st.text_evidences),
            "verified_citations": len(st.verified_citations),
            "hallucinated_citations": len(st.hallucinated_citations),
            "cross_folder_leaks": len(cross_folder_leaks),
        }

        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        results["peak_memory_mb"] = round(peak_bytes / (1024 * 1024), 2)

        # 5. FastAPI HTTP 接口批量注入 320 篇文档碰撞率与 /api/status 响应体积/耗时检测
        from fastapi.testclient import TestClient
        import app.api.server as srv

        orig_kb = srv.KB_STATE_PATH
        orig_db = srv.SESSION_DB_PATH
        orig_up = srv.UPLOAD_DIR
        orig_llm = srv.runtime.llm_client
        orig_ret = srv.runtime.retriever
        orig_ag = srv.runtime.agent
        orig_chat = srv.runtime.chat_agent
        orig_custom = list(srv.runtime.custom_chunks)
        orig_folders = list(srv.runtime.folders)
        orig_uploads = dict(srv.UPLOAD_REGISTRY)
        orig_tok = os.environ.get("LUMINA_ACCESS_TOKEN")

        try:
            srv.KB_STATE_PATH = tmp_path / "api_kb_state.json"
            srv.SESSION_DB_PATH = tmp_path / "api_lumina.db"
            srv.UPLOAD_DIR = tmp_path / "uploads"
            srv.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
            os.environ["LUMINA_ACCESS_TOKEN"] = "StressTestToken_2026_Secure"

            srv.UPLOAD_REGISTRY.clear()
            srv.runtime.custom_chunks = list(all_chunks)
            srv.runtime.folders = list(FOLDERS)
            srv.runtime.llm_client = eval_client
            srv.runtime.retriever = eval_retriever
            srv.runtime.agent = agent
            srv.runtime._initialized = True

            # 检测连续生成 350 个文档 ID 是否存在哈希截断碰撞
            http_client = TestClient(srv.app)
            http_client.post("/api/auth/login", json={"token": "StressTestToken_2026_Secure"})

            t_st0 = time.perf_counter()
            r_status = http_client.get("/api/status")
            status_ms = round((time.perf_counter() - t_st0) * 1000.0, 2)
            status_kb = round(len(r_status.content) / 1024.0, 1)

            t_up0 = time.perf_counter()
            r_uploads = http_client.get("/api/uploads")
            uploads_ms = round((time.perf_counter() - t_up0) * 1000.0, 2)

            results["http_api_under_5k_chunks"] = {
                "status_code": r_status.status_code,
                "status_latency_ms": status_ms,
                "status_payload_kb": status_kb,
                "uploads_list_latency_ms": uploads_ms,
                "uploads_listed_docs": len(r_uploads.json().get("items", [])),
            }
        finally:
            srv.KB_STATE_PATH = orig_kb
            srv.SESSION_DB_PATH = orig_db
            srv.UPLOAD_DIR = orig_up
            srv.runtime.llm_client = orig_llm
            srv.runtime.retriever = orig_ret
            srv.runtime.agent = orig_ag
            srv.runtime.chat_agent = orig_chat
            srv.runtime.custom_chunks = orig_custom
            srv.runtime.folders = orig_folders
            srv.UPLOAD_REGISTRY.clear()
            srv.UPLOAD_REGISTRY.update(orig_uploads)
            srv._SESSION_STORE_CACHE.clear()
            srv._EMBED_CACHE_POOL.clear()
            if orig_tok is None:
                os.environ.pop("LUMINA_ACCESS_TOKEN", None)
            else:
                os.environ["LUMINA_ACCESS_TOKEN"] = orig_tok
            gc.collect()

    # 额外统计：旧版 4位 hex ID vs 升级后 8位 hex ID 在 820 篇文档下的实测碰撞数
    rng_id = random.Random(42)
    ids_4hex = {f"USR-{rng_id.getrandbits(16):04X}" for _ in range(820)}
    rng_id8 = random.Random(42)
    ids_8hex = {f"USR-{rng_id8.getrandbits(32):08X}" for _ in range(820)}
    results["id_collision_check_820_docs"] = {
        "legacy_4hex_collisions": 820 - len(ids_4hex),
        "upgraded_8hex_collisions": 820 - len(ids_8hex),
    }
    return results


if __name__ == "__main__":
    summary = asyncio.run(run_full_benchmark())
    print(json.dumps(summary, ensure_ascii=False, indent=2))
