"""工业级异步 LLM 客户端（兼容 DeepSeek / 通义千问 / OpenAI 接口 + 本地 Mock 引擎）.

核心机制：
1. 指数退避重试 (Exponential Backoff with Jitter)：大模型 API 极易遇到 429 限流或 502/503 抖动，
   固定间隔重试容易造成“惊群效应”，必须采用 `base * 2^attempt + random_jitter`；
2. 统一消息与 Tool Call 抽象：屏蔽不同厂商微小的字段差异，并自动将 Token 消耗写入 TraceSpan。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import random
import ssl
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import certifi

from app.core.config import LLMConfig
from app.core.database import EmbeddingCacheStore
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


class _StreamRetryableError(Exception):
    def __init__(self, cause: Exception, emitted_any: bool = False) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.emitted_any = emitted_any


async def _emit_token(on_token: Callable[[str], Any] | None, piece: str) -> None:
    if not on_token or not piece:
        return
    res = on_token(piece)
    if inspect.isawaitable(res):
        await res


class AsyncLLMClient:
    """支持多供应商路由、指数退避重试与 Span 级链路追踪的异步大模型客户端."""

    def __init__(
        self,
        config: LLMConfig | None = None,
        embedding_cache: EmbeddingCacheStore | None = None,
    ) -> None:
        self.config = config or LLMConfig.from_env()
        self._ssl_ctx = ssl.create_default_context()
        self.embedding_cache = embedding_cache

    def attach_embedding_cache(self, target: EmbeddingCacheStore | Path) -> None:
        if isinstance(target, EmbeddingCacheStore):
            self.embedding_cache = target
        else:
            self.embedding_cache = EmbeddingCacheStore(Path(target))

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        enable_thinking: bool = False,
        max_tokens: int | None = None,
        tracer: TraceCollector | None = None,
    ) -> LLMResponse:
        if tracer is not None:
            with tracer.start_span(
                name=f"llm:{self.config.model}",
                kind="llm",
                provider=self.config.provider,
                msg_count=len(messages),
            ) as span:
                resp = await self._chat_with_retry(
                    messages, tools, enable_thinking=enable_thinking, max_tokens=max_tokens
                )
                span.prompt_tokens = resp.prompt_tokens
                span.completion_tokens = resp.completion_tokens
                span.metadata["tool_calls"] = [tc.name for tc in resp.tool_calls]
                return resp
        return await self._chat_with_retry(
            messages, tools, enable_thinking=enable_thinking, max_tokens=max_tokens
        )

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        on_token: Callable[[str], Any] | None = None,
        on_reasoning: Callable[[str], Any] | None = None,
        enable_search: bool = False,
        enable_thinking: bool = False,
        max_tokens: int | None = None,
        tracer: TraceCollector | None = None,
    ) -> LLMResponse:
        """增量流式对话：边生成边通过 on_token / on_reasoning 回调推送增量片段，兼容 Tool Call 聚合、原生联网与深度思考."""
        if tracer is not None:
            with tracer.start_span(
                name=f"llm_stream:{self.config.model}",
                kind="llm",
                provider=self.config.provider,
                msg_count=len(messages),
                web_search=enable_search,
                thinking=enable_thinking,
            ) as span:
                resp = await self._stream_chat_with_retry(
                    messages=messages,
                    tools=tools,
                    model_name=self.config.model,
                    on_token=on_token,
                    on_reasoning=on_reasoning,
                    enable_search=enable_search,
                    enable_thinking=enable_thinking,
                    max_tokens=max_tokens,
                )
                span.prompt_tokens = resp.prompt_tokens
                span.completion_tokens = resp.completion_tokens
                span.metadata["tool_calls"] = [tc.name for tc in resp.tool_calls]
                return resp
        return await self._stream_chat_with_retry(
            messages=messages,
            tools=tools,
            model_name=self.config.model,
            on_token=on_token,
            on_reasoning=on_reasoning,
            enable_search=enable_search,
            enable_thinking=enable_thinking,
            max_tokens=max_tokens,
        )

    async def _stream_chat_with_retry(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        model_name: str,
        on_token: Callable[[str], Any] | None,
        on_reasoning: Callable[[str], Any] | None = None,
        enable_search: bool = False,
        enable_thinking: bool = False,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        if self.config.provider == "mock":
            resp = await self._mock_chat(messages, tools)
            if enable_thinking and not resp.tool_calls:
                mock_thought = (
                    "1. 解析用户核心问题与上下文约束；\n"
                    "2. 核对可用工具、检索证据与公式/代码表达规范；\n"
                    "3. 组织层次清晰、无虚构引用的最终答复。"
                )
                resp.reasoning_content = mock_thought
                if on_reasoning is not None:
                    for idx in range(0, len(mock_thought), 8):
                        await asyncio.sleep(0.01)
                        await _emit_token(on_reasoning, mock_thought[idx : idx + 8])
            if not resp.tool_calls and resp.content and on_token is not None:
                for idx in range(0, len(resp.content), 6):
                    await asyncio.sleep(0.012)
                    await _emit_token(on_token, resp.content[idx : idx + 6])
            return resp

        payload: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "temperature": self.config.temperature,
            "stream": True,
        }
        if self.config.provider in ("bailian", "deepseek", "openai"):
            payload["stream_options"] = {"include_usage": True}
        if enable_search and self.config.provider == "bailian":
            payload["enable_search"] = True
        # 百炼 deepseek-v4.1-flash 省略 enable_thinking 时默认开启超长推理链，必须显式传入 True/False
        if self.config.provider == "bailian" and model_name == self.config.model:
            payload["enable_thinking"] = bool(enable_thinking)
        if max_tokens is not None and max_tokens > 0:
            payload["max_tokens"] = int(max_tokens)
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        url = f"{self.config.base_url.rstrip('/')}/chat/completions"
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Authorization": f"Bearer {self.config.api_key}",
        }

        last_err: Exception | None = None
        for attempt in range(self.config.max_retries):
            emitted_any = False
            try:
                return await self._consume_sse_once(
                    url, body, headers, model_name, on_token, on_reasoning=on_reasoning
                )
            except _StreamRetryableError as exc:
                last_err = exc.cause
                emitted_any = exc.emitted_any
            except asyncio.CancelledError:
                raise

            if emitted_any or attempt >= self.config.max_retries - 1:
                break
            backoff = (0.5 * (2**attempt)) + random.uniform(0.05, 0.25)
            await asyncio.sleep(backoff)

        raise RuntimeError(f"LLM 流式 API 请求失败: {last_err}")

    async def _consume_sse_once(
        self,
        url: str,
        body: bytes,
        headers: dict[str, str],
        model_name: str,
        on_token: Callable[[str], Any] | None,
        on_reasoning: Callable[[str], Any] | None = None,
    ) -> LLMResponse:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        cancel_event = threading.Event()
        holder: dict[str, Any] = {"resp": None}

        def _worker() -> None:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                resp = urllib.request.urlopen(
                    req, timeout=self.config.timeout_seconds, context=self._ssl_ctx
                )
                holder["resp"] = resp
                with resp:
                    while not cancel_event.is_set():
                        raw_line = resp.readline()
                        if not raw_line:
                            break
                        if cancel_event.is_set():
                            break
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line or line.startswith(":"):
                            continue
                        if not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk_obj = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        loop.call_soon_threadsafe(queue.put_nowait, ("chunk", chunk_obj))
                loop.call_soon_threadsafe(queue.put_nowait, ("done", None))
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 500, 502, 503, 504):
                    loop.call_soon_threadsafe(queue.put_nowait, ("retryable", exc))
                else:
                    detail = ""
                    try:
                        detail = exc.read().decode("utf-8", errors="replace")
                    except Exception:
                        pass
                    err = RuntimeError(f"LLM API 请求失败 (HTTP {exc.code}): {detail}")
                    loop.call_soon_threadsafe(queue.put_nowait, ("fatal", err))
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if not cancel_event.is_set():
                    loop.call_soon_threadsafe(queue.put_nowait, ("retryable", exc))
                else:
                    loop.call_soon_threadsafe(queue.put_nowait, ("done", None))
            except Exception as exc:
                if not cancel_event.is_set():
                    loop.call_soon_threadsafe(queue.put_nowait, ("fatal", exc))

        worker_thread = threading.Thread(target=_worker, name="lumina-llm-sse", daemon=True)
        worker_thread.start()

        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_calls_map: dict[int, dict[str, str]] = {}
        prompt_tokens = 0
        completion_tokens = 0
        resolved_model = model_name
        emitted_any = False

        try:
            while True:
                kind, payload = await queue.get()
                if kind == "done":
                    break
                if kind == "fatal":
                    raise payload
                if kind == "retryable":
                    raise _StreamRetryableError(payload, emitted_any=emitted_any)

                chunk: dict[str, Any] = payload
                if chunk.get("model"):
                    resolved_model = str(chunk["model"])
                usage = chunk.get("usage")
                if isinstance(usage, dict):
                    prompt_tokens = int(usage.get("prompt_tokens", prompt_tokens) or 0)
                    completion_tokens = int(usage.get("completion_tokens", completion_tokens) or 0)

                choices = chunk.get("choices")
                if not isinstance(choices, list) or not choices:
                    continue
                delta = choices[0].get("delta") or {}
                if not isinstance(delta, dict):
                    continue

                if delta.get("reasoning_content"):
                    r_piece = str(delta["reasoning_content"])
                    reasoning_parts.append(r_piece)
                    emitted_any = True
                    await _emit_token(on_reasoning, r_piece)

                raw_tcs = delta.get("tool_calls")
                if isinstance(raw_tcs, list):
                    for tc in raw_tcs:
                        if not isinstance(tc, dict):
                            continue
                        idx = int(tc.get("index", 0) or 0)
                        entry = tool_calls_map.setdefault(
                            idx, {"id": "", "name": "", "arguments": ""}
                        )
                        if tc.get("id"):
                            entry["id"] = str(tc["id"])
                        fn = tc.get("function") or {}
                        if isinstance(fn, dict):
                            if fn.get("name"):
                                entry["name"] += str(fn["name"])
                            if fn.get("arguments"):
                                entry["arguments"] += str(fn["arguments"])

                piece = delta.get("content")
                if piece:
                    piece_str = str(piece)
                    content_parts.append(piece_str)
                    if not tool_calls_map:
                        emitted_any = True
                        await _emit_token(on_token, piece_str)
        finally:
            cancel_event.set()
            raw_resp = holder.get("resp")
            if raw_resp is not None:
                try:
                    raw_resp.close()
                except Exception:
                    pass

        tool_calls = [
            ToolCallRequest(
                id=item["id"] or f"call_{idx}",
                name=item["name"],
                arguments=item["arguments"] or "{}",
            )
            for idx, item in sorted(tool_calls_map.items(), key=lambda kv: kv[0])
            if item["name"]
        ]
        full_content = "".join(content_parts)
        if not completion_tokens and full_content:
            completion_tokens = max(1, len(full_content) // 2)

        return LLMResponse(
            content=full_content,
            reasoning_content="".join(reasoning_parts),
            tool_calls=tool_calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            model=resolved_model,
        )

    async def _post_json_with_retry(
        self,
        url: str,
        body: bytes,
        headers: dict[str, str],
        label: str = "LLM API",
    ) -> dict[str, Any]:
        """统一的异步指数退避 JSON POST 封装（同时服务于 chat / vision_chat / embed）."""
        last_err: Exception | None = None
        for attempt in range(self.config.max_retries):
            try:
                return await asyncio.to_thread(self._sync_post, url, body, headers)
            except urllib.error.HTTPError as exc:
                last_err = exc
                # 仅对 408/429 (超时/限流) 和 5xx (服务端瞬时故障) 做指数退避重试；400/401/404 直接抛出
                if exc.code not in (408, 429, 500, 502, 503, 504):
                    err_detail = ""
                    try:
                        err_detail = exc.read().decode("utf-8", errors="replace")
                    except Exception:
                        pass
                    raise RuntimeError(f"{label} 请求失败 (HTTP {exc.code}): {err_detail}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = exc

            if attempt < self.config.max_retries - 1:
                backoff = (0.5 * (2**attempt)) + random.uniform(0.05, 0.25)
                await asyncio.sleep(backoff)

        raise RuntimeError(f"{label} 在重试 {self.config.max_retries} 次后仍失败: {last_err}")

    async def _chat_with_retry(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        enable_thinking: bool = False,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        if self.config.provider == "mock":
            return await self._mock_chat(messages, tools)

        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature,
        }
        if self.config.provider == "bailian":
            payload["enable_thinking"] = bool(enable_thinking)
        if max_tokens is not None and max_tokens > 0:
            payload["max_tokens"] = int(max_tokens)
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        url = f"{self.config.base_url.rstrip('/')}/chat/completions"
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }
        raw_data = await self._post_json_with_retry(url, body, headers, label="LLM Chat API")
        return self._parse_openai_response(raw_data)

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
            raw = await self._post_json_with_retry(
                url, json.dumps(payload).encode("utf-8"), headers, label="LLM Vision API"
            )
            return self._parse_openai_response(raw)

        if tracer is not None:
            with tracer.start_span(name=f"vision:{self.config.vision_model}", kind="llm", images=len(image_data_uris)) as span:
                resp = await _do()
                span.prompt_tokens = resp.prompt_tokens
                span.completion_tokens = resp.completion_tokens
                return resp
        return await _do()

    async def vision_chat_stream(
        self,
        prompt: str,
        image_data_uris: list[str],
        history: list[dict[str, Any]] | None = None,
        on_token: Callable[[str], Any] | None = None,
        tracer: TraceCollector | None = None,
    ) -> LLMResponse:
        """多模态视觉理解（流式版）：实时通过 on_token 推送视觉模型生成的增量文字."""
        if self.config.provider == "mock":
            resp = await self.vision_chat(prompt, image_data_uris, history=history, tracer=tracer)
            if resp.content and on_token is not None:
                for idx in range(0, len(resp.content), 6):
                    await asyncio.sleep(0.012)
                    await _emit_token(on_token, resp.content[idx : idx + 6])
            return resp

        content: list[dict[str, Any]] = [
            {"type": "image_url", "image_url": {"url": uri}} for uri in image_data_uris
        ]
        content.append({"type": "text", "text": prompt})
        messages: list[dict[str, Any]] = [*(history or []), {"role": "user", "content": content}]

        if tracer is not None:
            with tracer.start_span(
                name=f"vision_stream:{self.config.vision_model}",
                kind="llm",
                images=len(image_data_uris),
            ) as span:
                resp = await self._stream_chat_with_retry(
                    messages=messages,
                    tools=None,
                    model_name=self.config.vision_model,
                    on_token=on_token,
                )
                span.prompt_tokens = resp.prompt_tokens
                span.completion_tokens = resp.completion_tokens
                return resp
        return await self._stream_chat_with_retry(
            messages=messages,
            tools=None,
            model_name=self.config.vision_model,
            on_token=on_token,
        )

    async def embed_with_cache(
        self,
        texts: list[str],
        raw_embed_fn: Callable[[list[str]], Any],
        tracer: TraceCollector | None = None,
    ) -> list[list[float]]:
        """带内容哈希持久化的增量向量化包装器：仅对未命中缓存的新文本发起底层向量计算."""
        if not texts:
            return []
        cache = self.embedding_cache
        model_tag = f"{self.config.provider}:{self.config.embedding_model}"
        if cache is None:
            res = raw_embed_fn(texts)
            return await res if inspect.isawaitable(res) else res

        keys = [cache.make_key(model_tag, t) for t in texts]
        unique_keys = list(dict.fromkeys(keys))
        cached_map = await asyncio.to_thread(cache.get_many_by_keys, unique_keys)
        missing_texts: list[str] = []
        missing_keys: list[str] = []
        missing_seen: set[str] = set()
        for t, k in zip(texts, keys):
            if k not in cached_map and k not in missing_seen:
                missing_seen.add(k)
                missing_texts.append(t)
                missing_keys.append(k)

        if missing_texts:
            res = raw_embed_fn(missing_texts)
            fresh_vecs: list[list[float]] = await res if inspect.isawaitable(res) else res
            to_save: list[tuple[str, list[float]]] = []
            for t, k, v in zip(missing_texts, missing_keys, fresh_vecs):
                cached_map[k] = v
                to_save.append((t, v))
            await asyncio.to_thread(cache.put_many, model_tag, to_save)

        return [cached_map[k] for k in keys]

    async def embed(
        self,
        texts: list[str],
        tracer: TraceCollector | None = None,
    ) -> list[list[float]]:
        """批量获取文本稠密向量表示（支持 SQLite + 内存增量缓存，默认百炼 qwen3.7-text-embedding）."""
        if not texts:
            return []

        total_tokens = 0

        async def _compute_uncached(subset: list[str]) -> list[list[float]]:
            nonlocal total_tokens
            if not subset:
                return []
            if self.config.provider == "mock":
                total_tokens += sum(len(t) for t in subset)
                return self._mock_embed(subset)

            url = f"{self.config.base_url.rstrip('/')}/embeddings"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.config.api_key}",
            }
            all_vecs: list[list[float]] = []
            batch_size = 10
            for i in range(0, len(subset), batch_size):
                batch = subset[i : i + batch_size]
                body = json.dumps({"model": self.config.embedding_model, "input": batch}).encode("utf-8")
                raw = await self._post_json_with_retry(url, body, headers, label="Embedding API")
                items = sorted(raw["data"], key=lambda item: item["index"])
                all_vecs.extend(item["embedding"] for item in items)
                total_tokens += int((raw.get("usage") or {}).get("prompt_tokens", 0))
            return all_vecs

        if tracer is not None:
            with tracer.start_span(
                name=f"embed:{self.config.embedding_model}",
                kind="rag",
                batch_count=len(texts),
            ) as span:
                vecs = await self.embed_with_cache(texts, raw_embed_fn=_compute_uncached, tracer=tracer)
                span.prompt_tokens = total_tokens
                return vecs
        return await self.embed_with_cache(texts, raw_embed_fn=_compute_uncached, tracer=tracer)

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

