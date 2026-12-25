"""Lumina 自进化核心引擎 (EvolutionStore + 主动定向造器官 Mode A + 低 Token 夜间自主觅食 Mode B).

Token 节流与安全保障：
1. 觅食阶段 (GitHub / B站公开榜单与 README 节选) 纯 HTTP 解析，消耗 **0 Token**；
2. 单次进化仅发起 1 次高密度 JSON 生成请求（若沙箱自测报错，最多触发 2 次轻量级补丁修复，约 4k~7k tokens / 次，折合百炼约 0.01 元）；
3. 夜间自动进化 (Mode B) 设有多重硬熔断：
   - 默认关闭，需管理员手动开启；
   - 每日硬性 Token 预算上限（默认 12,000 tokens/天，约 1~2 分钱）；
   - 待审批草稿达到 3 个时自动暂停巡航，绝不在无人查看时空跑浪费额度；
   - 已学过的 GitHub 仓库 / B站 BV 号记录进 `evolution_seen_sources`，永不重复消费。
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

MAX_PENDING_AUTO_DRAFTS = 3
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
    """持久化存储所有已进化器官、待审批草稿与已学习外部来源指纹."""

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
                        widget_state TEXT NOT NULL DEFAULT '{}',
                        heal_rounds INTEGER NOT NULL DEFAULT 0,
                        token_cost INTEGER NOT NULL DEFAULT 0,
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_organs_status_updated
                        ON evolved_organs(status, updated_at DESC);

                    CREATE TABLE IF NOT EXISTS evolution_seen_sources (
                        source_key TEXT PRIMARY KEY,
                        seen_at INTEGER NOT NULL
                    );
                    """
                )
            self._initialized = True

    def _row_to_dict(self, row: sqlite3.Row, include_code: bool = False) -> dict[str, Any]:
        try:
            sample_params = json.loads(row["sample_params"] or "{}")
            if not isinstance(sample_params, dict):
                sample_params = {}
        except Exception:
            sample_params = {}
        try:
            widget_state = json.loads(row["widget_state"] or "{}")
            if not isinstance(widget_state, dict):
                widget_state = {}
        except Exception:
            widget_state = {}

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
                rows = conn.execute(
                    "SELECT * FROM evolved_organs ORDER BY updated_at DESC"
                ).fetchall()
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
                    skill_code, sample_params, ui_html, ui_css, ui_js,
                    widget_state, heal_rounds, token_cost, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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

    def seen_source_keys(self) -> set[str]:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT source_key FROM evolution_seen_sources").fetchall()
            return {str(r["source_key"]) for r in rows if r["source_key"]}


_ARCHITECT_SYSTEM_PROMPT = f"""你是 Lumina 自进化架构师 (Self-Evolving Full-Stack Organ Builder)。
请根据管理员需求或采回的 GitHub/B站灵感，为 Lumina 编写一个**前后端联动的轻量级新器官**，严格仅输出一个合法 JSON 对象（不要用多余文字包裹），字段如下：
{{
  "slug": "小写英文加下划线唯一标识，如 github_pulse_radar",
  "title": "极简中文名（4~10字）",
  "icon": "单个贴切 Emoji，如 🔭",
  "description": "一句话说明功能亮点（40字内）",
  "sample_params": {{"自测默认入参": "值"}},
  "skill_code": "完整可独立运行的 Python 后端技能源码",
  "ui_html": "纯净 HTML 主体片段（不含 <html>/<head>/<body>/<script> 标签）",
  "ui_css": "Apple HIG 纯白极简风 CSS（背景 #fff/#f5f5f7，主色 #0071e3，圆角 12px）",
  "ui_js": "前端交互 JS 代码（直接运行在沙箱内，不含 <script> 标签）"
}}

【硬性安全与质量铁律】
1. `skill_code` 必须包含同步入口函数 `def run(params: dict) -> dict:`，返回值必须是可 JSON 序列化的 dict；
2. `skill_code` 仅允许导入标准库：{", ".join(sorted(ALLOWED_IMPORTS))}；**严禁导入 os / sys / subprocess / pathlib / socket / urllib.request，严禁使用 open / eval / exec / getattr / 双下划线属性**；
3. 若需请求公网 API（如 GitHub API `https://api.github.com/...`、B站排行榜 `https://api.bilibili.com/x/web-interface/ranking/v2?rid=188&type=all`、HackerNews 等），直接调用已内置注入的全局函数 `safe_http_get_json(url)` 或 `safe_http_get_text(url, max_chars=4000)`，且**必须用 `try...except Exception:` 包裹并提供优雅的兜底数据**，确保离线或接口限流时自测依然 100% 返回有效 dict；
4. `ui_js` 可直接调用预注入的全局对象 `window.Lumina`：
   - `const res = await Lumina.callSkill({{...}})`：调用你刚写的后端 `run(params)` 获取数据；
   - `const st = await Lumina.getState()` / `await Lumina.setState({{...}})`：持久化保存用户在该器官内的小数据；
   - 也可用浏览器原生 `AudioContext` (Web Audio API 合成白噪音/音效)、`<canvas>`、`<svg>` 实现丰富交互，严禁引用任何外部 CDN；
5. 代码务必精炼高质：`skill_code` 控制在 55 行以内，`ui_html` + `ui_css` + `ui_js` 合计控制在 110 行以内，切勿编写冗长废话注释。"""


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


def _validate_frontend_bundle(ui_html: str, ui_js: str) -> None:
    if re.search(r"<script\b", ui_html or "", flags=re.IGNORECASE):
        raise SkillSandboxError("ui_html 中请勿内嵌 <script> 标签，请将脚本放入 ui_js 字段")
    if re.search(r"https?://cdn\.|unpkg\.com|jsdelivr\.net", (ui_html or "") + (ui_js or ""), flags=re.IGNORECASE):
        raise SkillSandboxError("器官前端禁止引用外部 CDN，请使用原生 HTML/CSS/JS/Canvas/WebAudio")
    if not (ui_html or "").strip() and not (ui_js or "").strip():
        raise SkillSandboxError("ui_html 与 ui_js 不能同时为空")


def _build_mock_organ_spec(goal: str, inspirations: list[dict[str, str]]) -> dict[str, Any]:
    """离线 Mock 模式下零 Token 生成真实可运行、可通过 AST 沙箱自测的交互器官（支持测试与无密钥体验）."""
    g_low = (goal or "").lower()
    if "github" in g_low or "b站" in g_low or "bilibili" in g_low or "榜" in g_low or (inspirations and not goal):
        return {
            "slug": "community_pulse_radar",
            "title": "开源与科技灵感雷达",
            "icon": "🔭",
            "description": "实时聚合 GitHub 热门仓库与 B站科技区热榜，支持按关键词快速过滤。",
            "sample_params": {"keyword": ""},
            "skill_code": (
                "import datetime\n\n"
                "def run(params: dict) -> dict:\n"
                "    kw = str(params.get('keyword') or '').strip().lower()\n"
                "    items = []\n"
                "    try:\n"
                "        gh = safe_http_get_json('https://api.github.com/search/repositories?q=stars:>300+topic:cli&sort=updated&order=desc&per_page=4', timeout=5)\n"
                "        for it in (gh.get('items') or [])[:4]:\n"
                "            items.append({'source': 'GitHub', 'title': it.get('full_name', ''), 'meta': f\"★ {it.get('stargazers_count', 0)} · {it.get('language') or 'Code'}\", 'desc': str(it.get('description') or '')[:90], 'url': it.get('html_url', '')})\n"
                "    except Exception:\n"
                "        items.append({'source': 'GitHub', 'title': 'lumina/self-evolving-organ', 'meta': '★ 1280 · Python', 'desc': '离线演示条目：连接公网后自动拉取实时 GitHub 飙升项目。', 'url': 'https://github.com'})\n"
                "    if kw:\n"
                "        items = [x for x in items if kw in x['title'].lower() or kw in x['desc'].lower()] or items\n"
                "    return {'updated_at': datetime.datetime.now().strftime('%H:%M:%S'), 'items': items}\n"
            ),
            "ui_html": (
                "<div class='radar-box'>"
                "  <div class='radar-bar'>"
                "    <input id='kwInput' class='radar-input' placeholder='筛选关键词…' />"
                "    <button id='btnRefresh' class='radar-btn'>刷新灵感</button>"
                "  </div>"
                "  <div id='radarMeta' class='radar-meta'>准备就绪</div>"
                "  <div id='radarList' class='radar-list'></div>"
                "</div>"
            ),
            "ui_css": (
                ".radar-box { display:flex; flex-direction:column; gap:10px; }"
                ".radar-bar { display:flex; gap:8px; }"
                ".radar-input { flex:1; padding:7px 11px; border:1px solid #d2d2d7; border-radius:10px; font-size:13px; outline:none; }"
                ".radar-btn { padding:7px 14px; border:none; border-radius:10px; background:#0071e3; color:#fff; font-size:13px; font-weight:500; cursor:pointer; }"
                ".radar-meta { font-size:12px; color:#86868b; }"
                ".radar-list { display:flex; flex-direction:column; gap:8px; }"
                ".radar-item { padding:10px 12px; border-radius:11px; background:#f5f5f7; display:flex; flex-direction:column; gap:4px; }"
                ".radar-head { display:flex; justify-content:space-between; align-items:center; font-size:13px; font-weight:600; color:#1d1d1f; }"
                ".radar-tag { font-size:11px; color:#0071e3; background:#e8f2ff; padding:2px 7px; border-radius:999px; }"
                ".radar-desc { font-size:12px; color:#515154; line-height:1.45; }"
            ),
            "ui_js": (
                "const listEl = document.getElementById('radarList');\n"
                "const metaEl = document.getElementById('radarMeta');\n"
                "const kwEl = document.getElementById('kwInput');\n"
                "async function loadRadar() {\n"
                "  metaEl.textContent = '正在同步最新灵感…';\n"
                "  const res = await Lumina.callSkill({ keyword: kwEl.value });\n"
                "  metaEl.textContent = '更新于 ' + (res.updated_at || '');\n"
                "  listEl.innerHTML = (res.items || []).map(it => `\n"
                "    <div class='radar-item'>\n"
                "      <div class='radar-head'><span>${Lumina.escape(it.title)}</span><span class='radar-tag'>${Lumina.escape(it.meta)}</span></div>\n"
                "      <div class='radar-desc'>${Lumina.escape(it.desc)}</div>\n"
                "    </div>`).join('');\n"
                "}\n"
                "document.getElementById('btnRefresh').addEventListener('click', loadRadar);\n"
                "loadRadar();\n"
            ),
        }

    return {
        "slug": "rain_focus_capsule",
        "title": "合成雨声专注舱",
        "icon": "🌧️",
        "description": "原生 Web Audio 实时合成柔和雨声白噪音 + 25 分钟番茄倒计时与完成统计。",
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
    """生成运行在 `<iframe sandbox='allow-scripts'>` 无源隔离沙箱中的完整微应用 HTML."""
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
    """编排『外部觅食 -> 前后端代码生成 -> AST/运行时沙箱自测与自动修 Bug -> 热插拔上线 / 夜间草稿』."""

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

        draft_count = len(self.store.list_organs(status="draft", include_code=False))
        return {
            "auto_enabled": enabled,
            "interval_hours": interval_h,
            "sources": sources,
            "daily_token_budget": budget,
            "tokens_today": tokens_today,
            "last_auto_at": last_auto_at,
            "last_auto_note": self.settings.get("evo_last_auto_note", "") or "",
            "pending_drafts": draft_count,
            "max_pending_drafts": MAX_PENDING_AUTO_DRAFTS,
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

    async def evolve_stream(
        self,
        llm_client: AsyncLLMClient,
        goal: str = "",
        sources: tuple[str, ...] = ("github", "bilibili"),
        mode_origin: str = "manual",  # "manual" -> 直接挂载 active | "auto" -> 存入 draft 待审批
        forage_online: bool = True,
    ) -> AsyncIterator[dict[str, Any]]:
        """执行完整五步自进化流水线并实时产出进度帧."""
        async with self._evolve_lock:
            clean_goal = (goal or "").strip()
            target_status = "draft" if mode_origin == "auto" else "active"
            total_tokens = 0

            # Step 1: 外部觅食（0 Token）
            inspirations: list[dict[str, str]] = []
            need_forage = forage_online or mode_origin == "auto" or any(
                kw in clean_goal.lower() for kw in ("github", "b站", "bilibili", "开源", "热榜", "学", "逛")
            )
            if need_forage:
                yield {
                    "type": "evo_step",
                    "step": "forage",
                    "status": "running",
                    "detail": "正在嗅探 GitHub / B站公开灵感源（0 Token 预筛）…",
                }
                seen_keys = self.store.seen_source_keys() if mode_origin == "auto" else set()
                inspirations = await forage_external_inspirations(
                    goal=clean_goal,
                    sources=sources,
                    exclude_keys=seen_keys,
                    llm_client=llm_client,
                )
                picked_titles = " · ".join(x["title"][:34] for x in inspirations[:2]) or "使用通用架构知识合成"
                yield {
                    "type": "evo_step",
                    "step": "forage",
                    "status": "done",
                    "detail": f"觅食完成：{picked_titles}",
                    "inspirations": inspirations,
                }

            primary_src = inspirations[0] if inspirations else {}
            existing_titles = [o["title"] for o in self.store.list_organs(include_code=False)[:15]]

            # Step 2: 架构设计与前后端双栖编码
            yield {
                "type": "evo_step",
                "step": "codegen",
                "status": "running",
                "detail": "正在编写后端 Python 技能与前端交互器官代码…",
            }

            if llm_client.config.provider == "mock":
                await asyncio.sleep(0.05)
                spec = _build_mock_organ_spec(clean_goal, inspirations)
            else:
                insp_text = "\n\n".join(
                    f"[{i}] 来源({it['platform']}): {it['title']}\n链接: {it['url']}\n{it['summary']}"
                    for i, it in enumerate(inspirations[:2], start=1)
                )
                user_prompt_parts = []
                if clean_goal:
                    user_prompt_parts.append(f"【管理员进化指令】\n{clean_goal}")
                else:
                    user_prompt_parts.append(
                        "【自主觅食进化模式】请基于下方从 GitHub / B站采回的真实项目或话题灵感，"
                        "提炼并创造一个对开发者/学生日常极其实用、有交互趣味的轻量微应用器官（避免与已有器官重名）。"
                    )
                if insp_text:
                    user_prompt_parts.append(f"【采回的外部技术灵感】\n{insp_text}")
                if existing_titles:
                    user_prompt_parts.append(f"【当前已存在的器官（请勿重复）】\n{', '.join(existing_titles)}")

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

            yield {
                "type": "evo_step",
                "step": "codegen",
                "status": "done",
                "detail": f"代码编写完成：「{spec.get('title', '新器官')}」",
            }

            # Step 3: AST 安全审计 + 沙箱运行自测 + 自动修 Bug 自愈闭环（最多 2 轮修复）
            heal_rounds = 0
            max_heals = 2
            while True:
                yield {
                    "type": "evo_step",
                    "step": "verify",
                    "status": "running",
                    "detail": (
                        "正在执行 AST 安全白名单扫描与沙箱试运行…"
                        if heal_rounds == 0
                        else f"第 {heal_rounds} 轮自动修 Bug 后重新沙箱自测…"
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
                        "detail": f"沙箱安全审计与运行自测全部通过（自愈修复 {heal_rounds} 次）",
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
                        "detail": f"捕获自测异常（{err}），正在自主重写修复补丁 ({heal_rounds}/{max_heals})…",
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

            # Step 4: 持久化入库与零重启热挂载
            saved_organ = self.store.save_organ(
                {
                    "slug": spec.get("slug") or "custom_organ",
                    "title": spec.get("title") or "新进化器官",
                    "icon": spec.get("icon") or "🧬",
                    "description": spec.get("description") or clean_goal[:80],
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
                    "heal_rounds": heal_rounds,
                    "token_cost": total_tokens,
                }
            )

            if mode_origin == "auto":
                self._record_auto_tokens(total_tokens, f"已生成草稿「{saved_organ['title']}」")

            yield {
                "type": "evo_complete",
                "organ": saved_organ,
                "token_cost": total_tokens,
                "heal_rounds": heal_rounds,
            }

    async def invoke_organ_skill(self, organ_id_or_slug: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """运行某个已进化器官的后端 Python 技能（允许测试草稿预览与运行已激活器官）."""
        organ = self.store.get_organ(organ_id_or_slug, include_code=True)
        if organ is None:
            raise KeyError(f"进化器官 `{organ_id_or_slug}` 不存在")
        if organ["status"] == "disabled":
            raise PermissionError(f"进化器官「{organ['title']}」当前已停用")
        code = (organ.get("skill_code") or "").strip()
        if not code:
            return {"ok": True, "message": "该器官为纯前端组件，无后端计算逻辑"}
        return await execute_skill_async(code, params or organ.get("sample_params") or {}, timeout_seconds=10.0)

    async def run_auto_forage_once(self, llm_client: AsyncLLMClient, force: bool = False) -> dict[str, Any]:
        """执行单次低功耗自主觅食进化（生成待审批草稿 draft）."""
        cfg = self.get_auto_config()
        if not force:
            if not cfg["auto_enabled"]:
                return {"skipped": True, "reason": "auto_disabled"}
            if llm_client.config.provider == "mock":
                return {"skipped": True, "reason": "mock_provider"}
            if cfg["pending_drafts"] >= MAX_PENDING_AUTO_DRAFTS:
                return {"skipped": True, "reason": "max_pending_drafts_reached"}
            if cfg["tokens_today"] >= cfg["daily_token_budget"]:
                return {"skipped": True, "reason": "daily_token_budget_reached"}
            elapsed_ms = _now_ms() - int(cfg["last_auto_at"] or 0)
            if elapsed_ms < int(cfg["interval_hours"]) * 3600 * 1000:
                return {"skipped": True, "reason": "interval_not_elapsed"}

        created_organ: dict[str, Any] | None = None
        async for ev in self.evolve_stream(
            llm_client=llm_client,
            goal="",
            sources=tuple(cfg["sources"]),
            mode_origin="auto",
            forage_online=True,
        ):
            if ev.get("type") == "evo_complete":
                created_organ = ev.get("organ")
        return {"skipped": False, "organ": created_organ, "auto_config": self.get_auto_config()}

    def start_background_loop(self, get_llm_client_fn) -> None:
        """启动轻量后台巡航协程（每 15 分钟做一次纯本地时间戳检查，0 空闲内存/CPU/Token 开销）."""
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
