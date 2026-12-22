import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import pansou_bridge as bridge


class FakeResp:
    status_code = 200

    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class FakeSession:
    def __init__(self):
        self.headers = {}
        self.proxies = {}
        self.calls = 0

    def get(self, url, **kw):
        return FakeResp({"status": "ok"})

    def post(self, url, **kw):
        self.calls += 1
        return FakeResp({"merged_by_type": {}})


def _cfg(**kw: Any):
    base: dict[str, Any] = dict(
        keywords=["k1"], max_per_run=10, send_interval=0,
        target_chat="-100", api_id=1, api_hash="x",
    )
    base.update(kw)
    return bridge.Config(**base)


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #
def test_route_by_type_and_chats():
    cfg = _cfg(target_chats=["-1", "-2"], route_by_type={"baidu": "-2"})
    assert cfg.chats() == ["-1", "-2"]
    assert cfg.chat_for_type("baidu") == "-2"
    assert cfg.chat_for_type("quark") == "-1"
    assert cfg.chat_for_type("anything") == "-1"


def test_chat_for_type_without_targets():
    cfg = _cfg(target_chat="", target_chats=[])
    assert cfg.chat_for_type("baidu") == ""


def test_validate_rejects_bad_values():
    for bad in (
        dict(interval=0), dict(max_per_run=0), dict(send_interval=-1),
        dict(max_attempts=0), dict(request_timeout=0), dict(pansou_retries=0),
        dict(stale_sending_minutes=0), dict(ack_lookback=0),
        dict(flood_wait_max=-1), dict(log_level="NOPE"),
        dict(log_format="xml"),
    ):
        cfg = _cfg(**bad)
        try:
            cfg.validate()
        except ValueError:
            continue
        raise AssertionError(f"validate() accepted {bad}")


def test_validate_for_send_missing():
    cfg = _cfg(target_chat="", api_id=0, api_hash="")
    try:
        cfg.validate_for_send()
    except ValueError as exc:
        assert "TARGET_CHAT" in str(exc)
        assert "API_ID" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_env_file_secret(monkeypatch, tmp_path):
    secret = tmp_path / "token"
    secret.write_text("s3cr3t\n", encoding="utf-8")
    monkeypatch.setenv("PANSOU_TOKEN_FILE", str(secret))
    monkeypatch.delenv("PANSOU_TOKEN", raising=False)
    assert bridge._env("PANSOU_TOKEN") == "s3cr3t"


def test_env_file_missing_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("PANSOU_TOKEN_FILE", str(tmp_path / "nope"))
    try:
        bridge._env("PANSOU_TOKEN")
    except ValueError:
        return
    raise AssertionError("expected ValueError")


# --------------------------------------------------------------------------- #
# url / title helpers
# --------------------------------------------------------------------------- #
def test_normalize_url_strips_tracking_and_slash():
    url = "HTTPS://Pan.Quark.CN/s/abc/?utm_source=x&pwd=1&from=y"
    assert bridge.normalize_url(url) == "https://pan.quark.cn/s/abc?pwd=1"
    assert bridge.normalize_url("not a url") == "not a url"


def test_title_key():
    assert bridge.title_key("流浪地球 2023 4K") == "流浪地球2023"
    assert bridge.title_key("!!!") is None
    assert bridge.title_key("") is None


def test_guess_type():
    assert bridge._guess_type("https://pan.baidu.com/s/1") == "baidu"
    assert bridge._guess_type("https://pan.quark.cn/s/1") == "quark"
    assert bridge._guess_type("https://cloud.189.cn/x") == "tianyi"
    assert bridge._guess_type("https://example.com/x") == "unknown"


# --------------------------------------------------------------------------- #
# dedup store
# --------------------------------------------------------------------------- #
def test_migration_from_old_schema(tmp_path):
    p = tmp_path / "old.db"
    conn = sqlite3.connect(str(p))
    conn.execute(
        "CREATE TABLE sent (url TEXT PRIMARY KEY, keyword TEXT, sent_at TEXT)")
    conn.execute(
        "INSERT INTO sent VALUES ('u1', 'k1', '2026-01-01T00:00:00+00:00')")
    conn.commit()
    conn.close()

    store = bridge.DedupStore(str(p))
    try:
        row = store.conn.execute(
            "SELECT url, chat_id, status, attempts FROM sent").fetchone()
        assert row == ("u1", "", "done", 1)
        pk = [r[1] for r in store.conn.execute("PRAGMA table_info(sent)")
              if r[5] > 0]
        assert pk == ["url", "chat_id"]
        # old rows are treated as already sent
        assert store.should_skip("u1", 3, 0)[0] is True
    finally:
        store.close()


def test_claim_second_claim_blocked(tmp_path):
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    try:
        link = {"url": "u1", "password": "", "type": "baidu", "note": ""}
        first = store.claim("u1", "k1", "-1", link, 3, 24)
        assert first is not None
        # while the row is 'sending', a concurrent claim must be refused
        assert store.claim("u1", "k1", "-1", link, 3, 24) is None
        store.complete("u1", "-1", True, 3, message_id=42)
        # still within retry window -> refused
        assert store.claim("u1", "k1", "-1", link, 3, 24) is None
    finally:
        store.close()


def test_abort_restores_previous_row(tmp_path):
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    try:
        link = {"url": "u1", "password": "", "type": "baidu", "note": ""}
        assert store.claim("u1", "k1", "-1", link, 3, 0) is not None
        store.complete("u1", "-1", False, 3, message_id=1)
        assert store.should_skip("u1", 3, 0) == (True, "done")
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        store.conn.execute(
            "UPDATE sent SET status = 'pending', last_attempt_at = ? "
            "WHERE url = 'u1'", (old,))
        claim2 = store.claim("u1", "k1", "-1", link, 3, 24)
        assert claim2 is not None and claim2.prev is not None
        assert claim2.prev["attempts"] == 1
        store.abort("u1", "-1", claim2.prev)
        row = store.conn.execute(
            "SELECT status, attempts, message_id FROM sent").fetchone()
        assert row == ("pending", 1, 1)
    finally:
        store.close()


def test_abort_new_row_deletes_it(tmp_path):
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    try:
        link = {"url": "u1", "password": "", "type": "baidu", "note": ""}
        claim = store.claim("u1", "k1", "-1", link, 3, 0)
        assert claim is not None
        store.abort("u1", "-1", claim.prev)
        assert store.count() == 0
    finally:
        store.close()


def test_recover_stale_sending(tmp_path):
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    try:
        link = {"url": "u1", "password": "", "type": "baidu", "note": ""}
        store.claim("u1", "k1", "-1", link, 3, 0)
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        store.conn.execute(
            "UPDATE sent SET last_attempt_at = ? WHERE url = 'u1'", (old,))
        assert store.recover_stale(30, 3, False) == 1
        assert store.should_skip("u1", 3, 0) == (True, "done")
        # retry enabled and attempts left -> pending
        store.conn.execute(
            "UPDATE sent SET status='sending', attempts=1, last_attempt_at=? "
            "WHERE url='u1'", (old,))
        assert store.recover_stale(30, 3, True) == 1
        status = store.conn.execute(
            "SELECT status FROM sent WHERE url='u1'").fetchone()[0]
        assert status == "pending"
    finally:
        store.close()


def test_meta_roundtrip(tmp_path):
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    try:
        assert store.get_meta_int("x", 7) == 7
        store.set_meta("x", "3")
        assert store.get_meta_int("x") == 3
        store.set_meta("x", "5")
        assert store.get_meta("x") == "5"
    finally:
        store.close()


def test_ack_states(tmp_path):
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    try:
        link = {"url": "u1", "password": "", "type": "baidu", "note": ""}
        store.claim("u1", "k1", "-1", link, 3, 0)
        store.complete("u1", "-1", False, 3, message_id=9)
        assert len(store.ack_pending()) == 1
        store.mark_acked("u1", "-1")
        assert store.ack_pending() == []
        assert store.should_skip("u1", 3, 0) == (True, "acked")
        store.mark_failed("u1", "-1")
        assert store.should_skip("u1", 3, 0) == (True, "failed")
    finally:
        store.close()


def test_dedup_by_title_cross_netdisk(tmp_path):
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    try:
        a = {"url": "u1", "password": "", "type": "baidu",
             "note": "流浪地球 2023"}
        b = {"url": "u2", "password": "", "type": "quark",
             "note": "流浪地球2023"}
        assert store.claim("u1", "k", "-1", a, 3, 0,
                           dedup_by_title=True) is not None
        store.complete("u1", "-1", False, 3)
        assert store.claim("u2", "k", "-1", b, 3, 0,
                           dedup_by_title=True) is None
        # different chat is still allowed
        assert store.claim("u2", "k", "-2", b, 3, 0,
                           dedup_by_title=True) is not None
    finally:
        store.close()


def test_same_url_different_chat(tmp_path):
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    try:
        link = {"url": "u1", "password": "", "type": "baidu", "note": ""}
        assert store.claim("u1", "k", "-1", link, 3, 0) is not None
        store.complete("u1", "-1", False, 3)
        assert store.claim("u1", "k", "-2", link, 3, 0) is not None
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# round behaviour
# --------------------------------------------------------------------------- #
class FakeClient:
    def __init__(self, flood_once=False, fail=False, flood_seconds=0):
        self.sent = []
        self.flood_once = flood_once
        self.fail = fail
        self.flood_seconds = flood_seconds
        self.calls = 0

    async def connect(self):
        return None

    async def is_user_authorized(self):
        return True

    async def get_entity(self, chat):
        return object()

    async def send_message(self, chat, text):
        self.calls += 1
        if self.flood_once and self.calls == 1:
            raise FloodWaitError(self.flood_seconds)
        if self.fail:
            raise RuntimeError("boom")
        self.sent.append((chat, text))
        return type("Msg", (), {"id": 100 + self.calls})()

    async def disconnect(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FloodWaitError(Exception):
    def __init__(self, seconds):
        super().__init__("flood")
        self.seconds = seconds


class FakePansou:
    def __init__(self, cfg):
        self.cfg = cfg

    def search(self, keyword):
        return getattr(self.cfg, "_links_by_kw", {}).get(keyword, [])


def _links(*urls, kind="baidu"):
    return [{"url": u, "password": "", "type": kind, "note": ""}
            for u in urls]


def test_keyword_fairness(monkeypatch, tmp_path):
    cfg = _cfg(keywords=["k1", "k2"], max_per_run=3)
    cfg._links_by_kw = {
        "k1": _links("a1", "a2", "a3", "a4", "a5"),
        "k2": _links("b1"),
    }
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1", "k2"]))
        assert stats["sent"] == 3
        urls = {t.split()[-1] for _, t in fake.sent}
        assert "b1" in urls  # second keyword must not be starved
        assert store.get_meta_int("keyword_rotation") == 1
    finally:
        store.close()


def test_retry_queue_replays_even_if_link_gone(monkeypatch, tmp_path):
    cfg = _cfg(pending_retry_hours=1, max_attempts=3)
    cfg._links_by_kw = {"k1": _links("u1")}
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert len(fake.sent) == 1
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        store.conn.execute("UPDATE sent SET last_attempt_at = ?", (old,))
        # search now returns nothing: retry queue must still replay u1
        cfg._links_by_kw = {"k1": []}
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert stats["sent"] == 1
        assert [t for _, t in fake.sent] == ["/mirror u1", "/mirror u1"]
    finally:
        store.close()


def test_flood_wait_retried_once(monkeypatch, tmp_path):
    cfg = _cfg()
    cfg._links_by_kw = {"k1": _links("u1")}
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    fake = FakeClient(flood_once=True)
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert stats["sent"] == 1 and stats["failed"] == 0
        assert store.should_skip("u1", 3, 0) == (True, "done")
    finally:
        store.close()


def test_flood_wait_too_long_gives_up(monkeypatch, tmp_path):
    cfg = _cfg(flood_wait_max=0)
    cfg._links_by_kw = {"k1": _links("u1")}
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    fake = FakeClient(flood_once=True, flood_seconds=5)
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert stats["sent"] == 0 and stats["failed"] == 1
        assert store.count() == 1  # claim is kept and deferred, not aborted
        row = store.conn.execute(
            "SELECT status, next_attempt_at FROM sent").fetchone()
        assert row[0] == "pending" and row[1]
    finally:
        store.close()


def test_ack_reconcile(monkeypatch, tmp_path):
    cfg = _cfg(ack_enabled=True)
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    link = {"url": "u1", "password": "", "type": "baidu", "note": ""}
    store.claim("u1", "k", "-100", link, 3, 0)
    store.complete("u1", "-100", False, 3, message_id=7)

    class AckClient:
        async def get_messages(self, chat, limit=100):
            return [
                type("M", (), {"reply_to_msg_id": 7, "message": "已完成"})(),
                type("M", (), {"reply_to_msg_id": 8, "message": "失败"})(),
                type("M", (), {"reply_to_msg_id": None, "message": "hi"})(),
            ]

    try:
        updated = asyncio.run(bridge.reconcile_acks(AckClient(), cfg, store))
        assert updated == 1
        assert store.should_skip("u1", 3, 0) == (True, "acked")
    finally:
        store.close()


def test_ack_failure_word_marks_failed(monkeypatch, tmp_path):
    cfg = _cfg(ack_enabled=True)
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    link = {"url": "u1", "password": "", "type": "baidu", "note": ""}
    store.claim("u1", "k", "-100", link, 3, 0)
    store.complete("u1", "-100", False, 3, message_id=7)

    class AckClient:
        async def get_messages(self, chat, limit=100):
            return [type("M", (), {
                "reply_to_msg_id": 7, "message": "任务失败：链接失效"})()]

    try:
        asyncio.run(bridge.reconcile_acks(AckClient(), cfg, store))
        assert store.should_skip("u1", 3, 0) == (True, "failed")
    finally:
        store.close()


def test_template_invalid_placeholder():
    cfg = _cfg(bot_command_template="/mirror {nope}")
    try:
        bridge.build_command(cfg, {"url": "u1"})
    except ValueError as exc:
        assert "BOT_COMMAND_TEMPLATE" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_pansou_retries_then_succeeds(monkeypatch):
    cfg = _cfg(pansou_retries=3, request_timeout=5)

    class FlakySession(FakeSession):
        def post(self, url, **kw):
            self.calls += 1
            if self.calls < 3:
                import requests
                raise requests.ConnectionError("boom")
            return FakeResp({"merged_by_type": {}})

    client = bridge.PansouClient(cfg)
    fake = FlakySession()
    client.session = fake  # type: ignore[assignment]
    monkeypatch.setattr(bridge.time, "sleep", lambda *_: None)
    assert client.search("k") == []
    assert fake.calls == 3
