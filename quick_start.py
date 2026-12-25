"""Lumina 快捷交互启动台 (Windows 双击 / PyCharm 直接运行通用).

提供可视化菜单：
  [1] 运行 Stage 1 演示（工具反射 Schema + 参数越界自愈 + 并发调用 + Tracing）
  [2] 运行 Stage 2 演示（BM25 + 稠密向量 + RRF 倒数秩融合 + 跨模态图像检索）
  [3] 交互式问答体验（自己输入问题，实时看双路混合检索命中结果与 Agent 溯源回答）
  [4] 配置/切换阿里云百炼 API Key（自动生成本地 .env，立即生效）
  [0] 退出
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

from app.core.config import LLMConfig
from app.core.llm_client import AsyncLLMClient
from app.core.trace import TraceCollector
from app.rag.hybrid_retriever import HybridMultimodalRetriever
from app.rag.knowledge_seed import build_seed_chunks
from app.tools.builtin import create_hybrid_rag_registry


def print_banner(cfg: LLMConfig) -> None:
    mode_str = (
        f"真实大模型 ({cfg.provider}: {cfg.model})"
        if cfg.provider != "mock"
        else "本地免费离线仿真 (Mock 模式，无需 API Key)"
    )
    print("\n" + "=" * 68)
    print("   Lumina 多模态深度研究 Agent — 本地快捷启动台 (Stage 1 ~ 5)")
    print("=" * 68)
    print(f"  项目目录 : {ROOT_DIR}")
    print(f"  当前引擎 : {mode_str}")
    print("-" * 68)
    print("  [1] 一键运行 Stage 1 演示 (工具反射 + 参数容错自愈 + 并发调用追踪)")
    print("  [2] 一键运行 Stage 2 演示 (BM25 + 向量 + RRF 混合检索对比实验)")
    print("  [3] 一键运行 Stage 3&4 演示 (StateGraph 四节点状态机 + 幻觉引用核验)")
    print("  [4] 启动可视化 Web 网站前端 (自动在浏览器打开 http://127.0.0.1:8000)")
    print("  [5] 配置/切换阿里云百炼 API Key (写入本地 .env，不会上传 GitHub)")
    print("  [0] 退出启动台")
    print("=" * 68)


async def interactive_playground() -> None:
    """交互式检索与问答工作台."""
    client = AsyncLLMClient()
    retriever = HybridMultimodalRetriever(llm_client=client, rrf_k=60)
    chunks = build_seed_chunks()
    await retriever.index_chunks(chunks)
    registry = create_hybrid_rag_registry(retriever)
    schemas = registry.export_schemas()

    print("\n--- 已加载本地多模态知识库（共 9 个图文分块） ---")
    print("试试输入问题，例如：")
    print("  - 线上报 ERR-HNSW-4029 怎么处理？")
    print("  - 怎么防止 Agent 陷入死循环把 Token 烧光？")
    print("  - 为什么混合检索要用 RRF 而不是直接分数相加？")
    print("（输入 q 返回主菜单）")

    while True:
        try:
            query = input("\n请输入你的问题 > ").strip()
        except EOFError:
            break
        if not query or query.lower() in {"q", "quit", "exit", "0"}:
            break

        tracer = TraceCollector()
        text_hits = await retriever.retrieve(query, top_k=2, mode="hybrid", modality="text", tracer=tracer)
        img_hits = await retriever.retrieve(query, top_k=1, mode="hybrid", modality="image", tracer=tracer)

        print("\n[步骤 1/2] 双路混合 RAG (BM25 + Vector + RRF) 实时召回证据：")
        for idx, h in enumerate(text_hits, 1):
            first_line = h.chunk.content.splitlines()[0]
            print(
                f"  {idx}. [{h.chunk.chunk_id}] RRF={h.score:.6f} "
                f"(BM25排名={h.bm25_rank}, 向量排名={h.vector_rank}) -> {first_line}"
            )
        if img_hits:
            ih = img_hits[0]
            print(f"  [关联图] [{ih.chunk.chunk_id}] {ih.chunk.title} ({ih.chunk.metadata.get('path')})")

        print("\n[步骤 2/2] Agent 综合研究结论：")
        if client.config.provider != "mock":
            messages: list[dict] = [
                {
                    "role": "system",
                    "content": (
                        "你是 Lumina 多模态深度研究 Agent。请优先调用工具检索知识库与图片资产，"
                        "严格依据检索证据作答，并在关键结论后标注 [DOC-xxx#Cxx] 或 [IMG-xxxx] 引用编号。"
                    ),
                },
                {"role": "user", "content": query},
            ]
            final_text = ""
            for step in range(1, 4):
                active_tools = schemas if step < 3 else None
                resp = await client.chat(messages, tools=active_tools, tracer=tracer)
                messages.append(resp.to_assistant_message())
                if not resp.tool_calls:
                    final_text = resp.content
                    break
                obs_list = await asyncio.gather(
                    *(registry.execute(tc.name, tc.arguments, tracer=tracer) for tc in resp.tool_calls)
                )
                for tc, obs in zip(resp.tool_calls, obs_list):
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": obs})
            print(final_text)
        else:
            # 离线 Mock 模式下基于真实检索命中的分块动态合成溯源回答
            for h in text_hits:
                body = "\n     ".join(h.chunk.content.splitlines())
                print(f"  * 依据 [{h.chunk.chunk_id}]：\n     {body}")
            if img_hits:
                ih = img_hits[0]
                print(f"  * 配套图示 [{ih.chunk.chunk_id}]：{ih.chunk.title} -> {ih.chunk.metadata.get('path')}")
            print("  (提示：当前为离线 Mock 模式；在主菜单按 [4] 填入百炼 Key 后可切换真实大模型自由推理)")

        summary = tracer.summary()
        print(f"\n[Tracing] 共 {summary['span_count']} 个 Span | 总耗时 {summary['total_duration_ms']} ms | Token {summary['total_tokens']}")


def _update_env_keys(updates: dict[str, str | None]) -> None:
    """仅更新或移除指定配置行，保留 .env 中的访问密码、访客密码与限流配置，并原子替换写入."""
    env_file = ROOT_DIR / ".env"
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
    except OSError:
        lines = []

    target_keys = set(updates.keys())
    kept: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in target_keys:
                continue
        kept.append(raw)

    for k, val in updates.items():
        if val:
            kept.append(f"{k}={val}")

    payload = "\n".join(kept).rstrip()
    if payload:
        payload += "\n"
    if not payload and not env_file.exists():
        return
    tmp_path = env_file.with_name(".env.tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, env_file)
    try:
        os.chmod(env_file, 0o600)
    except OSError:
        pass


def configure_api_key() -> None:
    """交互式写入或清空本地 .env 中的大模型 API Key（保留其他环境配置）."""
    env_file = ROOT_DIR / ".env"
    print("\n--- 配置阿里云百炼 (DashScope) API Key ---")
    print("说明：密钥仅保存在你电脑本地 .env 文件中（.gitignore 已忽略，不会上传 GitHub）。")
    print("直接按回车取消；输入 clear 可切回免费离线 Mock 模式（不会删除已设置的访问密码）。")
    try:
        key = input("请粘贴 sk-... 开头的密钥 > ").strip()
    except EOFError:
        return

    if not key:
        print("已取消修改。")
        return
    if any(ch in key for ch in "\r\n"):
        print("[错误] 密钥格式包含非法换行符。")
        return
    if key.lower() == "clear":
        _update_env_keys({"DASHSCOPE_API_KEY": None, "DEEPSEEK_API_KEY": None, "LLM_API_KEY": None})
        for env_k in ("DASHSCOPE_API_KEY", "DEEPSEEK_API_KEY", "LLM_API_KEY"):
            os.environ.pop(env_k, None)
        print("[OK] 已清除本地模型密钥（保留其余配置），现已切回免费离线 Mock 模式。")
        return

    _update_env_keys({"DASHSCOPE_API_KEY": key})
    os.environ["DASHSCOPE_API_KEY"] = key
    print(f"[OK] 密钥已安全更新至 {env_file}，已切换为阿里云百炼真实模型模式！")


async def main_loop() -> None:
    from examples import stage1_demo, stage2_rag_demo, stage3_agent_demo

    while True:
        cfg = LLMConfig.from_env()
        print_banner(cfg)
        try:
            choice = input("请输入功能编号 [0-5] 并回车 > ").strip()
        except EOFError:
            print("\n已退出启动台。")
            break

        if choice == "1":
            print("\n>>> 正在运行 Stage 1 演示...\n")
            await stage1_demo.main()
        elif choice == "2":
            print("\n>>> 正在运行 Stage 2 演示...\n")
            await stage2_rag_demo.main()
        elif choice == "3":
            print("\n>>> 正在运行 Stage 3 & 4 状态机深度研究演示...\n")
            await stage3_agent_demo.main()
        elif choice == "4":
            import subprocess
            subprocess.run([sys.executable, str(ROOT_DIR / "launch_web.py")], check=False)
            break
        elif choice == "5":
            configure_api_key()
        elif choice in {"0", "q", "quit", "exit"}:
            print("\n再见！随时双击 一键启动网页版_Lumina.bat 或 一键启动_Lumina.bat 回来。")
            break
        else:
            print("\n[提示] 请输入 0 ~ 5 之间的数字编号。")


if __name__ == "__main__":
    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        print("\n已退出启动台。")
