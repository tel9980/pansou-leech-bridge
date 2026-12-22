import sqlite3
from datetime import datetime, timedelta, timezone

import pansou_bridge as bridge


def _store(tmp_path):
    return bridge.DedupStore(str(tmp_path / "bridge.db"))


def test_new_store_marks_and_skips(tmp_path):
    store = _store(tmp_path)
    try:
        assert store.should_skip("u1", 3, 0) == (False, "")
        store.mark_sent("u1", "kw", "-100", max_attempts=3, retry_enabled=False)
        assert store.should_skip("u1", 3, 0) == (True, "done")
        assert store.count() == 1
    finally:
        store.close()


def test_retry_state_machine(tmp_path):
    store = _store(tmp_path)
    try:
        store.mark_sent("u1", "kw", "-100", max_attempts=3, retry_enabled=True)
        # fresh pending row: waiting for the retry window
        assert store.should_skip("u1", 3, 24)[1] == "pending (waiting)"

        # age the row beyond the retry window -> eligible again
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        store.conn.execute(
            "UPDATE sent SET last_attempt_at = ? WHERE url = ?", (old, "u1")
        )
        store.conn.commit()
        assert store.should_skip("u1", 3, 24) == (False, "retry")
        assert store.retry_candidates(3, 24) == ["u1"]

        # second attempt: still pending
        store.mark_sent("u1", "kw", "-100", max_attempts=3, retry_enabled=True)
        row = store.conn.execute(
            "SELECT attempts, status FROM sent WHERE url='u1'"
        ).fetchone()
        assert row == (2, "pending")

        # third attempt: max reached -> done, never retried again
        store.mark_sent("u1", "kw", "-100", max_attempts=3, retry_enabled=True)
        row = store.conn.execute(
            "SELECT attempts, status FROM sent WHERE url='u1'"
        ).fetchone()
        assert row == (3, "done")
        assert store.should_skip("u1", 3, 24) == (True, "done")
    finally:
        store.close()


def test_retry_disabled_marks_done(tmp_path):
    store = _store(tmp_path)
    try:
        store.mark_sent("u1", "kw", "-100", max_attempts=3, retry_enabled=False)
        assert store.should_skip("u1", 3, 0) == (True, "done")
    finally:
        store.close()


def test_migration_from_old_schema(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE sent (url TEXT PRIMARY KEY, sent_at TEXT NOT NULL, "
        "keyword TEXT, chat_id TEXT)"
    )
    conn.execute(
        "INSERT INTO sent (url, sent_at, keyword, chat_id) VALUES (?, ?, ?, ?)",
        ("u_old", "2025-01-01T00:00:00+00:00", "kw", "-100"),
    )
    conn.commit()
    conn.close()

    store = bridge.DedupStore(str(path))
    try:
        cols = {r[1] for r in store.conn.execute("PRAGMA table_info(sent)")}
        assert {"status", "attempts", "last_attempt_at"} <= cols
        row = store.conn.execute(
            "SELECT status, attempts, last_attempt_at FROM sent WHERE url='u_old'"
        ).fetchone()
        assert row == ("done", 1, "2025-01-01T00:00:00+00:00")
        # upgraded rows must never be re-sent
        assert store.should_skip("u_old", 3, 24) == (True, "done")
    finally:
        store.close()


def test_purge_older_than(tmp_path):
    store = _store(tmp_path)
    try:
        store.mark_sent("old", "kw", "-100")
        store.mark_sent("new", "kw", "-100")
        cutoff = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
        store.conn.execute("UPDATE sent SET sent_at = ? WHERE url = 'old'",
                           (cutoff,))
        store.conn.commit()
        assert store.purge_older_than(30) == 1
        assert store.count() == 1
        assert store.should_skip("old", 3, 0) == (False, "")
    finally:
        store.close()


def test_stats(tmp_path):
    store = _store(tmp_path)
    try:
        store.mark_sent("u1", "kw", "-100")
        store.mark_sent("u2", "kw", "-100")
        store.mark_failed("u2")
        data = store.stats()
        assert data["total"] == 2
        assert data["by_status"] == {"done": 1, "failed": 1}
        assert {r["url"] for r in data["recent"]} == {"u1", "u2"}
    finally:
        store.close()
