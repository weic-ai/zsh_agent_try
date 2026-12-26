"""零 Token 外部觅食探针 (聚焦：网页视觉美化 / Apple 动效氛围 / 日常高频实用工具 / 学习效率微应用).

设计原则：
1. 采集筛选阶段纯 HTTP JSON 解析，消耗 **0 大模型 Token**；
2. 强力剔除枯燥无用的底层运维/编译器/CLI 命令行库，优先抓取前端视觉动效、极简桌面组件、学习闪卡、专注白噪音与高频效率工具；
3. 自动跳过 `exclude_keys` 中已推荐过的来源，避免重复推荐。
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import json
import random
import re
import ssl
import urllib.parse
import urllib.request
from typing import Any

from app.tools.web_tools import _DEFAULT_UA, web_search_async

_GH_REPO_URL_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", flags=re.IGNORECASE)
_BILI_BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")

# 精选高颜值美化池 + 日常高频实用池（每次自动各抽 1 类，保证既有美化又有真工具，且不依赖本机时钟）
_GH_AESTHETIC_QUERIES: tuple[str, ...] = (
    "topic:glassmorphism stars:>25",
    "topic:css-effects stars:>60",
    "topic:canvas-animation stars:>40",
    "topic:color-palette stars:>60",
    "topic:startpage stars:>60",
    "ambient background canvas stars:>20",
)

_GH_UTILITY_QUERIES: tuple[str, ...] = (
    "topic:pomodoro language:JavaScript stars:>40",
    "topic:habit-tracker language:TypeScript stars:>40",
    "topic:flashcards stars:>40",
    "topic:ambient-sound stars:>15",
    "topic:white-noise stars:>15",
    "minimalist timer todo web stars:>25",
)

# 强力黑名单：拦截对普通日常使用毫无意义的底层 CLI、Linter、K8s 运维与驱动库
_BORING_PLUMBING_WORDS: tuple[str, ...] = (
    "cli ",
    " cli",
    "command-line",
    "terminal",
    "linter",
    "typecheck",
    "compiler",
    "kubernetes",
    "k8s",
    "terraform",
    "docker",
    "pre-commit",
    "safety-net",
    "kernel",
    "driver",
    "firmware",
    "daemon",
    "proxy",
    "vpn",
    "exploit",
    "cve-",
    "neovim",
    "vim-",
    "dotfiles",
)

# 拦截 B站硬件带货/手机电脑开箱评测视频，确保推荐出来的都是真软件工具、桌面美化或可视化创意
_BILI_HARDWARE_AD_WORDS: tuple[str, ...] = (
    "评测",
    "测评",
    "开箱",
    "跑分",
    "续航",
    "骁龙",
    "天玑",
    "显卡",
    "笔记本",
    "手机",
    "平板",
    "耳机",
    "显示器",
    "路由器",
    "性价比",
    "买前必看",
    "选购",
    "装机",
    "主板",
    "充电头",
)

# B站高价值关键词加权（优先挑选桌面美化、极简设计、效率神器、可视化、前端动效与学习工具）
_BILI_VALUE_WORDS: tuple[str, ...] = (
    "美化",
    "极简",
    "桌面",
    "主题",
    "壁纸",
    "动画",
    "动效",
    "前端",
    "网页",
    "设计",
    "配色",
    "效率",
    "神器",
    "工具",
    "可视化",
    "番茄",
    "专注",
    "白噪音",
    "背单词",
    "学习",
    "算法",
    "交互",
    "小组件",
)


def _is_boring_plumbing(text: str) -> bool:
    low = f" {(text or '').lower()} "
    return any(bw in low for bw in _BORING_PLUMBING_WORDS)


def _http_get_json(url: str, headers: dict[str, str], timeout: float = 5.0) -> Any:
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read(1024 * 1024).decode("utf-8", errors="replace"))


def _fetch_github_readme_excerpt(full_name: str, max_chars: int = 1100) -> str:
    url = f"https://api.github.com/repos/{full_name}/readme"
    headers = {
        "User-Agent": _DEFAULT_UA,
        "Accept": "application/vnd.github+json",
    }
    try:
        data = _http_get_json(url, headers=headers, timeout=4.2)
        b64 = data.get("content") or ""
        if not b64:
            return ""
        raw_md = base64.b64decode(b64).decode("utf-8", errors="replace")
        cleaned = re.sub(r"<[^>]+>", " ", raw_md)
        cleaned = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", cleaned)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
        return cleaned[:max_chars]
    except Exception:
        return ""


def forage_github_sync(
    query: str = "",
    max_items: int = 3,
    exclude_keys: set[str] | None = None,
) -> list[dict[str, str]]:
    """从 GitHub 指定仓库或高颜值/高实用度前端与微应用主题中抓取灵感."""
    excluded = exclude_keys or set()
    headers = {
        "User-Agent": _DEFAULT_UA,
        "Accept": "application/vnd.github+json",
    }

    m_repo = _GH_REPO_URL_RE.search(query or "")
    if m_repo:
        owner, repo = m_repo.group(1), m_repo.group(2).removesuffix(".git")
        full_name = f"{owner}/{repo}"
        try:
            info = _http_get_json(f"https://api.github.com/repos/{full_name}", headers=headers, timeout=5.5)
            readme = _fetch_github_readme_excerpt(full_name, max_chars=1400)
            desc = str(info.get("description") or "").strip()
            topics = ", ".join((info.get("topics") or [])[:6])
            stars = info.get("stargazers_count", 0)
            lang = info.get("language") or "Web"
            summary = f"Stars: {stars} | Language: {lang}" + (f" | Topics: {topics}" if topics else "")
            if desc:
                summary += f"\n简介: {desc}"
            if readme:
                summary += f"\nREADME 摘要:\n{readme}"
            return [
                {
                    "source_key": f"gh:{full_name.lower()}",
                    "platform": "github",
                    "title": f"{full_name} ({desc[:48] or lang})",
                    "url": f"https://github.com/{full_name}",
                    "summary": summary[:1600],
                }
            ]
        except Exception:
            pass

    clean_q = re.sub(r"https?://\S+", "", (query or "")).strip()
    if clean_q:
        search_queries = [f"{clean_q} stars:>15"]
    else:
        search_queries = [
            random.choice(_GH_AESTHETIC_QUERIES),
            random.choice(_GH_UTILITY_QUERIES),
        ]

    results: list[dict[str, str]] = []
    seen_batch: set[str] = set()
    per_query_quota = max_items if len(search_queries) == 1 else max(2, (max_items + 1) // 2)

    for sq in search_queries:
        if len(results) >= max_items:
            break
        api_url = (
            f"https://api.github.com/search/repositories?q={urllib.parse.quote(sq)}"
            f"&sort=stars&order=desc&per_page=18"
        )
        added_here = 0
        try:
            payload = _http_get_json(api_url, headers=headers, timeout=5.0)
            items = list(payload.get("items") or [])
            if not clean_q:
                random.shuffle(items)
            for it in items:
                if not isinstance(it, dict):
                    continue
                full_name = str(it.get("full_name") or "").strip()
                if not full_name:
                    continue
                skey = f"gh:{full_name.lower()}"
                if skey in excluded or skey in seen_batch:
                    continue
                desc = str(it.get("description") or "").strip()
                topics_list = [str(t) for t in (it.get("topics") or [])[:6]]
                topics = ", ".join(topics_list)
                if not clean_q and _is_boring_plumbing(f"{full_name} {desc} {topics}"):
                    continue
                seen_batch.add(skey)
                stars = it.get("stargazers_count", 0)
                lang = str(it.get("language") or "Web")
                readme = _fetch_github_readme_excerpt(full_name, max_chars=800) if added_here == 0 else ""
                summary = f"GitHub 开源项目: {full_name} (★{stars}, {lang})"
                if topics:
                    summary += f" | 标签: {topics}"
                if desc:
                    summary += f"\n核心功能: {desc}"
                if readme:
                    summary += f"\n详情节选:\n{readme}"
                results.append(
                    {
                        "source_key": skey,
                        "platform": "github",
                        "title": f"{full_name} — {desc[:52] or lang}",
                        "url": str(it.get("html_url") or f"https://github.com/{full_name}"),
                        "summary": summary[:1300],
                    }
                )
                added_here += 1
                if added_here >= per_query_quota or len(results) >= max_items:
                    break
        except Exception:
            continue

    return results


def forage_bilibili_sync(
    query: str = "",
    max_items: int = 3,
    exclude_keys: set[str] | None = None,
) -> list[dict[str, str]]:
    """从 B站科技/知识榜优先筛选美化设计、极简效率工具、学习可视化与创意交互灵感."""
    excluded = exclude_keys or set()
    results: list[dict[str, str]] = []

    m_bv = _BILI_BVID_RE.search(query or "")
    target_bvid = m_bv.group(1) if m_bv else ""

    rids = [188, 36]
    kw_tokens = [
        t.lower()
        for t in re.findall(r"[A-Za-z0-9+#.-]{2,}|[\u4e00-\u9fff]{2,}", query or "")
        if t.lower() not in {"bilibili", "b站", "视频", target_bvid.lower()}
    ]

    candidates: list[dict[str, Any]] = []
    headers = {
        "User-Agent": _DEFAULT_UA,
        "Referer": "https://www.bilibili.com/",
    }
    for rid in rids:
        url = f"https://api.bilibili.com/x/web-interface/ranking/v2?rid={rid}&type=all"
        try:
            data = _http_get_json(url, headers=headers, timeout=5.5)
            items = ((data.get("data") or {}).get("list")) or []
            for it in items[:50]:
                if isinstance(it, dict) and it.get("bvid"):
                    if target_bvid and str(it.get("bvid")) == target_bvid:
                        title = str(it.get("title") or target_bvid).strip()
                        desc = str(it.get("desc") or "").strip()
                        owner = str((it.get("owner") or {}).get("name") or "UP主")
                        return [
                            {
                                "source_key": f"bili:{target_bvid}",
                                "platform": "bilibili",
                                "title": title,
                                "url": f"https://www.bilibili.com/video/{target_bvid}",
                                "summary": f"B站视频 ({target_bvid} · UP主: {owner}): {title}\n简介: {desc[:700]}",
                            }
                        ]
                    candidates.append(it)
        except Exception:
            continue

    if target_bvid:
        return []

    scored: list[tuple[int, float, dict[str, Any]]] = []
    for it in candidates:
        blob = f"{it.get('title', '')} {it.get('desc', '')} {it.get('tname', '')}".lower()
        if not kw_tokens and any(hw in blob for hw in _BILI_HARDWARE_AD_WORDS):
            continue
        if kw_tokens:
            score = sum(3 for tok in kw_tokens if tok in blob)
            if score == 0:
                continue
        else:
            score = sum(2 for vw in _BILI_VALUE_WORDS if vw in blob)
            if "计算机" in blob or "软件" in blob or "应用" in blob:
                score += 1
            if score < 2:
                continue
        scored.append((score, random.random(), it))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    ordered = [item[2] for item in scored]

    for it in ordered:
        bvid = str(it.get("bvid") or "").strip()
        skey = f"bili:{bvid}"
        if not bvid or skey in excluded:
            continue
        title = str(it.get("title") or "").strip()
        desc = str(it.get("desc") or "").strip()
        tname = str(it.get("tname") or "科技")
        owner = str((it.get("owner") or {}).get("name") or "UP主")
        summary = f"B站灵感 ({tname} · UP主: {owner}): {title}"
        if desc and desc != "-":
            summary += f"\n简介: {desc[:420]}"
        results.append(
            {
                "source_key": skey,
                "platform": "bilibili",
                "title": title,
                "url": f"https://www.bilibili.com/video/{bvid}",
                "summary": summary,
            }
        )
        if len(results) >= max_items:
            break

    return results


async def forage_external_inspirations(
    goal: str = "",
    sources: tuple[str, ...] = ("github", "bilibili"),
    exclude_keys: set[str] | None = None,
    llm_client: Any = None,
) -> list[dict[str, str]]:
    """并发采集高颜值美化 / 实用微工具外部灵感；离线时返回高质量美学与实用种子."""
    is_mock = bool(llm_client is not None and getattr(getattr(llm_client, "config", None), "provider", "") == "mock")
    if is_mock:
        return [
            {
                "source_key": f"mock:aurora-{abs(hash(goal or 'auto')) % 10000}",
                "platform": "github",
                "title": "apple-aurora-theme — 极光柔光背景画布与护眼纸质主题控制器",
                "url": "https://github.com/topics/glassmorphism",
                "summary": "为极简网页提供实时极光流体背景、微雨粒子、Kindle 暖纸护眼配色一键切换。",
            },
            {
                "source_key": f"mock:flashcard-{abs(hash((goal or 'auto') + '2')) % 10000}",
                "platform": "bilibili",
                "title": "极简随手待办 + 倒数日与番茄白噪音专注台",
                "url": "https://www.bilibili.com/",
                "summary": "集考试倒数日、今日三件要事清单与合成雨声白噪音于一体的桌面效率卡片。",
            },
        ]

    clean_goal = (goal or "").strip()
    want_gh = "github" in sources or "github.com" in clean_goal.lower()
    want_bi = "bilibili" in sources or "bilibili.com" in clean_goal.lower() or "b站" in clean_goal.lower() or bool(_BILI_BVID_RE.search(clean_goal))

    tasks: list[Any] = []
    if want_gh:
        tasks.append(asyncio.to_thread(forage_github_sync, clean_goal, 4, exclude_keys))
    if want_bi:
        tasks.append(asyncio.to_thread(forage_bilibili_sync, clean_goal, 2, exclude_keys))

    gathered: list[dict[str, str]] = []
    if tasks:
        batches = await asyncio.gather(*tasks, return_exceptions=True)
        # 交替穿插 GitHub 与 B站来源，保证每批提案兼具开源项目与视频灵感原链接
        lists = [b for b in batches if isinstance(b, list) and b]
        max_len = max((len(lst) for lst in lists), default=0)
        for i in range(max_len):
            for lst in lists:
                if i < len(lst):
                    gathered.append(lst[i])

    if clean_goal and not gathered:
        web_hits = await web_search_async(f"极简 网页工具 OR 美化 {clean_goal}", max_results=3, llm_client=llm_client)
        for idx, wh in enumerate(web_hits, start=1):
            u = wh.get("url") or ""
            t = wh.get("title") or f"灵感 {idx}"
            s = wh.get("snippet") or ""
            if s or t:
                gathered.append(
                    {
                        "source_key": f"web:{u or t[:40]}",
                        "platform": "web",
                        "title": t,
                        "url": u,
                        "summary": f"{t}\n{s}"[:1000],
                    }
                )

    return gathered[:6]
