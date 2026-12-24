# Lumina — 多模态深度研究与混合 RAG 状态机 Agent

> 从零手写有向图状态机（StateGraph）+ Okapi BM25 / 稠密向量双路 RRF 混合检索 + 强制引用核验的多模态全栈 Agent 项目。

Lumina 是一个轻量、透明的多模态 RAG 与智能体平台：核心检索、状态机编排与引用核验均从零实现，不依赖 LangChain、LlamaIndex 等重型框架，结构清晰，便于阅读、调试与二次开发。当前设计边界与已知局限见第 9 节。

---

## 1. 项目定位

Lumina 解决两类问题：

| 场景 | 处理方式 | 输出 |
| --- | --- | --- |
| 日常对话、写代码、联网搜索、网页链接解读 | 带工具的多轮 Function Calling（`web_search` / 防 SSRF `fetch_url` / 计算器 / 时间） | 逐字流式自然语言回复（附外部参考链接） |
| 私有知识库 + 互联网联合深度研究 | 四节点 StateGraph + 混合检索 + 可选实时联网证据 | 带 `[DOC-xxx]` / `[IMG-xxx]` / `[WEB-xx]` 角标的溯源报告 |

系统只有一个输入框，入口会根据问题类型自动路由到「对话核」或「研究核」，也可以手动锁定模式。

---

## 2. 快速开始

### 2.1 安装

```bash
pip install -r requirements.txt
```

### 2.2 启动

Windows 可直接双击 `一键启动网页版_Lumina.bat`，或命令行运行：

```bash
python launch_web.py
```

浏览器打开 `http://127.0.0.1:8000`。

左侧边栏支持新建、搜索、切换、删除历史会话与知识库文件夹管理。会话与增量向量缓存均持久化在服务端 SQLite（`data/lumina.db`，WAL 模式），手机与电脑登录同一站点实时互通。

### 2.3 运行模式

| 模式 | 触发条件 | 说明 |
| --- | --- | --- |
| 离线 Mock | 未配置任何 Key | 无需网络，检索、状态机、引用校验全流程可跑通 |
| 阿里云百炼 | 设置 `DASHSCOPE_API_KEY` | 兼容 DeepSeek / 通义千问，支持视觉模型 |
| DeepSeek 官方 | 设置 `DEEPSEEK_API_KEY` | 直连 `api.deepseek.com` |

网页右上角「模型设置」可以在线保存 Key，或随时切回离线 Mock。

### 2.4 分阶段演示脚本

```bash
python examples/stage1_demo.py          # 工具反射、参数自纠错、并发、Tracing
python examples/stage2_rag_demo.py      # BM25 vs 向量 vs RRF 对比
python examples/stage3_agent_demo.py    # StateGraph 四节点 + 引用核验
python examples/stress_test_large_kb.py # ~5,000 块大规模注入压测与 Recall@5 / QPS 评测基准
```

---

## 3. 架构总览

```text
用户请求
   │
   ▼
FastAPI（REST + SSE 流式接口）
   │
   ├── 意图路由 ──► 普通对话：多轮记忆 + Function Calling + 工具执行
   │
   └── 深度研究：StateGraph(max_steps=12)
          │
          ├─ Planner   拆解子问题
          ├─ Executor  SHA-1 指纹去重 + asyncio.gather 并发图文检索
          ├─ Critic    证据覆盖度检查；不足则生成补查词回跳
          └─ Reporter  强制引用合成 + 幻觉引用拦截
                 │
                 ├── 混合检索：BM25 + 稠密向量 + RRF(k=60)
                 ├── 模型网关：多供应商 / 指数退避 / Mock 降级
                 └── 可观测性：TraceCollector + SSE 节点事件
```

分层职责：

| 层 | 关键文件 | 职责 |
| --- | --- | --- |
| 接入层 | `app/api/server.py` | 路由、上传、SSE、静态资源 |
| 编排层 | `app/agent/state_graph.py`、`deep_research.py` | 图执行引擎、四节点 Agent |
| 能力层 | `app/rag/`、`app/tools/`、`app/core/llm_client.py` | 检索、工具、模型调用 |
| 基础层 | `app/core/config.py`、`trace.py` | 配置、追踪 |

---

## 4. 一次请求的完整流程

### 4.1 入口与路由

1. 前端向 `/api/agent/stream` 发送 `query`、`agent_mode`（auto/chat/research）、`retrieval_mode`。
2. `IntentRouter` 判断问题类型：寒暄、代码、数学、时间等走对话核；涉及知识库专有内容走研究核。
3. 路由结果与原因通过 SSE `route` 事件推给前端，页面点亮对应模式。

### 4.2 深度研究链路

以「线上报 ERR-HNSW-4029 怎么处理？如何防止状态机死循环？」为例：

**Step 1 Planner：拆问题**

- 有真实模型时，要求模型输出 JSON 数组；
- 模型不可用或解析失败时，退回启发式拆解（按问号、连接词切分）。
- 产物写入 `ResearchState.sub_queries` 和 `pending_queries`。

**Step 2 Executor：检索**

- 对每个子问题计算 SHA-1 指纹，已执行过的查询直接跳过，避免重复烧 Token；
- 用 `asyncio.gather` 并发执行：每个子问题一路文本检索，主问题一路图像检索；
- 文本按 `chunk_id` 合并，同一块保留更高分；图像单独存入 `image_evidences`。

**Step 3 Critic：证据够不够**

- 统计文本证据数量，并检查每个子问题的关键词是否在证据中出现；
- 满足「至少 2 条证据且无未覆盖子问题」→ 通过；
- 不满足 → 生成补查词写回 `pending_queries`，条件边跳回 Executor；
- 达到 `max_iterations` 或补查词命中指纹去重 → 强制收敛，进入 Reporter。

**Step 4 Reporter：写报告**

- 真实模型模式：把证据编号与正文一起放进 Prompt，要求每句事实标注 `[DOC-xxx]`；
- Mock 模式：用确定性模板拼接证据摘要，保证离线也能演示完整链路；
- 报告生成后执行引用核验（见 5.7）。

**Step 5 返回**

- `graph_done` 事件携带 `verified_citations`、`hallucinated_citations`、耗时与证据列表；
- 前端渲染报告、右侧证据卡片和 Tracing 瀑布流。

### 4.3 普通对话链路

`GeneralChatAgent` 维护多轮消息历史，把工具 Schema 交给模型；模型返回 `tool_calls` 时执行工具，把结果回填后继续推理，直到产出最终回答。参数校验失败会返回 `[ToolValidationError]` 错误信息，回传给模型触发自我纠错。

---

## 5. 核心原理

### 5.1 语义分块（SemanticChunker）

固定长度硬切会把一个论点切断。本项目按 Markdown 结构切：

1. 识别 `# / ## / ###` 标题层级，维护标题栈；
2. 每个块头部注入「面包屑」，例如 `部署指南 > Docker > 常见错误`，让块脱离原文后仍有上下文；
3. 按自然段合并到 `chunk_size=320` 字符；
4. 相邻块保留 `chunk_overlap=60` 字符重叠，避免跨段答案被截断。

产物是 `DocumentChunk`：`chunk_id`、`doc_id`、`title`、`content`、`metadata`（含 section/category）。

### 5.2 混合检索

**分词**：`mixed_tokenize` 同时处理中文连续片段与英文/数字/下划线，兼顾中文术语和 `ERR-HNSW-4029` 这类标识符。

**BM25**（稀疏、关键词精确匹配）：

```text
IDF(q) = ln(1 + (N - df + 0.5) / (df + 0.5))
TF(q,d) = f(q,d) * (k1 + 1) / (f(q,d) + k1 * (1 - b + b * |d| / avgdl))

score(q,d) = Σ IDF(q) * TF(q,d)
```

- `k1=1.5`：控制词频饱和，词出现很多次不会无限加分；
- `b=0.75`：控制文档长度惩罚，长文档不会仅因为长而占优。

**稠密向量**（语义召回）：调用 Embedding 接口得到向量，L2 归一化后用点积等价于余弦相似度。它能召回「说法不同但意思相同」的内容。

**RRF 融合**（Reciprocal Rank Fusion）：

```text
RRF(d) = Σ 1 / (k + rank_i(d)),  k = 60
```

为什么不用加权求和：BM25 分数无上界，余弦分数在 0~1，量纲不可比，权重很难调。RRF 只使用名次，对两路分数量纲不敏感，是工业界常用的无监督融合方法。

**元数据前置过滤**：检索前可按 `category`、`modality` 过滤候选集，再做打分，避免跨类目噪声。

### 5.3 StateGraph 执行引擎

四个核心数据结构：

| 结构 | 作用 |
| --- | --- |
| `_nodes` | 节点名 → 处理函数 |
| `_edges` | 固定边：A 执行完去 B |
| `_conditional_edges` | 条件边：根据状态决定下一节点 |
| `GraphStepEvent` | 流式事件：node_start / node_end / graph_done |

执行循环（简化）：

```python
current = entry_point
while current != END:
    step += 1
    if step > max_steps:
        raise RuntimeError("熔断")
    yield node_start(current)
    detail = await handler(state, tracer)
    current = router(state) if has_conditional_edge else next_edge
    yield node_end(current, detail)
yield graph_done()
```

相比 `while True` 手写循环，它的价值是：

- 控制流显式化，节点可单独测试；
- 引擎层统一做 `max_steps` 熔断，业务代码不需要各自防死循环；
- 每个节点天然产出事件，SSE 可以直接消费。

### 5.4 四节点职责与失败兜底

| 节点 | 输入 | 输出 | 失败兜底 |
| --- | --- | --- | --- |
| Planner | 原始问题 | 子问题列表 | JSON 解析失败 → 规则拆解 |
| Executor | 待查子问题 | 文本/图像证据池 | 并发异常向上抛，由 API 层转 SSE error |
| Critic | 证据池 + 子问题 | 通过/补查词 | 达到轮数上限或重复查询 → 强制通过 |
| Reporter | 证据池 | 带引用报告 | 离线 / 无证据 → 模板合成；真实调用失败 → SSE error |

### 5.5 工具调用与自纠错

`ToolRegistry` 用 Pydantic 模型定义参数，自动生成 JSON Schema 给模型。执行时先做参数校验：

- 校验通过 → 执行函数；
- 校验失败 → 返回 `[ToolValidationError]` 错误文本，把「哪个字段错了、期望什么」回传模型，让它重新生成参数；
- 连续失败达到上限则终止，避免无限重试。

### 5.6 模型网关

`AsyncLLMClient` 统一封装：

- 多供应商配置（百炼 / DeepSeek / OpenAI 兼容接口 / Mock）；
- 429、5xx、超时使用指数退避 + 随机抖动重试；
- 无 Key 时自动降级 Mock，保证离线可演示；
- 所有调用可挂 Trace Span，记录耗时与错误。

### 5.7 引用核验（Citation Grounding Verifier）

1. 用正则提取报告中的 `[DOC-xxx]`、`[IMG-xxx]`；
2. 与 `text_evidences` / `image_evidences` 的真实 ID 集合比对；
3. 不存在的编号替换为「疑似幻觉引用已拦截」，并写入 `hallucinated_citations`；
4. 校验通过的编号写入 `verified_citations`，前端可点击定位证据卡片。

**局限**：只验证「编号是否存在」，不验证「证据是否真的支持这句话」。更强的做法是逐句 NLI / LLM 蕴含判断，见第 9 节。

### 5.8 可观测性

`TraceCollector` 以 Span 树记录意图路由、检索、Embedding、模型调用、节点执行的耗时与状态；SSE 将节点事件实时推给前端，形成瀑布流。排查慢请求时，先看哪个 Span 占用时间最长，再定位到具体节点。

---

## 6. 目录结构

```text
app/
├── agent/
│   ├── state_graph.py      # 手写状态机引擎
│   ├── deep_research.py    # 四节点研究 Agent
│   └── chat_agent.py       # 意图路由 + 多轮对话 Agent
├── rag/
│   ├── chunker.py          # 语义分块 + 标题面包屑
│   ├── hybrid_retriever.py # BM25 + 向量 + RRF
│   └── file_parser.py      # PDF / Word / 文本 / 图片解析
├── tools/
│   ├── registry.py         # Pydantic 反射生成工具 Schema
│   ├── builtin.py          # 时间、计算器、知识库检索等工具
│   └── web_tools.py        # 联网搜索 (web_search) + 防 SSRF 安全网页正文提取 (fetch_url)
├── core/
│   ├── llm_client.py       # 异步流式模型网关 + 原生联网 + 重试 + Mock
│   ├── database.py         # SQLite 会话跨设备同步 + Embedding 二进制向量增量缓存
│   ├── config.py           # 多供应商配置
│   └── trace.py            # Span 追踪
├── api/server.py           # FastAPI + SSE
└── static/                 # 前端页面（原生 HTML/CSS/JS）
examples/                   # 三阶段原理演示脚本
data/                       # 知识库与上传文件
```

---

## 7. API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 存活探针（公开） |
| GET | `/api/auth/config` | 是否需要登录（公开） |
| POST | `/api/auth/login` | 提交访问令牌，换取会话 Cookie |
| POST | `/api/auth/logout` | 退出并清除会话 Cookie |
| GET | `/api/status` | 引擎状态、知识库块数、模型模式 |
| POST | `/api/documents` | 导入 Markdown，切分并重建索引 |
| POST | `/api/upload` | 上传图片 / PDF / Word / 文本 |
| PUT | `/api/upload/{file_id}` | 替换已上传文件内容并重建索引 |
| DELETE | `/api/upload/{file_id}` | 删除上传文件及其知识库切块 |
| GET | `/api/uploads` | 列出文件上传与文本导入文档（类型、文件名、chunk 数） |
| DELETE | `/api/documents/{doc_id}` | 删除文本导入文档；若为上传文件则转交文件删除 |
| POST | `/api/config/apikey` | 热更新 API Key，`clear` 切回 Mock |
| POST | `/api/agent/stream` | SSE：自动路由对话或研究 |
| POST | `/api/research/stream` | SSE：强制走深度研究 |

SSE 事件类型：`route_decision`、`node_start`、`node_end`、`graph_done`、`chat_reply`、`final_report`、`error`。

---

## 8. 配置

| 环境变量 | 说明 |
| --- | --- |
| `DASHSCOPE_API_KEY` | 阿里云百炼 Key，优先级最高 |
| `DEEPSEEK_API_KEY` | DeepSeek 官方 Key |
| `LLM_API_KEY` | 任意 OpenAI 兼容服务的 Key |
| `LLM_BASE_URL` | 覆盖默认 Base URL |
| `LLM_MODEL` | 覆盖默认对话模型 |
| `VISION_MODEL` | 视觉模型，默认 `qwen3-vl-plus` |
| `LUMINA_ACCESS_TOKEN` | 访问令牌；公网部署必须设置强随机值 |
| `LUMINA_ALLOW_KEY_UPDATE` | 是否允许网页改 Key；公网设为 `0` |
| `LUMINA_ENABLE_DOCS` | 是否开放 `/docs`；公网默认 `0` |
| `LUMINA_TRUST_PROXY` | 反向代理后设为 `1`，按真实客户端 IP 限流 |
| `LUMINA_LLM_RATE_LIMIT` | 模型请求上限，默认 20 次/分钟/IP |
| `LUMINA_UPLOAD_RATE_LIMIT` | 上传上限，默认 10 次/分钟/IP |
| `LUMINA_WRITE_RATE_LIMIT` | 其他写请求上限，默认 40 次/分钟/IP |

复制 `.env.example` 为 `.env` 后填写。Key 只保存在本地，不要提交到 Git。

### 8.1 访问安全

- 未配置 `LUMINA_ACCESS_TOKEN` 时，仅 `127.0.0.1` 可直接访问；带代理头的请求一律视为远程并拒绝。
- 配置令牌后，`/api/*`、`/uploads/*` 与 API 文档均需登录；支持登录页 Cookie、`Authorization: Bearer <token>`、`X-Access-Token` 三种方式。
- 登录 Cookie 为 HMAC 派生值，`HttpOnly + SameSite=Lax`，HTTPS 下自动加 `Secure`，有效期 7 天。
- 公网默认锁定网页改 Key 与 API 文档；上传限制 15MB，并已加 CSP、HSTS、`nosniff`、`no-store` 等响应头。
- 登录 6 次/分钟/IP，模型、上传、其他写请求分别限流；`X-Forwarded-For` 仅在 `LUMINA_TRUST_PROXY=1` 时采信。

生成令牌：

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

---

## 9. 设计取舍与已知局限

| 现状 | 原因 | 改进方向 |
| --- | --- | --- |
| Critic 是规则版（关键词覆盖） | 零额外模型成本、可离线、行为可预测 | 增加 LLM 语义判断开关，规则作兜底 |
| 引用核验只查 ID 存在性 | 实现简单，能拦住「编造编号」 | 增加逐句蕴含判断 / 引用段落相似度 |
| 向量检索是全量暴力扫描 | 数据量小，代码直观 | 数据量上来后换 HNSW / FAISS |
| 索引在单进程内存中 | 轻量本地部署，启动即用 | 持久化到 SQLite / 向量库 |
| 默认 Mock 模式 | 无 Key 也能跑通全流程 | 生产环境应强制真实模型并加限流 |
| 暂无自动化测试与评测集 | Stage 6 待完成 | pytest + Recall@K / 引用准确率 |

---

## 10. 开发路线

- [x] Stage 1：异步模型网关与工具底座
- [x] Stage 2：语义分块 + BM25 + 稠密向量 + RRF
- [x] Stage 3：手写 StateGraph 与多步研究循环
- [x] Stage 4：Critic 核验、防死循环、引用溯源
- [x] Stage 5：FastAPI + SSE + 可视化前端
- [x] Stage 6：评测基准（Recall@K / 引用准确率 / 5,000 块并发压测）与联网工具生态
