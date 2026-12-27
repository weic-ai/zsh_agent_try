"""基于 SQLite (WAL 模式) 的会话与多轮消息持久化存储层.

设计要点：
1. 零第三方依赖：基于 Python 标准库 `sqlite3`，在 1GB 内存轻量服务器与本地 Windows 上开箱即用；
2. 并发与崩溃安全：启用 `PRAGMA journal_mode=WAL` 与外键级联删除 (`ON DELETE CASCADE`)，配合可重入锁串行化写事务；
3. 跨端同步支持：提供完整会话 CRUD 与浏览器旧版 `localStorage` 历史记录无损合并迁移 (`merge_sessions`)。
"""

from __future__ import annotations

import array
from contextlib import contextmanager
import hashlib
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator


def _now_ms() -> int:
    return int(time.time() * 1000)


class SessionStore:
    """管理跨设备同步的对话会话 (sessions) 与消息明细 (messages)."""

    def __init__(self, db_path: Path, max_sessions: int = 100) -> None:
        self.db_path = Path(db_path)
        self.max_sessions = max_sessions
        self._lock = threading.RLock()
        self._initialized = False

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        if self._initialized and self.db_path.is_file():
            return
        with self._lock:
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode = WAL;")
                conn.execute("PRAGMA synchronous = NORMAL;")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS sessions (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL,
                        rev INTEGER NOT NULL DEFAULT 1
                    );

                    CREATE TABLE IF NOT EXISTS messages (
                        id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        seq INTEGER NOT NULL,
                        role TEXT NOT NULL,
                        content TEXT NOT NULL,
                        quote_excerpt TEXT NOT NULL DEFAULT '',
                        reasoning TEXT NOT NULL DEFAULT '',
                        reasoning_ms INTEGER NOT NULL DEFAULT 0,
                        FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
                    );

                    CREATE INDEX IF NOT EXISTS idx_sessions_updated
                        ON sessions(updated_at DESC);

                    CREATE INDEX IF NOT EXISTS idx_messages_session_seq
                        ON messages(session_id, seq ASC);
                    """
                )
                session_cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
                if "rev" not in session_cols:
                    conn.execute("ALTER TABLE sessions ADD COLUMN rev INTEGER NOT NULL DEFAULT 1")
                cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
                if "reasoning" not in cols:
                    conn.execute("ALTER TABLE messages ADD COLUMN reasoning TEXT NOT NULL DEFAULT ''")
                if "reasoning_ms" not in cols:
                    conn.execute("ALTER TABLE messages ADD COLUMN reasoning_ms INTEGER NOT NULL DEFAULT 0")
            self._initialized = True

    @staticmethod
    def _normalize_messages(raw_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        cleaned: list[dict[str, Any]] = []
        for idx, m in enumerate(raw_messages or []):
            if not isinstance(m, dict):
                continue
            role = "user" if m.get("role") == "user" else "assistant"
            content = str(m.get("content") or "")
            if not content.strip():
                continue
            mid = str(m.get("id") or f"m-{_now_ms()}-{idx}-{uuid.uuid4().hex[:5]}")
            quote = str(m.get("quoteExcerpt") or m.get("quote_excerpt") or "")[:200]
            reasoning = str(m.get("reasoning") or "")[:40000] if role == "assistant" else ""
            try:
                reasoning_ms = max(0, int(m.get("reasoningMs") or m.get("reasoning_ms") or 0)) if role == "assistant" else 0
            except (TypeError, ValueError):
                reasoning_ms = 0
            cleaned.append(
                {
                    "id": mid,
                    "role": role,
                    "content": content,
                    "quoteExcerpt": quote,
                    "reasoning": reasoning,
                    "reasoningMs": reasoning_ms,
                }
            )
        return cleaned

    @staticmethod
    def _derive_title(title: str | None, messages: list[dict[str, str]]) -> str:
        raw_title = (title or "").strip()
        if raw_title and raw_title != "新会话":
            return raw_title[:60]
        first_user = next((m["content"] for m in messages if m["role"] == "user"), "")
        derived = " ".join(first_user.split()).strip()[:24]
        return derived or raw_title[:60] or "新会话"

    @staticmethod
    def _strip_sid_prefix(sid: str, raw_mid: str) -> str:
        prefix = f"{sid}:"
        return raw_mid[len(prefix) :] if raw_mid.startswith(prefix) else raw_mid

    def list_sessions(self, include_messages: bool = True, limit: int | None = None) -> list[dict[str, Any]]:
        self.ensure_schema()
        cap = limit or self.max_sessions
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, title, created_at, updated_at, rev
                FROM sessions
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (cap,),
            ).fetchall()

            if not rows:
                return []

            sessions: list[dict[str, Any]] = []
            session_ids = [r["id"] for r in rows]
            msgs_by_sid: dict[str, list[dict[str, Any]]] = {sid: [] for sid in session_ids}

            if include_messages:
                placeholders = ",".join("?" for _ in session_ids)
                msg_rows = conn.execute(
                    f"""
                    SELECT id, session_id, role, content, quote_excerpt, reasoning, reasoning_ms
                    FROM messages
                    WHERE session_id IN ({placeholders})
                    ORDER BY session_id, seq ASC
                    """,
                    session_ids,
                ).fetchall()
                for mr in msg_rows:
                    sid_val = mr["session_id"]
                    item: dict[str, Any] = {
                        "id": self._strip_sid_prefix(sid_val, mr["id"]),
                        "role": mr["role"],
                        "content": mr["content"],
                    }
                    if mr["quote_excerpt"]:
                        item["quoteExcerpt"] = mr["quote_excerpt"]
                    if mr["reasoning"]:
                        item["reasoning"] = mr["reasoning"]
                        if mr["reasoning_ms"]:
                            item["reasoningMs"] = int(mr["reasoning_ms"])
                    msgs_by_sid[sid_val].append(item)

            for r in rows:
                sid = r["id"]
                msgs = msgs_by_sid[sid]
                sessions.append(
                    {
                        "id": sid,
                        "title": r["title"],
                        "createdAt": r["created_at"],
                        "updatedAt": r["updated_at"],
                        "rev": int(r["rev"] or 1),
                        "messages": msgs,
                    }
                )
            return sessions

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, title, created_at, updated_at, rev FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            msg_rows = conn.execute(
                """
                SELECT id, role, content, quote_excerpt, reasoning, reasoning_ms
                FROM messages
                WHERE session_id = ?
                ORDER BY seq ASC
                """,
                (session_id,),
            ).fetchall()
            msgs: list[dict[str, Any]] = []
            for mr in msg_rows:
                item: dict[str, Any] = {
                    "id": self._strip_sid_prefix(session_id, mr["id"]),
                    "role": mr["role"],
                    "content": mr["content"],
                }
                if mr["quote_excerpt"]:
                    item["quoteExcerpt"] = mr["quote_excerpt"]
                if mr["reasoning"]:
                    item["reasoning"] = mr["reasoning"]
                    if mr["reasoning_ms"]:
                        item["reasoningMs"] = int(mr["reasoning_ms"])
                msgs.append(item)
            return {
                "id": row["id"],
                "title": row["title"],
                "createdAt": row["created_at"],
                "updatedAt": row["updated_at"],
                "rev": int(row["rev"] or 1),
                "messages": msgs,
            }

    def save_session(
        self,
        session_id: str,
        messages: list[dict[str, Any]],
        title: str | None = None,
        updated_at: int | None = None,
        expected_rev: int | None = None,
    ) -> dict[str, Any] | None:
        """创建或更新单条会话；携带旧 expected_rev 时自动做无损消息合并以防跨设备并发覆盖."""
        self.ensure_schema()
        sid = session_id.strip()
        if not sid:
            raise ValueError("session_id 不能为空")

        norm_msgs = self._normalize_messages(messages)
        if not norm_msgs:
            self.delete_session(sid)
            return None

        now = updated_at if (updated_at and updated_at > 0) else _now_ms()
        merged_conflict = False

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT created_at, updated_at, rev FROM sessions WHERE id = ?",
                (sid,),
            ).fetchone()
            created_at = int(existing["created_at"]) if existing else now
            current_rev = int(existing["rev"] or 1) if existing else 0

            # 乐观并发合并保护：若客户端基于旧版本 rev 发起写入，保留另一台设备已写入的新增消息，绝不覆盖丢失
            if existing is not None and expected_rev is not None and expected_rev < current_rev:
                merged_conflict = True
                db_msg_rows = conn.execute(
                    """
                    SELECT id, role, content, quote_excerpt, reasoning, reasoning_ms
                    FROM messages
                    WHERE session_id = ?
                    ORDER BY seq ASC
                    """,
                    (sid,),
                ).fetchall()
                db_msgs: list[dict[str, Any]] = [
                    {
                        "id": self._strip_sid_prefix(sid, mr["id"]),
                        "role": mr["role"],
                        "content": mr["content"],
                        "quoteExcerpt": mr["quote_excerpt"] or "",
                        "reasoning": mr["reasoning"] or "",
                        "reasoningMs": int(mr["reasoning_ms"] or 0),
                    }
                    for mr in db_msg_rows
                ]
                seen_ids = {m["id"] for m in db_msgs}
                merged_list = list(db_msgs)
                incoming_by_id = {m["id"]: m for m in norm_msgs}
                # 更新已有消息（如刚流式完成的回复内容），并追加本端新增的消息
                for idx_m, dm in enumerate(merged_list):
                    inc = incoming_by_id.get(dm["id"])
                    if inc and len(inc["content"]) >= len(dm["content"]):
                        merged_list[idx_m] = inc
                for inc in norm_msgs:
                    if inc["id"] not in seen_ids:
                        merged_list.append(inc)
                        seen_ids.add(inc["id"])
                norm_msgs = merged_list
                now = max(now, int(existing["updated_at"] or 0) + 1)

            next_rev = current_rev + 1
            final_title = self._derive_title(title, norm_msgs)

            conn.execute(
                """
                INSERT INTO sessions (id, title, created_at, updated_at, rev)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    updated_at = excluded.updated_at,
                    rev = excluded.rev
                """,
                (sid, final_title, created_at, now, next_rev),
            )
            conn.execute("DELETE FROM messages WHERE session_id = ?", (sid,))

            used_ids: set[str] = set()
            rows_to_insert: list[tuple[str, str, int, str, str, str, str, int]] = []
            for seq, m in enumerate(norm_msgs):
                mid = m["id"]
                # 防止不同会话或重试时消息主键冲突
                scoped_mid = mid if mid.startswith(f"{sid}:") else f"{sid}:{mid}"
                while scoped_mid in used_ids:
                    scoped_mid = f"{sid}:{mid}-{uuid.uuid4().hex[:4]}"
                used_ids.add(scoped_mid)
                rows_to_insert.append(
                    (
                        scoped_mid,
                        sid,
                        seq,
                        m["role"],
                        m["content"],
                        m["quoteExcerpt"],
                        m["reasoning"],
                        int(m["reasoningMs"]),
                    )
                )

            conn.executemany(
                """
                INSERT INTO messages (id, session_id, seq, role, content, quote_excerpt, reasoning, reasoning_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )

            # 超出上限时自动裁剪最旧的会话
            conn.execute(
                """
                DELETE FROM sessions
                WHERE id NOT IN (
                    SELECT id FROM sessions ORDER BY updated_at DESC LIMIT ?
                )
                """,
                (self.max_sessions,),
            )

        # 返回给前端的 message id 保持前端原本的短 id，方便 DOM data-msg-id 对齐
        out_msgs: list[dict[str, Any]] = []
        for m in norm_msgs:
            item: dict[str, Any] = {"id": m["id"], "role": m["role"], "content": m["content"]}
            if m["quoteExcerpt"]:
                item["quoteExcerpt"] = m["quoteExcerpt"]
            if m["reasoning"]:
                item["reasoning"] = m["reasoning"]
                if m["reasoningMs"]:
                    item["reasoningMs"] = int(m["reasoningMs"])
            out_msgs.append(item)

        return {
            "id": sid,
            "title": final_title,
            "createdAt": created_at,
            "updatedAt": now,
            "rev": next_rev,
            "merged": merged_conflict,
            "messages": out_msgs,
        }

    def merge_sessions(self, client_sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """将浏览器本地历史会话安全合并进 SQLite（仅当云端不存在或客户端版本更新时写入）."""
        self.ensure_schema()
        with self._lock:
            for raw in client_sessions or []:
                if not isinstance(raw, dict):
                    continue
                sid = str(raw.get("id") or "").strip()
                msgs = raw.get("messages")
                if not sid or not isinstance(msgs, list) or not msgs:
                    continue
                client_ts = int(raw.get("updatedAt") or raw.get("updated_at") or _now_ms())
                existing = self.get_session(sid)
                if existing is None or client_ts > int(existing.get("updatedAt") or 0):
                    self.save_session(
                        session_id=sid,
                        messages=msgs,
                        title=str(raw.get("title") or ""),
                        updated_at=client_ts,
                    )
            return self.list_sessions(include_messages=True)

    def delete_session(self, session_id: str) -> bool:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            return cur.rowcount > 0

    def clear_all(self) -> int:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM sessions")
            return cur.rowcount


class EmbeddingCacheStore:
    """基于内容 SHA-256 与 SQLite 二进制 float32 BLOB 的增量向量持久化缓存.

    解决痛点：
    - 大规模知识库新增/删除单篇文档或服务重启时，已计算过的切块直接毫秒级命中缓存，
      零重复 Embedding API 调用，节省 99%+ 向量化耗时与 Token 成本。
    """

    def __init__(self, db_path: Path, max_mem_entries: int = 25000) -> None:
        self.db_path = Path(db_path)
        self.max_mem_entries = max_mem_entries
        self._lock = threading.RLock()
        self._initialized = False
        self._mem_cache: dict[str, list[float]] = {}

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        if self._initialized and self.db_path.is_file():
            return
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS embedding_cache (
                    cache_key TEXT PRIMARY KEY,
                    model TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    vec_blob BLOB NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            self._initialized = True

    @staticmethod
    def make_key(model: str, text: str) -> str:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return f"{model}:{digest}"

    def get_many_by_keys(self, unique_keys: list[str]) -> dict[str, list[float]]:
        """按预计算好的 cache_key 批量读取已缓存向量（避免重复计算 SHA-256）."""
        if not unique_keys:
            return {}
        self.ensure_schema()
        found: dict[str, list[float]] = {}
        missing_keys: list[str] = []

        with self._lock:
            for k in unique_keys:
                cached = self._mem_cache.get(k)
                if cached is not None:
                    found[k] = cached
                else:
                    missing_keys.append(k)

            if missing_keys:
                with self._connect() as conn:
                    for i in range(0, len(missing_keys), 400):
                        batch = missing_keys[i : i + 400]
                        placeholders = ",".join("?" for _ in batch)
                        rows = conn.execute(
                            f"SELECT cache_key, vec_blob FROM embedding_cache WHERE cache_key IN ({placeholders})",
                            batch,
                        ).fetchall()
                        for k, blob in rows:
                            arr = array.array("f")
                            arr.frombytes(blob)
                            vec = arr.tolist()
                            found[k] = vec
                            if len(self._mem_cache) < self.max_mem_entries:
                                self._mem_cache[k] = vec

        return found

    def get_many(self, model: str, texts: list[str]) -> dict[str, list[float]]:
        if not texts:
            return {}
        unique_keys = list(dict.fromkeys(self.make_key(model, t) for t in texts))
        return self.get_many_by_keys(unique_keys)

    def put_many(self, model: str, items: list[tuple[str, list[float]]]) -> None:
        """批量写入新计算的向量."""
        if not items:
            return
        self.ensure_schema()
        now = _now_ms()
        rows: list[tuple[str, str, int, bytes, int]] = []

        with self._lock:
            if len(self._mem_cache) + len(items) > self.max_mem_entries:
                self._mem_cache.clear()
            seen: set[str] = set()
            for text, vec in items:
                if not vec:
                    continue
                k = self.make_key(model, text)
                if k in seen:
                    continue
                seen.add(k)
                self._mem_cache[k] = vec
                blob = array.array("f", vec).tobytes()
                rows.append((k, model, len(vec), blob, now))

            if rows:
                with self._connect() as conn:
                    conn.executemany(
                        """
                        INSERT INTO embedding_cache (cache_key, model, dim, vec_blob, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(cache_key) DO UPDATE SET
                            dim = excluded.dim,
                            vec_blob = excluded.vec_blob,
                            updated_at = excluded.updated_at
                        """,
                        rows,
                    )


class AppSettingsStore:
    """持久化系统级安全配置（例如管理员在网页端设置/更新的访客独立密码）."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._initialized = False

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        if self._initialized and self.db_path.is_file():
            return
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )
            self._initialized = True

    def get(self, key: str, default: str | None = None) -> str | None:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
            return str(row[0]) if row is not None else default

    def set(self, key: str, value: str) -> None:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, _now_ms()),
            )

    def delete(self, key: str) -> None:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))


class GuestLogStore:
    """管理员专享的访客对话审计归档（默认保留 3 天自动过期清除，支持一键手动清空，与管理员会话物理分表）."""

    DEFAULT_RETENTION_DAYS = 3

    def __init__(
        self,
        db_path: Path,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        max_sessions: int = 150,
        max_messages_per_session: int = 80,
    ) -> None:
        self.db_path = Path(db_path)
        self.retention_days = max(1, int(retention_days))
        self.retention_ms = self.retention_days * 24 * 3600 * 1000
        self.max_sessions = max(10, int(max_sessions))
        self.max_messages_per_session = max(10, int(max_messages_per_session))
        self._lock = threading.RLock()
        self._initialized = False

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        if self._initialized and self.db_path.is_file():
            return
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS guest_sessions (
                    id TEXT PRIMARY KEY,
                    visitor_tag TEXT NOT NULL,
                    ip_masked TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS guest_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guest_session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    route TEXT NOT NULL DEFAULT 'chat',
                    created_at INTEGER NOT NULL,
                    FOREIGN KEY (guest_session_id) REFERENCES guest_sessions(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_guest_sessions_updated
                    ON guest_sessions(updated_at DESC);

                CREATE INDEX IF NOT EXISTS idx_guest_messages_sid
                    ON guest_messages(guest_session_id, id ASC);
                """
            )
            self._initialized = True

    def _purge_expired_locked(self, conn: sqlite3.Connection, now_ms: int) -> int:
        cutoff = now_ms - self.retention_ms
        conn.execute("DELETE FROM guest_messages WHERE created_at < ?", (cutoff,))
        cur = conn.execute(
            """
            DELETE FROM guest_sessions
            WHERE updated_at < ?
               OR id NOT IN (SELECT DISTINCT guest_session_id FROM guest_messages)
            """,
            (cutoff,),
        )
        return int(cur.rowcount or 0)

    def purge_expired(self, now_ms: int | None = None) -> int:
        """自动清除超过 3 天（retention_ms）的历史访客对话."""
        self.ensure_schema()
        ts = now_ms if now_ms is not None else _now_ms()
        with self._lock, self._connect() as conn:
            return self._purge_expired_locked(conn, ts)

    def append_message(
        self,
        guest_session_id: str,
        visitor_tag: str,
        ip_masked: str,
        role: str,
        content: str,
        route: str = "chat",
        now_ms: int | None = None,
    ) -> None:
        sid = (guest_session_id or "").strip()[:120]
        clean_text = (content or "").strip()[:30000]
        if not sid or not clean_text:
            return

        self.ensure_schema()
        ts = now_ms if now_ms is not None else _now_ms()
        norm_role = "user" if role == "user" else "assistant"
        safe_tag = (visitor_tag or "访客").strip()[:32]
        safe_ip = (ip_masked or "").strip()[:40]
        safe_route = (route or "chat").strip()[:24]

        with self._lock, self._connect() as conn:
            self._purge_expired_locked(conn, ts)
            existing = conn.execute(
                "SELECT title, created_at FROM guest_sessions WHERE id = ?",
                (sid,),
            ).fetchone()

            if existing is None:
                derived_title = " ".join(clean_text.split()).strip()[:28] or "访客对话"
                conn.execute(
                    """
                    INSERT INTO guest_sessions (id, visitor_tag, ip_masked, title, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (sid, safe_tag, safe_ip, derived_title, ts, ts),
                )
            else:
                new_title = existing["title"]
                if (not new_title or new_title == "访客对话") and norm_role == "user":
                    new_title = " ".join(clean_text.split()).strip()[:28] or "访客对话"
                conn.execute(
                    """
                    UPDATE guest_sessions
                    SET title = ?, updated_at = ?, ip_masked = CASE WHEN ? != '' THEN ? ELSE ip_masked END
                    WHERE id = ?
                    """,
                    (new_title, ts, safe_ip, safe_ip, sid),
                )

            conn.execute(
                """
                INSERT INTO guest_messages (guest_session_id, role, content, route, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (sid, norm_role, clean_text, safe_route, ts),
            )

            # 限制单个访客会话的最大消息数与总会话数，防止恶意刷屏撑爆轻量服务器磁盘
            conn.execute(
                """
                DELETE FROM guest_messages
                WHERE guest_session_id = ?
                  AND id NOT IN (
                      SELECT id FROM guest_messages
                      WHERE guest_session_id = ?
                      ORDER BY id DESC
                      LIMIT ?
                  )
                """,
                (sid, sid, self.max_messages_per_session),
            )
            conn.execute(
                """
                DELETE FROM guest_sessions
                WHERE id NOT IN (
                    SELECT id FROM guest_sessions ORDER BY updated_at DESC LIMIT ?
                )
                """,
                (self.max_sessions,),
            )

    def count_sessions(self, now_ms: int | None = None) -> int:
        self.ensure_schema()
        ts = now_ms if now_ms is not None else _now_ms()
        with self._lock, self._connect() as conn:
            self._purge_expired_locked(conn, ts)
            row = conn.execute("SELECT COUNT(*) FROM guest_sessions").fetchone()
            return int(row[0] or 0) if row is not None else 0

    def list_sessions(self, limit: int = 100, now_ms: int | None = None) -> list[dict[str, Any]]:
        self.ensure_schema()
        ts = now_ms if now_ms is not None else _now_ms()
        cap = max(1, min(int(limit or 100), self.max_sessions))
        with self._lock, self._connect() as conn:
            self._purge_expired_locked(conn, ts)
            rows = conn.execute(
                """
                SELECT id, visitor_tag, ip_masked, title, created_at, updated_at
                FROM guest_sessions
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (cap,),
            ).fetchall()
            if not rows:
                return []

            sids = [r["id"] for r in rows]
            placeholders = ",".join("?" for _ in sids)
            msg_rows = conn.execute(
                f"""
                SELECT id, guest_session_id, role, content, route, created_at
                FROM guest_messages
                WHERE guest_session_id IN ({placeholders})
                ORDER BY guest_session_id, id ASC
                """,
                sids,
            ).fetchall()

            msgs_by_sid: dict[str, list[dict[str, Any]]] = {sid: [] for sid in sids}
            for mr in msg_rows:
                msgs_by_sid[mr["guest_session_id"]].append(
                    {
                        "id": int(mr["id"]),
                        "role": mr["role"],
                        "content": mr["content"],
                        "route": mr["route"] or "chat",
                        "createdAt": int(mr["created_at"]),
                    }
                )

            out: list[dict[str, Any]] = []
            for r in rows:
                sid = r["id"]
                msgs = msgs_by_sid.get(sid, [])
                updated_at = int(r["updated_at"])
                out.append(
                    {
                        "id": sid,
                        "visitorTag": r["visitor_tag"],
                        "ipMasked": r["ip_masked"] or "",
                        "title": r["title"],
                        "createdAt": int(r["created_at"]),
                        "updatedAt": updated_at,
                        "expiresAt": updated_at + self.retention_ms,
                        "messageCount": len(msgs),
                        "messages": msgs,
                    }
                )
            return out

    def delete_session(self, guest_session_id: str) -> bool:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM guest_sessions WHERE id = ?", ((guest_session_id or "").strip(),))
            return bool(cur.rowcount and cur.rowcount > 0)

    def clear_all(self) -> int:
        """手动一键清空全部访客对话记录."""
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM guest_sessions").fetchone()
            count = int(row[0] or 0) if row is not None else 0
            conn.execute("DELETE FROM guest_messages")
            conn.execute("DELETE FROM guest_sessions")
            return count


