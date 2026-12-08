# DeepSight — 多模态深度研究与混合 RAG 状态机 Agent

> 从零手写有向图状态机编排引擎（`StateGraph`）+ Okapi BM25 & 1024 维稠密向量双路 RRF 混合检索 + 强制引用防幻觉核验的全栈可视化 AI Agent 系统。

## 核心技术架构

```text
User Query
   │
   ▼
[FastAPI + SSE Streaming API & DeepSight Studio Web 前端]
   │
   ▼
[StateGraph 有向图状态机编排引擎 (max_steps 硬熔断防死循环)]
   ├── 01. Planner  ──> 复杂复合问题正交拆解 (Sub-queries Decomposition)
   ├── 02. Executor ──> 动作指纹去重 (SHA-1) + asyncio.gather 并发双路图文召回
   ├── 03. Critic   ──> 证据覆盖度核验、缺口改写补查与迭代上限收敛保护
   └── 04. Reporter ──> 强制角标引用合成 + Citation Grounding 正则幻觉拦截器
   │
   ├──────────────────────────────────┐
   ▼                                  ▼
[异步模型网关与反射工具中心]          [多模态混合 RAG 检索引擎]
 - AsyncLLMClient (阿里云百炼/Mock)    - SemanticChunker (Markdown 标题面包屑注入)
 - 429/5xx 随机抖动指数退避重试        - 手写 Okapi BM25 (k1=1.5, b=0.75) 稀疏索引
 - Pydantic v2 函数签名自动转 Schema   - 1024维 L2 归一化余弦稠密向量索引
 - [ToolValidationError] 自我纠错闭环  - RRF (k=60) 跨量纲倒数秩融合 + 元数据下推过滤
 - TraceCollector 全链路 Span 瀑布流
```

## 快速本地运行（Windows / macOS / Linux）

### 1. 安装依赖
```bash
pip install -r requirements.txt
```

### 2. 一键启动可视化 Web 网站（推荐）
* **Windows 双击运行**：直接双击项目根目录下的 **`一键启动网页版_DeepSight.bat`**，自动启动服务并打开浏览器 `http://127.0.0.1:8000`。
* **命令行或 PyCharm 运行**：
  ```bash
  python launch_web.py
  ```

> **双模免 Key 即开即用**：未配置 API Key 时自动启用内置离线仿真引擎；如需连接真实的 **DeepSeek / 通义千问**，可在网页右上角点击 **「API 密钥模式」**（或复制 `.env.example` 为 `.env`）填入阿里云百炼 `DASHSCOPE_API_KEY`。

### 3. 分阶段核心原理解析脚本
* `python examples/stage1_demo.py` — 验证工具自动反射 Schema、越界参数自我纠错、并发工具调用与 Tracing
* `python examples/stage2_rag_demo.py` — 验证 BM25 vs 稠密向量 vs RRF 双路混合检索与跨模态图像检索消融实验
* `python examples/stage3_agent_demo.py` — 验证 `StateGraph` 四节点有向图流转与幻觉引用核验

---

## 零成本部署到公网网站（生成在线 Demo 链接）

仓库已内置标准 `Dockerfile` 与 `render.yaml`，支持一键免费部署至公网：

### 方式 A：Render 一键连接 GitHub 自动部署（最省心）
1. 打开 [https://dashboard.render.com](https://dashboard.render.com) 并使用你的 GitHub 账号登录；
2. 点击右上角 **New +** $\rightarrow$ **Blueprint**（或 **Web Service**），选择本仓库 `weic-ai/zsh_agent_try`；
3. Render 会自动识别仓库内的 `render.yaml` 与 `Dockerfile`（选 **Free** 免费实例）；
4. （可选）在 Environment Variables 中添加 `DASHSCOPE_API_KEY=你的百炼密钥`（不填也能以离线演示模式完整运行）；
5. 点击 **Deploy**，等待约 2 分钟即可获得 `https://deepsight-agent-studio.onrender.com` 永久公网网址！

### 方式 B：Hugging Face Spaces 免费部署（2 核 CPU + 16GB 内存）
1. 登录 [https://huggingface.co/new-space](https://huggingface.co/new-space)，SDK 选择 **Docker**（Blank 模板），点击创建；
2. 在 Space 的 **Settings $\rightarrow$ Variables and secrets** 中可选添加 Secret `DASHSCOPE_API_KEY`；
3. 将本仓库推送至该 Space 即可自动构建上线，获得 `https://<用户名>-<空间名>.hf.space` 公网链接。
