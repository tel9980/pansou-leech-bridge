"""v0.7 feature tests: alerting, metrics, caching, concurrency, CLI."""

import asyncio
import json
import signal
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

import pansou_bridge as bridge


def _cfg(**kw: Any):
    base: dict[str, Any] = dict(
        keywords=["k1"], max_per_run=10, send_interval=0,
        target_chat="-100", api_id=1, api_hash="x",
    )
    base.update(kw)
    return bridge.Config(**base)


def _links(*urls, kind="baidu"):
    return [{"url": u, "password": "", "type": kind, "note": ""}
            for u in urls]


class FakeMsg:
    def __init__(self, text, reply_to=None):
        self.message = text
        self.reply_to_msg_id = reply_to


class FakeClient:
    def __init__(self, msgs=None, fail=None, delay=0.0, auth=True):
        self.msgs = msgs or {}
        self.fail = fail
        self.delay = delay
        self.auth = auth
        self.sent: list[tuple[str, str]] = []
        self.calls = 0
        self.disconnected = 0
        self.connected = False

    async def connect(self):
        self.connected = True

    def is_connected(self):
        return self.connected

    async def is_user_authorized(self):
        return self.auth

    async def get_entity(self, chat):
        return object()

    async def send_message(self, chat, text):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise self.fail
        self.sent.append((chat, text))
        return type("Msg", (), {"id": 100 + self.calls})()

    async def get_messages(self, chat, limit=100):
        return self.msgs.get(chat, [])

    async def disconnect(self):
        self.disconnected += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakePansou:
    calls = 0

    def __init__(self, cfg):
        self.cfg = cfg

    def search(self, keyword):
        FakePansou.calls += 1
        links = getattr(self.cfg, "_links_by_kw", {}).get(keyword, [])
        if getattr(self.cfg, "_fail_kw", None) == keyword:
            raise RuntimeError("pansou down")
        return links


# --------------------------------------------------------------------------- #
# ack: title fallback + window
# --------------------------------------------------------------------------- #
def test_ack_title_fallback_matches_long_title(tmp_path):
    cfg = _cfg(ack_enabled=True)
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    url = "https://pan.baidu.com/s/abc"
    link = {"url": url, "password": "", "type": "baidu",
            "note": "流浪地球 2023 4K"}
    store.claim(url, "k", "-100", link, 3, 0)
    store.complete(url, "-100", False, 3, message_id=7)
    client = FakeClient(msgs={"-100": [
        FakeMsg("任务已加入队列 流浪地球 2023 4K")]})
    try:
        assert asyncio.run(bridge.reconcile_acks(client, cfg, store)) == 1
        assert store.conn.execute(
            "SELECT status FROM sent").fetchone()[0] == "acked"
    finally:
        store.close()


def test_ack_title_fallback_skips_short_titles(tmp_path):
    cfg = _cfg(ack_enabled=True, ack_title_min_chars=6)
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    url = "https://pan.baidu.com/s/abc"
    link = {"url": url, "password": "", "type": "baidu", "note": "电影"}
    store.claim(url, "k", "-100", link, 3, 0)
    store.complete(url, "-100", False, 3, message_id=7)
    client = FakeClient(msgs={"-100": [
        FakeMsg("任务已加入队列 电影 1080p")]})
    try:
        assert asyncio.run(bridge.reconcile_acks(client, cfg, store)) == 0
    finally:
        store.close()


def test_ack_title_fallback_can_be_disabled(tmp_path):
    cfg = _cfg(ack_enabled=True, ack_title_fallback=False)
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    url = "https://pan.baidu.com/s/abc"
    link = {"url": url, "password": "", "type": "baidu",
            "note": "流浪地球 2023 4K"}
    store.claim(url, "k", "-100", link, 3, 0)
    store.complete(url, "-100", False, 3, message_id=7)
    client = FakeClient(msgs={"-100": [
        FakeMsg("任务已加入队列 流浪地球 2023 4K")]})
    try:
        assert asyncio.run(bridge.reconcile_acks(client, cfg, store)) == 0
    finally:
        store.close()


def test_ack_pending_window_excludes_old_rows(tmp_path):
    cfg = _cfg(ack_enabled=True, ack_max_age_minutes=60)
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    for i, age in enumerate((10, 180)):
        url = f"https://pan.baidu.com/s/{i}"
        store.claim(url, "k", "-100", {"url": url, "type": "baidu"}, 3, 0)
        store.complete(url, "-100", False, 3, message_id=i)
        old = (datetime.now(timezone.utc)
               - timedelta(minutes=age)).isoformat()
        store.conn.execute(
            "UPDATE sent SET last_attempt_at = ? WHERE url = ?", (old, url))
    try:
        rows = store.ack_pending(limit=10,
                                 older_than_minutes=cfg.ack_max_age_minutes)
        assert len(rows) == 1
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# defer / next_attempt_at
# --------------------------------------------------------------------------- #
def test_defer_keeps_claim_and_blocks_until_due(monkeypatch, tmp_path):
    cfg = _cfg(flood_wait_max=0, pending_retry_hours=0)
    cfg._links_by_kw = {"k1": _links("u1")}
    store = bridge.DedupStore(str(tmp_path / "b.db"))

    class FloodClient(FakeClient):
        async def send_message(self, chat, text):
            raise FloodWait(120)

    fake = FloodClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert stats["failed"] == 1
        row = store.conn.execute(
            "SELECT status, next_attempt_at FROM sent").fetchone()
        assert row[0] == "pending" and row[1]
        assert store.due_retries(3, 0, 0) == []
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        store.conn.execute("UPDATE sent SET next_attempt_at = ?", (past,))
        assert len(store.due_retries(3, 0, 0)) == 1
    finally:
        store.close()


class FloodWait(Exception):
    def __init__(self, seconds):
        super().__init__("flood")
        self.seconds = seconds


# --------------------------------------------------------------------------- #
# metrics
# --------------------------------------------------------------------------- #
def test_render_metrics_has_new_series(tmp_path):
    cfg = _cfg()
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    try:
        store.set_meta("last_success_at", "2026-01-01T00:00:00+00:00")
        bridge._metric_inc("searches_total", 2)
        bridge._metric_inc_labeled("send_failures_total",
                                   'reason="flood_wait"')
        body = bridge.render_metrics(cfg, store)
        series = {}
        for line in body.splitlines():
            if line and not line.startswith("#"):
                key, value = line.rsplit(" ", 1)
                series[key] = float(value)
        assert series["pansou_bridge_searches_total"] >= 2
        assert series[
            'pansou_bridge_send_failures_total{reason="flood_wait"}'] >= 1
        assert "pansou_bridge_last_success_timestamp_seconds" in series
        assert "pansou_bridge_round_duration_seconds_sum" in series
        assert "pansou_bridge_search_duration_seconds_count" in series
    finally:
        store.close()


def test_metrics_handler_requires_token(tmp_path):
    cfg = _cfg(metrics_token="s3cret")
    store = bridge.DedupStore(str(tmp_path / "b.db"))

    class Reader:
        def __init__(self, data):
            self.lines = list(data.splitlines(keepends=True)) + [b""]
            self.pos = 0

        async def readline(self):
            line = self.lines[min(self.pos, len(self.lines) - 1)]
            self.pos += 1
            return line

    class Writer:
        def __init__(self):
            self.buf = b""

        def write(self, data):
            self.buf += data

        async def drain(self):
            return None

        def close(self):
            return None

    try:
        handler = bridge._metrics_handler(cfg, store)
        w = Writer()
        asyncio.run(handler(Reader(b"GET /metrics HTTP/1.1\r\n\r\n"), w))
        assert b"401" in w.buf
        w = Writer()
        req = (b"GET /metrics HTTP/1.1\r\n"
               b"Authorization: Bearer s3cret\r\n\r\n")
        asyncio.run(handler(Reader(req), w))
        assert b"200" in w.buf and b"pansou_bridge_up" in w.buf
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# search cache + error isolation
# --------------------------------------------------------------------------- #
def test_search_cache_avoids_second_call(monkeypatch, tmp_path):
    cfg = _cfg(search_cache_minutes=5)
    cfg._links_by_kw = {"k1": _links("u1")}
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    fake = FakeClient()
    FakePansou.calls = 0
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    cache: dict[str, tuple[float, list[dict[str, str]]]] = {}
    try:
        asyncio.run(bridge.run_round(cfg, store, ["k1"], cache=cache))
        asyncio.run(bridge.run_round(cfg, store, ["k1"], cache=cache))
        assert FakePansou.calls == 1
    finally:
        store.close()


def test_search_error_does_not_abort_round(monkeypatch, tmp_path):
    cfg = _cfg(keywords=["k1", "k2"], max_per_run=10)
    cfg._links_by_kw = {"k1": _links("u1"), "k2": _links("u2")}
    cfg._fail_kw = "k1"
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1", "k2"]))
        assert stats["search_failed"] == 1
        assert stats["sent"] == 1
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# send jitter + concurrency
# --------------------------------------------------------------------------- #
def test_send_jitter_sleeps(monkeypatch, tmp_path):
    cfg = _cfg(send_jitter_sec=2.0, max_per_run=1)
    cfg._links_by_kw = {"k1": _links("u1")}
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    monkeypatch.setattr(bridge.random, "uniform", lambda a, b: 1.5)
    sleeps: list[float] = []

    async def fake_sleep(sec):
        sleeps.append(sec)

    monkeypatch.setattr(bridge.asyncio, "sleep", fake_sleep)
    try:
        asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert sleeps == [1.5]
    finally:
        store.close()


def test_deliver_batch_concurrency_preserves_order(tmp_path):
    cfg = _cfg(send_concurrency=3)
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    fake = FakeClient(delay=0.01)
    links = [{"url": f"u{i}", "password": "", "type": "baidu", "note": ""}
             for i in range(3)]
    items = [(link, "-100", "k1") for link in links]
    stats = {"sent": 0, "skipped": 0, "failed": 0, "searched": 0}
    try:
        sent = asyncio.run(bridge._deliver_batch(
            cfg, store, fake, items, False, stats, set(), 3))
        assert sent == 3
        assert [t for _, t in fake.sent] == [
            bridge.build_command(cfg, link) for link in links]
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# alert file + webhook
# --------------------------------------------------------------------------- #
def test_send_alert_writes_file_and_webhook(monkeypatch, tmp_path):
    cfg = _cfg(alert_file=str(tmp_path / "alerts.log"),
               alert_webhook_url="http://hook.local/x")
    posted: list[Any] = []
    monkeypatch.setattr(
        bridge, "requests",
        type("R", (), {"post": staticmethod(
            lambda url, json=None, timeout=None: posted.append((url, json)))}))
    monkeypatch.setattr(bridge, "make_client",
                        lambda cfg: FakeClient(auth=False))
    asyncio.run(bridge.send_alert(cfg, "hello"))
    assert posted == [("http://hook.local/x", {"text": "hello"})]
    assert "hello" in (tmp_path / "alerts.log").read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# daemon: auth error, startup/empty/db alerts
# --------------------------------------------------------------------------- #
def test_daemon_auth_error_alerts_and_raises(monkeypatch, tmp_path):
    cfg = _cfg(interval=0)
    store = bridge.DedupStore(str(tmp_path / "b.db"))
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)

    class FakeLoop:
        def add_signal_handler(self, sig, cb, *args):
            return None

    monkeypatch.setattr(bridge.asyncio, "get_running_loop", lambda: FakeLoop())

    async def fake_round(cfg, store, kws, client=None, cache=None):
        raise AuthKeyUnregisteredError("session dead")

    alerts: list[str] = []

    async def fake_alert(cfg, text, client=None):
        alerts.append(text)

    monkeypatch.setattr(bridge, "run_round", fake_round)
    monkeypatch.setattr(bridge, "send_alert", fake_alert)
    try:
        with pytest.raises(RuntimeError):
            asyncio.run(bridge.daemon(cfg, store))
        assert alerts and "会话失效" in alerts[0]
    finally:
        store.close()


class AuthKeyUnregisteredError(Exception):
    pass


def test_daemon_startup_empty_and_db_alerts(monkeypatch, tmp_path):
    db = tmp_path / "b.db"
    cfg = _cfg(interval=0, alert_on_start=True, alert_empty_rounds=1,
               alert_db_size_mb=0.000001, db_path=str(db))
    store = bridge.DedupStore(str(db))
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    callbacks: dict[int, Any] = {}

    class FakeLoop:
        def add_signal_handler(self, sig, cb, *args):
            callbacks[sig] = cb

    monkeypatch.setattr(bridge.asyncio, "get_running_loop", lambda: FakeLoop())

    async def fake_round(cfg, store, kws, client=None, cache=None):
        store.set_meta("kw_empty:k1", "1")
        callbacks[signal.SIGTERM]()
        return {"sent": 0, "skipped": 0, "failed": 0, "searched": 0}

    alerts: list[str] = []

    async def fake_alert(cfg, text, client=None):
        alerts.append(text)

    monkeypatch.setattr(bridge, "run_round", fake_round)
    monkeypatch.setattr(bridge, "send_alert", fake_alert)
    try:
        asyncio.run(bridge.daemon(cfg, store))
        assert any("已启动" in a for a in alerts)
        assert any("没有结果" in a for a in alerts)
        assert any("MB" in a for a in alerts)
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# CLI: vacuum / backup / show-url
# --------------------------------------------------------------------------- #
def test_run_vacuum_and_backup(tmp_path, capsys):
    cfg = _cfg(db_path=str(tmp_path / "b.db"))
    store = bridge.DedupStore(cfg.db_path)
    store.mark_sent("u1", "kw", "-100")
    store.close()
    asyncio.run(bridge.run(cfg, "vacuum"))
    assert "vacuumed" in capsys.readouterr().out
    dest = tmp_path / "copy.db"
    asyncio.run(bridge.run(cfg, "backup", [str(dest)]))
    assert dest.is_file()
    assert "backup written" in capsys.readouterr().out


def test_run_backup_requires_path(tmp_path):
    cfg = _cfg(db_path=str(tmp_path / "b.db"))
    bridge.DedupStore(cfg.db_path).close()
    with pytest.raises(ValueError):
        asyncio.run(bridge.run(cfg, "backup", []))


def test_status_show_url_flag(tmp_path, capsys):
    cfg = _cfg(db_path=str(tmp_path / "b.db"))
    store = bridge.DedupStore(cfg.db_path)
    store.mark_sent("https://pan.baidu.com/s/xyz", "kw", "-100")
    store.close()
    asyncio.run(bridge.run(cfg, "status", show_url=True))
    data = json.loads(capsys.readouterr().out)
    assert data["recent"][0]["url"] == "https://pan.baidu.com/s/xyz"
