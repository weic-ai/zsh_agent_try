"""零 Token 外部觅食探针 (GitHub & B站 & 网页灵感采集器).

设计原则：
1. 全部采用公开免密钥 HTTP JSON / 页面解析，采集筛选阶段消耗 **0 大模型 Token**；
2. 自动剔除 `exclude_keys` 中已经学习过的项目或视频，避免夜间自动进化重复消费同一个来源；
3. 对 README / 视频简介严格截断在 1,600 字符以内，把单次进化的 Prompt 输入控制在极低成本区间。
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

from app.tools.web_tools import _DEFAULT_UA, fetch_url_sync, web_search_async

_GH_REPO_URL_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", flags=re.IGNORECASE)
_BILI_BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")

# 夜间自主觅食轮换主题（偏向轻量、极简、能在单页沙箱做出惊艳小工具/信息雷达的方向）
_AUTO_GH_TOPICS: tuple[str, ...] = (
    "topic:minimalist stars:>80",
    "topic:developer-tools stars:>200",
    "topic:visualization stars:>150",
    "topic:productivity stars:>150",
    "topic:cli stars:>300",
    "topic:creative-coding stars:>80",
    "topic:web-audio stars:>40",
)


def _http_get_json(url: str, headers: dict[str, str], timeout: float = 8.0) -> Any:
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read(1024 * 1024).decode("utf-8", errors="replace"))


def _fetch_github_readme_excerpt(full_name: str, max_chars: int = 1500) -> str:
    url = f"https://api.github.com/repos/{full_name}/readme"
    headers = {
        "User-Agent": _DEFAULT_UA,
        "Accept": "application/vnd.github+json",
    }
    try:
        data = _http_get_json(url, headers=headers, timeout=7.0)
        b64 = data.get("content") or ""
        if not b64:
            return ""
        raw_md = base64.b64decode(b64).decode("utf-8", errors="replace")
        # 剔除冗长 HTML 徽章与图片标签，保留高密度功能描述减少 Token 浪费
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
    """从 GitHub 指定仓库或热门搜索中抓取开源灵感摘要."""
    excluded = exclude_keys or set()
    headers = {
        "User-Agent": _DEFAULT_UA,
        "Accept": "application/vnd.github+json",
    }

    # 1. 若直接给出了 GitHub 仓库链接，精准读取该仓库详情与 README
    m_repo = _GH_REPO_URL_RE.search(query or "")
    if m_repo:
        owner, repo = m_repo.group(1), m_repo.group(2).removesuffix(".git")
        full_name = f"{owner}/{repo}"
        try:
            info = _http_get_json(f"https://api.github.com/repos/{full_name}", headers=headers, timeout=8.0)
            readme = _fetch_github_readme_excerpt(full_name, max_chars=1800)
            desc = str(info.get("description") or "").strip()
            topics = ", ".join((info.get("topics") or [])[:6])
            stars = info.get("stargazers_count", 0)
            lang = info.get("language") or "Unknown"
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
                    "summary": summary[:2000],
                }
            ]
        except Exception:
            pass

    # 2. 关键词搜索或自主随机热门主题嗅探
    clean_q = re.sub(r"https?://\S+", "", (query or "")).strip()
    if clean_q:
        search_q = f"{clean_q} stars:>20"
        sort_by = "stars"
    else:
        recent_date = (datetime.date.today() - datetime.timedelta(days=120)).isoformat()
        chosen_topic = random.choice(_AUTO_GH_TOPICS)
        search_q = f"{chosen_topic} pushed:>{recent_date}"
        sort_by = "updated"

    api_url = (
        f"https://api.github.com/search/repositories?q={urllib.parse.quote(search_q)}"
        f"&sort={sort_by}&order=desc&per_page=10"
    )
    results: list[dict[str, str]] = []
    try:
        payload = _http_get_json(api_url, headers=headers, timeout=8.0)
        items = payload.get("items") or []
        for idx, it in enumerate(items):
            if not isinstance(it, dict):
                continue
            full_name = str(it.get("full_name") or "").strip()
            if not full_name:
                continue
            skey = f"gh:{full_name.lower()}"
            if skey in excluded:
                continue
            desc = str(it.get("description") or "").strip()
            stars = it.get("stargazers_count", 0)
            lang = str(it.get("language") or "Web")
            topics = ", ".join((it.get("topics") or [])[:5])
            # 仅为首条核心参考抓取 README 片段，极度节省网络与 Token
            readme = _fetch_github_readme_excerpt(full_name, max_chars=1200) if len(results) == 0 else ""
            summary = f"GitHub 仓库: {full_name} (★{stars}, {lang})"
            if topics:
                summary += f" | 标签: {topics}"
            if desc:
                summary += f"\n项目说明: {desc}"
            if readme:
                summary += f"\nREADME 节选:\n{readme}"
            results.append(
                {
                    "source_key": skey,
                    "platform": "github",
                    "title": f"{full_name} — {desc[:50] or lang}",
                    "url": str(it.get("html_url") or f"https://github.com/{full_name}"),
                    "summary": summary[:1800],
                }
            )
            if len(results) >= max_items:
                break
    except Exception:
        pass

    return results


def forage_bilibili_sync(
    query: str = "",
    max_items: int = 3,
    exclude_keys: set[str] | None = None,
) -> list[dict[str, str]]:
    """从 B站直链视频或科技/知识区实时热门榜采集技术与创意灵感."""
    excluded = exclude_keys or set()
    results: list[dict[str, str]] = []

    # 1. 若输入了具体 BV 号或 B站视频链接，优先从公开榜单匹配，未命中则交由上层联网摘要兜底
    m_bv = _BILI_BVID_RE.search(query or "")
    target_bvid = m_bv.group(1) if m_bv else ""

    # 2. 读取 B站科技区 (rid=188) 与知识区 (rid=36) 公开热门榜单（免 Cookie、0 Token）
    rids = [188, 36]
    random.shuffle(rids)
    kw_tokens = [t.lower() for t in re.findall(r"[A-Za-z0-9+#.-]{2,}|[\u4e00-\u9fff]{2,}", query or "") if t.lower() not in {"bilibili", "b站", "视频", target_bvid.lower()}]

    candidates: list[dict[str, Any]] = []
    headers = {
        "User-Agent": _DEFAULT_UA,
        "Referer": "https://www.bilibili.com/",
    }
    for rid in rids:
        url = f"https://api.bilibili.com/x/web-interface/ranking/v2?rid={rid}&type=all"
        try:
            data = _http_get_json(url, headers=headers, timeout=7.0)
            items = ((data.get("data") or {}).get("list")) or []
            for it in items[:45]:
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
        # 不在当期热门榜内的指定 BV 视频，交由上层联网检索精准提取标题简介（避免直爬触发 412）
        return []

    if kw_tokens:
        scored: list[tuple[int, dict[str, Any]]] = []
        for it in candidates:
            blob = f"{it.get('title', '')} {it.get('desc', '')} {it.get('tname', '')}".lower()
            hits = sum(1 for tok in kw_tokens if tok in blob)
            if hits > 0:
                scored.append((hits, it))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        ordered = [pair[1] for pair in scored]
    else:
        ordered = list(candidates)
        random.shuffle(ordered)

    for it in ordered:
        bvid = str(it.get("bvid") or "").strip()
        skey = f"bili:{bvid}"
        if not bvid or skey in excluded:
            continue
        title = str(it.get("title") or "").strip()
        desc = str(it.get("desc") or "").strip()
        tname = str(it.get("tname") or "科技")
        owner = str((it.get("owner") or {}).get("name") or "UP主")
        views = (it.get("stat") or {}).get("view", 0)
        summary = f"B站热门 ({tname} · UP主: {owner} · 播放: {views}): {title}"
        if desc and desc != "-":
            summary += f"\n简介: {desc[:600]}"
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
    """统一异步觅食调度：并发采集 GitHub / B站 / 定向网页灵感；离线或断网时自动提供内置创意种子兜底."""
    is_mock = bool(llm_client is not None and getattr(getattr(llm_client, "config", None), "provider", "") == "mock")
    if is_mock:
        return [
            {
                "source_key": f"mock:seed-{abs(hash(goal or 'auto')) % 10000}",
                "platform": "github",
                "title": "minimal-focus-synth — 极简番茄钟与浏览器合成白噪音实验舱",
                "url": "https://github.com/topics/web-audio",
                "summary": "基于原生 Web Audio API 实时合成雨声/棕噪音与极简专注计时器，零外部音频文件依赖，结合后端专注统计接口。",
            }
        ]

    clean_goal = (goal or "").strip()
    want_gh = "github" in sources or "github.com" in clean_goal.lower() or "gh" in clean_goal.lower()
    want_bi = "bilibili" in sources or "bilibili.com" in clean_goal.lower() or "b站" in clean_goal.lower() or bool(_BILI_BVID_RE.search(clean_goal))

    tasks: list[Any] = []
    if want_gh:
        tasks.append(asyncio.to_thread(forage_github_sync, clean_goal, 2, exclude_keys))
    if want_bi:
        tasks.append(asyncio.to_thread(forage_bilibili_sync, clean_goal, 2, exclude_keys))

    gathered: list[dict[str, str]] = []
    if tasks:
        batches = await asyncio.gather(*tasks, return_exceptions=True)
        for b in batches:
            if isinstance(b, list):
                gathered.extend(b)

    # 若用户指定了明确的冷门主题而榜单未命中，补做一次定向联网搜索
    if clean_goal and not gathered:
        web_hits = await web_search_async(f"GitHub OR B站 {clean_goal}", max_results=3, llm_client=llm_client)
        for idx, wh in enumerate(web_hits, start=1):
            u = wh.get("url") or ""
            t = wh.get("title") or f"联网灵感 {idx}"
            s = wh.get("snippet") or ""
            if s or t:
                gathered.append(
                    {
                        "source_key": f"web:{u or t[:40]}",
                        "platform": "web",
                        "title": t,
                        "url": u,
                        "summary": f"{t}\n{s}"[:1200],
                    }
                )

    return gathered[:4]
