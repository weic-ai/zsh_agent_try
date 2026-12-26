"""Lumina 两阶段自进化引擎：
Stage 1（觅食与通俗提案）：去 GitHub / B站采集灵感 -> 生成带【真实原网址】与【大白话说明这是干嘛的】的提案卡（仅 ~600 tokens）；
Stage 2（管理员确认后建造）：只有管理员对某个提案点击「感兴趣，开始制作」后，才真正动手写前后端代码、沙箱自测并热挂载上线（支持主网页主题配色与动态氛围背景美化！）。
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import datetime
import html
import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, AsyncIterator

from app.core.database import AppSettingsStore
from app.core.llm_client import AsyncLLMClient
from app.evolution.forager import forage_external_inspirations
from app.evolution.sandbox import (
    ALLOWED_IMPORTS,
    SkillSandboxError,
    execute_skill_async,
    validate_skill_ast,
)

logger = logging.getLogger("lumina.evolution")

MAX_PENDING_AUTO_PROPOSALS = 6
DEFAULT_DAILY_TOKEN_BUDGET = 12000


def _now_ms() -> int:
    return int(time.time() * 1000)


def _today_str() -> str:
    return datetime.date.today().isoformat()


def _sanitize_slug(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", (raw or "").strip().lower()).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"organ_{cleaned}" if cleaned else f"organ_{uuid.uuid4().hex[:6]}"
    return cleaned[:36]


class EvolutionStore:
    """持久化存储：灵感提案队列 (`evolution_proposals`)、已建成器官 (`evolved_organs`) 与已读外部来源指纹."""

    def __init__(self, db_path: Path, skills_dir: Path) -> None:
        self.db_path = Path(db_path)
        self.skills_dir = Path(skills_dir)
        self._lock = threading.RLock()
        self._initialized = False

    @contextmanager
    def _connect(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        if self._initialized and self.db_path.is_file():
            return
        with self._lock:
            self.skills_dir.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode = WAL;")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS evolved_organs (
                        id TEXT PRIMARY KEY,
                        slug TEXT NOT NULL UNIQUE,
                        title TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        icon TEXT NOT NULL DEFAULT '🧬',
                        mode_origin TEXT NOT NULL DEFAULT 'manual',
                        source_key TEXT NOT NULL DEFAULT '',
                        source_title TEXT NOT NULL DEFAULT '',
                        source_url TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'active',
                        pinned INTEGER NOT NULL DEFAULT 1,
                        skill_code TEXT NOT NULL DEFAULT '',
                        sample_params TEXT NOT NULL DEFAULT '{}',
                        ui_html TEXT NOT NULL DEFAULT '',
                        ui_css TEXT NOT NULL DEFAULT '',
                        ui_js TEXT NOT NULL DEFAULT '',
                        theme_json TEXT NOT NULL DEFAULT '{}',
                        widget_state TEXT NOT NULL DEFAULT '{}',
                        heal_rounds INTEGER NOT NULL DEFAULT 0,
                        token_cost INTEGER NOT NULL DEFAULT 0,
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_organs_status_updated
                        ON evolved_organs(status, updated_at DESC);

                    CREATE TABLE IF NOT EXISTS evolution_proposals (
                        id TEXT PRIMARY KEY,
                        category TEXT NOT NULL DEFAULT 'utility',
                        icon TEXT NOT NULL DEFAULT '✨',
                        title TEXT NOT NULL,
                        what_it_does TEXT NOT NULL,
                        effect_preview TEXT NOT NULL DEFAULT '',
                        build_blueprint TEXT NOT NULL DEFAULT '',
                        platform TEXT NOT NULL DEFAULT 'github',
                        source_key TEXT NOT NULL DEFAULT '',
                        source_title TEXT NOT NULL DEFAULT '',
                        source_url TEXT NOT NULL DEFAULT '',
                        mode_origin TEXT NOT NULL DEFAULT 'manual',
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at INTEGER NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_proposals_status_created
                        ON evolution_proposals(status, created_at DESC);

                    CREATE TABLE IF NOT EXISTS evolution_seen_sources (
                        source_key TEXT PRIMARY KEY,
                        seen_at INTEGER NOT NULL
                    );
                    """
                )
                organ_cols = {r[1] for r in conn.execute("PRAGMA table_info(evolved_organs)").fetchall()}
                if "theme_json" not in organ_cols:
                    conn.execute("ALTER TABLE evolved_organs ADD COLUMN theme_json TEXT NOT NULL DEFAULT '{}'")
            self._initialized = True

    def _row_to_dict(self, row: sqlite3.Row, include_code: bool = False) -> dict[str, Any]:
        def _safe_obj(raw_s: str) -> dict[str, Any]:
            try:
                v = json.loads(raw_s or "{}")
                return v if isinstance(v, dict) else {}
            except Exception:
                return {}

        sample_params = _safe_obj(row["sample_params"])
        widget_state = _safe_obj(row["widget_state"])
        theme_obj = _safe_obj(row["theme_json"]) if "theme_json" in row.keys() else {}

        item: dict[str, Any] = {
            "id": row["id"],
            "slug": row["slug"],
            "title": row["title"],
            "description": row["description"],
            "icon": row["icon"] or "🧬",
            "mode_origin": row["mode_origin"],
            "source_key": row["source_key"],
            "source_title": row["source_title"],
            "source_url": row["source_url"],
            "status": row["status"],
            "pinned": bool(row["pinned"]),
            "has_backend": bool((row["skill_code"] or "").strip()),
            "has_frontend": bool((row["ui_html"] or "").strip() or (row["ui_js"] or "").strip()),
            "has_theme": bool(theme_obj),
            "theme": theme_obj,
            "sample_params": sample_params,
            "heal_rounds": int(row["heal_rounds"] or 0),
            "token_cost": int(row["token_cost"] or 0),
            "created_at": int(row["created_at"] or 0),
            "updated_at": int(row["updated_at"] or 0),
        }
        if include_code:
            item["skill_code"] = row["skill_code"] or ""
            item["ui_html"] = row["ui_html"] or ""
            item["ui_css"] = row["ui_css"] or ""
            item["ui_js"] = row["ui_js"] or ""
            item["widget_state"] = widget_state
        return item

    def list_organs(self, status: str | None = None, include_code: bool = False) -> list[dict[str, Any]]:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM evolved_organs WHERE status = ? ORDER BY pinned DESC, updated_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM evolved_organs ORDER BY updated_at DESC").fetchall()
            return [self._row_to_dict(r, include_code=include_code) for r in rows]

    def get_organ(self, organ_id_or_slug: str, include_code: bool = True) -> dict[str, Any] | None:
        self.ensure_schema()
        key = (organ_id_or_slug or "").strip()
        if not key:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evolved_organs WHERE id = ? OR slug = ?",
                (key, key),
            ).fetchone()
            return self._row_to_dict(row, include_code=include_code) if row else None

    def save_organ(self, data: dict[str, Any]) -> dict[str, Any]:
        self.ensure_schema()
        now = _now_ms()
        organ_id = str(data.get("id") or f"org-{uuid.uuid4().hex[:8]}")
        base_slug = _sanitize_slug(str(data.get("slug") or data.get("title") or organ_id))
        skill_code = str(data.get("skill_code") or "").strip()
        ui_html = str(data.get("ui_html") or "").strip()
        ui_css = str(data.get("ui_css") or "").strip()
        ui_js = str(data.get("ui_js") or "").strip()
        theme_str = json.dumps(data.get("theme") if isinstance(data.get("theme"), dict) else {}, ensure_ascii=False)
        sample_params_str = json.dumps(data.get("sample_params") or {}, ensure_ascii=False)
        status = str(data.get("status") or "active")
        if status not in ("active", "draft", "disabled"):
            status = "active"

        with self._lock, self._connect() as conn:
            slug = base_slug
            suffix = 2
            while True:
                clash = conn.execute(
                    "SELECT id FROM evolved_organs WHERE slug = ? AND id != ?",
                    (slug, organ_id),
                ).fetchone()
                if clash is None:
                    break
                slug = f"{base_slug[:30]}_{suffix}"
                suffix += 1

            existing = conn.execute(
                "SELECT created_at, widget_state FROM evolved_organs WHERE id = ?",
                (organ_id,),
            ).fetchone()
            created_at = int(existing["created_at"]) if existing else now
            widget_state = existing["widget_state"] if existing else "{}"

            conn.execute(
                """
                INSERT INTO evolved_organs (
                    id, slug, title, description, icon, mode_origin,
                    source_key, source_title, source_url, status, pinned,
                    skill_code, sample_params, ui_html, ui_css, ui_js, theme_json,
                    widget_state, heal_rounds, token_cost, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    slug = excluded.slug,
                    title = excluded.title,
                    description = excluded.description,
                    icon = excluded.icon,
                    status = excluded.status,
                    pinned = excluded.pinned,
                    skill_code = excluded.skill_code,
                    sample_params = excluded.sample_params,
                    ui_html = excluded.ui_html,
                    ui_css = excluded.ui_css,
                    ui_js = excluded.ui_js,
                    theme_json = excluded.theme_json,
                    heal_rounds = excluded.heal_rounds,
                    token_cost = excluded.token_cost,
                    updated_at = excluded.updated_at
                """,
                (
                    organ_id,
                    slug,
                    str(data.get("title") or slug)[:60],
                    str(data.get("description") or "")[:240],
                    str(data.get("icon") or "🧬")[:4],
                    str(data.get("mode_origin") or "manual"),
                    str(data.get("source_key") or "")[:160],
                    str(data.get("source_title") or "")[:160],
                    str(data.get("source_url") or "")[:400],
                    status,
                    1 if data.get("pinned", True) else 0,
                    skill_code,
                    sample_params_str,
                    ui_html,
                    ui_css,
                    ui_js,
                    theme_str,
                    widget_state,
                    int(data.get("heal_rounds") or 0),
                    int(data.get("token_cost") or 0),
                    created_at,
                    now,
                ),
            )

            source_key = str(data.get("source_key") or "").strip()
            if source_key:
                conn.execute(
                    """
                    INSERT INTO evolution_seen_sources (source_key, seen_at)
                    VALUES (?, ?)
                    ON CONFLICT(source_key) DO UPDATE SET seen_at = excluded.seen_at
                    """,
                    (source_key, now),
                )

            if skill_code:
                py_path = self.skills_dir / f"{slug}.py"
                try:
                    py_path.write_text(skill_code, encoding="utf-8")
                except OSError:
                    pass

        saved = self.get_organ(organ_id, include_code=True)
        assert saved is not None
        return saved

    def update_status(
        self,
        organ_id: str,
        status: str | None = None,
        pinned: bool | None = None,
    ) -> dict[str, Any] | None:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM evolved_organs WHERE id = ?", (organ_id,)).fetchone()
            if row is None:
                return None
            next_status = status if status in ("active", "draft", "disabled") else row["status"]
            next_pinned = (1 if pinned else 0) if pinned is not None else int(row["pinned"])
            conn.execute(
                "UPDATE evolved_organs SET status = ?, pinned = ?, updated_at = ? WHERE id = ?",
                (next_status, next_pinned, _now_ms(), organ_id),
            )
        return self.get_organ(organ_id, include_code=False)

    def update_theme(self, organ_id: str, theme_obj: dict[str, Any]) -> bool:
        self.ensure_schema()
        raw = json.dumps(theme_obj or {}, ensure_ascii=False)
        if len(raw) > 4000:
            raise ValueError("主题配置过大")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE evolved_organs SET theme_json = ?, updated_at = ? WHERE id = ?",
                (raw, _now_ms(), organ_id),
            )
            return cur.rowcount > 0

    def update_widget_state(self, organ_id: str, state_obj: dict[str, Any]) -> bool:
        self.ensure_schema()
        raw = json.dumps(state_obj or {}, ensure_ascii=False)
        if len(raw) > 24000:
            raise ValueError("组件状态存储超过 24KB 上限")
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE evolved_organs SET widget_state = ?, updated_at = ? WHERE id = ?",
                (raw, _now_ms(), organ_id),
            )
            return cur.rowcount > 0

    def delete_organ(self, organ_id: str) -> bool:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT slug FROM evolved_organs WHERE id = ?", (organ_id,)).fetchone()
            if row is None:
                return False
            slug = row["slug"]
            conn.execute("DELETE FROM evolved_organs WHERE id = ?", (organ_id,))
            py_path = self.skills_dir / f"{slug}.py"
            try:
                if py_path.is_file():
                    py_path.unlink()
            except OSError:
                pass
            return True

    # ---------- 灵感提案 (Proposals) CRUD ----------

    @staticmethod
    def _proposal_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "category": row["category"],
            "icon": row["icon"] or "✨",
            "title": row["title"],
            "what_it_does": row["what_it_does"],
            "effect_preview": row["effect_preview"],
            "build_blueprint": row["build_blueprint"],
            "platform": row["platform"],
            "source_key": row["source_key"],
            "source_title": row["source_title"],
            "source_url": row["source_url"],
            "mode_origin": row["mode_origin"],
            "status": row["status"],
            "created_at": int(row["created_at"] or 0),
        }

    def list_proposals(self, status: str = "pending") -> list[dict[str, Any]]:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM evolution_proposals WHERE status = ? ORDER BY created_at DESC LIMIT 20",
                (status,),
            ).fetchall()
            return [self._proposal_row_to_dict(r) for r in rows]

    def get_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM evolution_proposals WHERE id = ?",
                ((proposal_id or "").strip(),),
            ).fetchone()
            return self._proposal_row_to_dict(row) if row else None

    def save_proposals(
        self,
        proposals: list[dict[str, Any]],
        replace_manual_pending: bool = False,
    ) -> list[dict[str, Any]]:
        self.ensure_schema()
        now = _now_ms()
        saved_items: list[dict[str, Any]] = []
        with self._lock, self._connect() as conn:
            if replace_manual_pending:
                conn.execute("DELETE FROM evolution_proposals WHERE status = 'pending' AND mode_origin = 'manual'")
            for idx, p in enumerate(proposals):
                pid = str(p.get("id") or f"prop-{uuid.uuid4().hex[:8]}")
                cat = str(p.get("category") or "utility")
                if cat not in ("aesthetic", "utility", "interactive"):
                    cat = "utility"
                sk = str(p.get("source_key") or "").strip()
                conn.execute(
                    """
                    INSERT INTO evolution_proposals (
                        id, category, icon, title, what_it_does, effect_preview,
                        build_blueprint, platform, source_key, source_title,
                        source_url, mode_origin, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        pid,
                        cat,
                        str(p.get("icon") or "✨")[:4],
                        str(p.get("title") or "灵感提案")[:60],
                        str(p.get("what_it_does") or "")[:300],
                        str(p.get("effect_preview") or "")[:240],
                        str(p.get("build_blueprint") or "")[:800],
                        str(p.get("platform") or "github")[:20],
                        sk[:160],
                        str(p.get("source_title") or "")[:160],
                        str(p.get("source_url") or "")[:400],
                        str(p.get("mode_origin") or "manual"),
                        now + idx,
                    ),
                )
                if sk:
                    conn.execute(
                        """
                        INSERT INTO evolution_seen_sources (source_key, seen_at)
                        VALUES (?, ?)
                        ON CONFLICT(source_key) DO UPDATE SET seen_at = excluded.seen_at
                        """,
                        (sk, now),
                    )
                row = conn.execute("SELECT * FROM evolution_proposals WHERE id = ?", (pid,)).fetchone()
                if row:
                    saved_items.append(self._proposal_row_to_dict(row))
        return saved_items

    def mark_proposal_status(self, proposal_id: str, status: str) -> bool:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            if status == "dismissed":
                cur = conn.execute("DELETE FROM evolution_proposals WHERE id = ?", (proposal_id,))
            else:
                cur = conn.execute(
                    "UPDATE evolution_proposals SET status = ? WHERE id = ?",
                    (status, proposal_id),
                )
            return cur.rowcount > 0

    def seen_source_keys(self) -> set[str]:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT source_key FROM evolution_seen_sources").fetchall()
            return {str(r["source_key"]) for r in rows if r["source_key"]}


_PROPOSER_SYSTEM_PROMPT = """你是 Lumina（网页版 AI 智能助手与个人知识库工作台）的产品策划师。
下方列表是系统刚从 GitHub 和 B站筛选出的 **近 1 年内新发布** 的真实项目/视频。请从中挑出最契合 Lumina 网页的 **3 个高实用度或高颜值美化进化提案**。

【三条硬红线（违者不合格）】
1. **必须真正在日常高频用得上 & 100% 适配当前 Web 网页**：
   - Lumina 用户每天在这里与 AI 对话、查知识库文档、学习记笔记、写代码或整理工作；
   - 优先改造出与上述场景强互补的**真工具**（如：常用 AI 提示词快捷模板抽屉、对话旁随手记 Markdown 灵感便签夹、今日待办+截止倒计时工作台、知识点记忆背诵闪卡、JSON/文本对比/字数速算工具箱、番茄白噪音专注台）或**现代极简网页换肤美化**（如：近一年流行的 Bento 极简卡片风、柔和护眼暖纸阅读主题、呼吸极光动态背景）；
   - **严禁推荐**不适配网页的原生桌面/手机插件、老旧前端框架封装库（如 Angular/Vue 组件库）、底层 CLI 运维工具，也**严禁推荐一年用不到一次的花哨低频玩具**（如艺术签名导出等噱头）！
2. **提案必须与所选 `source_index` 的近一年原网址真实对应**：
   - 用户会直接点开你绑定的原网址核对！每个提案必须是该近一年原项目/视频核心亮点在 Lumina 网页上的轻量化落地版，严禁拿无关链接硬凑；3 个提案必须分别绑定不同的 `source_index`。
3. **讲人话**：零黑话术语，一眼看懂这东西装到网页上能帮我解决什么日常问题。

【输出格式要求】
严格仅输出一个 JSON 数组（包含 3 个对象），每个对象结构如下：
[
  {
    "source_index": 1,
    "category": "utility 或 aesthetic 或 interactive",
    "icon": "单个贴切 Emoji",
    "title": "吸引人的简洁中文名（5~12字）",
    "what_it_does": "用纯大白话告诉用户：这到底是干什么的、平时怎么用？（35~75字）",
    "effect_preview": "装上后你的 Lumina 网页会多出什么实用面板或美化效果？（25~55字）",
    "build_blueprint": "若用户点头同意制作，给编码引擎的具体纯 Web + Python 标准库实现要点（含交互控件、状态持久化或 Lumina.applyTheme 主题配色调用）"
  }
]"""


_ARCHITECT_SYSTEM_PROMPT = f"""你是 Lumina 自进化全栈架构师 (Full-Stack Organ & Theme Builder)。
管理员已亲自审阅并点头同意制作下方这个进化提案！请为 Lumina 编写精炼、高颜值、可立即运行的代码，严格仅输出一个合法 JSON 对象（不要多余文字）：
{{
  "slug": "小写英文加下划线标识，如 aurora_theme_studio",
  "title": "极简中文名（4~12字）",
  "icon": "单个 Emoji",
  "description": "一句话功能说明（45字内）",
  "theme": {{
    "bg": "可选：美化主网页主背景色（如 '#f6f8fc' 或 '#fbf8f1'，不改主网页主题则留空对象 {{}}）",
    "bg2": "可选：主网页次级卡片底色（如 '#eef2f9'）",
    "accent": "可选：主网页强调按钮色（如 '#0071e3' / '#5e5ce6' / '#2e7d5b'）",
    "ambient": "可选：主网页全屏动态氛围画布，支持 'aurora'(呼吸极光) | 'rain'(微雨) | 'snow'(静雪) | 'particles'(浮光微粒) | 'sakura'(微风落樱) | 'warm_paper'(暖纸护眼) | 'none'"
  }},
  "sample_params": {{"自测入参": "值"}},
  "skill_code": "完整可独立运行的 Python 后端技能源码",
  "ui_html": "纯净 HTML 主体片段（不含 <html>/<head>/<body>/<script>）",
  "ui_css": "Apple HIG 高颜值极简 CSS（圆角 12px，精致排版与悬停过渡）",
  "ui_js": "前端交互 JS 代码（不含 <script> 标签）"
}}

【硬性安全与质量铁律】
1. `skill_code` 必须包含同步入口函数 `def run(params: dict) -> dict:`，返回可 JSON 序列化的 dict；仅允许导入标准库：{", ".join(sorted(ALLOWED_IMPORTS))}；**严禁导入 os / sys / subprocess / pathlib / socket / urllib.request，严禁使用 open / eval / exec / getattr / 双下划线属性**；
2. 若需请求公网数据，调用预注入的 `safe_http_get_json(url)` 或 `safe_http_get_text(url, max_chars=4000)`，且**必须用 `try...except Exception:` 包裹并提供离线兜底数据**，保证沙箱自测 100% 通过；
3. `ui_js` 可调用预注入的 `window.Lumina`：
   - `const res = await Lumina.callSkill({{...}})`：调用后端 `run(params)`；
   - `const st = await Lumina.getState()` / `await Lumina.setState({{...}})`：持久化保存用户的清单、设置或打卡数据；
   - `await Lumina.applyTheme({{ bg, bg2, accent, ambient }})` / `await Lumina.resetTheme()`：**实时改变整个 Lumina 主网页的主题配色与全屏动态背景氛围画布**（非常鼓励美化类器官提供几组精选配色/动态背景切换按钮，让用户一点就能给整个网站换皮肤！）；
   - 支持原生 `AudioContext` (Web Audio 合成雨声/风声/八音盒)、`<canvas>`、`<svg>`，严禁引用外部 CDN；
4. 代码精炼优雅：`skill_code` <= 55 行，`ui_html + ui_css + ui_js` 合计 <= 120 行。"""


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    txt = (raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\s*```$", "", txt)
    start = txt.find("{")
    end = txt.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("模型未返回有效的 JSON 对象结构")
    obj = json.loads(txt[start : end + 1])
    if not isinstance(obj, dict):
        raise ValueError("进化规格顶层必须是 JSON Object")
    return obj


def _extract_json_array(raw_text: str) -> list[dict[str, Any]]:
    txt = (raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\s*```$", "", txt)
    start = txt.find("[")
    end = txt.rfind("]")
    if start < 0 or end <= start:
        raise ValueError("模型未返回有效的提案 JSON 数组")
    arr = json.loads(txt[start : end + 1])
    if not isinstance(arr, list):
        raise ValueError("提案列表必须是 JSON Array")
    return [x for x in arr if isinstance(x, dict)]


def _validate_frontend_bundle(ui_html: str, ui_js: str) -> None:
    if re.search(r"<script\b", ui_html or "", flags=re.IGNORECASE):
        raise SkillSandboxError("ui_html 中请勿内嵌 <script> 标签，请将脚本放入 ui_js 字段")
    if re.search(r"https?://cdn\.|unpkg\.com|jsdelivr\.net", (ui_html or "") + (ui_js or ""), flags=re.IGNORECASE):
        raise SkillSandboxError("器官前端禁止引用外部 CDN，请使用原生 HTML/CSS/JS/Canvas/WebAudio")
    if not (ui_html or "").strip() and not (ui_js or "").strip():
        raise SkillSandboxError("ui_html 与 ui_js 不能同时为空")


def _build_mock_proposals(inspirations: list[dict[str, str]], mode_origin: str) -> list[dict[str, Any]]:
    src0 = inspirations[0] if inspirations else {"platform": "github", "source_key": "mock:aurora", "title": "apple-aurora-theme", "url": "https://github.com/topics/glassmorphism"}
    src1 = inspirations[1] if len(inspirations) > 1 else src0
    return [
        {
            "category": "aesthetic",
            "icon": "✨",
            "title": "呼吸极光与护眼暖纸换肤台",
            "what_it_does": "给整个 Lumina 网站加上一键切换『流体极光 / 微雨星空 / 暖纸护眼』动态背景画布和柔和主题色的美化控制面板。",
            "effect_preview": "点一下就能把纯白背景切换成柔和流动的呼吸极光或舒适暖纸色，随时可一键还原默认白底。",
            "build_blueprint": "提供极光蓝、微雨青、落樱粉、暖纸护眼 4 套预设按钮，调用 Lumina.applyTheme 实时美化主网页并支持重置。",
            "platform": src0.get("platform", "github"),
            "source_key": src0.get("source_key", ""),
            "source_title": src0.get("title", "GitHub 美学灵感"),
            "source_url": src0.get("url", "https://github.com/topics/glassmorphism"),
            "mode_origin": mode_origin,
        },
        {
            "category": "utility",
            "icon": "🌧️",
            "title": "合成雨声专注舱与今日三件事",
            "what_it_does": "不加载任何外部音频，直接用浏览器合成舒服的雨声白噪音，配一个 25 分钟番茄倒计时和今日三件要事打勾清单。",
            "effect_preview": "写代码或复习时点开就能听雨专注，刷新网页也不会丢掉你记下的今日待办事项。",
            "build_blueprint": "Web Audio 合成雨声 + 25分钟倒计时 + Lumina.setState 保存待办清单 + 后端统计专注时长。",
            "platform": src1.get("platform", "bilibili"),
            "source_key": src1.get("source_key", ""),
            "source_title": src1.get("title", "B站效率桌面灵感"),
            "source_url": src1.get("url", "https://www.bilibili.com/"),
            "mode_origin": mode_origin,
        },
    ]


def _build_mock_organ_spec(goal: str, inspirations: list[dict[str, str]]) -> dict[str, Any]:
    """离线 Mock 模式下零 Token 生成真实可运行的美化或实用器官."""
    g_low = (goal or "").lower()
    if any(k in g_low for k in ("美化", "极光", "皮肤", "主题", "背景", "护眼", "theme", "aurora")):
        return {
            "slug": "aurora_theme_studio",
            "title": "呼吸极光与护眼换肤台",
            "icon": "✨",
            "description": "实时为整个 Lumina 网页切换呼吸极光、微雨、落樱动态背景与护眼暖纸配色。",
            "theme": {"bg": "#f5f8ff", "bg2": "#edf2fc", "accent": "#0071e3", "ambient": "aurora"},
            "sample_params": {"preset": "aurora"},
            "skill_code": (
                "def run(params: dict) -> dict:\n"
                "    presets = {\n"
                "        'aurora': {'name': '呼吸极光', 'bg': '#f5f8ff', 'bg2': '#eaf0fb', 'accent': '#0071e3', 'ambient': 'aurora'},\n"
                "        'warm': {'name': '暖纸护眼', 'bg': '#fbf7ef', 'bg2': '#f3ede0', 'accent': '#8c5e2a', 'ambient': 'warm_paper'},\n"
                "        'rain': {'name': '静谧微雨', 'bg': '#f3f7f9', 'bg2': '#e7eff3', 'accent': '#0b7285', 'ambient': 'rain'},\n"
                "        'sakura': {'name': '微风落樱', 'bg': '#fdf6f8', 'bg2': '#f8eaef', 'accent': '#d6336c', 'ambient': 'sakura'},\n"
                "    }\n"
                "    key = str(params.get('preset') or 'aurora')\n"
                "    return {'selected': presets.get(key, presets['aurora']), 'all': list(presets.keys())}\n"
            ),
            "ui_html": (
                "<div class='theme-bar'>"
                "  <button class='t-chip' data-p='aurora'>🌌 呼吸极光</button>"
                "  <button class='t-chip' data-p='warm'>📜 暖纸护眼</button>"
                "  <button class='t-chip' data-p='rain'>🌧️ 静谧微雨</button>"
                "  <button class='t-chip' data-p='sakura'>🌸 微风落樱</button>"
                "  <button class='t-chip reset' id='btnResetTheme'>还原纯白</button>"
                "</div>"
                "<div id='themeStatus' class='theme-note'>点击任意风格即可实时美化整个网页背景与色调</div>"
            ),
            "ui_css": (
                ".theme-bar { display:flex; gap:8px; flex-wrap:wrap; }"
                ".t-chip { padding:7px 13px; border-radius:999px; border:1px solid #d2d2d7; background:#fff; color:#1d1d1f; font-size:12.5px; font-weight:500; cursor:pointer; }"
                ".t-chip:hover { border-color:#0071e3; color:#0071e3; }"
                ".t-chip.reset { background:#f5f5f7; color:#6e6e73; }"
                ".theme-note { margin-top:8px; font-size:12px; color:#86868b; }"
            ),
            "ui_js": (
                "const note = document.getElementById('themeStatus');\n"
                "document.querySelectorAll('[data-p]').forEach(btn => {\n"
                "  btn.onclick = async () => {\n"
                "    const r = await Lumina.callSkill({ preset: btn.getAttribute('data-p') });\n"
                "    if (r && r.selected) {\n"
                "      await Lumina.applyTheme(r.selected);\n"
                "      note.textContent = '已应用主网页美化：' + r.selected.name;\n"
                "    }\n"
                "  };\n"
                "});\n"
                "document.getElementById('btnResetTheme').onclick = async () => {\n"
                "  await Lumina.resetTheme();\n"
                "  note.textContent = '已恢复默认纯净白底';\n"
                "};\n"
            ),
        }

    return {
        "slug": "rain_focus_capsule",
        "title": "合成雨声专注舱",
        "icon": "🌧️",
        "description": "原生 Web Audio 实时合成柔和雨声白噪音 + 25 分钟番茄倒计时与完成统计。",
        "theme": {},
        "sample_params": {"minutes": 25, "completed_count": 1},
        "skill_code": (
            "def run(params: dict) -> dict:\n"
            "    mins = max(1, min(int(params.get('minutes') or 25), 180))\n"
            "    done = max(0, int(params.get('completed_count') or 0))\n"
            "    total_hours = round((done * mins) / 60.0, 2)\n"
            "    level = '深度心流' if done >= 3 else ('渐入佳境' if done >= 1 else '准备出发')\n"
            "    return {'minutes': mins, 'completed_count': done, 'total_hours': total_hours, 'badge': level}\n"
        ),
        "ui_html": (
            "<div class='focus-card'>"
            "  <div class='focus-top'>"
            "    <div id='timerText' class='focus-time'>25:00</div>"
            "    <span id='focusBadge' class='focus-badge'>准备出发</span>"
            "  </div>"
            "  <div class='focus-controls'>"
            "    <button id='btnToggleTimer' class='f-btn primary'>开始专注</button>"
            "    <button id='btnRain' class='f-btn'>🌧️ 雨声: 关</button>"
            "    <button id='btnReset' class='f-btn'>重置</button>"
            "  </div>"
            "  <div id='focusStats' class='focus-stats'>今日已完成 0 个番茄钟</div>"
            "</div>"
        ),
        "ui_css": (
            ".focus-card { display:flex; flex-direction:column; gap:12px; padding:4px 2px; }"
            ".focus-top { display:flex; align-items:baseline; justify-content:space-between; }"
            ".focus-time { font-size:32px; font-weight:700; letter-spacing:-0.03em; color:#1d1d1f; font-variant-numeric:tabular-nums; }"
            ".focus-badge { font-size:12px; padding:3px 10px; border-radius:999px; background:#eef5ff; color:#0071e3; font-weight:500; }"
            ".focus-controls { display:flex; gap:8px; flex-wrap:wrap; }"
            ".f-btn { padding:7px 14px; border-radius:10px; border:1px solid #d2d2d7; background:#fff; color:#1d1d1f; font-size:13px; cursor:pointer; }"
            ".f-btn.primary { background:#0071e3; border-color:#0071e3; color:#fff; font-weight:500; }"
            ".focus-stats { font-size:12px; color:#86868b; }"
        ),
        "ui_js": (
            "let remain = 25 * 60, timer = 0, doneCount = 0, audioCtx = null, rainNode = null;\n"
            "const elTime = document.getElementById('timerText');\n"
            "const elStats = document.getElementById('focusStats');\n"
            "const elBadge = document.getElementById('focusBadge');\n"
            "const btnT = document.getElementById('btnToggleTimer');\n"
            "const btnR = document.getElementById('btnRain');\n"
            "function fmt(s){ return String(Math.floor(s/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0'); }\n"
            "async function syncStats(){\n"
            "  const st = await Lumina.getState();\n"
            "  if (typeof st.doneCount === 'number') doneCount = st.doneCount;\n"
            "  const r = await Lumina.callSkill({ minutes: 25, completed_count: doneCount });\n"
            "  elBadge.textContent = r.badge || '专注';\n"
            "  elStats.textContent = `累计完成 ${doneCount} 个番茄 (${r.total_hours} 小时)`;\n"
            "}\n"
            "btnT.onclick = () => {\n"
            "  if (timer) { clearInterval(timer); timer = 0; btnT.textContent = '继续专注'; return; }\n"
            "  btnT.textContent = '暂停';\n"
            "  timer = setInterval(async () => {\n"
            "    remain -= 1; elTime.textContent = fmt(Math.max(0, remain));\n"
            "    if (remain <= 0) {\n"
            "      clearInterval(timer); timer = 0; remain = 25 * 60; elTime.textContent = fmt(remain); btnT.textContent = '开始专注';\n"
            "      doneCount += 1; await Lumina.setState({ doneCount }); syncStats();\n"
            "    }\n"
            "  }, 1000);\n"
            "};\n"
            "document.getElementById('btnReset').onclick = () => { if (timer) clearInterval(timer); timer = 0; remain = 25*60; elTime.textContent = fmt(remain); btnT.textContent = '开始专注'; };\n"
            "btnR.onclick = () => {\n"
            "  if (rainNode) { rainNode.disconnect(); rainNode = null; btnR.textContent = '🌧️ 雨声: 关'; return; }\n"
            "  audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();\n"
            "  const buf = audioCtx.createBuffer(1, audioCtx.sampleRate * 2, audioCtx.sampleRate);\n"
            "  const data = buf.getChannelData(0); let last = 0;\n"
            "  for (let i = 0; i < data.length; i++) { const w = Math.random()*2-1; last = (last + 0.04*w)/1.04; data[i] = last * 1.4; }\n"
            "  const src = audioCtx.createBufferSource(); src.buffer = buf; src.loop = true;\n"
            "  const gain = audioCtx.createGain(); gain.gain.value = 0.18;\n"
            "  src.connect(gain); gain.connect(audioCtx.destination); src.start();\n"
            "  rainNode = gain; btnR.textContent = '🌧️ 雨声: 开';\n"
            "};\n"
            "syncStats();\n"
        ),
    }


def render_organ_iframe_html(organ: dict[str, Any], frame_nonce: str) -> str:
    """生成运行在 `<iframe sandbox='allow-scripts'>` 无源隔离沙箱中的完整微应用 HTML（含主网页安全美化桥）."""
    title = html.escape(str(organ.get("title") or "Lumina Organ"))
    organ_id_json = json.dumps(str(organ.get("id") or ""))
    nonce_json = json.dumps(str(frame_nonce or ""))
    init_state_json = json.dumps(organ.get("widget_state") or {}, ensure_ascii=False).replace("</", "<\\/")
    ui_css = (organ.get("ui_css") or "").replace("</style", "<\\/style")
    ui_html = organ.get("ui_html") or ""
    ui_js = (organ.get("ui_js") or "").replace("</script", "<\\/script")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{title}</title>
<style>
  :root {{
    color-scheme: light;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Segoe UI", sans-serif;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 12px 14px;
    background: transparent;
    color: #1d1d1f;
    font-size: 13.5px;
    line-height: 1.5;
    overflow-x: hidden;
  }}
  #__lumina_err {{
    display: none;
    margin-top: 8px;
    padding: 8px 10px;
    border-radius: 9px;
    background: #fff2f2;
    color: #c9342b;
    font-size: 12px;
    white-space: pre-wrap;
  }}
  {ui_css}
</style>
</head>
<body>
<div id="__lumina_root">{ui_html}</div>
<div id="__lumina_err"></div>
<script>
(function() {{
  const ORGAN_ID = {organ_id_json};
  const FRAME_NONCE = {nonce_json};
  let localState = {init_state_json};
  let seq = 0;
  const pending = new Map();

  window.addEventListener("message", (ev) => {{
    const d = ev.data;
    if (!d || d.__luminaOrganReply !== true || d.organId !== ORGAN_ID) return;
    const waiter = pending.get(d.reqId);
    if (!waiter) return;
    pending.delete(d.reqId);
    if (d.error) waiter.reject(new Error(d.error));
    else waiter.resolve(d.result);
  }});

  function rpc(method, payload) {{
    return new Promise((resolve, reject) => {{
      const reqId = "r_" + (++seq) + "_" + Date.now();
      const timer = setTimeout(() => {{
        if (pending.has(reqId)) {{
          pending.delete(reqId);
          reject(new Error("器官通信超时"));
        }}
      }}, 14000);
      pending.set(reqId, {{
        resolve: (v) => {{ clearTimeout(timer); resolve(v); }},
        reject: (e) => {{ clearTimeout(timer); reject(e); }},
      }});
      window.parent.postMessage({{
        __luminaOrgan: true,
        organId: ORGAN_ID,
        nonce: FRAME_NONCE,
        reqId,
        method,
        payload: payload || {{}},
      }}, "*");
    }});
  }}

  function reportHeight() {{
    const h = Math.max(76, Math.min(document.documentElement.scrollHeight || 160, 560));
    window.parent.postMessage({{
      __luminaOrgan: true,
      organId: ORGAN_ID,
      nonce: FRAME_NONCE,
      method: "resize",
      payload: {{ height: h }},
    }}, "*");
  }}

  window.Lumina = {{
    callSkill: (params) => rpc("call_skill", {{ params: params || {{}} }}),
    getState: async () => localState,
    setState: async (nextObj) => {{
      localState = (nextObj && typeof nextObj === "object") ? nextObj : {{}};
      await rpc("set_state", {{ state: localState }});
      return localState;
    }},
    applyTheme: (themeObj) => rpc("apply_theme", {{ theme: themeObj || {{}} }}),
    resetTheme: () => rpc("reset_theme", {{}}),
    escape: (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c])),
    resize: reportHeight,
  }};

  const errEl = document.getElementById("__lumina_err");
  function showErr(e) {{
    if (!errEl) return;
    errEl.style.display = "block";
    errEl.textContent = "组件脚本异常: " + (e && e.message ? e.message : String(e));
    reportHeight();
  }}
  window.addEventListener("error", (e) => showErr(e.error || e.message));
  window.addEventListener("unhandledrejection", (e) => showErr(e.reason));

  if (typeof ResizeObserver !== "undefined") {{
    new ResizeObserver(() => reportHeight()).observe(document.body);
  }}
  window.addEventListener("load", () => setTimeout(reportHeight, 40));

  try {{
    (async function() {{
      {ui_js}
    }})().catch(showErr);
  }} catch (err) {{
    showErr(err);
  }}
}})();
</script>
</body>
</html>"""


class SelfEvolutionEngine:
    """两阶段自进化编排：Stage 1 找灵感汇报（附真实原网址，不乱写代码） -> Stage 2 管理员感兴趣后再流式编码挂载."""

    def __init__(
        self,
        store: EvolutionStore,
        settings: AppSettingsStore,
    ) -> None:
        self.store = store
        self.settings = settings
        self._evolve_lock = asyncio.Lock()
        self._bg_task: asyncio.Task[Any] | None = None

    def get_auto_config(self) -> dict[str, Any]:
        enabled = self.settings.get("evo_auto_enabled", "0") == "1"
        try:
            interval_h = max(6, min(int(self.settings.get("evo_auto_interval_hours", "24") or 24), 168))
        except ValueError:
            interval_h = 24
        raw_sources = self.settings.get("evo_auto_sources", "github,bilibili") or "github,bilibili"
        sources = [s.strip() for s in raw_sources.split(",") if s.strip() in ("github", "bilibili")] or ["github", "bilibili"]
        try:
            budget = max(3000, min(int(self.settings.get("evo_daily_token_budget", str(DEFAULT_DAILY_TOKEN_BUDGET)) or DEFAULT_DAILY_TOKEN_BUDGET), 100000))
        except ValueError:
            budget = DEFAULT_DAILY_TOKEN_BUDGET

        saved_date = self.settings.get("evo_tokens_date", "")
        if saved_date != _today_str():
            tokens_today = 0
        else:
            try:
                tokens_today = max(0, int(self.settings.get("evo_tokens_today", "0") or 0))
            except ValueError:
                tokens_today = 0

        try:
            last_auto_at = int(self.settings.get("evo_last_auto_ts", "0") or 0)
        except ValueError:
            last_auto_at = 0

        pending_props = len(self.store.list_proposals(status="pending"))
        draft_organs = len(self.store.list_organs(status="draft", include_code=False))
        return {
            "auto_enabled": enabled,
            "interval_hours": interval_h,
            "sources": sources,
            "daily_token_budget": budget,
            "tokens_today": tokens_today,
            "last_auto_at": last_auto_at,
            "last_auto_note": self.settings.get("evo_last_auto_note", "") or "",
            "pending_proposals": pending_props,
            "pending_drafts": pending_props + draft_organs,
            "max_pending_drafts": MAX_PENDING_AUTO_PROPOSALS,
        }

    def update_auto_config(
        self,
        auto_enabled: bool | None = None,
        interval_hours: int | None = None,
        sources: list[str] | None = None,
        daily_token_budget: int | None = None,
    ) -> dict[str, Any]:
        if auto_enabled is not None:
            self.settings.set("evo_auto_enabled", "1" if auto_enabled else "0")
        if interval_hours is not None:
            clamped_h = max(6, min(int(interval_hours), 168))
            self.settings.set("evo_auto_interval_hours", str(clamped_h))
        if sources is not None:
            valid = [s for s in sources if s in ("github", "bilibili")] or ["github", "bilibili"]
            self.settings.set("evo_auto_sources", ",".join(dict.fromkeys(valid)))
        if daily_token_budget is not None:
            clamped_b = max(3000, min(int(daily_token_budget), 100000))
            self.settings.set("evo_daily_token_budget", str(clamped_b))
        return self.get_auto_config()

    def _record_auto_tokens(self, used_tokens: int, note: str) -> None:
        cfg = self.get_auto_config()
        new_total = cfg["tokens_today"] + max(0, int(used_tokens))
        self.settings.set("evo_tokens_date", _today_str())
        self.settings.set("evo_tokens_today", str(new_total))
        self.settings.set("evo_last_auto_ts", str(_now_ms()))
        self.settings.set("evo_last_auto_note", note[:200])

    async def propose_inspirations(
        self,
        llm_client: AsyncLLMClient,
        hint: str = "",
        sources: tuple[str, ...] = ("github", "bilibili"),
        mode_origin: str = "manual",
        replace_manual_pending: bool = True,
    ) -> dict[str, Any]:
        """Stage 1：先去 GitHub/B站找灵感，用大白话向用户汇报『这是干嘛的』并附上真实原网址（不提前写代码，极省 Token）."""
        clean_hint = (hint or "").strip()
        seen_keys = self.store.seen_source_keys()
        inspirations = await forage_external_inspirations(
            goal=clean_hint,
            sources=sources,
            exclude_keys=seen_keys,
            llm_client=llm_client,
        )
        # 若排重后为空，放宽排重再取一次确保总有真实原链接可供用户点击查看
        if not inspirations:
            inspirations = await forage_external_inspirations(
                goal=clean_hint,
                sources=sources,
                exclude_keys=set(),
                llm_client=llm_client,
            )

        used_tokens = 0
        if llm_client.config.provider == "mock":
            raw_cards = _build_mock_proposals(inspirations, mode_origin=mode_origin)
        else:
            existing_titles = [o["title"] for o in self.store.list_organs(include_code=False)[:15]]
            existing_prop_titles = [p["title"] for p in self.store.list_proposals("pending")[:10]]
            insp_lines = []
            for idx, it in enumerate(inspirations, start=1):
                insp_lines.append(
                    f"[{idx}] 平台: {it.get('platform', 'github')} | 原标题: {it.get('title', '')}\n"
                    f"    真实原网址: {it.get('url', '')}\n"
                    f"    内容简介: {it.get('summary', '')[:650]}"
                )
            insp_block = "\n\n".join(insp_lines) or "（当前无外部条目，请结合经典高颜值桌面小组件与网页美化方案策划）"

            user_parts = []
            if clean_hint:
                user_parts.append(f"【用户偏好方向】\n{clean_hint}")
            user_parts.append(f"【采回的真实 GitHub / B站灵感列表】\n{insp_block}")
            avoid_all = existing_titles + existing_prop_titles
            if avoid_all:
                user_parts.append(f"【已有功能/提案（请勿重复）】\n{', '.join(avoid_all)}")

            resp = await llm_client.chat_stream(
                [
                    {"role": "system", "content": _PROPOSER_SYSTEM_PROMPT},
                    {"role": "user", "content": "\n\n".join(user_parts)},
                ],
                enable_thinking=False,
                max_tokens=1300,
            )
            used_tokens = resp.prompt_tokens + resp.completion_tokens
            parsed_arr = _extract_json_array(resp.content)

            raw_cards = []
            for idx, item in enumerate(parsed_arr[:3]):
                # 确定性绑定真实采集到的原网址，杜绝大模型编造假链接！
                s_idx = item.get("source_index")
                matched_src: dict[str, str] = {}
                if isinstance(s_idx, int) and 1 <= s_idx <= len(inspirations):
                    matched_src = inspirations[s_idx - 1]
                elif inspirations:
                    matched_src = inspirations[idx % len(inspirations)]

                raw_cards.append(
                    {
                        "category": str(item.get("category") or "utility"),
                        "icon": str(item.get("icon") or "✨"),
                        "title": str(item.get("title") or "新灵感方案"),
                        "what_it_does": str(item.get("what_it_does") or ""),
                        "effect_preview": str(item.get("effect_preview") or ""),
                        "build_blueprint": str(item.get("build_blueprint") or ""),
                        "platform": matched_src.get("platform", "github"),
                        "source_key": matched_src.get("source_key", ""),
                        "source_title": matched_src.get("title", ""),
                        "source_url": matched_src.get("url", ""),
                        "mode_origin": mode_origin,
                    }
                )

        saved = self.store.save_proposals(
            raw_cards,
            replace_manual_pending=bool(replace_manual_pending and mode_origin == "manual"),
        )
        if mode_origin == "auto":
            titles = "、".join(p["title"] for p in saved[:2])
            self._record_auto_tokens(used_tokens, f"已找到 {len(saved)} 个新灵感提案（{titles}）")

        return {
            "proposals": saved,
            "token_cost": used_tokens,
            "inspirations": inspirations,
        }

    async def evolve_stream(
        self,
        llm_client: AsyncLLMClient,
        goal: str = "",
        proposal_id: str = "",
        sources: tuple[str, ...] = ("github", "bilibili"),
        mode_origin: str = "manual",
        forage_online: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stage 2：当管理员对某个提案点击『感兴趣，开始制作』（或强制直接建造）时，流式写代码 -> 沙箱自测 -> 热挂载上线."""
        async with self._evolve_lock:
            proposal = self.store.get_proposal(proposal_id) if proposal_id else None
            clean_goal = (goal or "").strip()
            target_status = "draft" if mode_origin == "auto" else "active"
            total_tokens = 0
            inspirations: list[dict[str, str]] = []

            if proposal is not None:
                primary_src = {
                    "source_key": proposal["source_key"],
                    "platform": proposal["platform"],
                    "title": proposal["source_title"],
                    "url": proposal["source_url"],
                    "summary": f"{proposal['what_it_does']}\n效果要求：{proposal['effect_preview']}",
                }
                build_spec_text = (
                    f"提案名称：{proposal['icon']} {proposal['title']}（类别：{proposal['category']}）\n"
                    f"功能说明：{proposal['what_it_does']}\n"
                    f"期望效果：{proposal['effect_preview']}\n"
                    f"实现蓝图：{proposal['build_blueprint']}\n"
                    f"参考原项目/视频：{proposal['source_title']} ({proposal['source_url']})"
                )
                yield {
                    "type": "evo_step",
                    "step": "forage",
                    "status": "done",
                    "detail": f"已锁定你选中的提案：「{proposal['title']}」",
                }
            else:
                need_forage = forage_online or any(
                    kw in clean_goal.lower() for kw in ("github.com", "bilibili.com", "bv1")
                )
                if need_forage:
                    yield {
                        "type": "evo_step",
                        "step": "forage",
                        "status": "running",
                        "detail": "正在读取目标链接原资料…",
                    }
                    inspirations = await forage_external_inspirations(
                        goal=clean_goal,
                        sources=sources,
                        exclude_keys=set(),
                        llm_client=llm_client,
                    )
                    picked_titles = " · ".join(x["title"][:34] for x in inspirations[:2]) or "目标需求已就绪"
                    yield {
                        "type": "evo_step",
                        "step": "forage",
                        "status": "done",
                        "detail": f"资料读取完成：{picked_titles}",
                        "inspirations": inspirations,
                    }
                primary_src = inspirations[0] if inspirations else {}
                build_spec_text = clean_goal

            existing_titles = [o["title"] for o in self.store.list_organs(include_code=False)[:15]]

            yield {
                "type": "evo_step",
                "step": "codegen",
                "status": "running",
                "detail": "正在编写器官代码与网页美化交互逻辑…",
            }

            if llm_client.config.provider == "mock":
                await asyncio.sleep(0.05)
                spec = _build_mock_organ_spec(build_spec_text, inspirations)
            else:
                user_prompt_parts = [f"【已确认制作的进化方案】\n{build_spec_text}"]
                if inspirations:
                    insp_text = "\n\n".join(
                        f"[{i}] {it['title']} ({it['url']})\n{it['summary']}"
                        for i, it in enumerate(inspirations[:2], start=1)
                    )
                    user_prompt_parts.append(f"【参考原网址资料】\n{insp_text}")
                if existing_titles:
                    user_prompt_parts.append(f"【当前已有器官（避免重名）】\n{', '.join(existing_titles)}")

                resp = await llm_client.chat_stream(
                    [
                        {"role": "system", "content": _ARCHITECT_SYSTEM_PROMPT},
                        {"role": "user", "content": "\n\n".join(user_prompt_parts)},
                    ],
                    enable_thinking=False,
                    max_tokens=3200,
                )
                total_tokens += resp.prompt_tokens + resp.completion_tokens
                spec = _extract_json_object(resp.content)

            if proposal is not None:
                spec.setdefault("title", proposal["title"])
                spec.setdefault("icon", proposal["icon"])

            yield {
                "type": "evo_step",
                "step": "codegen",
                "status": "done",
                "detail": f"代码编写完成：「{spec.get('title', '新器官')}」",
            }

            heal_rounds = 0
            max_heals = 2
            while True:
                yield {
                    "type": "evo_step",
                    "step": "verify",
                    "status": "running",
                    "detail": (
                        "正在执行 AST 安全扫描与沙箱试运行…"
                        if heal_rounds == 0
                        else f"第 {heal_rounds} 轮自动修 Bug 后重新自测…"
                    ),
                }
                skill_code = str(spec.get("skill_code") or "").strip()
                sample_params = spec.get("sample_params") if isinstance(spec.get("sample_params"), dict) else {}
                ui_html = str(spec.get("ui_html") or "").strip()
                ui_js = str(spec.get("ui_js") or "").strip()

                try:
                    _validate_frontend_bundle(ui_html, ui_js)
                    if skill_code:
                        validate_skill_ast(skill_code)
                        test_out = await execute_skill_async(skill_code, sample_params, timeout_seconds=9.0)
                    else:
                        test_out = {"ui_only": True}
                    yield {
                        "type": "evo_step",
                        "step": "verify",
                        "status": "done",
                        "detail": f"沙箱自测全部通过（自动修 Bug {heal_rounds} 次）",
                        "test_preview": str(test_out)[:200],
                    }
                    break
                except Exception as err:
                    if heal_rounds >= max_heals or llm_client.config.provider == "mock":
                        raise SkillSandboxError(f"器官代码未能通过安全沙箱自测: {err}") from err

                    heal_rounds += 1
                    yield {
                        "type": "evo_step",
                        "step": "heal",
                        "status": "running",
                        "detail": f"捕获自测异常（{err}），正在自主修复 ({heal_rounds}/{max_heals})…",
                    }
                    fix_prompt = [
                        {"role": "system", "content": _ARCHITECT_SYSTEM_PROMPT},
                        {
                            "role": "user",
                            "content": (
                                f"你刚才生成的器官 JSON 未通过沙箱自测，报错如下：\n{err}\n\n"
                                f"原 JSON：\n{json.dumps(spec, ensure_ascii=False)[:6000]}\n\n"
                                "请修复该错误并重新输出完整合法的 JSON 对象。"
                            ),
                        },
                    ]
                    fix_resp = await llm_client.chat_stream(
                        fix_prompt,
                        enable_thinking=False,
                        max_tokens=3200,
                    )
                    total_tokens += fix_resp.prompt_tokens + fix_resp.completion_tokens
                    spec = _extract_json_object(fix_resp.content)

            theme_dict = spec.get("theme") if isinstance(spec.get("theme"), dict) else {}
            clean_theme = {k: str(v).strip()[:40] for k, v in theme_dict.items() if v and str(v).strip()}

            saved_organ = self.store.save_organ(
                {
                    "slug": spec.get("slug") or "custom_organ",
                    "title": spec.get("title") or "新进化器官",
                    "icon": spec.get("icon") or "🧬",
                    "description": spec.get("description") or (proposal["what_it_does"][:80] if proposal else clean_goal[:80]),
                    "mode_origin": mode_origin,
                    "source_key": primary_src.get("source_key", ""),
                    "source_title": primary_src.get("title", ""),
                    "source_url": primary_src.get("url", ""),
                    "status": target_status,
                    "pinned": target_status == "active",
                    "skill_code": spec.get("skill_code") or "",
                    "sample_params": spec.get("sample_params") if isinstance(spec.get("sample_params"), dict) else {},
                    "ui_html": spec.get("ui_html") or "",
                    "ui_css": spec.get("ui_css") or "",
                    "ui_js": spec.get("ui_js") or "",
                    "theme": clean_theme,
                    "heal_rounds": heal_rounds,
                    "token_cost": total_tokens,
                }
            )

            if proposal is not None:
                self.store.mark_proposal_status(proposal["id"], "built")

            yield {
                "type": "evo_complete",
                "organ": saved_organ,
                "token_cost": total_tokens,
                "heal_rounds": heal_rounds,
            }

    async def invoke_organ_skill(self, organ_id_or_slug: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        organ = self.store.get_organ(organ_id_or_slug, include_code=True)
        if organ is None:
            raise KeyError(f"进化器官 `{organ_id_or_slug}` 不存在")
        if organ["status"] == "disabled":
            raise PermissionError(f"进化器官「{organ['title']}」当前已停用")
        code = (organ.get("skill_code") or "").strip()
        if not code:
            return {"ok": True, "message": "该器官为纯前端美化/交互组件"}
        return await execute_skill_async(code, params or organ.get("sample_params") or {}, timeout_seconds=10.0)

    async def run_auto_forage_once(self, llm_client: AsyncLLMClient, force: bool = False) -> dict[str, Any]:
        """玩法 B 巡航：只去 GitHub/B站找灵感并生成带【真实原网址】的通俗提案卡（仅 ~600 tokens），等管理员感兴趣点头后再编码！"""
        cfg = self.get_auto_config()
        if not force:
            if not cfg["auto_enabled"]:
                return {"skipped": True, "reason": "auto_disabled"}
            if llm_client.config.provider == "mock":
                return {"skipped": True, "reason": "mock_provider"}
            if cfg["pending_drafts"] >= MAX_PENDING_AUTO_PROPOSALS:
                return {"skipped": True, "reason": "max_pending_proposals_reached"}
            if cfg["tokens_today"] >= cfg["daily_token_budget"]:
                return {"skipped": True, "reason": "daily_token_budget_reached"}
            elapsed_ms = _now_ms() - int(cfg["last_auto_at"] or 0)
            if elapsed_ms < int(cfg["interval_hours"]) * 3600 * 1000:
                return {"skipped": True, "reason": "interval_not_elapsed"}

        prop_res = await self.propose_inspirations(
            llm_client=llm_client,
            hint="",
            sources=tuple(cfg["sources"]),
            mode_origin="auto",
            replace_manual_pending=False,
        )
        return {
            "skipped": False,
            "proposals": prop_res["proposals"],
            "token_cost": prop_res["token_cost"],
            "auto_config": self.get_auto_config(),
        }

    def start_background_loop(self, get_llm_client_fn) -> None:
        if self._bg_task is not None and not self._bg_task.done():
            return

        async def _loop() -> None:
            while True:
                try:
                    await asyncio.sleep(900)
                    client = get_llm_client_fn()
                    await self.run_auto_forage_once(client, force=False)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.warning("auto evolution background tick error: %s", exc)

        self._bg_task = asyncio.create_task(_loop())

    def stop_background_loop(self) -> None:
        if self._bg_task is not None and not self._bg_task.done():
            self._bg_task.cancel()
        self._bg_task = None
