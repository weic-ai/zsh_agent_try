"""多供应商大模型配置管理.

面试考点提示：
工业级 Agent 不会把单一模型写死在代码里，而是将 Base URL、模型名、超时与重试策略解耦，
方便在推理复杂规划时路由到强模型（如 deepseek-reasoner / qwen-max），
在高频简单提取时路由到轻量低成本模型（如 deepseek-chat / qwen-turbo）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass


PROVIDER_DEFAULTS: dict[str, tuple[str, str]] = {
    "bailian": ("https://dashscope.aliyuncs.com/compatible-mode/v1", "deepseek-v4.1-flash"),
    "deepseek": ("https://api.deepseek.com/v1", "deepseek-chat"),
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "mock": ("mock://local", "mock-deepresearch-v1"),
}


@dataclass(frozen=True)
class LLMConfig:
    provider: str
    api_key: str
    base_url: str
    model: str
    embedding_model: str = "qwen3.7-text-embedding"
    vision_model: str = os.getenv("VISION_MODEL", "qwen3-vl-plus")
    timeout_seconds: float = 45.0
    max_retries: int = 3
    temperature: float = 0.2

    @staticmethod
    def _load_local_dotenv() -> None:
        """零第三方依赖自动加载项目根目录下的 .env 文件，方便本地 Windows/Mac IDE 直接点击运行."""
        from pathlib import Path

        env_path = Path(__file__).resolve().parents[2] / ".env"
        if not env_path.is_file():
            return
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val

    @classmethod
    def from_env(cls) -> LLMConfig:
        """优先读取环境变量或本地 .env 自动识别可用模型（支持阿里云百炼调用 DeepSeek/千问），未配 Key 时降级至 Mock."""
        cls._load_local_dotenv()
        if os.getenv("DASHSCOPE_API_KEY"):
            default_url, default_model = PROVIDER_DEFAULTS["bailian"]
            return cls(
                provider="bailian",
                api_key=os.environ["DASHSCOPE_API_KEY"],
                base_url=os.getenv("LLM_BASE_URL", default_url),
                # 阿里云百炼同一 Key 可无缝切换 deepseek-v3 / deepseek-r1 / qwen-plus
                model=os.getenv("LLM_MODEL", default_model),
            )
        if os.getenv("DEEPSEEK_API_KEY"):
            default_url, default_model = PROVIDER_DEFAULTS["deepseek"]
            return cls(
                provider="deepseek",
                api_key=os.environ["DEEPSEEK_API_KEY"],
                base_url=os.getenv("LLM_BASE_URL", default_url),
                model=os.getenv("LLM_MODEL", default_model),
            )
        if os.getenv("LLM_API_KEY"):
            default_url, default_model = PROVIDER_DEFAULTS["openai"]
            return cls(
                provider=os.getenv("LLM_PROVIDER", "custom"),
                api_key=os.environ["LLM_API_KEY"],
                base_url=os.getenv("LLM_BASE_URL", default_url),
                model=os.getenv("LLM_MODEL", default_model),
            )

        default_url, default_model = PROVIDER_DEFAULTS["mock"]
        return cls(
            provider="mock",
            api_key="mock-key",
            base_url=default_url,
            model=default_model,
        )
