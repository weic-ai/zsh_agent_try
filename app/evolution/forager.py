"""零 Token 外部觅食探针 (严格限定近 1 年内新项目 · 聚焦网页实用生产力工具与现代视觉美化).

设计原则：
1. 采集筛选阶段纯 HTTP JSON 解析，消耗 **0 大模型 Token**；
2. **严格时间门槛（仅选 1 年内项目）**：GitHub 强制附加 `created:>={365天前} archived:false` 并二次校验 `created_at`（校准服务端 HTTP Date 头，不受本机时钟漂移影响）；B站强制校验 `pubdate` 在近 365 天内；
3. **高实用度与网页兼容性过滤**：剔除 Android/iOS 原生安装包、老旧框架封装库（Angular/WordPress/Bot 模板）、底层 CLI/运维工具，优先抓取可直接适配 Lumina 网页的效率工作台（Prompt 模板库、随手便签、待办番茄钟、记忆闪卡、开发小工具）与近一年现代极简主题美化；
4. 自动跳过 `exclude_keys` 中已推荐过的来源，避免重复推荐。
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import email.utils
import json
import random
import re
import ssl
import time
import urllib.parse
import urllib.request
from typing import Any

from app.tools.web_tools import _DEFAULT_UA, web_search_async

MAX_PROJECT_AGE_DAYS = 365

_GH_REPO_URL_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", flags=re.IGNORECASE)
_BILI_BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")

# 池 A：日常真高频实用网页生产力工具（2~3 词高命中率查询，与 AI 对话 & 知识库学习高度互补）
_GH_UTILITY_QUERIES: tuple[str, ...] = (
    "markdown notes web stars:>20",
    "todo panel stars:>20",
    "pomodoro web stars:>15",
    "flashcards web stars:>15",
    "prompt manager stars:>20",
    "json tools web stars:>15",
    "habit tracker web stars:>15",
    "bookmark dashboard stars:>20",
)

# 池 B：近一年现代网页视觉美化、护眼阅读配色与专注氛围组件
_GH_AESTHETIC_QUERIES: tuple[str, ...] = (
    "topic:startpage stars:>15",
    "bento dashboard stars:>15",
    "topic:color-palette stars:>15",
    "ambient sound web stars:>10",
    "glassmorphism web stars:>15",
)

# 强力黑名单：拦截底层 CLI/运维库 + 不适配网页的手机原生 App / 框架封装组件 / 机器人模板
_INCOMPATIBLE_OR_BORING_WORDS: tuple[str, ...] = (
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
    "for android",
    "android app",
    "android client",
    ".apk",
    "for ios",
    "ios app",
    "swiftui",
    "xcode",
    "react-native",
    "flutter",
    "angular ",
    "ng2-",
    "wordpress",
    "woocommerce",
    "shopify",
    "telegram bot",
    "telegram-bot",
    "discord bot",
    "discord-bot",
    "minecraft",
    "roblox",
    "claude code",
    "claude-code",
    "mcp server",
    "mcp-server",
    "sdk for",
    "boilerplate",
    "starter-kit",
    "starter template",
)

# 拦截 B站硬件带货/手机电脑开箱评测视频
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

# B站高价值关键词加权（优先挑选实用效率工具、AI 提效工作流、网页美化设计与学习工具）
_BILI_VALUE_WORDS: tuple[str, ...] = (
    "效率",
    "工具",
    "神器",
    "笔记",
    "待办",
    "知识库",
    "提示词",
    "美化",
    "极简",
    "桌面",
    "主题",
    "前端",
    "网页",
    "设计",
    "配色",
    "可视化",
    "番茄",
    "专注",
    "白噪音",
    "背单词",
    "闪卡",
    "小组件",
)


def _is_incompatible_or_boring(text: str) -> bool:
    low = f" {(text or '').lower()} "
    return any(bw in low for bw in _INCOMPATIBLE_OR_BORING_WORDS)


def _http_get_json(url: str, headers: dict[str, str], timeout: float = 5.0) -> tuple[Any, datetime.date | None]:
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        srv_date: datetime.date | None = None
        raw_date = resp.headers.get("Date")
        if raw_date:
            try:
                srv_date = email.utils.parsedate_to_datetime(raw_date).date()
            except Exception:
                srv_date = None
        payload = json.loads(resp.read(1024 * 1024).decode("utf-8", errors="replace"))
        return payload, srv_date


def _one_year_cutoff_iso(ref_date: datetime.date | None = None) -> str:
    base = ref_date or datetime.datetime.now(datetime.timezone.utc).date()
    return (base - datetime.timedelta(days=MAX_PROJECT_AGE_DAYS)).isoformat()


def _fetch_github_readme_excerpt(full_name: str, max_chars: int = 900) -> str:
    url = f"https://api.github.com/repos/{full_name}/readme"
    headers = {
        "User-Agent": _DEFAULT_UA,
        "Accept": "application/vnd.github+json",
    }
    try:
        data, _ = _http_get_json(url, headers=headers, timeout=4.2)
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
    max_items: int = 4,
    exclude_keys: set[str] | None = None,
) -> list[dict[str, str]]:
    """从 GitHub 检索近 1 年内新创建且活跃的高实用度 Web 工具与现代美化项目."""
    excluded = exclude_keys or set()
    headers = {
        "User-Agent": _DEFAULT_UA,
        "Accept": "application/vnd.github+json",
    }

    # 若用户显式贴了某个具体 GitHub 仓库链接，则直接读取该指定仓库
    m_repo = _GH_REPO_URL_RE.search(query or "")
    if m_repo:
        owner, repo = m_repo.group(1), m_repo.group(2).removesuffix(".git")
        full_name = f"{owner}/{repo}"
        try:
            info, _ = _http_get_json(f"https://api.github.com/repos/{full_name}", headers=headers, timeout=5.5)
            readme = _fetch_github_readme_excerpt(full_name, max_chars=1400)
            desc = str(info.get("description") or "").strip()
            topics = ", ".join((info.get("topics") or [])[:6])
            stars = info.get("stargazers_count", 0)
            lang = info.get("language") or "Web"
            created_ym = str(info.get("created_at") or "")[:7]
            date_tag = f"[{created_ym} · ★{stars}] " if created_ym else ""
            summary = f"创建时间: {created_ym or '近期'} | Stars: {stars} | Language: {lang}" + (f" | Topics: {topics}" if topics else "")
            if desc:
                summary += f"\n简介: {desc}"
            if readme:
                summary += f"\nREADME 摘要:\n{readme}"
            return [
                {
                    "source_key": f"gh:{full_name.lower()}",
                    "platform": "github",
                    "title": f"{full_name} {date_tag}— {desc[:48] or lang}",
                    "url": f"https://github.com/{full_name}",
                    "summary": summary[:1600],
                }
            ]
        except Exception:
            pass

    cutoff_iso = _one_year_cutoff_iso()
    clean_q = re.sub(r"https?://\S+", "", (query or "")).strip()
    if clean_q:
        base_queries = [f"{clean_q} stars:>10"]
    else:
        # 实用生产力优先 + 现代网页美化搭配，每次仅发 2 个请求保护匿名 API 额度
        base_queries = [
            random.choice(_GH_UTILITY_QUERIES),
            random.choice(_GH_AESTHETIC_QUERIES),
        ]

    results: list[dict[str, str]] = []
    seen_batch: set[str] = set()
    per_query_quota = max_items if len(base_queries) == 1 else max(2, (max_items + 1) // 2)

    for bq in base_queries:
        if len(results) >= max_items:
            break
        # 强制限定近 1 年内新建仓库且未归档废弃
        sq = f"{bq} created:>={cutoff_iso} archived:false"
        api_url = (
            f"https://api.github.com/search/repositories?q={urllib.parse.quote(sq)}"
            f"&sort=stars&order=desc&per_page=20"
        )
        added_here = 0
        try:
            payload, srv_date = _http_get_json(api_url, headers=headers, timeout=5.5)
            effective_cutoff = _one_year_cutoff_iso(srv_date) if srv_date else cutoff_iso
            cutoff_iso = effective_cutoff
            items = list(payload.get("items") or [])
            if not clean_q:
                # 在高星前排结果中适度打乱，保证每次点“找新灵感”都有新鲜项目
                top_slice = items[:12]
                random.shuffle(top_slice)
                items = top_slice + items[12:]
            for it in items:
                if not isinstance(it, dict):
                    continue
                if it.get("archived") or it.get("disabled"):
                    continue
                created_iso = str(it.get("created_at") or "")[:10]
                if not created_iso or created_iso < effective_cutoff:
                    continue
                full_name = str(it.get("full_name") or "").strip()
                if not full_name:
                    continue
                skey = f"gh:{full_name.lower()}"
                if skey in excluded or skey in seen_batch:
                    continue
                desc = str(it.get("description") or "").strip()
                lang = str(it.get("language") or "Web")
                if lang.lower() in {"kotlin", "swift", "objective-c", "dart", "c#", "c", "assembly"}:
                    continue
                topics_list = [str(t) for t in (it.get("topics") or [])[:6]]
                topics = ", ".join(topics_list)
                if _is_incompatible_or_boring(f"{full_name} {desc} {topics}"):
                    continue
                seen_batch.add(skey)
                stars = it.get("stargazers_count", 0)
                created_ym = created_iso[:7]
                readme = _fetch_github_readme_excerpt(full_name, max_chars=800) if added_here == 0 else ""
                summary = f"GitHub 近一年新项目 ({created_iso} 创建 · ★{stars} · {lang}): {full_name}"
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
                        "title": f"{full_name} [{created_ym} · ★{stars}] — {desc[:50] or lang}",
                        "url": str(it.get("html_url") or f"https://github.com/{full_name}"),
                        "summary": summary[:1350],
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
    max_items: int = 2,
    exclude_keys: set[str] | None = None,
) -> list[dict[str, str]]:
    """从 B站科技/知识榜筛选近 1 年内发布的高实用度效率工具、美化设计与可视化灵感."""
    excluded = exclude_keys or set()
    results: list[dict[str, str]] = []

    m_bv = _BILI_BVID_RE.search(query or "")
    target_bvid = m_bv.group(1) if m_bv else ""

    rids = [36, 188]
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
    ref_server_date: datetime.date | None = None
    for rid in rids:
        url = f"https://api.bilibili.com/x/web-interface/ranking/v2?rid={rid}&type=all"
        try:
            data, srv_date = _http_get_json(url, headers=headers, timeout=5.5)
            if srv_date and ref_server_date is None:
                ref_server_date = srv_date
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

    if ref_server_date:
        ref_now_ts = int(datetime.datetime.combine(ref_server_date, datetime.time(23, 59, 59), tzinfo=datetime.timezone.utc).timestamp())
    else:
        ref_now_ts = int(time.time())
    cutoff_ts = ref_now_ts - MAX_PROJECT_AGE_DAYS * 86400

    scored: list[tuple[int, float, dict[str, Any]]] = []
    for it in candidates:
        pub_ts = int(it.get("pubdate") or it.get("ctime") or 0)
        # 严格过滤超过 1 年的旧视频
        if pub_ts <= 0 or pub_ts < cutoff_ts:
            continue
        blob = f"{it.get('title', '')} {it.get('desc', '')} {it.get('tname', '')}".lower()
        if not kw_tokens and (any(hw in blob for hw in _BILI_HARDWARE_AD_WORDS) or _is_incompatible_or_boring(blob)):
            continue
        if kw_tokens:
            score = sum(3 for tok in kw_tokens if tok in blob)
            if score == 0:
                continue
        else:
            score = sum(2 for vw in _BILI_VALUE_WORDS if vw in blob)
            if "计算机" in blob or "软件" in blob or "应用" in blob:
                score += 1
            if score < 3:
                continue
        scored.append((score, random.random(), it))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    ordered = [item[2] for item in scored]

    for it in ordered:
        bvid = str(it.get("bvid") or "").strip()
        skey = f"bili:{bvid}"
        if not bvid or skey in excluded:
            continue
        pub_ts = int(it.get("pubdate") or it.get("ctime") or 0)
        pub_ym = datetime.datetime.fromtimestamp(pub_ts, tz=datetime.timezone.utc).strftime("%Y-%m") if pub_ts > 0 else "近1年"
        title = str(it.get("title") or "").strip()
        desc = str(it.get("desc") or "").strip()
        tname = str(it.get("tname") or "科技")
        owner = str((it.get("owner") or {}).get("name") or "UP主")
        summary = f"B站近一年视频 ({pub_ym} 发布 · {tname} · UP主: {owner}): {title}"
        if desc and desc != "-":
            summary += f"\n简介: {desc[:420]}"
        results.append(
            {
                "source_key": skey,
                "platform": "bilibili",
                "title": f"[{pub_ym}] {title}",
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
    """并发采集近 1 年内的高实用度 Web 工具与现代美化外部灵感；离线时返回高质量种子."""
    is_mock = bool(llm_client is not None and getattr(getattr(llm_client, "config", None), "provider", "") == "mock")
    if is_mock:
        ym = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m")
        return [
            {
                "source_key": f"mock:aurora-{abs(hash(goal or 'auto')) % 10000}",
                "platform": "github",
                "title": f"lumina-labs/aurora-bento-theme [{ym} · ★320] — 近一年极简流光主题与护眼纸质换肤台",
                "url": "https://github.com/topics/glassmorphism",
                "summary": "近一年新建现代网页主题控制器：提供实时极光柔光背景、微雨粒子、Kindle 暖纸护眼配色一键切换。",
            },
            {
                "source_key": f"mock:workbench-{abs(hash((goal or 'auto') + '2')) % 10000}",
                "platform": "github",
                "title": f"lumina-labs/quick-notes-pomodoro [{ym} · ★410] — 随手待办速记便签 + 番茄专注白噪音工作台",
                "url": "https://github.com/topics/pomodoro",
                "summary": "近一年轻量 Web 效率工作台：集成今日三件要事清单、灵感便签速记与原生合成雨声专注倒计时。",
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
        lists = [b for b in batches if isinstance(b, list) and b]
        max_len = max((len(lst) for lst in lists), default=0)
        for i in range(max_len):
            for lst in lists:
                if i < len(lst):
                    gathered.append(lst[i])

    if clean_goal and not gathered:
        cur_year = datetime.datetime.now(datetime.timezone.utc).year
        web_hits = await web_search_async(f"{cur_year} 极简 实用 网页工具 {clean_goal}", max_results=3, llm_client=llm_client)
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
