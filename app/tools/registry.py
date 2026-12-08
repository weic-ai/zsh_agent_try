"""基于反射 (inspect) 与 Pydantic v2 的自动化 Tool 注册中心.

面试考点提示：
初级写法：手写一大坨 JSON 字典传给大模型的 `tools` 参数，一旦函数改名或加参数极易不一致。
工业级写法：
1. 用 `@registry.register` 装饰普通 Python 同步/异步函数，通过 `inspect.signature` + `Pydantic`
   自动生成符合 OpenAI / MCP 规范的 JSON Schema；
2. 大模型返回的参数经常有幻觉（缺字段、类型错、JSON 截断），不能直接 `func(**args)` 导致服务崩溃，
   必须先过 Pydantic 强类型校验，校验失败时将结构化报错回传给大模型触发 Self-Correction（自我纠错）！
"""

from __future__ import annotations

import asyncio
import inspect
import json
from dataclasses import dataclass
from typing import Any, Callable, get_type_hints

from pydantic import BaseModel, ValidationError, create_model

from app.core.trace import TraceCollector


@dataclass
class ToolSpec:
    name: str
    description: str
    func: Callable[..., Any]
    args_model: type[BaseModel]
    is_async: bool
    timeout_seconds: float = 15.0

    def to_openai_schema(self) -> dict[str, Any]:
        """导出为 OpenAI / DeepSeek / Qwen 兼容的 Function Calling Schema."""
        raw_schema = self.args_model.model_json_schema()
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": raw_schema.get("properties", {}),
                    "required": raw_schema.get("required", []),
                },
            },
        }


class ToolRegistry:
    """统一管理 Agent 可调用的工具集，提供 Schema 导出、参数校验、超时控制与异常隔离."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(
        self,
        name: str | None = None,
        description: str | None = None,
        timeout_seconds: float = 15.0,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """装饰器：将普通函数或协程自动注册为强类型 Agent 工具."""

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            tool_name = name or func.__name__
            tool_desc = (description or inspect.getdoc(func) or "").strip()
            if not tool_desc:
                raise ValueError(f"工具 '{tool_name}' 必须提供 docstring 或 description，方便大模型理解用途")

            sig = inspect.signature(func)
            type_hints = get_type_hints(func, include_extras=True)
            fields: dict[str, Any] = {}

            for param_name, param in sig.parameters.items():
                annotation = type_hints.get(param_name, Any)
                default = ... if param.default is inspect.Parameter.empty else param.default
                fields[param_name] = (annotation, default)

            args_model = create_model(f"{tool_name}_Args", **fields)
            self._tools[tool_name] = ToolSpec(
                name=tool_name,
                description=tool_desc,
                func=func,
                args_model=args_model,
                is_async=inspect.iscoroutinefunction(func),
                timeout_seconds=timeout_seconds,
            )
            return func

        return decorator

    def export_schemas(self) -> list[dict[str, Any]]:
        return [spec.to_openai_schema() for spec in self._tools.values()]

    async def execute(
        self,
        tool_name: str,
        raw_arguments: str | dict[str, Any],
        tracer: TraceCollector | None = None,
    ) -> str:
        """安全执行工具调用；任何解析/校验/超时错误均转化为可被大模型理解的反馈文本."""
        spec = self._tools.get(tool_name)
        if spec is None:
            available = ", ".join(self._tools.keys())
            return f"[ToolError] 未知工具 '{tool_name}'。当前可用工具: [{available}]"

        # 1. JSON 反序列化容错
        if isinstance(raw_arguments, str):
            try:
                parsed_args = json.loads(raw_arguments) if raw_arguments.strip() else {}
            except json.JSONDecodeError as exc:
                return f"[ToolError] 工具 '{tool_name}' 参数不是合法 JSON ({exc})，请修正格式后重试。"
        else:
            parsed_args = raw_arguments

        # 2. Pydantic 强类型与必填项校验
        try:
            validated = spec.args_model.model_validate(parsed_args)
            kwargs = {field_name: getattr(validated, field_name) for field_name in spec.args_model.model_fields}
        except ValidationError as exc:
            return f"[ToolValidationError] 工具 '{tool_name}' 参数校验未通过，请修正参数后重调:\n{exc}"

        # 3. 带超时隔离与 Span 追踪的实际执行
        async def _invoke() -> Any:
            if spec.is_async:
                return await spec.func(**kwargs)
            return await asyncio.to_thread(spec.func, **kwargs)

        try:
            if tracer is not None:
                with tracer.start_span(name=f"tool:{tool_name}", kind="tool", args=kwargs):
                    result = await asyncio.wait_for(_invoke(), timeout=spec.timeout_seconds)
            else:
                result = await asyncio.wait_for(_invoke(), timeout=spec.timeout_seconds)
        except asyncio.TimeoutError:
            return f"[ToolTimeoutError] 工具 '{tool_name}' 执行超过 {spec.timeout_seconds}s 已熔断。"
        except Exception as exc:
            return f"[ToolRuntimeError] 工具 '{tool_name}' 运行异常: {type(exc).__name__}: {exc}"

        if isinstance(result, (dict, list)):
            return json.dumps(result, ensure_ascii=False, indent=2)
        return str(result)
