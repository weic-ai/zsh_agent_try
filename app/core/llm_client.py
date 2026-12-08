"""工业级异步 LLM 客户端（兼容 DeepSeek / 通义千问 / OpenAI 接口 + 本地 Mock 引擎）.

面试考点提示：
1. 指数退避重试 (Exponential Backoff with Jitter)：大模型 API 极易遇到 429 限流或 502/503 抖动，
   固定间隔重试容易造成“惊群效应”，必须采用 `base * 2^attempt + random_jitter`；
2. 统一消息与 Tool Call 抽象：屏蔽不同厂商微小的字段差异，并自动将 Token 消耗写入 TraceSpan。
"""

from __future__ import annotations

import asyncio
import json
import random
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

import certifi

from app.core.config import LLMConfig
from app.core.trace import TraceCollector


@dataclass
class ToolCallRequest:
    id: str
    name: str
    arguments: str  # 原始 JSON 字符串，交给 ToolRegistry 做容错反序列化与 Pydantic 校验


@dataclass
class LLMResponse:
    content: str
    reasoning_content: str = ""
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = ""

    def to_assistant_message(self) -> dict[str, Any]:
        """转换为可追加进对话历史 (messages) 的标准 assistant 消息结构."""
        msg: dict[str, Any] = {"role": "assistant", "content": self.content or ""}
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.arguments},
                }
                for tc in self.tool_calls
            ]
        return msg


class AsyncLLMClient:
    """支持多供应商路由、指数退避重试与 Span 级链路追踪的异步大模型客户端."""

    def __init__(self, config: LLMConfig | None = None) -> None:
        self.config = config or LLMConfig.from_env()
        self._ssl_ctx = ssl.create_default_context()

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tracer: TraceCollector | None = None,
    ) -> LLMResponse:
        if tracer is not None:
            with tracer.start_span(
                name=f"llm:{self.config.model}",
                kind="llm",
                provider=self.config.provider,
                msg_count=len(messages),
            ) as span:
                resp = await self._chat_with_retry(messages, tools)
                span.prompt_tokens = resp.prompt_tokens
                span.completion_tokens = resp.completion_tokens
                span.metadata["tool_calls"] = [tc.name for tc in resp.tool_calls]
                return resp
        return await self._chat_with_retry(messages, tools)

    async def _chat_with_retry(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
    ) -> LLMResponse:
        if self.config.provider == "mock":
            return await self._mock_chat(messages, tools)

        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        url = f"{self.config.base_url.rstrip('/')}/chat/completions"
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }

        last_err: Exception | None = None
        for attempt in range(self.config.max_retries):
            try:
                raw_data = await asyncio.to_thread(self._sync_post, url, body, headers)
                return self._parse_openai_response(raw_data)
            except urllib.error.HTTPError as exc:
                last_err = exc
                # 仅对 429 (限流) 和 5xx (服务端瞬时故障) 做指数退避重试；400/401 直接抛出
                if exc.code not in (429, 500, 502, 503, 504):
                    err_detail = exc.read().decode("utf-8", errors="replace")
                    raise RuntimeError(f"LLM API 请求失败 (HTTP {exc.code}): {err_detail}") from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                last_err = exc

            if attempt < self.config.max_retries - 1:
                backoff = (0.5 * (2**attempt)) + random.uniform(0.05, 0.25)
                await asyncio.sleep(backoff)

        raise RuntimeError(f"LLM API 在重试 {self.config.max_retries} 次后仍失败: {last_err}")

    def _sync_post(self, url: str, body: bytes, headers: dict[str, str]) -> dict[str, Any]:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.config.timeout_seconds, context=self._ssl_ctx) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _parse_openai_response(self, data: dict[str, Any]) -> LLMResponse:
        choice = data["choices"][0]["message"]
        usage = data.get("usage") or {}
        tool_calls: list[ToolCallRequest] = []
        for raw_tc in choice.get("tool_calls") or []:
            fn = raw_tc.get("function") or {}
            tool_calls.append(
                ToolCallRequest(
                    id=raw_tc.get("id", "call_unknown"),
                    name=fn.get("name", ""),
                    arguments=fn.get("arguments", "{}"),
                )
            )
        return LLMResponse(
            content=choice.get("content") or "",
            reasoning_content=choice.get("reasoning_content") or "",
            tool_calls=tool_calls,
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
            model=data.get("model", self.config.model),
        )

    async def _mock_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
    ) -> LLMResponse:
        """内置高仿真 Mock 推理器：在未配置 API Key 时完整演示并发 Tool Call 与引用合成闭环."""
        await asyncio.sleep(0.03)
        has_tool_observation = any(m.get("role") == "tool" for m in messages)

        if tools and not has_tool_observation:
            # 第一轮：同时触发文本知识库检索 + 图像资产跨模态检索（演示并发多工具调用）
            return LLMResponse(
                content="我将并发检索混合 RAG 架构文档与对应的系统架构示意图。",
                tool_calls=[
                    ToolCallRequest(
                        id="call_mock_01",
                        name="search_knowledge_base",
                        arguments=json.dumps({"query": "Hybrid RAG CLIP RRF", "top_k": 2}, ensure_ascii=False),
                    ),
                    ToolCallRequest(
                        id="call_mock_02",
                        name="search_image_assets",
                        arguments=json.dumps(
                            {"semantic_query": "双路召回与跨模态向量检索架构图", "category_filter": "architecture"},
                            ensure_ascii=False,
                        ),
                    ),
                ],
                prompt_tokens=185,
                completion_tokens=64,
                model=self.config.model,
            )

        # 第二轮：基于工具返回的证据生成带强制溯源编号的回答
        return LLMResponse(
            content=(
                "根据多模态知识库检索结果，构建图文混合检索系统的核心要点如下：\n"
                "1. **文本混合召回**：结合 BM25 稀疏检索与稠密向量检索，并通过 RRF (k=60) 倒数秩融合，"
                "可有效解决专有名词漏召回问题，Recall@5 提升约 12%~18% [DOC-101]。\n"
                "2. **图文跨模态对齐**：利用 CLIP 对比学习将图像与自然语言映射至同一归一化向量空间，"
                "配合 MySQL 元数据过滤即可实现毫秒级混合以文搜图 [DOC-102]。\n"
                "3. **配套架构图资产**：已关联系统流程图 `/assets/rag_rrf_pipeline.png` [IMG-8801] "
                "与向量空间示意图 `/assets/clip_embedding_space.png` [IMG-8802]。"
            ),
            prompt_tokens=420,
            completion_tokens=156,
            model=self.config.model,
        )

    async def vision_chat(
        self,
        prompt: str,
        image_data_uris: list[str],
        history: list[dict[str, Any]] | None = None,
        tracer: TraceCollector | None = None,
    ) -> LLMResponse:
        """多模态视觉理解：将图片 (base64 data URI) 与文字问题一起发给视觉大模型 (默认 qwen3-vl-plus)."""
        if self.config.provider == "mock":
            await asyncio.sleep(0.02)
            return LLMResponse(
                content=(
                    f"（离线 Mock 模式）已收到 {len(image_data_uris)} 张图片。"
                    "填入阿里云百炼 API Key 后，将由 qwen3-vl-plus 视觉模型真实识别图片内容、OCR 文字并回答你的问题。"
                ),
                model="mock-vision",
            )

        content: list[dict[str, Any]] = [
            {"type": "image_url", "image_url": {"url": uri}} for uri in image_data_uris
        ]
        content.append({"type": "text", "text": prompt})
        messages: list[dict[str, Any]] = [*(history or []), {"role": "user", "content": content}]
        payload = {"model": self.config.vision_model, "messages": messages, "temperature": self.config.temperature}
        url = f"{self.config.base_url.rstrip('/')}/chat/completions"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.config.api_key}"}

        async def _do() -> LLMResponse:
            raw = await asyncio.to_thread(self._sync_post, url, json.dumps(payload).encode("utf-8"), headers)
            return self._parse_openai_response(raw)

        if tracer is not None:
            with tracer.start_span(name=f"vision:{self.config.vision_model}", kind="llm", images=len(image_data_uris)) as span:
                resp = await _do()
                span.prompt_tokens = resp.prompt_tokens
                span.completion_tokens = resp.completion_tokens
                return resp
        return await _do()

    async def embed(
        self,
        texts: list[str],
        tracer: TraceCollector | None = None,
    ) -> list[list[float]]:
        """批量获取文本稠密向量表示（默认使用阿里云百炼 qwen3.7-text-embedding 1024 维向量）."""
        if not texts:
            return []

        async def _do_embed() -> tuple[list[list[float]], int]:
            if self.config.provider == "mock":
                return self._mock_embed(texts), sum(len(t) for t in texts)

            url = f"{self.config.base_url.rstrip('/')}/embeddings"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.config.api_key}",
            }
            # 阿里云百炼单次 embedding 建议分批（每批 <= 10 条）保证稳定性
            all_vecs: list[list[float]] = []
            total_tokens = 0
            batch_size = 10
            for i in range(0, len(texts), batch_size):
                batch = texts[i : i + batch_size]
                body = json.dumps({"model": self.config.embedding_model, "input": batch}).encode("utf-8")
                raw = await asyncio.to_thread(self._sync_post, url, body, headers)
                items = sorted(raw["data"], key=lambda item: item["index"])
                all_vecs.extend(item["embedding"] for item in items)
                total_tokens += int((raw.get("usage") or {}).get("prompt_tokens", 0))
            return all_vecs, total_tokens

        if tracer is not None:
            with tracer.start_span(
                name=f"embed:{self.config.embedding_model}",
                kind="rag",
                batch_count=len(texts),
            ) as span:
                vecs, tok = await _do_embed()
                span.prompt_tokens = tok
                return vecs
        vecs, _ = await _do_embed()
        return vecs

    @staticmethod
    def _mock_embed(texts: list[str], dim: int = 64) -> list[list[float]]:
        """离线无网络兜底：基于字符 n-gram 哈希投影生成确定性归一化向量."""
        import hashlib
        import math

        out: list[list[float]] = []
        for text in texts:
            vec = [0.0] * dim
            for idx in range(len(text)):
                gram = text[idx : idx + 2].encode("utf-8")
                h = int.from_bytes(hashlib.md5(gram).digest()[:4], "little")
                vec[h % dim] += 1.0 if (h >> 8) % 2 == 0 else -1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out

