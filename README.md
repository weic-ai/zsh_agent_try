# Lumina — 多租户共享知识库与多模态混合 RAG 智能体平台

> 从零手写有向图状态机（`StateGraph`）+ 倒排 Okapi BM25 / 稠密向量双路 RRF 混合检索 + 多租户企业知识库读写分离的全栈 AI Agent 平台。

Lumina 是一个轻量、可自托管的多模态对话与深度研究平台。核心状态机编排、混合检索引擎、引用幻觉拦截、多租户 RBAC 权限隔离与前端流式工作台均基于标准库与轻量组件从零实现，不依赖 LangChain、LlamaIndex 或重型外部向量数据库，在 **1 vCPU / 1 GB 内存** 的轻量云服务器上即可稳定运行。

---

## 1. 核心特性

| 模块 | 核心能力 |
| --- | --- |
| **双核智能路由** | 单一输入框自动分流「日常对话核（多轮记忆 + Function Calling）」与「知识库深度研究核（四节点 `StateGraph`）」，亦支持手动切换「对话 / 检索资料」工作模式与手机端极简对话自适应布局 |
| **多模态混合 RAG** | 标题栈语义分块（自动注入章节面包屑）+ 倒排索引 BM25 + NumPy 归一化向量检索 + `RRF(k=60)` 无监督融合 + SQLite `float32` 二进制增量向量缓存 |
| **全格式文档与视觉理解** | 支持直接上传或拖拽 **PDF、Word (`.docx`)、PPT (`.pptx`)、Excel (`.xlsx`)、Markdown、代码/文本** 及 **多格式图片**（接入 `qwen3-vl-plus` 多模态视觉识别与入库检索），支持文件夹分组、批量归类与原文件直链预览 |
| **多租户与企业共享知识库** | 五级身份与 RBAC 权限体系（平台管理员 / 企业管理员 / 企业普通成员 / 个人用户 / 临时访客）：企业内知识库共享且**读写权限分离**（管理员维护资料、普通成员只读检索），不同企业与个人聊天记录严格隔离；平台管理员支持全局空间切换 |
| **联网搜索与深度思考** | 支持实时互联网搜索增强（`web_search` + 防 SSRF / 防压缩炸弹网页正文提取 `fetch_url`）与可折叠的**深度思考（Reasoning）推理链面板**，内置代码块一键复制与 LaTeX 数学公式渲染 |
| **跨端无损同步与访客沙箱** | 注册账号基于 SQLite WAL + 乐观版本号（`rev`）实现手机与电脑跨设备并发防丢消息合并；临时访客同设备刷新不丢记录、空闲满 **30 分钟自动销毁内存沙箱**，并支持 3 天自动过期的后台对话审计 |

---

## 2. 快速开始

### 2.1 安装依赖

```bash
pip install -r requirements.txt
```

### 2.2 启动服务

Windows 可直接双击 `一键启动网页版_Lumina.bat`（或 `一键启动_Lumina.bat`），也可通过命令行运行：

```bash
python launch_web.py
```

启动后浏览器访问 `http://127.0.0.1:8000`。

### 2.3 模型运行模式

| 模式 | 触发条件 | 说明 |
| --- | --- | --- |
| **离线 Mock** | 未配置任何 API Key | 零网络依赖，完整跑通登录鉴权、分块入库、混合检索、四节点状态机与引用核验 |
| **阿里云百炼** | 配置 `DASHSCOPE_API_KEY` | 支持 DeepSeek / 通义千问推理与流式思考链、文本向量化及 `qwen3-vl-plus` 视觉理解 |
| **DeepSeek 官方** | 配置 `DEEPSEEK_API_KEY` | 直连 `api.deepseek.com` |
| **OpenAI 兼容接口** | 配置 `LLM_API_KEY` + `LLM_BASE_URL` | 兼容任意标准 `/v1/chat/completions` 服务 |

### 2.4 分阶段原理演示与压测脚本

```bash
python examples/stage1_demo.py          # 工具反射、参数自纠错、并发与 Tracing
python examples/stage2_rag_demo.py      # BM25 vs 向量检索 vs RRF 混合融合对比
python examples/stage3_agent_demo.py    # StateGraph 四节点循环 + 引用幻觉拦截
python examples/stress_test_large_kb.py # ~5,000 块大规模知识库压测（Recall@5 / 延迟 / 并发 QPS）
```

---

## 3. 系统架构

```text
浏览器 / 移动端 Web 工作台（Apple HIG 极简浅色界面 · 原生 ES6 + SSE 增量流式渲染）
   │
   ▼
FastAPI 安全接入层（HMAC HttpOnly 会话 Cookie · 五级 RBAC 鉴权 · IP 滑动窗口限流 · 每日配额）
   │
   ├── 意图路由（IntentRouter · 按当前授权租户 kb_scope 探测相关性）
   │      │
   │      ├─► 日常对话核（GeneralChatAgent）
   │      │     多轮上下文 + 深度思考流 + Function Calling（时间 / 安全数学计算 / 租户知识查询 / 联网搜索 / 网页抓取）
   │      │
   │      └─► 深度研究核（DeepResearchAgent · StateGraph(max_steps=12)）
   │            ├─ 01 Planner   结合多轮上下文拆解子问题
   │            ├─ 02 Executor  唯一子查询批量 Embedding + SHA-1 去重 + 租户/文件夹前置过滤并发图文检索（可选融合联网证据）
   │            ├─ 03 Critic    证据覆盖度核验；不足则生成补查词经条件边回跳 Executor，达上限强制收敛
   │            └─ 04 Reporter  支持「精简 / 审计 / 全量」三种报告策略 + 逐字流式合成 + 幻觉引用核验拦截
   │
   └── 存储与索引底座（data/ 单目录自包含架构）
          ├─ SQLite WAL (lumina.db) ：多租户账号/企业/邀请码、乐观锁跨端会话、3 天访客审计日志、Embedding 向量缓存
          ├─ 原子快照索引替换        ：asyncio.Lock 后台构建新索引后原子切换引用，并发读写互不阻塞污染
          └─ 租户文件存储            ：kb_state.json + data/uploads/（按租户归属校验原件访问权限）
```

---

## 4. 多租户身份与知识库权限矩阵

系统通过服务端签名 Cookie 与底层检索 `kb_scope` 硬过滤实现多租户隔离：

| 身份角色 | 个人对话记录 | 知识库访问与操作权限 | 管理能力 |
| --- | --- | --- | --- |
| **平台管理员** | 永久云端跨端同步（私密） | 拥有独立的**私有知识库**，并可通过**空间切换器**单向查看、检索或维护任意企业的共享知识库 | 创建/删除企业、签发与轮换各类邀请码、调整用户角色与每日配额、模型与访客通道设置、查看用户与访客对话记录 |
| **企业管理员** | 永久云端跨端同步（个人私密） | **本企业共享知识库完整读写权**（上传文件、导入文本、重命名、新建/删除文件夹、删除资料）+ 检索问答 | 查看本企业成员名单与成员邀请码、移出普通成员 |
| **企业普通成员** | 永久云端跨端同步（成员间互不可见） | **本企业共享知识库只读权**（对话与检索资料模式问答、按文件夹筛选、预览与打开引用原件；一切增删改接口返回 `403`） | — |
| **个人注册用户** | 永久云端跨端同步（个人私密） | 无长期知识库权限；支持日常多轮对话、联网搜索、深度思考及单次对话临时发送图片/文档当场解读 | — |
| **临时访客** | 同设备刷新保留，**连续空闲 30 分钟自动清空** | 无长期知识库权限；单次临时上传文件仅驻留独立内存沙箱，超时自动销毁 | — |

**安全机制要点**：
- **密码安全**：注册用户密码采用 `PBKDF2-HMAC-SHA256`（200,000 次迭代 + 16 字节随机盐）哈希存储；每当角色变更、重置密码、移出企业或禁用账号时，`session_ver` 自动递增，历史登录 Cookie **即时失效**。
- **防盗刷保护**：新用户注册需凭有效邀请码（支持后台随时一键总开关或刷新作废旧码）；非平台管理员账号受每日提问配额限制（超额返回 `HTTP 429`），企业共享知识库受单企业文档容量上限保护。

---

## 5. 核心工程实现细节

### 5.1 结构感知语义分块（`SemanticChunker`）
- 解析 Markdown `# / ## / ###` 标题树，在每个分块头部自动拼接章节面包屑（如 `系统规范 > 存储层 > 常见故障`），防止切块脱离上下文后语义丢失；
- 按自然段落聚合至目标窗口（默认 `chunk_size=260`、`chunk_overlap=50`），兼顾召回精度与上下文完整性。

### 5.2 倒排 BM25 + 稠密向量 + RRF 混合检索（`HybridMultimodalRetriever`）
- **中英混合分词**：同时切分中文字符片段与英文/数字/连字符标识（如错误码 `ERR-HNSW-4029`、型号与代码符号）；
- **倒排稀疏检索（Okapi BM25）** 与 **L2 归一化稠密向量矩阵点积** 双路召回，通过倒数秩融合 $\text{RRF}(d) = \sum_i \frac{1}{60 + \text{rank}_i(d)}$ 消除不同分数量纲差异；
- **租户与文件夹前置过滤**：在打分前严格按 `kb_scope`、`category`（文件夹）与 `modality` 过滤候选集，彻底杜绝跨租户或跨文件夹串数据；
- **批量向量化与持久化缓存**：多子问题检索前合并唯一查询一次性批量调用 Embedding API，并配合 SQLite 内容 SHA-256 向量缓存，避免重复计费与限流。

### 5.3 状态机三种输出策略与引用核验
- **精简模式（`concise`）**：仅基于高相关命中证据直接作答；
- **审计模式（`audit`）**：输出采纳证据结论，并由后端基于同文件夹候选集确定性计算未采纳资料清单，辅助排查漏召；
- **全量盘点模式（`full`）**：在当前授权空间与选定文件夹范围内盘点全部图文资产；
- **幻觉引用拦截**：正则提取报告中的 `[DOC-xxx]` / `[IMG-xxx]` / `[WEB-xx]` 角标并与当次真实证据池逐一核对，伪造编号自动拦截替换并记入 `hallucinated_citations`。

### 5.4 外部联网工具安全防护（`web_tools.py`）
- `fetch_url` 内置 **DNS 解析校验与私网/环回/链路本地 IP 阻断**（防 SSRF）、响应流分块体积截断与 **解压后大小硬上限**（防 Gzip 压缩炸弹）；
- 外部抓取内容注入模型前统一包裹不可信外部资料隔离边界提示，降低网页提示词注入（Prompt Injection）风险。

---

## 6. 目录结构

```text
app/
├── agent/
│   ├── state_graph.py       # 轻量有向图状态机引擎（固定边 / 条件边 / max_steps 熔断 / 流式事件）
│   ├── deep_research.py     # Planner -> Executor <-> Critic -> Reporter 四节点深度研究 Agent
│   └── chat_agent.py        # 租户感知意图路由 + 多轮对话与工具调用 Agent
├── rag/
│   ├── chunker.py           # Markdown 标题面包屑语义分块器
│   ├── file_parser.py       # PDF / DOCX / PPTX / XLSX / 文本代码 / 图片解析器
│   ├── hybrid_retriever.py  # 倒排 BM25 + NumPy 向量 + RRF + 租户/文件夹前置过滤检索器
│   └── knowledge_seed.py    # 离线演示种子知识生成
├── tools/
│   ├── registry.py          # 基于 Pydantic 的工具 JSON Schema 反射与参数校验自纠错
│   ├── builtin.py           # 时间、安全 AST 数学计算、租户作用域本地知识检索工具
│   └── web_tools.py         # 互联网实时搜索 (web_search) 与防 SSRF 网页提取 (fetch_url)
├── core/
│   ├── config.py            # 多供应商环境变量与本地 .env 加载
│   ├── database.py          # SQLite WAL：多租户会话、用户与企业组织、访客日志、向量缓存、系统设置
│   ├── llm_client.py        # 异步流式/非流式模型网关（含思考链流、视觉流、指数退避重试与离线 Mock）
│   └── trace.py             # Span 耗时与调用链采集器
├── api/
│   ├── server.py            # FastAPI 主服务、五级 RBAC 中间件、多租户知识库与 SSE 流式接口
│   └── assets.py            # 内置矢量示意资产
└── static/
    ├── index.html           # 响应式主工作台、三标签认证弹窗、知识库与多租户管理弹窗
    ├── styles.css           # Apple HIG 浅色设计系统与桌面/移动端响应式样式
    └── app.js               # 流式渲染（思考折叠面板 / 代码复制 / LaTeX）、跨端会话同步与权限状态管理
examples/                    # 分阶段演示与 5,000 块知识库基准压测脚本
launch_web.py                # 本地一键启动入口
Dockerfile / render.yaml     # 容器化与云端部署配置
```

---

## 7. 主要 API 一览

| 分类 | 方法与路径 | 权限要求 | 说明 |
| --- | --- | --- | --- |
| **认证与状态** | `GET /api/health` | 公开 | 服务存活探针 |
| | `GET /api/auth/config` | 公开 | 获取登录、访客通道与注册开放状态 |
| | `POST /api/auth/login` | 公开（限频） | 账号密码登录或临时访客登录，签发 `HttpOnly` 签名 Cookie |
| | `POST /api/auth/register` | 公开（凭邀请码） | 凭邀请码注册账号并自动登录 |
| | `POST /api/auth/logout` | 已登录 | 退出并清除会话 Cookie |
| | `GET /api/status` | 已登录 | 当前身份权限、可用知识库空间、文件夹列表与模型状态 |
| **多租户管理** | `GET /api/admin/overview` | 平台管理员 | 企业空间、邀请码、注册总开关与全量用户总览 |
| | `POST /api/admin/registration-config` | 平台管理员 | 开关新用户注册、刷新个人邀请码、设置默认每日配额 |
| | `POST /api/admin/orgs` / `DELETE /api/admin/orgs/{org_id}` | 平台管理员 | 新建或删除企业空间（删除时自动清理该企业知识库并安全降级原成员） |
| | `POST /api/admin/orgs/{org_id}/rotate-code` | 平台管理员 | 轮换指定企业的成员码或管理员码 |
| | `PATCH /api/admin/users/{user_id}` / `DELETE ...` | 平台管理员 | 调整用户角色/企业、调整配额、重置密码、禁用或删除账号 |
| | `GET /api/org/info` / `DELETE /api/org/members/{uid}` | 企业管理员+ | 查看本企业成员列表与成员邀请码、移出普通成员 |
| | `GET /api/guest-logs` / `DELETE ...` | 平台管理员 | 查看或清理已注册用户云端对话审计与 3 天自动过期访客记录 |
| **会话同步** | `GET /api/sessions` / `POST /api/sessions/sync` | 已登录 | 拉取或批量合并当前账号名下的历史会话（访客读写 30 分钟内存沙箱） |
| | `GET / PUT / DELETE /api/sessions/{session_id}` | 已登录 | 单条会话读取、乐观锁增量保存（`baseRev`）与删除 |
| **知识库管理** | `GET /api/uploads` / `GET /api/documents/{doc_id}` | 知识库只读+ | 按授权租户空间列出文档、查看分块详情 |
| | `GET /uploads/{saved_name}` | 知识库只读+ | 校验租户归属后返回上传原文件/原图 |
| | `POST /api/upload` / `POST /api/documents` | 知识库读写（或临时附件） | 上传多模态文件或导入 Markdown 入库；无写权限角色在聊天框上传时自动转入独立临时内存沙箱 |
| | `PATCH / DELETE /api/documents/{doc_id}` | 知识库读写 | 文档重命名、移动文件夹或删除 |
| | `POST / PATCH / DELETE /api/folders...` | 知识库读写 | 租户空间内新建、重命名、批量划入或删除文件夹 |
| **流式对话与研究** | `POST /api/agent/stream` | 已登录（受配额保护） | 统一 SSE 流式入口（支持 `token_delta`、`reasoning_delta`、`route_decision`、`node_start/end`、`chat_reply`、`final_report`） |

---

## 8. 环境变量配置

复制 `.env.example` 为 `.env` 后按需填写（`.gitignore` 已默认忽略 `.env` 与 `data/` 运行数据）：

| 环境变量 | 说明 |
| --- | --- |
| `DASHSCOPE_API_KEY` | 阿里云百炼 API Key（推荐，同时支持对话、思考链、向量与视觉模型） |
| `DEEPSEEK_API_KEY` | DeepSeek 官方 API Key |
| `LLM_API_KEY` / `LLM_BASE_URL` | 自定义 OpenAI 兼容服务密钥与接口地址 |
| `LLM_MODEL` | 对话与研究主模型名称（可按需覆盖默认值） |
| `EMBEDDING_MODEL` | 文本向量模型名称 |
| `VISION_MODEL` | 多模态视觉模型名称（默认 `qwen3-vl-plus`） |
| `LUMINA_ACCESS_TOKEN` | **公网部署必填**：平台管理员高强度登录密码 |
| `LUMINA_GUEST_TOKEN` | 可选：临时访客通道初始密码（亦可在管理后台在线开启、修改或关闭） |
| `LUMINA_ALLOW_KEY_UPDATE` | 是否允许在网页端在线修改模型 Key（公网部署建议设为 `0`） |
| `LUMINA_ENABLE_DOCS` | 是否开放 `/docs` 接口文档（公网默认 `0`，且仅平台管理员可访问） |
| `LUMINA_TRUST_PROXY` | 位于 Nginx / Cloudflare 等可信反向代理后时设为 `1`，按真实客户端 IP 限流 |
| `LUMINA_LLM_RATE_LIMIT` | 模型流式接口限流阈值（默认 `24` 次/分钟/IP） |
| `LUMINA_UPLOAD_RATE_LIMIT` | 文件上传接口限流阈值（默认 `12` 次/分钟/IP） |
| `LUMINA_WRITE_RATE_LIMIT` | 其他写操作限流阈值（默认 `50` 次/分钟/IP） |

生成高强度随机管理员密码示例：

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

---

## 9. 数据备份与服务器迁移

本项目采用**单目录自包含持久化设计**，所有运行期状态均位于：

- `.env`：模型密钥与管理员访问配置
- `data/lumina.db`：注册用户、企业组织、邀请码、跨端历史会话、3 天访客日志与向量缓存
- `data/kb_state.json` + `data/uploads/`：私有与各企业知识库元数据及原始上传文件

迁移服务器时，仅需在新机器克隆代码仓库并将 `.env` 与 `data/` 目录整体复制过去启动服务，即可 100% 无损恢复全部账号、知识库与对话数据。

---

## 10. 当前架构边界与后续演进方向

| 当前设计 | 适用范围与取舍 | 规模化演进方向 |
| --- | --- | --- |
| 进程内倒排 BM25 + NumPy 向量矩阵 + 限流桶 | 零外部中间件开销，1 GB 内存云服务器即可秒级启动、毫秒级检索（数千至上万知识块内极快），需以**单 Worker** 运行 | 多实例横向扩容时迁移至 PostgreSQL (`pgvector`) / Qdrant + Redis 共享状态 |
| 正则 ID 级引用核验 | 零额外推理延迟，100% 拦截伪造文档编号 | 叠加轻量 NLI / 小模型逐句事实蕴含度评分 |
| 基于邀请码与账号密码的认证 | 免域名备案、免短信资质、有效防爬虫盗刷 API 余额 | 按需扩展 SMTP 邮箱验证码找回密码或 GitHub OAuth 登录 |
