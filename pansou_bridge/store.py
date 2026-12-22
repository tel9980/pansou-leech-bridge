"""SQLite dedup store and the instance lock."""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import title_key

LOG = logging.getLogger("bridge")

# --------------------------------------------------------------------------- #
# dedup store
# --------------------------------------------------------------------------- #
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Claim:
    """Result of claiming a link for sending; ``prev`` is the pre-claim row."""
    prev: dict[str, Any] | None


class DedupStore:
    """SQLite-backed link state.

    Primary key is (url, chat_id) so one link can be sent to several chats.
    States:
        sending  claimed, message is being sent (placeholder against races)
        pending  sent, waiting for the retry window (only when retry enabled)
        done     no more retries (retry disabled, or max attempts reached)
        acked    bot confirmed success (ACK_ENABLED)
        failed   bot reported failure (ACK_ENABLED), or permanent failure
    """

    SCHEMA = """
        CREATE TABLE IF NOT EXISTS sent (
            url TEXT NOT NULL,
            chat_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 1,
            sent_at TEXT NOT NULL,
            last_attempt_at TEXT,
            keyword TEXT,
            password TEXT,
            type TEXT,
            note TEXT,
            title_key TEXT,
            message_id INTEGER,
            next_attempt_at TEXT,
            PRIMARY KEY (url, chat_id)
        );
        CREATE INDEX IF NOT EXISTS idx_sent_status ON sent(status);
        CREATE INDEX IF NOT EXISTS idx_sent_title ON sent(title_key);
        CREATE INDEX IF NOT EXISTS idx_sent_keyword ON sent(keyword);
        CREATE INDEX IF NOT EXISTS idx_sent_status_time
            ON sent(status, last_attempt_at);
        CREATE INDEX IF NOT EXISTS idx_sent_chat_status ON sent(chat_id, status);
        CREATE INDEX IF NOT EXISTS idx_sent_next_attempt ON sent(next_attempt_at);
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
    """

    def __init__(self, path: str):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(p), timeout=30, isolation_level=None)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._migrate()

    # -- schema ------------------------------------------------------------
    def _migrate(self) -> None:
        info = list(self.conn.execute("PRAGMA table_info(sent)"))
        if not info:
            self.conn.executescript(self.SCHEMA)
            return
        cols = {r[1] for r in info}
        # Columns missing from pre-0.4 databases.
        for col, ddl in (
            ("status", "TEXT NOT NULL DEFAULT 'done'"),
            ("attempts", "INTEGER NOT NULL DEFAULT 1"),
            ("last_attempt_at", "TEXT"),
            ("chat_id", "TEXT DEFAULT ''"),
        ):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE sent ADD COLUMN {col} {ddl}")
                if col == "last_attempt_at":
                    self.conn.execute(
                        "UPDATE sent SET last_attempt_at = sent_at")
        info = list(self.conn.execute("PRAGMA table_info(sent)"))
        pk_cols = [r[1] for r in info if r[5] > 0]
        if pk_cols != ["url", "chat_id"]:
            self._rebuild_composite_pk(info)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(sent)")}
        for col, ddl in (
            ("password", "TEXT"), ("type", "TEXT"), ("note", "TEXT"),
            ("title_key", "TEXT"), ("message_id", "INTEGER"),
            ("next_attempt_at", "TEXT"),
        ):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE sent ADD COLUMN {col} {ddl}")
        self.conn.executescript(self.SCHEMA)

    def _rebuild_composite_pk(self, info: list[tuple]) -> None:
        cols = {r[1] for r in info}

        def pick(name: str, fallback: str) -> str:
            return name if name in cols else fallback

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                """
                CREATE TABLE sent_v2 (
                    url TEXT NOT NULL,
                    chat_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 1,
                    sent_at TEXT NOT NULL,
                    last_attempt_at TEXT,
                    keyword TEXT,
                    password TEXT,
                    type TEXT,
                    note TEXT,
                    title_key TEXT,
                    message_id INTEGER,
                    next_attempt_at TEXT,
                    PRIMARY KEY (url, chat_id)
                )
                """
            )
            self.conn.execute(
                f"""
                INSERT INTO sent_v2 (url, chat_id, status, attempts, sent_at,
                                     last_attempt_at, keyword)
                SELECT url, COALESCE(chat_id, ''),
                       {pick('status', "'done'")},
                       {pick('attempts', '1')},
                       sent_at,
                       {pick('last_attempt_at', 'sent_at')},
                       {pick('keyword', 'NULL')}
                FROM sent
                """
            )
            self.conn.execute("DROP TABLE sent")
            self.conn.execute("ALTER TABLE sent_v2 RENAME TO sent")
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    # -- state helpers -----------------------------------------------------
    @staticmethod
    def _skip_reason(status: str, attempts: int, last_attempt: str | None,
                     max_attempts: int, retry_hours: float,
                     failed_retry_hours: float = 0.0,
                     next_attempt: str | None = None) -> tuple[bool, str]:
        if status in ("done", "acked"):
            return True, status
        if next_attempt and status in ("pending", "failed"):
            try:
                due = datetime.now(timezone.utc) >= datetime.fromisoformat(
                    next_attempt)
            except ValueError:
                due = True
            if not due:
                return True, "deferred"
            return False, "retry (deferred)"
        if status == "failed":
            if failed_retry_hours <= 0:
                return True, "failed"
            if attempts >= max_attempts:
                return True, "failed (max attempts)"
            if last_attempt:
                try:
                    age = (datetime.now(timezone.utc)
                           - datetime.fromisoformat(last_attempt)).total_seconds()
                except ValueError:
                    age = failed_retry_hours * 3600
                if age < failed_retry_hours * 3600:
                    return True, "failed (waiting)"
            return False, "retry (failed)"
        if status == "sending":
            return True, "sending"
        if status != "pending":
            return True, f"unknown status {status!r}"
        if attempts >= max_attempts:
            return True, "pending (max attempts)"
        if retry_hours <= 0:
            return True, "pending (retry disabled)"
        if last_attempt:
            try:
                age = (datetime.now(timezone.utc)
                       - datetime.fromisoformat(last_attempt)).total_seconds()
            except ValueError:
                age = retry_hours * 3600
            if age < retry_hours * 3600:
                return True, "pending (waiting)"
        return False, "retry"

    def should_skip(self, url: str, max_attempts: int, retry_hours: float,
                    chat_id: str | None = None,
                    failed_retry_hours: float = 0.0) -> tuple[bool, str]:
        if chat_id is None:
            row = self.conn.execute(
                "SELECT status, attempts, last_attempt_at, next_attempt_at "
                "FROM sent "
                "WHERE url = ? ORDER BY last_attempt_at DESC LIMIT 1",
                (url,),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT status, attempts, last_attempt_at, next_attempt_at "
                "FROM sent "
                "WHERE url = ? AND chat_id = ?",
                (url, str(chat_id)),
            ).fetchone()
        if row is None:
            return False, ""
        return self._skip_reason(row[0], row[1], row[2],
                                 max_attempts, retry_hours,
                                 failed_retry_hours, row[3])

    def claim(self, url: str, keyword: str, chat_id: str,
              link: dict[str, str], max_attempts: int, retry_hours: float,
              dedup_by_title: bool = False,
              failed_retry_hours: float = 0.0) -> Claim | None:
        """Atomically claim a link for sending.

        Writes a ``sending`` placeholder inside a BEGIN IMMEDIATE transaction.
        Returns None when the link must be skipped, otherwise a Claim whose
        ``prev`` snapshot is passed to ``abort`` on send failure.
        """
        chat = str(chat_id)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT status, attempts, last_attempt_at, sent_at, keyword, "
                "password, type, note, title_key, message_id, next_attempt_at "
                "FROM sent WHERE url = ? AND chat_id = ?",
                (url, chat),
            ).fetchone()
            if row is not None:
                skip, _ = self._skip_reason(
                    row[0], row[1], row[2], max_attempts, retry_hours,
                    failed_retry_hours, row[10])
                if skip:
                    self.conn.execute("COMMIT")
                    return None
            tkey = title_key(link.get("note", "")) if dedup_by_title else None
            if tkey:
                other = self.conn.execute(
                    "SELECT 1 FROM sent WHERE title_key = ? AND chat_id = ? "
                    "AND NOT (url = ? AND chat_id = ?) LIMIT 1",
                    (tkey, chat, url, chat),
                ).fetchone()
                if other:
                    self.conn.execute("COMMIT")
                    return None
            now = _now_iso()
            if row is None:
                self.conn.execute(
                    "INSERT INTO sent (url, chat_id, status, attempts, sent_at, "
                    "last_attempt_at, keyword, password, type, note, title_key) "
                    "VALUES (?, ?, 'sending', 1, ?, ?, ?, ?, ?, ?, ?)",
                    (url, chat, now, now, keyword, link.get("password", ""),
                     link.get("type", ""), link.get("note", ""), tkey),
                )
                prev = None
            else:
                prev = {
                    "status": row[0], "attempts": row[1],
                    "last_attempt_at": row[2], "sent_at": row[3],
                    "keyword": row[4], "password": row[5], "type": row[6],
                    "note": row[7], "title_key": row[8], "message_id": row[9],
                    "next_attempt_at": row[10],
                }
                self.conn.execute(
                    "UPDATE sent SET status = 'sending', attempts = ?, "
                    "last_attempt_at = ?, keyword = ?, password = ?, type = ?, "
                    "note = ?, title_key = ?, next_attempt_at = NULL "
                    "WHERE url = ? AND chat_id = ?",
                    (row[1] + 1, now, keyword, link.get("password", ""),
                     link.get("type", ""), link.get("note", ""),
                     tkey or row[8], url, chat),
                )
            self.conn.execute("COMMIT")
            return Claim(prev=prev)
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def complete(self, url: str, chat_id: str, retry_enabled: bool,
                 max_attempts: int, message_id: int | None = None) -> None:
        """Mark a claimed link as successfully sent."""
        chat = str(chat_id)
        row = self.conn.execute(
            "SELECT attempts FROM sent WHERE url = ? AND chat_id = ?",
            (url, chat),
        ).fetchone()
        attempts = row[0] if row else 1
        status = "pending" if (retry_enabled and attempts < max_attempts) else "done"
        self.conn.execute(
            "UPDATE sent SET status = ?, message_id = COALESCE(?, message_id), "
            "next_attempt_at = NULL "
            "WHERE url = ? AND chat_id = ?",
            (status, message_id, url, chat),
        )

    def abort(self, url: str, chat_id: str, prev: dict[str, Any] | None) -> None:
        """Undo a claim after a failed send (restore the previous row)."""
        chat = str(chat_id)
        if prev is None:
            self.conn.execute(
                "DELETE FROM sent WHERE url = ? AND chat_id = ?", (url, chat))
            return
        self.conn.execute(
            "UPDATE sent SET status = ?, attempts = ?, last_attempt_at = ?, "
            "sent_at = ?, keyword = ?, password = ?, type = ?, note = ?, "
            "title_key = ?, message_id = ?, next_attempt_at = ? "
            "WHERE url = ? AND chat_id = ?",
            (prev["status"], prev["attempts"], prev["last_attempt_at"],
             prev["sent_at"], prev["keyword"], prev["password"], prev["type"],
             prev["note"], prev["title_key"], prev["message_id"],
             prev.get("next_attempt_at"), url, chat),
        )

    def defer(self, url: str, chat_id: str, prev: dict[str, Any] | None,
              seconds: float) -> None:
        """Schedule a retry after ``seconds`` (used on FloodWait)."""
        chat = str(chat_id)
        when = (datetime.now(timezone.utc)
                + timedelta(seconds=max(1.0, seconds))).isoformat()
        if prev is None:
            self.conn.execute(
                "UPDATE sent SET status = 'pending', next_attempt_at = ? "
                "WHERE url = ? AND chat_id = ?", (when, url, chat))
            return
        self.conn.execute(
            "UPDATE sent SET status = 'pending', attempts = ?, "
            "last_attempt_at = ?, next_attempt_at = ?, sent_at = ?, "
            "keyword = ?, password = ?, type = ?, note = ?, title_key = ?, "
            "message_id = ? WHERE url = ? AND chat_id = ?",
            (prev["attempts"], prev["last_attempt_at"], when, prev["sent_at"],
             prev["keyword"], prev["password"], prev["type"], prev["note"],
             prev["title_key"], prev["message_id"], url, chat),
        )

    def recover_stale(self, minutes: int, max_attempts: int,
                      retry_enabled: bool) -> int:
        """Recover rows stuck in 'sending' (process crashed mid-send)."""
        cutoff = (
            datetime.now(timezone.utc) - timedelta(minutes=minutes)
        ).isoformat()
        rows = self.conn.execute(
            "SELECT url, chat_id, attempts FROM sent "
            "WHERE status = 'sending' AND last_attempt_at IS NOT NULL "
            "AND last_attempt_at < ?",
            (cutoff,),
        ).fetchall()
        for url, chat, attempts in rows:
            status = (
                "pending" if (retry_enabled and attempts < max_attempts) else "done"
            )
            self.conn.execute(
                "UPDATE sent SET status = ? WHERE url = ? AND chat_id = ?",
                (status, url, chat),
            )
        return len(rows)

    def mark_sent(self, url: str, keyword: str, chat_id: str,
                  max_attempts: int = 3, retry_enabled: bool = False) -> None:
        """Legacy direct mark (no sending placeholder); kept for tests/API."""
        now = _now_iso()
        chat = str(chat_id)
        row = self.conn.execute(
            "SELECT attempts FROM sent WHERE url = ? AND chat_id = ?",
            (url, chat),
        ).fetchone()
        attempts = (row[0] + 1) if row else 1
        status = "pending" if (retry_enabled and attempts < max_attempts) else "done"
        if row:
            self.conn.execute(
                "UPDATE sent SET status = ?, attempts = ?, last_attempt_at = ?, "
                "keyword = ?, chat_id = ? WHERE url = ? AND chat_id = ?",
                (status, attempts, now, keyword, chat, url, chat),
            )
        else:
            self.conn.execute(
                "INSERT INTO sent (url, chat_id, status, attempts, sent_at, "
                "last_attempt_at, keyword) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (url, chat, status, attempts, now, now, keyword),
            )

    def mark_failed(self, url: str, chat_id: str | None = None) -> None:
        if chat_id is None:
            self.conn.execute(
                "UPDATE sent SET status = 'failed' WHERE url = ?", (url,))
        else:
            self.conn.execute(
                "UPDATE sent SET status = 'failed' WHERE url = ? AND chat_id = ?",
                (url, str(chat_id)),
            )

    def mark_acked(self, url: str, chat_id: str) -> None:
        self.conn.execute(
            "UPDATE sent SET status = 'acked' WHERE url = ? AND chat_id = ?",
            (url, str(chat_id)),
        )

    def purge_older_than(self, days: int) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        cur = self.conn.execute(
            "DELETE FROM sent WHERE sent_at < ?", (cutoff,)
        )
        return cur.rowcount

    def due_retries(self, max_attempts: int, retry_hours: float,
                    failed_retry_hours: float = 0.0
                    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in self.conn.execute(
            "SELECT url, chat_id, status, attempts, last_attempt_at, keyword, "
            "password, type, note, next_attempt_at FROM sent "
            "WHERE status IN ('pending', 'failed')"
        ):
            (url, chat, status, attempts, last_attempt, kw, pw, typ, note,
             next_attempt) = row
            skip, _ = self._skip_reason(
                status, attempts, last_attempt, max_attempts, retry_hours,
                failed_retry_hours, next_attempt)
            if not skip:
                out.append({
                    "url": url, "chat_id": chat, "keyword": kw or "",
                    "password": pw or "", "type": typ or "", "note": note or "",
                })
        return out

    def retry_candidates(self, max_attempts: int, retry_hours: float,
                         failed_retry_hours: float = 0.0) -> list[str]:
        return [r["url"] for r in self.due_retries(
            max_attempts, retry_hours, failed_retry_hours)]

    def ack_pending(self, limit: int = 500,
                    older_than_minutes: float | None = None
                    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT url, chat_id, message_id, status, last_attempt_at, note "
            "FROM sent WHERE message_id IS NOT NULL "
            "AND status IN ('done', 'pending') "
        )
        params: list[Any] = []
        if older_than_minutes is not None:
            cutoff = (
                datetime.now(timezone.utc)
                - timedelta(minutes=older_than_minutes)).isoformat()
            sql += "AND last_attempt_at >= ? "
            params.append(cutoff)
        sql += "ORDER BY last_attempt_at DESC LIMIT ?"
        params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        return [
            {"url": r[0], "chat_id": r[1], "message_id": r[2], "status": r[3],
             "last_attempt_at": r[4], "note": r[5] or ""}
            for r in rows
        ]

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM sent").fetchone()[0]

    def by_keyword(self) -> dict[str, int]:
        return {
            (r[0] or ""): r[1]
            for r in self.conn.execute(
                "SELECT keyword, COUNT(*) FROM sent GROUP BY keyword")
        }

    def list_status(self, status: str, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT url, chat_id, attempts, last_attempt_at FROM sent "
            "WHERE status = ? ORDER BY last_attempt_at DESC LIMIT ?",
            (status, limit),
        ).fetchall()
        return [
            {"url": r[0], "chat_id": r[1], "attempts": r[2],
             "last_attempt_at": r[3]}
            for r in rows
        ]

    def stats(self, limit: int = 10) -> dict[str, Any]:
        total = self.count()
        by_status = {
            row[0]: row[1]
            for row in self.conn.execute(
                "SELECT status, COUNT(*) FROM sent GROUP BY status"
            )
        }
        recent = [
            {
                "url": r[0], "status": r[1], "attempts": r[2],
                "sent_at": r[3], "last_attempt_at": r[4], "keyword": r[5],
                "chat_id": r[6], "type": r[7],
            }
            for r in self.conn.execute(
                "SELECT url, status, attempts, sent_at, last_attempt_at, "
                "keyword, chat_id, type FROM sent "
                "ORDER BY last_attempt_at DESC LIMIT ?",
                (limit,),
            )
        ]
        return {"total": total, "by_status": by_status, "recent": recent}

    # -- meta --------------------------------------------------------------
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def get_meta_int(self, key: str, default: int = 0) -> int:
        raw = self.get_meta(key)
        if raw is None:
            return default
        try:
            return int(raw)
        except ValueError:
            return default

    def close(self) -> None:
        self.conn.close()

    def vacuum(self) -> None:
        """Reclaim free pages; safe to run outside a transaction."""
        self.conn.execute("PRAGMA optimize")
        self.conn.execute("VACUUM")

    def backup(self, path: str) -> None:
        """Consistent online copy of the dedup DB (SQLite backup API)."""
        dest_path = Path(path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest = sqlite3.connect(str(dest_path))
        try:
            self.conn.backup(dest)
        finally:
            dest.close()


class _InstanceLock:
    """Exclusive non-blocking flock on <db_path>.lock (no-op on non-POSIX)."""

    def __init__(self, db_path: str):
        self.path = f"{db_path}.lock"
        self.fh: Any = None

    def acquire(self) -> bool:
        try:
            import fcntl
        except ImportError:
            return True
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "w")  # noqa: SIM115 (held for the lock)
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.fh.close()
            self.fh = None
            return False

    def release(self) -> None:
        if self.fh is not None:
            try:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            self.fh.close()
            self.fh = None


