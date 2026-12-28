"""基于 SQLite (WAL 模式) 的会话与多轮消息持久化存储层.

设计要点：
1. 零第三方依赖：基于 Python 标准库 `sqlite3`，在 1GB 内存轻量服务器与本地 Windows 上开箱即用；
2. 并发与崩溃安全：启用 `PRAGMA journal_mode=WAL` 与外键级联删除 (`ON DELETE CASCADE`)，配合可重入锁串行化写事务；
3. 跨端同步支持：提供完整会话 CRUD 与浏览器旧版 `localStorage` 历史记录无损合并迁移 (`merge_sessions`)。
"""

from __future__ import annotations

import array
from contextlib import contextmanager
import datetime
import hashlib
import hmac
import re
import secrets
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
                if "owner_id" not in session_cols:
                    conn.execute("ALTER TABLE sessions ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'super_admin'")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sessions_owner_updated ON sessions(owner_id, updated_at DESC)"
                )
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

    @staticmethod
    def _norm_owner(owner_id: str | None) -> str:
        clean = (owner_id or "super_admin").strip()
        return clean or "super_admin"

    @classmethod
    def _db_sid(cls, owner_id: str | None, client_sid: str) -> str:
        owner = cls._norm_owner(owner_id)
        sid = client_sid.strip()
        if owner == "super_admin":
            return sid
        prefix = f"{owner}::"
        return sid if sid.startswith(prefix) else f"{prefix}{sid}"

    @classmethod
    def _client_sid(cls, owner_id: str | None, db_sid: str) -> str:
        owner = cls._norm_owner(owner_id)
        if owner == "super_admin":
            return db_sid
        prefix = f"{owner}::"
        return db_sid[len(prefix) :] if db_sid.startswith(prefix) else db_sid

    def list_sessions(
        self,
        include_messages: bool = True,
        limit: int | None = None,
        owner_id: str = "super_admin",
    ) -> list[dict[str, Any]]:
        self.ensure_schema()
        owner = self._norm_owner(owner_id)
        cap = limit or self.max_sessions
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, title, created_at, updated_at, rev
                FROM sessions
                WHERE owner_id = ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (owner, cap),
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
                db_sid = r["id"]
                msgs = msgs_by_sid[db_sid]
                sessions.append(
                    {
                        "id": self._client_sid(owner, db_sid),
                        "title": r["title"],
                        "createdAt": r["created_at"],
                        "updatedAt": r["updated_at"],
                        "rev": int(r["rev"] or 1),
                        "messages": msgs,
                    }
                )
            return sessions

    def get_session(self, session_id: str, owner_id: str = "super_admin") -> dict[str, Any] | None:
        self.ensure_schema()
        owner = self._norm_owner(owner_id)
        db_sid = self._db_sid(owner, session_id)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, title, created_at, updated_at, rev FROM sessions WHERE id = ? AND owner_id = ?",
                (db_sid, owner),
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
                (db_sid,),
            ).fetchall()
            msgs: list[dict[str, Any]] = []
            for mr in msg_rows:
                item: dict[str, Any] = {
                    "id": self._strip_sid_prefix(db_sid, mr["id"]),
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
                "id": self._client_sid(owner, row["id"]),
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
        owner_id: str = "super_admin",
    ) -> dict[str, Any] | None:
        """创建或更新当前账号归属的会话；携带旧 expected_rev 时自动做无损消息合并以防跨设备并发覆盖."""
        self.ensure_schema()
        owner = self._norm_owner(owner_id)
        client_sid = self._client_sid(owner, session_id.strip())
        if not client_sid:
            raise ValueError("session_id 不能为空")
        sid = self._db_sid(owner, client_sid)

        norm_msgs = self._normalize_messages(messages)
        if not norm_msgs:
            self.delete_session(client_sid, owner_id=owner)
            return None

        now = updated_at if (updated_at and updated_at > 0) else _now_ms()
        merged_conflict = False

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT created_at, updated_at, rev FROM sessions WHERE id = ? AND owner_id = ?",
                (sid, owner),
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
                INSERT INTO sessions (id, title, created_at, updated_at, rev, owner_id)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    updated_at = excluded.updated_at,
                    rev = excluded.rev,
                    owner_id = excluded.owner_id
                """,
                (sid, final_title, created_at, now, next_rev, owner),
            )
            conn.execute("DELETE FROM messages WHERE session_id = ?", (sid,))

            used_ids: set[str] = set()
            rows_to_insert: list[tuple[str, str, int, str, str, str, str, int]] = []
            for seq, m in enumerate(norm_msgs):
                mid = m["id"]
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

            # 仅裁剪当前 owner_id 名下超出上限的最旧会话，绝不影响其他用户或超管
            conn.execute(
                """
                DELETE FROM sessions
                WHERE owner_id = ?
                  AND id NOT IN (
                      SELECT id FROM sessions WHERE owner_id = ? ORDER BY updated_at DESC LIMIT ?
                  )
                """,
                (owner, owner, self.max_sessions),
            )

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
            "id": client_sid,
            "title": final_title,
            "createdAt": created_at,
            "updatedAt": now,
            "rev": next_rev,
            "merged": merged_conflict,
            "messages": out_msgs,
        }

    def merge_sessions(
        self,
        client_sessions: list[dict[str, Any]],
        owner_id: str = "super_admin",
    ) -> list[dict[str, Any]]:
        """将浏览器本地历史会话安全合并进当前账号的 SQLite 空间."""
        self.ensure_schema()
        owner = self._norm_owner(owner_id)
        with self._lock:
            for raw in client_sessions or []:
                if not isinstance(raw, dict):
                    continue
                sid = str(raw.get("id") or "").strip()
                msgs = raw.get("messages")
                if not sid or not isinstance(msgs, list) or not msgs:
                    continue
                client_ts = int(raw.get("updatedAt") or raw.get("updated_at") or _now_ms())
                existing = self.get_session(sid, owner_id=owner)
                if existing is None or client_ts > int(existing.get("updatedAt") or 0):
                    self.save_session(
                        session_id=sid,
                        messages=msgs,
                        title=str(raw.get("title") or ""),
                        updated_at=client_ts,
                        owner_id=owner,
                    )
            return self.list_sessions(include_messages=True, owner_id=owner)

    def delete_session(self, session_id: str, owner_id: str = "super_admin") -> bool:
        self.ensure_schema()
        owner = self._norm_owner(owner_id)
        db_sid = self._db_sid(owner, session_id)
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE id = ? AND owner_id = ?", (db_sid, owner))
            return cur.rowcount > 0

    def delete_owner_sessions(self, owner_id: str) -> int:
        self.ensure_schema()
        owner = self._norm_owner(owner_id)
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE owner_id = ?", (owner,))
            return int(cur.rowcount or 0)

    def count_non_super_admin_sessions(self) -> int:
        """统计所有已注册用户（不含平台超管自身）的云端会话总数."""
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE owner_id != 'super_admin' AND owner_id != ''"
            ).fetchone()
            return int(row[0] or 0) if row is not None else 0

    def list_non_super_admin_sessions(
        self,
        limit: int = 200,
        owner_id_filter: str = "",
    ) -> list[dict[str, Any]]:
        """列出所有已注册用户（或指定 user_id）的云端历史会话及消息明细，供平台超管统一查看审计."""
        self.ensure_schema()
        cap = max(1, min(int(limit or 200), 500))
        target_owner = (owner_id_filter or "").strip()
        with self._lock, self._connect() as conn:
            if target_owner and target_owner != "super_admin":
                rows = conn.execute(
                    """
                    SELECT id, title, created_at, updated_at, rev, owner_id
                    FROM sessions
                    WHERE owner_id = ?
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (target_owner, cap),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, title, created_at, updated_at, rev, owner_id
                    FROM sessions
                    WHERE owner_id != 'super_admin' AND owner_id != ''
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (cap,),
                ).fetchall()

            if not rows:
                return []

            db_sids = [r["id"] for r in rows]
            placeholders = ",".join("?" for _ in db_sids)
            msg_rows = conn.execute(
                f"""
                SELECT id, session_id, role, content, quote_excerpt, reasoning, reasoning_ms
                FROM messages
                WHERE session_id IN ({placeholders})
                ORDER BY session_id, seq ASC
                """,
                db_sids,
            ).fetchall()

            msgs_by_sid: dict[str, list[dict[str, Any]]] = {sid: [] for sid in db_sids}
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

            out: list[dict[str, Any]] = []
            for r in rows:
                db_sid = r["id"]
                owner = str(r["owner_id"] or "")
                msgs = msgs_by_sid.get(db_sid, [])
                out.append(
                    {
                        "id": db_sid,
                        "sessionId": self._client_sid(owner, db_sid),
                        "ownerId": owner,
                        "title": r["title"],
                        "createdAt": int(r["created_at"]),
                        "updatedAt": int(r["updated_at"]),
                        "messageCount": len(msgs),
                        "messages": msgs,
                    }
                )
            return out

    def clear_all(self, owner_id: str = "super_admin") -> int:
        self.ensure_schema()
        owner = self._norm_owner(owner_id)
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE owner_id = ?", (owner,))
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


_INVITE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]{2,32}$")
_RESERVED_USERNAMES = frozenset({"admin", "super_admin", "root", "guest", "system", "管理员", "访客"})


def generate_invite_code(prefix: str = "PER") -> str:
    """生成易读防混淆的邀请码（如 PER-8K3F-92A1 / MEM-4D7Q-18B3 / ADM-7W2M-65C9）."""
    p1 = "".join(secrets.choice(_INVITE_ALPHABET) for _ in range(4))
    p2 = "".join(secrets.choice(_INVITE_ALPHABET) for _ in range(4))
    return f"{prefix.upper()}-{p1}-{p2}"


def hash_password_pbkdf2(password: str, iterations: int = 200_000) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${dk.hex()}"


def verify_password_pbkdf2(password: str, stored_hash: str) -> bool:
    try:
        algo, iter_str, salt_hex, hash_hex = (stored_hash or "").split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iters = int(iter_str)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), iters)
        return hmac.compare_digest(dk.hex().encode("ascii"), hash_hex.encode("ascii"))
    except Exception:
        return False


class UserOrgStore:
    """多租户用户账号、企业组织、邀请码身份自动分流与每日防盗刷配额存储层.

    角色定义：
    - personal   : 个人注册用户（拥有个人云端历史对话，无任何长期知识库权限）
    - org_member : 企业普通成员（个人私密历史对话 + 所属企业共享知识库【只读检索权】）
    - org_admin  : 企业管理员  （个人私密历史对话 + 所属企业共享知识库【读写管理权】 + 查看/移除本企业普通成员）
    （注：super_admin 平台超管由环境变量 LUMINA_ACCESS_TOKEN 认证，拥有最高全局权限与个人私有知识库）
    """

    VALID_USER_ROLES = frozenset({"personal", "org_member", "org_admin"})

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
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
                CREATE TABLE IF NOT EXISTS organizations (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    member_invite_code TEXT NOT NULL UNIQUE,
                    admin_invite_code TEXT NOT NULL UNIQUE,
                    max_docs INTEGER NOT NULL DEFAULT 120,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    username_norm TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'personal',
                    org_id TEXT NOT NULL DEFAULT '',
                    disabled INTEGER NOT NULL DEFAULT 0,
                    session_ver INTEGER NOT NULL DEFAULT 1,
                    daily_quota INTEGER NOT NULL DEFAULT 80,
                    quota_date TEXT NOT NULL DEFAULT '',
                    quota_used INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL,
                    last_login_at INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_users_org
                    ON users(org_id);
                """
            )
            self._initialized = True

    @staticmethod
    def _today_iso() -> str:
        return datetime.date.today().isoformat()

    @classmethod
    def _validate_username(cls, username: str) -> str:
        clean = (username or "").strip()
        if not _USERNAME_RE.match(clean):
            raise ValueError("用户名需为 2~32 位中英文、数字、下划线或连字符")
        if clean.lower() in _RESERVED_USERNAMES:
            raise ValueError(f"用户名「{clean}」为系统保留名称，请换一个")
        return clean

    @staticmethod
    def _validate_password(password: str) -> str:
        raw = (password or "").strip()
        if len(raw) < 4 or len(raw) > 128:
            raise ValueError("密码长度需在 4~128 位之间")
        if any(ch in raw for ch in "\r\n"):
            raise ValueError("密码包含非法字符")
        return raw

    def _user_row_to_dict(self, row: sqlite3.Row, org_name: str = "") -> dict[str, Any]:
        today = self._today_iso()
        used = int(row["quota_used"] or 0) if (row["quota_date"] == today) else 0
        return {
            "id": row["id"],
            "username": row["username"],
            "role": row["role"],
            "orgId": row["org_id"] or "",
            "orgName": org_name or "",
            "disabled": bool(row["disabled"]),
            "sessionVer": int(row["session_ver"] or 1),
            "dailyQuota": int(row["daily_quota"] or 80),
            "quotaUsedToday": used,
            "createdAt": int(row["created_at"] or 0),
            "lastLoginAt": int(row["last_login_at"] or 0),
        }

    # ---------------- 企业空间 (Organizations) CRUD ----------------

    def create_org(self, name: str, max_docs: int = 120) -> dict[str, Any]:
        self.ensure_schema()
        clean_name = " ".join((name or "").split()).strip()
        if len(clean_name) < 2 or len(clean_name) > 40:
            raise ValueError("企业/团队名称需在 2~40 个字符之间")
        org_id = f"org_{uuid.uuid4().hex[:8]}"
        mem_code = generate_invite_code("MEM")
        adm_code = generate_invite_code("ADM")
        capped_docs = max(10, min(int(max_docs or 120), 1000))
        now = _now_ms()

        with self._lock, self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM organizations WHERE lower(name) = lower(?)",
                (clean_name,),
            ).fetchone()
            if exists is not None:
                raise ValueError(f"企业/团队「{clean_name}」已存在")
            conn.execute(
                """
                INSERT INTO organizations (id, name, member_invite_code, admin_invite_code, max_docs, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (org_id, clean_name, mem_code, adm_code, capped_docs, now),
            )
        return {
            "id": org_id,
            "name": clean_name,
            "memberInviteCode": mem_code,
            "adminInviteCode": adm_code,
            "maxDocs": capped_docs,
            "memberCount": 0,
            "adminCount": 0,
            "createdAt": now,
        }

    def get_org(self, org_id: str) -> dict[str, Any] | None:
        self.ensure_schema()
        oid = (org_id or "").strip()
        if not oid:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM organizations WHERE id = ?", (oid,)).fetchone()
            if row is None:
                return None
            counts = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_cnt,
                    SUM(CASE WHEN role = 'org_admin' THEN 1 ELSE 0 END) AS adm_cnt
                FROM users
                WHERE org_id = ?
                """,
                (oid,),
            ).fetchone()
            return {
                "id": row["id"],
                "name": row["name"],
                "memberInviteCode": row["member_invite_code"],
                "adminInviteCode": row["admin_invite_code"],
                "maxDocs": int(row["max_docs"] or 120),
                "memberCount": int((counts["total_cnt"] if counts else 0) or 0),
                "adminCount": int((counts["adm_cnt"] if counts else 0) or 0),
                "createdAt": int(row["created_at"] or 0),
            }

    def list_orgs(self) -> list[dict[str, Any]]:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    o.*,
                    COUNT(u.id) AS total_cnt,
                    SUM(CASE WHEN u.role = 'org_admin' THEN 1 ELSE 0 END) AS adm_cnt
                FROM organizations o
                LEFT JOIN users u ON u.org_id = o.id
                GROUP BY o.id
                ORDER BY o.created_at DESC
                """
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "memberInviteCode": r["member_invite_code"],
                    "adminInviteCode": r["admin_invite_code"],
                    "maxDocs": int(r["max_docs"] or 120),
                    "memberCount": int(r["total_cnt"] or 0),
                    "adminCount": int(r["adm_cnt"] or 0),
                    "createdAt": int(r["created_at"] or 0),
                }
                for r in rows
            ]

    def rotate_org_code(self, org_id: str, kind: str = "member") -> dict[str, Any]:
        self.ensure_schema()
        oid = (org_id or "").strip()
        is_adm = kind == "admin"
        new_code = generate_invite_code("ADM" if is_adm else "MEM")
        col = "admin_invite_code" if is_adm else "member_invite_code"
        with self._lock, self._connect() as conn:
            cur = conn.execute(f"UPDATE organizations SET {col} = ? WHERE id = ?", (new_code, oid))
            if not cur.rowcount:
                raise KeyError("企业不存在或已被删除")
        org = self.get_org(oid)
        if org is None:
            raise KeyError("企业不存在")
        return org

    def delete_org(self, org_id: str) -> bool:
        """删除企业空间，并将原属该企业的账号安全退回为普通个人用户 (personal)."""
        self.ensure_schema()
        oid = (org_id or "").strip()
        if not oid:
            return False
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE users
                SET role = 'personal', org_id = '', session_ver = session_ver + 1
                WHERE org_id = ?
                """,
                (oid,),
            )
            cur = conn.execute("DELETE FROM organizations WHERE id = ?", (oid,))
            return bool(cur.rowcount and cur.rowcount > 0)

    # ---------------- 用户注册、认证与配额管理 ----------------

    def register_user(
        self,
        username: str,
        password: str,
        invite_code: str,
        personal_invite_code: str,
        default_quota: int = 80,
    ) -> dict[str, Any]:
        self.ensure_schema()
        clean_user = self._validate_username(username)
        clean_pwd = self._validate_password(password)
        norm_code = (invite_code or "").strip().upper()
        if not norm_code:
            raise ValueError("请输入注册邀请码")

        norm_personal = (personal_invite_code or "").strip().upper()
        assigned_role = ""
        assigned_org_id = ""
        assigned_org_name = ""

        with self._lock, self._connect() as conn:
            dup = conn.execute(
                "SELECT 1 FROM users WHERE username_norm = ?",
                (clean_user.lower(),),
            ).fetchone()
            if dup is not None:
                raise ValueError(f"用户名「{clean_user}」已被注册，请换一个")

            if norm_personal and hmac.compare_digest(norm_code.encode("utf-8"), norm_personal.encode("utf-8")):
                assigned_role = "personal"
                assigned_org_id = ""
            else:
                org_rows = conn.execute("SELECT id, name, member_invite_code, admin_invite_code FROM organizations").fetchall()
                for orow in org_rows:
                    m_code = str(orow["member_invite_code"] or "").upper()
                    a_code = str(orow["admin_invite_code"] or "").upper()
                    if m_code and hmac.compare_digest(norm_code.encode("utf-8"), m_code.encode("utf-8")):
                        assigned_role = "org_member"
                        assigned_org_id = orow["id"]
                        assigned_org_name = orow["name"]
                        break
                    if a_code and hmac.compare_digest(norm_code.encode("utf-8"), a_code.encode("utf-8")):
                        assigned_role = "org_admin"
                        assigned_org_id = orow["id"]
                        assigned_org_name = orow["name"]
                        break

            if not assigned_role:
                raise ValueError("邀请码无效或已刷新失效，请联系管理员获取正确邀请码")

            uid = f"u_{uuid.uuid4().hex[:10]}"
            pwd_hash = hash_password_pbkdf2(clean_pwd)
            now = _now_ms()
            quota = max(5, min(int(default_quota or 80), 5000))
            conn.execute(
                """
                INSERT INTO users (
                    id, username, username_norm, password_hash, role, org_id,
                    disabled, session_ver, daily_quota, quota_date, quota_used,
                    created_at, last_login_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, 1, ?, ?, 0, ?, ?)
                """,
                (uid, clean_user, clean_user.lower(), pwd_hash, assigned_role, assigned_org_id, quota, self._today_iso(), now, now),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            return self._user_row_to_dict(row, org_name=assigned_org_name)

    def authenticate_user(self, username: str, password: str) -> dict[str, Any]:
        self.ensure_schema()
        clean_user = (username or "").strip().lower()
        raw_pwd = (password or "").strip()
        if not clean_user or not raw_pwd:
            raise ValueError("请输入用户名和密码")

        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT u.*, COALESCE(o.name, '') AS org_name
                FROM users u
                LEFT JOIN organizations o ON o.id = u.org_id
                WHERE u.username_norm = ?
                """,
                (clean_user,),
            ).fetchone()
            if row is None or not verify_password_pbkdf2(raw_pwd, row["password_hash"]):
                raise ValueError("用户名或密码错误")
            if row["disabled"]:
                raise PermissionError("该账号已被管理员停用")
            now = _now_ms()
            conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now, row["id"]))
            refreshed = conn.execute(
                """
                SELECT u.*, COALESCE(o.name, '') AS org_name
                FROM users u
                LEFT JOIN organizations o ON o.id = u.org_id
                WHERE u.id = ?
                """,
                (row["id"],),
            ).fetchone()
            return self._user_row_to_dict(refreshed, org_name=refreshed["org_name"])

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        self.ensure_schema()
        uid = (user_id or "").strip()
        if not uid:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT u.*, COALESCE(o.name, '') AS org_name
                FROM users u
                LEFT JOIN organizations o ON o.id = u.org_id
                WHERE u.id = ?
                """,
                (uid,),
            ).fetchone()
            if row is None:
                return None
            # 若原关联企业已被删除，自动修正为个人用户
            if row["role"] in ("org_member", "org_admin") and (not row["org_id"] or not row["org_name"]):
                conn.execute("UPDATE users SET role = 'personal', org_id = '' WHERE id = ?", (uid,))
                row = conn.execute(
                    "SELECT u.*, '' AS org_name FROM users u WHERE u.id = ?",
                    (uid,),
                ).fetchone()
            return self._user_row_to_dict(row, org_name=row["org_name"])

    def list_users(self) -> list[dict[str, Any]]:
        self.ensure_schema()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT u.*, COALESCE(o.name, '') AS org_name
                FROM users u
                LEFT JOIN organizations o ON o.id = u.org_id
                ORDER BY u.created_at DESC
                """
            ).fetchall()
            return [self._user_row_to_dict(r, org_name=r["org_name"]) for r in rows]

    def list_org_members(self, org_id: str) -> list[dict[str, Any]]:
        self.ensure_schema()
        oid = (org_id or "").strip()
        if not oid:
            return []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, username, role, disabled, created_at, last_login_at
                FROM users
                WHERE org_id = ?
                ORDER BY CASE WHEN role = 'org_admin' THEN 0 ELSE 1 END, created_at ASC
                """,
                (oid,),
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "username": r["username"],
                    "role": r["role"],
                    "disabled": bool(r["disabled"]),
                    "createdAt": int(r["created_at"] or 0),
                    "lastLoginAt": int(r["last_login_at"] or 0),
                }
                for r in rows
            ]

    def update_user(
        self,
        user_id: str,
        role: str | None = None,
        org_id: str | None = None,
        disabled: bool | None = None,
        new_password: str | None = None,
        daily_quota: int | None = None,
    ) -> dict[str, Any]:
        self.ensure_schema()
        uid = (user_id or "").strip()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if row is None:
                raise KeyError("用户不存在")

            next_role = row["role"]
            next_org = row["org_id"] or ""
            bump_ver = False

            if role is not None:
                if role not in self.VALID_USER_ROLES:
                    raise ValueError(f"不支持的用户角色: {role}")
                if role != next_role:
                    bump_ver = True
                next_role = role

            if org_id is not None:
                clean_oid = org_id.strip()
                if clean_oid != next_org:
                    bump_ver = True
                next_org = clean_oid

            if next_role == "personal":
                next_org = ""
            else:
                if not next_org:
                    raise ValueError("设为企业管理员或企业成员时，必须指定所属企业")
                org_exists = conn.execute("SELECT 1 FROM organizations WHERE id = ?", (next_org,)).fetchone()
                if org_exists is None:
                    raise ValueError("所选企业不存在")

            next_disabled = int(bool(disabled)) if disabled is not None else int(row["disabled"])
            if next_disabled != int(row["disabled"]):
                bump_ver = True

            next_pwd_hash = row["password_hash"]
            if new_password is not None and new_password.strip():
                clean_pwd = self._validate_password(new_password)
                next_pwd_hash = hash_password_pbkdf2(clean_pwd)
                bump_ver = True

            next_quota = (
                max(1, min(int(daily_quota), 5000))
                if daily_quota is not None
                else int(row["daily_quota"] or 80)
            )
            next_ver = int(row["session_ver"] or 1) + (1 if bump_ver else 0)

            conn.execute(
                """
                UPDATE users
                SET role = ?, org_id = ?, disabled = ?, password_hash = ?, daily_quota = ?, session_ver = ?
                WHERE id = ?
                """,
                (next_role, next_org, next_disabled, next_pwd_hash, next_quota, next_ver, uid),
            )
        out = self.get_user(uid)
        if out is None:
            raise KeyError("用户不存在")
        return out

    def remove_org_member(self, org_id: str, target_user_id: str, allow_remove_admin: bool = False) -> bool:
        """企业管理员将普通成员移出企业（移出后该账号降为无知识库权限的普通个人用户）."""
        self.ensure_schema()
        oid = (org_id or "").strip()
        uid = (target_user_id or "").strip()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT role, org_id FROM users WHERE id = ?", (uid,)).fetchone()
            if row is None or row["org_id"] != oid:
                raise KeyError("该成员不在当前企业内")
            if row["role"] == "org_admin" and not allow_remove_admin:
                raise PermissionError("企业管理员无权移除其他企业管理员，请联系平台超管")
            conn.execute(
                "UPDATE users SET role = 'personal', org_id = '', session_ver = session_ver + 1 WHERE id = ?",
                (uid,),
            )
            return True

    def delete_user(self, user_id: str) -> bool:
        self.ensure_schema()
        uid = (user_id or "").strip()
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM users WHERE id = ?", (uid,))
            return bool(cur.rowcount and cur.rowcount > 0)

    def consume_daily_quota(self, user_id: str) -> tuple[bool, int, int]:
        """检查并扣减普通注册用户的每日提问配额，返回 (allowed, used_after, daily_limit)."""
        self.ensure_schema()
        uid = (user_id or "").strip()
        today = self._today_iso()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT daily_quota, quota_date, quota_used FROM users WHERE id = ?",
                (uid,),
            ).fetchone()
            if row is None:
                return False, 0, 0
            limit = max(1, int(row["daily_quota"] or 80))
            used = int(row["quota_used"] or 0) if row["quota_date"] == today else 0
            if used >= limit:
                return False, used, limit
            next_used = used + 1
            conn.execute(
                "UPDATE users SET quota_date = ?, quota_used = ? WHERE id = ?",
                (today, next_used, uid),
            )
            return True, next_used, limit



