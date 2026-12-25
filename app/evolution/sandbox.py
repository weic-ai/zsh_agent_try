"""自编码后端技能安全沙箱：AST 静态白名单扫描 + 防逃逸受限 Builtins + 防 SSRF HTTP 桥接.

安全红线：
1. 严禁导入 os / sys / subprocess / pathlib / socket / sqlite3 / importlib / ctypes 等系统模块；
2. 严禁访问任何双下划线魔法属性（__class__ / __subclasses__ / __globals__ / __builtins__ 等），封死沙箱逃逸链；
3. 严禁使用 open / eval / exec / compile / getattr / setattr / __import__；
4. 所有外部网络访问统一通过预注入的 `safe_http_get_json` 与 `safe_http_get_text` 完成，
   自动继承公网 IP 校验（拦截 127.0.0.1、局域网与阿里云 100.100.100.200 元数据）及 4MB 解压上限。
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from app.tools.web_tools import (
    MAX_FETCH_BYTES,
    _DEFAULT_UA,
    _ReadableHTMLParser,
    _SafeRedirectHandler,
    _decode_http_bytes,
    validate_public_http_url,
)

ALLOWED_IMPORTS: frozenset[str] = frozenset(
    {
        "base64",
        "collections",
        "csv",
        "dataclasses",
        "datetime",
        "decimal",
        "fractions",
        "functools",
        "hashlib",
        "hmac",
        "html",
        "html.parser",
        "io",
        "itertools",
        "json",
        "math",
        "random",
        "re",
        "statistics",
        "textwrap",
        "time",
        "typing",
        "urllib.parse",
        "uuid",
        "xml.etree.ElementTree",
    }
)

FORBIDDEN_CALL_NAMES: frozenset[str] = frozenset(
    {
        "__import__",
        "breakpoint",
        "compile",
        "delattr",
        "dir",
        "eval",
        "exec",
        "getattr",
        "globals",
        "help",
        "input",
        "locals",
        "memoryview",
        "open",
        "setattr",
        "type",
        "vars",
    }
)

MAX_SKILL_CODE_CHARS = 24000
MAX_SKILL_OUTPUT_CHARS = 40000


class SkillSandboxError(ValueError):
    """当自生成代码违反安全策略、语法错误或自测运行失败时抛出."""


def safe_http_get_text(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = 8.0,
    max_chars: int = 8000,
) -> str:
    """供自进化技能直接调用的防 SSRF 公网 HTTP GET 文本/网页读取器."""
    safe_url = validate_public_http_url(url)
    ssl_ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(
        _SafeRedirectHandler(max_redirects=3),
        urllib.request.HTTPSHandler(context=ssl_ctx),
    )
    req_headers = {
        "User-Agent": _DEFAULT_UA,
        "Accept": "application/json,text/plain,text/html;q=0.9,*/*;q=0.7",
        "Accept-Encoding": "gzip, deflate",
    }
    if isinstance(headers, dict):
        for k, v in headers.items():
            k_str = str(k).strip()
            if k_str.lower() not in {"host", "cookie", "authorization"} and "\n" not in str(v) and "\r" not in str(v):
                req_headers[k_str] = str(v).strip()

    req = urllib.request.Request(safe_url, headers=req_headers, method="GET")
    capped_timeout = max(1.0, min(float(timeout or 8.0), 10.0))
    with opener.open(req, timeout=capped_timeout) as resp:
        final_url = resp.geturl() or safe_url
        validate_public_http_url(final_url)
        ctype = resp.headers.get("Content-Type", "")
        cenc = resp.headers.get("Content-Encoding", "")
        raw = resp.read(min(MAX_FETCH_BYTES, 768 * 1024) + 1)[: 768 * 1024]

    decoded, _ = _decode_http_bytes(raw, cenc, ctype)
    if "html" in ctype.lower() or "<html" in decoded[:800].lower():
        parser = _ReadableHTMLParser()
        parser.feed(decoded)
        _, body = parser.get_result()
        text_out = body
    else:
        text_out = decoded.strip()

    cap = max(200, min(int(max_chars or 8000), 16000))
    return text_out[:cap]


def safe_http_get_json(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: float = 8.0,
) -> Any:
    """供自进化技能直接调用的防 SSRF 公网 JSON 接口读取器."""
    safe_url = validate_public_http_url(url)
    ssl_ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(
        _SafeRedirectHandler(max_redirects=3),
        urllib.request.HTTPSHandler(context=ssl_ctx),
    )
    req_headers = {
        "User-Agent": _DEFAULT_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Encoding": "gzip, deflate",
    }
    if isinstance(headers, dict):
        for k, v in headers.items():
            k_str = str(k).strip()
            if k_str.lower() not in {"host", "cookie", "authorization"} and "\n" not in str(v) and "\r" not in str(v):
                req_headers[k_str] = str(v).strip()

    req = urllib.request.Request(safe_url, headers=req_headers, method="GET")
    capped_timeout = max(1.0, min(float(timeout or 8.0), 10.0))
    with opener.open(req, timeout=capped_timeout) as resp:
        final_url = resp.geturl() or safe_url
        validate_public_http_url(final_url)
        ctype = resp.headers.get("Content-Type", "")
        cenc = resp.headers.get("Content-Encoding", "")
        raw = resp.read(min(MAX_FETCH_BYTES, 768 * 1024) + 1)[: 768 * 1024]

    decoded, _ = _decode_http_bytes(raw, cenc, ctype)
    return json.loads(decoded)


def validate_skill_ast(code: str) -> None:
    """对 AI 生成的 Python 技能代码进行严格的 AST 静态安全审计."""
    src = (code or "").strip()
    if not src:
        raise SkillSandboxError("技能代码为空")
    if len(src) > MAX_SKILL_CODE_CHARS:
        raise SkillSandboxError(f"技能代码超出长度上限 ({MAX_SKILL_CODE_CHARS} 字符)")

    try:
        tree = ast.parse(src, filename="<evolved_skill>", mode="exec")
    except SyntaxError as exc:
        raise SkillSandboxError(f"Python 语法错误 (第 {exc.lineno} 行): {exc.msg}") from exc

    has_run_fn = False
    for top in tree.body:
        if isinstance(top, ast.FunctionDef) and top.name == "run":
            has_run_fn = True
        elif isinstance(top, ast.AsyncFunctionDef) and top.name == "run":
            raise SkillSandboxError("入口函数 `def run(params: dict) -> dict` 必须是同步函数，请勿使用 `async def run`")

    if not has_run_fn:
        raise SkillSandboxError("缺少顶层入口函数 `def run(params: dict) -> dict:`")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = alias.name.strip()
                if mod not in ALLOWED_IMPORTS:
                    raise SkillSandboxError(
                        f"禁止导入模块 `{mod}`；允许列表：{', '.join(sorted(ALLOWED_IMPORTS))}（网络请求请直接调用内置 `safe_http_get_json` / `safe_http_get_text`）"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                raise SkillSandboxError("禁止使用相对导入")
            mod = (node.module or "").strip()
            if mod not in ALLOWED_IMPORTS:
                raise SkillSandboxError(
                    f"禁止从模块 `{mod}` 导入；允许列表：{', '.join(sorted(ALLOWED_IMPORTS))}"
                )
            for alias in node.names:
                if alias.name == "*" or alias.name.startswith("__"):
                    raise SkillSandboxError("禁止通配符 `import *` 或导入双下划线属性")
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_CALL_NAMES or node.id.startswith("__"):
                raise SkillSandboxError(f"安全沙箱拦截：禁止访问受限标识符 `{node.id}`")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__"):
                raise SkillSandboxError(f"安全沙箱拦截：禁止访问双下划线属性 `.{node.attr}`")


def _safe_import(name: str, globals_: Any = None, locals_: Any = None, fromlist: tuple[str, ...] = (), level: int = 0) -> Any:
    if level > 0:
        raise ImportError("相对导入已被沙箱禁止")
    full_candidates = [name]
    if fromlist:
        for item in fromlist:
            full_candidates.append(f"{name}.{item}")
    if name not in ALLOWED_IMPORTS and not any(c in ALLOWED_IMPORTS for c in full_candidates):
        raise ImportError(f"模块 `{name}` 不在安全沙箱白名单内")
    return builtins.__import__(name, globals_, locals_, fromlist, level)


def _build_restricted_globals(logs: list[str]) -> dict[str, Any]:
    def _safe_print(*args: Any, **kwargs: Any) -> None:
        if len(logs) < 20:
            logs.append(" ".join(str(a) for a in args)[:300])

    safe_builtins: dict[str, Any] = {
        "__import__": _safe_import,
        "abs": abs,
        "all": all,
        "any": any,
        "bool": bool,
        "bytes": bytes,
        "chr": chr,
        "dict": dict,
        "divmod": divmod,
        "enumerate": enumerate,
        "filter": filter,
        "float": float,
        "format": format,
        "frozenset": frozenset,
        "hash": hash,
        "hex": hex,
        "int": int,
        "isinstance": isinstance,
        "issubclass": issubclass,
        "iter": iter,
        "len": len,
        "list": list,
        "map": map,
        "max": max,
        "min": min,
        "next": next,
        "oct": oct,
        "ord": ord,
        "pow": pow,
        "print": _safe_print,
        "range": range,
        "repr": repr,
        "reversed": reversed,
        "round": round,
        "set": set,
        "slice": slice,
        "sorted": sorted,
        "str": str,
        "sum": sum,
        "tuple": tuple,
        "zip": zip,
        "True": True,
        "False": False,
        "None": None,
        "Exception": Exception,
        "ValueError": ValueError,
        "TypeError": TypeError,
        "KeyError": KeyError,
        "IndexError": IndexError,
        "RuntimeError": RuntimeError,
        "ZeroDivisionError": ZeroDivisionError,
    }
    return {
        "__builtins__": safe_builtins,
        "__name__": "evolved_skill",
        "safe_http_get_json": safe_http_get_json,
        "safe_http_get_text": safe_http_get_text,
    }


def execute_skill_sync(code: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """在受限沙箱命名空间中同步编译并调用 `run(params)`，校验输出为合法 JSON 字典."""
    validate_skill_ast(code)
    logs: list[str] = []
    env = _build_restricted_globals(logs)
    compiled = compile(code, "<evolved_skill>", "exec")
    exec(compiled, env, env)  # noqa: S102 - AST 已严格白名单校验且 __builtins__ 已完全隔离

    run_fn = env.get("run")
    if not callable(run_fn):
        raise SkillSandboxError("未找到可调用的 `run(params)` 函数")

    safe_params = dict(params) if isinstance(params, dict) else {}
    raw_result = run_fn(safe_params)
    if not isinstance(raw_result, dict):
        raw_result = {"result": raw_result}

    if logs and "_logs" not in raw_result:
        raw_result = {**raw_result, "_logs": logs}

    try:
        serialized = json.dumps(raw_result, ensure_ascii=False, default=str)
    except (TypeError, ValueError) as exc:
        raise SkillSandboxError(f"技能返回值无法序列化为 JSON: {exc}") from exc

    if len(serialized) > MAX_SKILL_OUTPUT_CHARS:
        return {
            "truncated": True,
            "preview": serialized[:MAX_SKILL_OUTPUT_CHARS],
        }
    return json.loads(serialized)


async def execute_skill_async(
    code: str,
    params: dict[str, Any] | None = None,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """带硬超时保护的异步沙箱技能执行入口."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(execute_skill_sync, code, params),
            timeout=max(1.0, min(timeout_seconds, 18.0)),
        )
    except asyncio.TimeoutError as exc:
        raise SkillSandboxError(f"技能执行超时（超过 {timeout_seconds:.0f}s 上限）") from exc
    except SkillSandboxError:
        raise
    except Exception as exc:
        raise SkillSandboxError(f"技能运行期异常 ({type(exc).__name__}): {exc}") from exc
