"""Stage 1 动手验证脚本：测试「Pydantic 自动 Schema 导出 + 并发 Tool 调用 + 容错自愈 + 全链路 Tracing」.

运行方式：
    PYTHONPATH=. python3 examples/stage1_demo.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.llm_client import AsyncLLMClient
from app.core.trace import TraceCollector
from app.tools.builtin import default_registry


async def main() -> None:
    tracer = TraceCollector()
    client = AsyncLLMClient()
    schemas = default_registry.export_schemas()

    print(f"=== [1] 当前加载的模型配置: provider={client.config.provider}, model={client.config.model} ===")
    print(f"=== [2] 自动通过反射生成的 Tool JSON Schemas (共 {len(schemas)} 个) ===")
    print(json.dumps(schemas, ensure_ascii=False, indent=2))

    print("\n=== [3] 测试异常参数拦截与大模型自我纠错反馈 (故意传入越界 top_k=99) ===")
    bad_feedback = await default_registry.execute(
        "search_knowledge_base",
        {"query": "RAG", "top_k": 99},  # 违反 le=10 约束
        tracer=tracer,
    )
    print(bad_feedback)

    print("\n=== [4] 运行一次完整的「提问 -> 并发执行多工具 -> 证据融合回答」闭环 ===")
    messages: list[dict] = [
        {
            "role": "system",
            "content": "你是 DeepSight 深度研究助手。请优先调用工具获取证据，并在回答中标注 [DOC-xxx] 或 [IMG-xxx] 来源编号。",
        },
        {
            "role": "user",
            "content": "如何结合混合 RAG 与多模态模型升级现有的图像检索系统？请同时找出知识库里的相关架构图。",
        },
    ]

    max_steps = 4
    final_resp = None
    for step in range(1, max_steps + 1):
        # 最后一轮关闭 tools，强制模型基于已收集证据收敛输出结论（防无限检索死循环！）
        active_tools = schemas if step < max_steps else None
        resp = await client.chat(messages, tools=active_tools, tracer=tracer)
        messages.append(resp.to_assistant_message())

        if not resp.tool_calls:
            final_resp = resp
            break

        print(f"-> [第 {step} 轮] 模型并发调用 {len(resp.tool_calls)} 个工具: {[tc.name for tc in resp.tool_calls]}")
        observations = await asyncio.gather(
            *(default_registry.execute(tc.name, tc.arguments, tracer=tracer) for tc in resp.tool_calls)
        )
        for tc, obs in zip(resp.tool_calls, observations):
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": obs})

    print("\n--- 最终研究回答 ---")
    print(final_resp.content if final_resp else "")

    print("\n=== [5] 全链路 Tracing 统计面板 (耗时与 Token 账单) ===")
    print(json.dumps(tracer.summary(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
