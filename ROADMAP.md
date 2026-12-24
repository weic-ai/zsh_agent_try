# Lumina — 多模态深度研究 Agent 架构与 6 阶段开发路线图

## 系统整体架构

```text
User Query
   │
   ▼
[Stage 5: FastAPI + SSE Streaming API / 可视化观测面板]
   │
   ▼
[Stage 3 & 4: StateGraph 有向图状态机编排引擎]
   ├── 1. Planner 节点  ──> 任务拆解与子问题 DAG 生成
   ├── 2. Executor 节点 ──> asyncio.gather 并发调度工具与多模态检索
   ├── 3. Critic 节点   ──> 证据充分性评估、幻觉拦截与防重复死循环熔断
   └── 4. Reporter 节点 ──> 强制引用溯源 ([DOC-xxx] / [IMG-xxx]) 结构化报告合成
   │
   ├──────────────────────────────┐
   ▼                              ▼
[Stage 1: 异步模型网关与工具中心]  [Stage 2: 多模态混合 RAG 引擎]
 - AsyncLLMClient (百炼/Mock双模)  - SemanticChunker (标题面包屑滑动分块)
 - 指数退避重试 (429/5xx)          - Okapi BM25 稀疏倒排索引
 - ToolRegistry (Pydantic 反射)    - DenseVectorIndex (1024维稠密向量)
 - [ToolValidationError] 自我纠错  - RRF (k=60) 倒数秩融合 + 元数据前置过滤下推
 - TraceCollector 全链路 Span 追踪
```

## 6 阶段演进进度

- [x] **Stage 1：异步模型网关与自动化工具底座**（`app/core/`, `app/tools/registry.py`, `examples/stage1_demo.py`）
- [x] **Stage 2：多模态混合 RAG 检索引擎（语义分块 + BM25 + 稠密向量 + RRF 融合）**（`app/rag/`, `app/tools/builtin.py`, `examples/stage2_rag_demo.py`）
- [x] **Stage 3：从零手写有向图状态机引擎（`StateGraph`）与多步并发研究循环**（`app/agent/state_graph.py`, `app/agent/deep_research.py`）
- [x] **Stage 4：Critic 证据核查、防死循环熔断与强制引用溯源（Anti-Hallucination）**（`examples/stage3_agent_demo.py`）
- [x] **Stage 5：FastAPI + SSE 实时流式推理接口与可视化前端工作台**（`app/api/server.py`, `app/core/database.py`, `app/static/`, `launch_web.py`, `Dockerfile`）
- [x] **Stage 6：大规模知识库压力测试与基准评测集（Eval Benchmark：Recall@K / MRR / QPS / 增量缓存）**（`examples/stress_test_large_kb.py`）
