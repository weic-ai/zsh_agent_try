"""通用日常对话 Agent 与智能意图路由器 (Intent Router + Multi-turn Tool-Use Agent).

核心架构设计：
1. 智能意图路由 (Adaptive Intent Routing)：
   自动区分「日常闲聊 / 编程写代码 / 数学计算 / 通用知识问答」与「私有知识库深度调研」，
   避免用户说一句“你好”或“写个快排”也去跑四节点 RAG 状态机、耗时又答非所问；
2. 多轮对话记忆管理 (Sliding-Window Session Memory)：
   自动截取最近 N 轮上下文，支持自然连续追问（如“把它改成 C++ 递归版”），防止上下文无限膨胀；
3. 安全沙箱工具集 (Safe AST Evaluator)：
   内置实时日期时间工具与基于 `ast` 抽象语法树白名单的精确数学计算器（绝不使用危险的 `eval`）。
"""

from __future__ import annotations

import ast
import asyncio
import datetime
import json
import math
import operator
import re
from typing import Annotated, Any, Callable

from pydantic import Field

from app.core.llm_client import AsyncLLMClient, _emit_token
from app.core.trace import TraceCollector
from app.rag.hybrid_retriever import HybridMultimodalRetriever
from app.tools.registry import ToolRegistry

# 仅允许安全数学运算的 AST 操作符白名单
_SAFE_BIN_OPS: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_SAFE_UNARY_OPS: dict[type[ast.unaryop], Any] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_SAFE_FUNCS: dict[str, Any] = {
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "log": math.log,
    "log10": math.log10,
    "exp": math.exp,
    "abs": abs,
    "round": round,
    "pi": math.pi,
    "e": math.e,
}


def safe_eval_math(expr: str) -> float | int:
    """基于 AST 语法树白名单的安全数学求值器（杜绝 eval 代码注入风险）."""

    def _eval(node: ast.AST) -> float | int:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.Name) and node.id in ("pi", "e"):
            return _SAFE_FUNCS[node.id]
        if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BIN_OPS:
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 1000:
                raise ValueError("指数过大，已拦截")
            return _SAFE_BIN_OPS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARY_OPS:
            return _SAFE_UNARY_OPS[type(node.op)](_eval(node.operand))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SAFE_FUNCS:
            fn = _SAFE_FUNCS[node.func.id]
            args = [_eval(a) for a in node.args]
            return fn(*args)
        raise ValueError(f"不支持的表达式语法节点: {type(node).__name__}")

    tree = ast.parse(expr.strip(), mode="eval")
    return _eval(tree)


def create_daily_assistant_registry(retriever: HybridMultimodalRetriever | None = None) -> ToolRegistry:
    """构建日常通用对话 Agent 的实用工具集."""
    reg = ToolRegistry()

    @reg.register()
    def get_current_datetime() -> dict[str, str]:
        """获取当前的本地精确日期、时间与星期几（当用户询问今天几号、现在几点、星期几时调用）."""
        now = datetime.datetime.now()
        weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
        return {
            "date": now.strftime("%Y-%m-%d"),
            "time": now.strftime("%H:%M:%S"),
            "weekday": weekdays[now.weekday()],
            "iso": now.isoformat(timespec="seconds"),
        }

    @reg.register()
    def calculate_math(
        expression: Annotated[
            str,
            Field(description="合法的数学算式，支持 + - * / ** % sqrt() log() sin() cos() pi 等，例如 '(128 * 365) / 7'"),
        ],
    ) -> dict[str, Any]:
        """精确计算数学表达式的值（涉及算术、乘方、开方、统计换算时优先调用，避免心算误差）."""
        val = safe_eval_math(expression)
        return {"expression": expression, "result": round(val, 8) if isinstance(val, float) else val}

    if retriever is not None:
        @reg.register()
        async def lookup_local_knowledge(
            query: Annotated[str, Field(description="需要在本地私有知识库/图库中查询的关键词或编号(如 IMG-U2811)")],
            top_k: Annotated[int, Field(description="返回条数", ge=1, le=20)] = 4,
        ) -> list[dict[str, Any]]:
            """当用户在对话中提到本地知识库文档或已上传图片时，查询匹配的文本与图像描述."""
            hits = await retriever.retrieve(query=query, top_k=top_k, mode="hybrid", modality=None)
            return [
                {
                    "chunk_id": h.chunk.chunk_id,
                    "modality": h.chunk.modality,
                    "title": h.chunk.title,
                    "path": h.chunk.metadata.get("path", ""),
                    "content": h.chunk.content,
                }
                for h in hits
            ]

    return reg


class IntentRouter:
    """轻量零延迟意图分类路由器：判断用户提问应走『日常通用对话 Agent』还是『知识库深度研究状态机』."""

    _RESEARCH_FORCE_HINTS = (
        "深度研究",
        "调研报告",
        "查知识库",
        "知识库里",
        "架构图",
        "拓扑图",
        "err-",
        "hnsw",
        "bm25",
        "rrf",
        "efsearch",
        "倒数秩",
        "状态机死循环",
        "动作指纹",
        "pcb",
    )

    _CASUAL_FORCE_HINTS = (
        "你好",
        "嗨",
        "hello",
        "hi",
        "你是谁",
        "你能干嘛",
        "叫什么",
        "谢谢",
        "早上好",
        "晚上好",
        "几点",
        "几号",
        "星期几",
        "写一个",
        "写一段",
        "写个",
        "帮我算",
        "计算",
        "翻译",
        "润色",
        "讲个",
    )

    @classmethod
    def decide_route(cls, query: str, retriever: HybridMultimodalRetriever, requested_mode: str = "auto") -> tuple[str, str]:
        """返回 (route, reason)，其中 route 为 'chat' 或 'research'."""
        if requested_mode == "chat":
            return "chat", "用户手动指定：日常对话 Agent 模式"
        if requested_mode == "research":
            return "research", "用户手动指定：知识库深度研究模式"

        if not retriever.chunks:
            return "chat", "智能路由：当前知识库为空 -> 通用对话 Agent"

        q_low = query.strip().lower()
        if len(q_low) <= 6 and not any(k in q_low for k in cls._RESEARCH_FORCE_HINTS):
            return "chat", "智能路由：短句日常交流 -> 通用对话 Agent"

        for kw in cls._RESEARCH_FORCE_HINTS:
            if kw in q_low:
                return "research", f"智能路由：检测到专业知识库调研特征词「{kw}」-> StateGraph 深度研究引擎"

        # 检查是否与用户动态导入的自定义知识库文档高度命中（BM25 得分检测）
        bm25_hits = retriever.bm25.search(query, top_k=1)
        top_bm25_score = bm25_hits[0][1] if bm25_hits else 0.0
        if top_bm25_score >= 7.5 and not any(ck in q_low for ck in cls._CASUAL_FORCE_HINTS):
            matched_chunk = retriever.chunks[bm25_hits[0][0]]
            return "research", f"智能路由：高置信命中私有知识库《{matched_chunk.title}》(BM25={top_bm25_score:.1f}) -> StateGraph 深度研究"

        return "chat", "智能路由：日常问答 / 编程 / 工具辅助 -> 多轮对话 Agent"


class GeneralChatAgent:
    """支持多轮上下文记忆与日常工具调用（时间、计算器、写代码、日常闲聊）的通用对话 Agent."""

    SYSTEM_PROMPT = (
        "你是 Lumina 全能 AI 助手（兼具日常多轮对话、编程算法辅导、工具调用与技术研究能力）。\n"
        "- 当用户进行日常聊天、学习咨询、写 C++/Python 代码、翻译或头脑风暴时，请自然、亲切、清晰地直接回答，代码请使用 ```语言 ... ``` 格式；\n"
        "- 当涉及当前日期时间或数学算式计算时，请主动调用 `get_current_datetime` 或 `calculate_math` 工具获取精确结果；\n"
        "- 保持回答简洁有条理，充分结合多轮上下文记住用户之前说过的话。"
    )

    def __init__(
        self,
        llm_client: AsyncLLMClient,
        retriever: HybridMultimodalRetriever | None = None,
        max_history_messages: int = 12,
    ) -> None:
        self.llm = llm_client
        self.registry = create_daily_assistant_registry(retriever)
        self.max_history_messages = max_history_messages

    async def chat_turn(
        self,
        user_message: str,
        history: list[dict[str, str]] | None = None,
        report_style: str = "concise",
        on_token: Callable[[str], Any] | None = None,
        tracer: TraceCollector | None = None,
    ) -> dict[str, Any]:
        """执行一轮带历史记忆、工具调用与可选增量 Token 流式回调的日常对话."""
        trimmed_history = [
            {"role": m["role"], "content": m["content"]}
            for m in (history or [])[-self.max_history_messages :]
            if m.get("role") in ("user", "assistant") and m.get("content")
        ]

        used_tools: list[dict[str, Any]] = []

        if self.llm.config.provider == "mock":
            reply = self._offline_smart_reply(user_message, trimmed_history, used_tools)
            if on_token is not None and reply:
                for idx in range(0, len(reply), 6):
                    await asyncio.sleep(0.012)
                    await _emit_token(on_token, reply[idx : idx + 6])
            return {"reply": reply, "used_tools": used_tools}

        style_hint = {
            "concise": "当前呈现偏好：精简模式（若涉及检索结果展示，只陈列命中项，不列无关排除清单）。",
            "audit": "当前呈现偏好：审计模式（若涉及检索结果展示，同时列出命中项与排除项及排除原因）。",
            "full": "当前呈现偏好：全量模式（若涉及知识库/图库盘点，对所有条目包括不相关项也逐一完整描述）。",
        }.get(report_style, "")

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": f"{self.SYSTEM_PROMPT}\n{style_hint}".strip()},
            *trimmed_history,
            {"role": "user", "content": user_message},
        ]
        schemas = self.registry.export_schemas()

        final_reply = ""
        for step in range(1, 5):
            active_tools = schemas if step < 4 else None
            if on_token is not None:
                resp = await self.llm.chat_stream(
                    messages, tools=active_tools, on_token=on_token, tracer=tracer
                )
            else:
                resp = await self.llm.chat(messages, tools=active_tools, tracer=tracer)
            messages.append(resp.to_assistant_message())

            if not resp.tool_calls:
                final_reply = resp.content.strip()
                break

            observations = await asyncio.gather(
                *(self.registry.execute(tc.name, tc.arguments, tracer=tracer) for tc in resp.tool_calls)
            )
            for tc, obs in zip(resp.tool_calls, observations):
                used_tools.append({"name": tc.name, "arguments": tc.arguments, "output": obs})
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": obs})

        return {"reply": final_reply, "used_tools": used_tools}

    def _offline_smart_reply(
        self,
        user_message: str,
        history: list[dict[str, str]],
        used_tools: list[dict[str, Any]],
    ) -> str:
        """未配 API Key 时的本地离线对话兜底（依然支持真实时间工具、AST 计算器与多轮记忆演示）."""
        q = user_message.strip()
        q_low = q.lower()

        if any(k in q_low for k in ("几点", "几号", "日期", "时间", "星期")):
            now = datetime.datetime.now()
            weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
            info = {"date": now.strftime("%Y-%m-%d"), "time": now.strftime("%H:%M:%S"), "weekday": weekdays[now.weekday()]}
            used_tools.append({"name": "get_current_datetime", "arguments": "{}", "output": json.dumps(info, ensure_ascii=False)})
            return f"现在是 **{info['date']}（{info['weekday']}）{info['time']}**。"

        math_match = re.search(r"([0-9]+\s*[\+\-\*\/\%\(\)][0-9\s\+\-\*\/\%\(\)\.]*)", q)
        if math_match:
            expr = math_match.group(1).strip()
            try:
                val = safe_eval_math(expr)
                used_tools.append({"name": "calculate_math", "arguments": json.dumps({"expression": expr}), "output": str(val)})
                return f"已通过 AST 安全计算器为你算出结果：\n`{expr} = {val}`"
            except Exception:
                pass

        return (
            f"你好！我是 **Lumina 全能助手**（当前处于本地离线 Mock 模式，已记录上下文共 {len(history) + 1} 条消息）。\n\n"
            f"- 你可以问我**现在几点/今天星期几**、让我**算数学题**（如 `128 * 365 / 7`），或问**知识库里的技术难题**；\n"
            f"- 填入阿里云百炼 API Key 后，即可解锁完整的 **DeepSeek / 通义千问** 日常自由闲聊、写 C++/Python 代码与多轮问答！"
        )
