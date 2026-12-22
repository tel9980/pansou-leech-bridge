"""Tests for v0.6 features: config.toml, keyword scheduling, ack fallback,
failed-ack retries, long-lived daemon client, metrics, alerts, CLI paths."""
import asyncio
import json
import logging
import signal
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

import pansou_bridge as bridge


class FakeMsg:
    def __init__(self, text, reply_to=None, id=1):
        self.message = text
        self.reply_to_msg_id = reply_to
        self.id = id


class FakeSession:
    def save(self):
        return "SESSIONSTRING"


class FakeClient:
    def __init__(self, msgs=None, fail_substr=None, authorized=True):
        self.sent = []
        self.msgs = msgs or {}
        self.fail_substr = fail_substr
        self.authorized = authorized
        self.connected = False
        self.disconnected = 0
        self.session = FakeSession()
        self.fetched = []

    async def connect(self):
        self.connected = True

    def is_connected(self):
        return self.connected

    async def is_user_authorized(self):
        return self.authorized

    async def get_entity(self, chat):
        return SimpleNamespace(id=1)

    async def get_me(self):
        return SimpleNamespace(id=1, username="u", first_name="n")

    async def send_message(self, chat, text):
        if self.fail_substr and self.fail_substr in text:
            raise RuntimeError("send boom")
        self.sent.append((chat, text))
        return FakeMsg(text, id=len(self.sent))

    async def get_messages(self, chat, limit=100):
        self.fetched.append((chat, limit))
        return self.msgs.get(chat, [])

    async def disconnect(self):
        self.disconnected += 1
        self.connected = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakePansou:
    def __init__(self, cfg):
        self.cfg = cfg
        self.calls = 0

    def search(self, keyword):
        self.calls += 1
        return getattr(self.cfg, "_links_by_kw", {}).get(keyword, [])

    def health(self):
        return {"channels_count": 1, "plugin_count": 2}


class FakePansouFactory:
    last = None

    def __init__(self, cfg):
        self.cfg = cfg
        FakePansouFactory.last = self

    def search(self, keyword):
        return getattr(self.cfg, "_links_by_kw", {}).get(keyword, [])

    def health(self):
        return {"channels_count": 3, "plugin_count": 4}


def _cfg(**kw: Any):
    base: dict[str, Any] = dict(
        keywords=["k1"], max_per_run=10, send_interval=0,
        target_chat="-100", api_id=1, api_hash="x",
    )
    base.update(kw)
    return bridge.Config(**base)


def _store(tmp_path):
    return bridge.DedupStore(str(tmp_path / "bridge.db"))


def _links(*urls, note=""):
    return [{"url": u, "password": "", "type": "baidu", "note": note}
            for u in urls]


# --------------------------------------------------------------------------- #
# config.toml + redaction + title key
# --------------------------------------------------------------------------- #
def test_config_file_and_env_override(tmp_path, monkeypatch):
    for key in ("KEYWORDS", "INTERVAL_SEC", "ROUTE_BY_TYPE", "METRICS_PORT"):
        monkeypatch.delenv(key, raising=False)
    toml = tmp_path / "config.toml"
    toml.write_text(
        'KEYWORDS = ["剧1", "剧2"]\n'
        "INTERVAL_SEC = 120\n"
        "METRICS_PORT = 9090\n"
        "LOG_REDACT_URLS = false\n"
        "[ROUTE_BY_TYPE]\n"
        'baidu = "-1"\n'
        'quark = "-2"\n',
        encoding="utf-8",
    )
    try:
        bridge.load_config_file(str(toml))
        cfg = bridge.Config.from_env()
        assert cfg.keywords == ["剧1", "剧2"]
        assert cfg.interval == 120
        assert cfg.metrics_port == 9090
        assert cfg.log_redact_urls is False
        assert cfg.route_by_type == {"baidu": "-1", "quark": "-2"}
        monkeypatch.setenv("INTERVAL_SEC", "300")
        assert bridge.Config.from_env().interval == 300
    finally:
        bridge._FILE_CONFIG.clear()


def test_config_file_invalid_toml(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text("KEYWORDS = [\n", encoding="utf-8")
    try:
        bridge.load_config_file(str(bad))
    except ValueError as exc:
        assert "Invalid config file" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_config_file_missing_is_noop(tmp_path):
    bridge.load_config_file(str(tmp_path / "nope.toml"))


def test_validate_new_fields():
    for bad in (
        dict(keyword_search_interval_min=-1), dict(ack_failed_retry_hours=-1),
        dict(alert_cooldown_minutes=-1), dict(metrics_port=70000),
    ):
        try:
            _cfg(**bad).validate()
        except ValueError:
            continue
        raise AssertionError(f"validate() accepted {bad}")


def test_redact_url():
    out = bridge.redact_url("https://pan.baidu.com/s/1abc?pwd=1234")
    assert out.startswith("pan.baidu.com")
    assert "pwd" not in out and "1abc" not in out
    assert bridge.redact_url("not a url") == "***"
    assert bridge.redact_url("") == "***"


def test_log_url_respects_config():
    cfg = _cfg()
    url = "https://pan.baidu.com/s/secret"
    assert bridge._log_url(cfg, url) != url
    cfg.log_redact_urls = False
    assert bridge._log_url(cfg, url) == url


def test_title_key_strips_quality_tokens():
    assert bridge.title_key("流浪地球 2023 4K") == "流浪地球2023"
    assert (bridge.title_key("流浪地球 2023 4K 中字")
            == bridge.title_key("流浪地球 2023 1080p 双语"))


# --------------------------------------------------------------------------- #
# keyword scheduling
# --------------------------------------------------------------------------- #
def test_keyword_throttle_and_backoff(monkeypatch, tmp_path):
    cfg = _cfg(keyword_search_interval_min=60)
    cfg._links_by_kw = {"k1": _links("u1")}
    store = _store(tmp_path)
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        s1 = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert s1["sent"] == 1
        s2 = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert s2["sent"] == 0 and s2["searched"] == 0  # not due yet
        old = (datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat()
        store.set_meta("kw_last:k1", old)
        s3 = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert s3["searched"] == 1
        assert store.get_meta_int("kw_idle:k1") == 1  # no new links found
        # idle backoff doubles the interval: 61 min ago is not due any more
        store.set_meta("kw_last:k1", old)
        s4 = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert s4["searched"] == 0
        old2 = (datetime.now(timezone.utc) - timedelta(minutes=121)).isoformat()
        store.set_meta("kw_last:k1", old2)
        s5 = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert s5["searched"] == 1
        assert store.get_meta_int("kw_idle:k1") == 2
    finally:
        store.close()


def test_keyword_interval_zero_always_searches(monkeypatch, tmp_path):
    cfg = _cfg()
    cfg._links_by_kw = {"k1": _links("u1")}
    store = _store(tmp_path)
    monkeypatch.setattr(bridge, "make_client", lambda cfg: FakeClient())
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert store.get_meta("kw_last:k1") is None
    finally:
        store.close()


def test_keyword_idle_resets_on_new_links(monkeypatch, tmp_path):
    cfg = _cfg(keyword_search_interval_min=1)
    cfg._links_by_kw = {"k1": _links("u1")}
    store = _store(tmp_path)
    monkeypatch.setattr(bridge, "make_client", lambda cfg: FakeClient())
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        store.set_meta("kw_idle:k1", "3")
        asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert store.get_meta_int("kw_idle:k1") == 0
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# failed ack retry
# --------------------------------------------------------------------------- #
def test_failed_ack_retry_window(tmp_path):
    store = _store(tmp_path)
    try:
        store.mark_sent("u1", "kw", "-100")
        store.mark_failed("u1", "-100")
        assert store.should_skip("u1", 3, 0, "-100", 0) == (True, "failed")
        assert store.should_skip("u1", 3, 0, "-100", 24) == (
            True, "failed (waiting)")
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        store.conn.execute(
            "UPDATE sent SET last_attempt_at = ? WHERE url = 'u1'", (old,))
        assert store.should_skip("u1", 3, 0, "-100", 24) == (
            False, "retry (failed)")
        due = store.due_retries(3, 0, 24)
        assert [d["url"] for d in due] == ["u1"]
        claim = store.claim(
            "u1", "kw", "-100", {"url": "u1", "password": "", "type": "baidu",
                                 "note": ""}, 3, 0, failed_retry_hours=24)
        assert claim is not None
        assert store.conn.execute(
            "SELECT attempts, status FROM sent WHERE url = 'u1'"
        ).fetchone() == (2, "sending")
        # attempts exhausted -> no retry
        store.conn.execute(
            "UPDATE sent SET status = 'failed', attempts = 3 WHERE url = 'u1'")
        assert store.should_skip("u1", 3, 0, "-100", 24) == (
            True, "failed (max attempts)")
    finally:
        store.close()


def test_round_retries_failed_ack(monkeypatch, tmp_path):
    cfg = _cfg(ack_failed_retry_hours=24, max_attempts=3)
    cfg._links_by_kw = {"k1": _links("u1")}
    store = _store(tmp_path)
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        store.mark_failed("u1", "-100")
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        store.conn.execute(
            "UPDATE sent SET last_attempt_at = ? WHERE url = 'u1'", (old,))
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert stats["sent"] == 1
        assert len(fake.sent) == 2
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# ack reconcile fallback
# --------------------------------------------------------------------------- #
def _acked_row(store, url="https://pan.baidu.com/s/abc", note="流浪地球 2023 4K"):
    store.claim(url, "kw", "-100",
                {"url": url, "password": "", "type": "baidu", "note": note},
                3, 0)
    store.complete(url, "-100", False, 3, message_id=10)


def test_ack_fallback_url_in_text(tmp_path):
    cfg = _cfg(ack_enabled=True)
    store = _store(tmp_path)
    try:
        _acked_row(store)
        client = FakeClient(msgs={"-100": [
            FakeMsg("开始下载 https://pan.baidu.com/s/abc 请稍候", reply_to=None),
        ]})
        updated = asyncio.run(bridge.reconcile_acks(client, cfg, store))
        assert updated == 1
        assert store.conn.execute(
            "SELECT status FROM sent").fetchone()[0] == "acked"
    finally:
        store.close()


def test_ack_fallback_title_in_text(tmp_path):
    cfg = _cfg(ack_enabled=True)
    store = _store(tmp_path)
    try:
        _acked_row(store)
        client = FakeClient(msgs={"-100": [
            FakeMsg("流浪地球 2023 任务已加入队列", reply_to=None),
        ]})
        updated = asyncio.run(bridge.reconcile_acks(client, cfg, store))
        assert updated == 1
        assert store.conn.execute(
            "SELECT status FROM sent").fetchone()[0] == "acked"
    finally:
        store.close()


def test_ack_newest_message_wins(tmp_path):
    cfg = _cfg(ack_enabled=True)
    store = _store(tmp_path)
    try:
        _acked_row(store)
        client = FakeClient(msgs={"-100": [
            FakeMsg("下载失败", reply_to=10),
            FakeMsg("开始下载", reply_to=10),
        ]})
        updated = asyncio.run(bridge.reconcile_acks(client, cfg, store))
        assert updated == 1
        assert store.conn.execute(
            "SELECT status FROM sent").fetchone()[0] == "failed"
    finally:
        store.close()


def test_ack_skips_old_rows(tmp_path):
    cfg = _cfg(ack_enabled=True, ack_max_age_minutes=30)
    store = _store(tmp_path)
    try:
        _acked_row(store)
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        store.conn.execute("UPDATE sent SET last_attempt_at = ?", (old,))
        client = FakeClient(msgs={"-100": [FakeMsg("下载失败", reply_to=10)]})
        assert asyncio.run(bridge.reconcile_acks(client, cfg, store)) == 0
        assert client.fetched == []
    finally:
        store.close()


def test_ack_disabled_returns_zero(tmp_path):
    cfg = _cfg(ack_enabled=False)
    store = _store(tmp_path)
    try:
        assert asyncio.run(bridge.reconcile_acks(FakeClient(), cfg, store)) == 0
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# metrics
# --------------------------------------------------------------------------- #
def test_render_metrics(tmp_path):
    cfg = _cfg()
    store = _store(tmp_path)
    try:
        store.mark_sent("u1", "kw", "-100")
        body = bridge.render_metrics(cfg, store)
        assert "pansou_bridge_sent_total " in body
        assert 'pansou_bridge_dedup_rows{status="done"} 1' in body
        assert "pansou_bridge_retry_queue 0" in body
    finally:
        store.close()


class FakeReader:
    def __init__(self, data):
        self.data = data

    async def readline(self):
        return self.data


class FakeWriter:
    def __init__(self):
        self.buf = b""
        self.closed = False
        self.drained = False

    def write(self, data):
        self.buf += data

    async def drain(self):
        self.drained = True

    def close(self):
        self.closed = True


def test_metrics_handler(tmp_path):
    cfg = _cfg()
    store = _store(tmp_path)
    try:
        handler = bridge._metrics_handler(cfg, store)
        cases = (
            (b"GET /metrics HTTP/1.1\r\n", b"pansou_bridge_sent_total", b"200"),
            (b"GET /healthz HTTP/1.1\r\n", b"ok", b"200"),
            (b"GET /nope HTTP/1.1\r\n", b"not found", b"404"),
            (b"\r\n", b"404", b"404"),
        )
        for req, expect, status in cases:
            w = FakeWriter()
            asyncio.run(handler(FakeReader(req), w))
            assert expect in w.buf
            assert status in w.buf
            assert w.closed
    finally:
        store.close()


def test_metrics_server_lifecycle(monkeypatch, tmp_path):
    cfg = _cfg()
    store = _store(tmp_path)
    stop = asyncio.Event()
    captured = {}

    async def fake_start_server(handler, host, port):
        captured["handler"] = handler
        captured["host"] = host
        captured["port"] = port

        class FakeServer:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def close(self):
                captured["closed"] = True

        return FakeServer()

    monkeypatch.setattr(bridge.asyncio, "start_server", fake_start_server)

    async def go():
        task = asyncio.create_task(bridge._metrics_server(cfg, store, stop))
        await asyncio.sleep(0)
        stop.set()
        await task

    try:
        asyncio.run(go())
        assert callable(captured["handler"])
        assert captured["closed"] is True
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# run_round: provided client, flood wait, lock, metrics counters
# --------------------------------------------------------------------------- #
def test_round_reuses_client(monkeypatch, tmp_path):
    cfg = _cfg()
    cfg._links_by_kw = {"k1": _links("u1")}
    store = _store(tmp_path)
    fake = FakeClient()
    monkeypatch.setattr(
        bridge, "make_client",
        lambda cfg: (_ for _ in ()).throw(AssertionError("no new client")))
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        stats = asyncio.run(
            bridge.run_round(cfg, store, ["k1"], client=fake))
        assert stats["sent"] == 1
        assert fake.disconnected == 0
    finally:
        store.close()


class FloodWait(Exception):
    def __init__(self, seconds):
        super().__init__("flood")
        self.seconds = seconds


class FloodClient(FakeClient):
    def __init__(self, seconds):
        super().__init__()
        self.seconds = seconds
        self.calls = 0

    async def send_message(self, chat, text):
        self.calls += 1
        if self.calls == 1:
            raise FloodWait(self.seconds)
        return await super().send_message(chat, text)


def test_flood_wait_retry_succeeds(monkeypatch, tmp_path):
    cfg = _cfg(flood_wait_max=300)
    cfg._links_by_kw = {"k1": _links("u1")}
    store = _store(tmp_path)
    fake = FloodClient(seconds=0)
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert stats["sent"] == 1
        assert fake.calls == 2
    finally:
        store.close()


def test_flood_wait_over_limit_fails(monkeypatch, tmp_path):
    cfg = _cfg(flood_wait_max=300)
    cfg._links_by_kw = {"k1": _links("u1")}
    store = _store(tmp_path)
    fake = FloodClient(seconds=999)
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert stats["failed"] == 1
        assert fake.calls == 1
    finally:
        store.close()


def test_round_skips_when_lock_held(tmp_path):
    cfg = _cfg()
    cfg.db_path = str(tmp_path / "bridge.db")
    store = bridge.DedupStore(cfg.db_path)
    lock = bridge._InstanceLock(cfg.db_path)
    assert lock.acquire()
    try:
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert stats["locked"] == 1
    finally:
        lock.release()
        store.close()


def test_metrics_counters_increment(monkeypatch, tmp_path):
    cfg = _cfg()
    cfg._links_by_kw = {"k1": _links("u1", "u2")}
    store = _store(tmp_path)
    monkeypatch.setattr(bridge, "make_client", lambda cfg: FakeClient())
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    before = bridge._METRICS["sent_total"]
    try:
        asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert bridge._METRICS["sent_total"] == before + 2
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# send_alert with client
# --------------------------------------------------------------------------- #
def test_send_alert_with_client(monkeypatch):
    cfg = _cfg()
    fake = FakeClient()
    monkeypatch.setattr(
        bridge, "make_client",
        lambda cfg: (_ for _ in ()).throw(AssertionError("no new client")))
    asyncio.run(bridge.send_alert(cfg, "hi", client=fake))
    assert fake.sent == [("-100", "hi")]


# --------------------------------------------------------------------------- #
# daemon
# --------------------------------------------------------------------------- #
def test_daemon_reuses_client_alerts_and_recovers(monkeypatch, tmp_path):
    cfg = _cfg(interval=0, alert_after_failed_rounds=2,
               alert_cooldown_minutes=0, metrics_port=1, max_per_run=1)
    store = _store(tmp_path)
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    callbacks = {}

    class FakeLoop:
        def add_signal_handler(self, sig, cb, *args):
            callbacks[sig] = cb

    monkeypatch.setattr(bridge.asyncio, "get_running_loop", lambda: FakeLoop())

    async def fake_metrics(cfg, store, stop):
        await stop.wait()

    monkeypatch.setattr(bridge, "_metrics_server", fake_metrics)
    seq: list[Exception | None] = [RuntimeError("boom"), RuntimeError("boom"), None,
           RuntimeError("boom"), RuntimeError("boom"), None]
    state = {"n": 0}

    async def fake_round(cfg, store, kws, client=None, cache=None):
        assert client is fake
        i = state["n"]
        state["n"] += 1
        if i == len(seq) - 1:
            callbacks[signal.SIGTERM]()
        exc = seq[i]
        if exc is not None:
            raise exc
        return {"sent": 0, "skipped": 0, "failed": 0, "searched": 0}

    monkeypatch.setattr(bridge, "run_round", fake_round)
    alerts = []

    async def fake_alert(cfg, text, client=None):
        assert client is fake
        alerts.append(text)

    monkeypatch.setattr(bridge, "send_alert", fake_alert)
    try:
        asyncio.run(bridge.daemon(cfg, store))
    finally:
        store.close()
    assert state["n"] == 6
    assert len(alerts) == 4
    assert "连续" in alerts[0]
    assert "已恢复" in alerts[1]
    assert fake.disconnected == 1


def test_daemon_unauthorized_raises(monkeypatch, tmp_path):
    cfg = _cfg()
    store = _store(tmp_path)
    fake = FakeClient(authorized=False)
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    try:
        with pytest.raises(RuntimeError):
            asyncio.run(bridge.daemon(cfg, store))
    finally:
        store.close()


def test_daemon_dry_run_no_client(monkeypatch, tmp_path):
    cfg = _cfg(dry_run=True, interval=0)
    store = _store(tmp_path)
    monkeypatch.setattr(
        bridge, "make_client",
        lambda cfg: (_ for _ in ()).throw(AssertionError("no client")))
    callbacks = {}

    class FakeLoop:
        def add_signal_handler(self, sig, cb, *args):
            callbacks[sig] = cb

    monkeypatch.setattr(bridge.asyncio, "get_running_loop", lambda: FakeLoop())

    async def fake_round(cfg, store, kws, client=None, cache=None):
        assert client is None
        callbacks[signal.SIGINT]()
        return {"sent": 0, "skipped": 0, "failed": 0, "searched": 0}

    monkeypatch.setattr(bridge, "run_round", fake_round)
    try:
        asyncio.run(bridge.daemon(cfg, store))
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# login helpers
# --------------------------------------------------------------------------- #
class FakeLoginClient(FakeClient):
    def __init__(self, twofa=False, no_user=False):
        super().__init__()
        self.twofa = twofa
        self.no_user = no_user
        self.sign_ins = []
        self.code_requests = []
        self.started = False

    async def send_code_request(self, phone, force_sms=False):
        self.code_requests.append((phone, force_sms))
        return SimpleNamespace(phone_hash="PH",
                               type=SimpleNamespace())

    async def sign_in(self, **kw):
        self.sign_ins.append(kw)
        if "code" in kw and self.twofa:
            from telethon.errors import SessionPasswordNeededError
            raise SessionPasswordNeededError(request=None)
        return SimpleNamespace(id=1)

    async def get_me(self):
        if self.no_user:
            return None
        return SimpleNamespace(id=1, username="u", first_name="n")

    async def start(self, phone=None):
        self.started = True
        return self


def test_do_send_code(monkeypatch, capsys):
    cfg = _cfg(phone="+8613800000000")
    fake = FakeLoginClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    asyncio.run(bridge.do_send_code(cfg))
    assert fake.code_requests == [("+8613800000000", False)]
    assert "PHONE_HASH=PH" in capsys.readouterr().out


def test_do_send_code_force_sms_and_target(monkeypatch, capsys, caplog):
    class SentCodeTypeSms:
        pass

    class SmsClient(FakeLoginClient):
        async def send_code_request(self, phone, force_sms=False):
            self.code_requests.append((phone, force_sms))
            return SimpleNamespace(phone_hash="PH", type=SentCodeTypeSms())

    cfg = _cfg(phone="+8613800000000", sendcode_force_sms=True)
    fake = SmsClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    with caplog.at_level("INFO", logger="bridge"):
        asyncio.run(bridge.do_send_code(cfg))
    assert fake.code_requests == [("+8613800000000", True)]
    assert "短信" in caplog.text


def test_do_login_non_interactive(monkeypatch, capsys):
    cfg = _cfg(phone="+861", login_code="12345", phone_hash="PH")
    fake = FakeLoginClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    asyncio.run(bridge.do_login(cfg))
    assert fake.sign_ins == [{"phone": "+861", "code": "12345",
                              "phone_hash": "PH"}]
    out = capsys.readouterr().out
    assert "LOGIN OK" in out
    assert "TELETHON_SESSION=SESSIONSTRING" in out


def test_do_login_twofa(monkeypatch, capsys):
    cfg = _cfg(phone="+861", login_code="12345", phone_hash="PH",
               twofa_password="pw")
    fake = FakeLoginClient(twofa=True)
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    asyncio.run(bridge.do_login(cfg))
    assert fake.sign_ins[-1] == {"password": "pw"}


def test_do_login_twofa_missing_password(monkeypatch):
    cfg = _cfg(phone="+861", login_code="12345", phone_hash="PH")
    fake = FakeLoginClient(twofa=True)
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    with pytest.raises(RuntimeError):
        asyncio.run(bridge.do_login(cfg))


def test_do_login_interactive_fallback(monkeypatch, capsys):
    cfg = _cfg(phone="+861", login_code="")
    fake = FakeLoginClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    asyncio.run(bridge.do_login(cfg))
    assert fake.started is True
    assert "LOGIN OK" in capsys.readouterr().out


def test_login_finalize_no_user(monkeypatch):
    cfg = _cfg()
    fake = FakeLoginClient(no_user=True)
    with pytest.raises(RuntimeError):
        asyncio.run(bridge._login_finalize(fake, cfg))


# --------------------------------------------------------------------------- #
# do_check / do_send
# --------------------------------------------------------------------------- #
def test_do_check_dry_run(monkeypatch):
    cfg = _cfg(dry_run=True)
    monkeypatch.setattr(bridge, "PansouClient", FakePansouFactory)
    asyncio.run(bridge.do_check(cfg))
    assert isinstance(FakePansouFactory.last, FakePansouFactory)


def test_do_check_with_telegram(monkeypatch):
    cfg = _cfg()
    monkeypatch.setattr(bridge, "PansouClient", FakePansouFactory)
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    asyncio.run(bridge.do_check(cfg))
    assert fake.connected is True


def test_do_check_unauthorized(monkeypatch):
    cfg = _cfg()
    monkeypatch.setattr(bridge, "PansouClient", FakePansouFactory)
    monkeypatch.setattr(bridge, "make_client",
                        lambda cfg: FakeClient(authorized=False))
    with pytest.raises(RuntimeError):
        asyncio.run(bridge.do_check(cfg))


def test_do_check_pansou_error(monkeypatch):
    class Broken(FakePansouFactory):
        def health(self):
            raise RuntimeError("pansou down")

    cfg = _cfg()
    monkeypatch.setattr(bridge, "PansouClient", Broken)
    with pytest.raises(RuntimeError):
        asyncio.run(bridge.do_check(cfg))


def test_do_send_dry_run(tmp_path, capsys):
    cfg = _cfg(dry_run=True)
    store = _store(tmp_path)
    try:
        asyncio.run(bridge.do_send(cfg, store, "https://pan.baidu.com/s/1"))
        assert "sent: https://pan.baidu.com/s/1" in capsys.readouterr().out
    finally:
        store.close()


def test_do_send_real_and_skipped(monkeypatch, tmp_path, capsys):
    cfg = _cfg()
    store = _store(tmp_path)
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    try:
        asyncio.run(bridge.do_send(cfg, store, "https://pan.baidu.com/s/1"))
        assert "sent:" in capsys.readouterr().out
        asyncio.run(bridge.do_send(cfg, store, "https://pan.baidu.com/s/1"))
        assert "skipped" in capsys.readouterr().out
        assert fake.disconnected == 2
    finally:
        store.close()


def test_do_send_failure_raises(monkeypatch, tmp_path):
    cfg = _cfg()
    store = _store(tmp_path)
    fake = FakeClient(fail_substr="1")
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    try:
        with pytest.raises(RuntimeError):
            asyncio.run(bridge.do_send(cfg, store, "https://pan.baidu.com/s/1"))
    finally:
        store.close()


def test_do_send_missing_chat(tmp_path):
    cfg = _cfg(target_chat="")
    store = _store(tmp_path)
    try:
        with pytest.raises(ValueError):
            asyncio.run(bridge.do_send(cfg, store, "https://pan.baidu.com/s/1"))
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# run() dispatch
# --------------------------------------------------------------------------- #
def test_run_dispatch(monkeypatch, tmp_path, capsys):
    cfg = _cfg()
    cfg.db_path = str(tmp_path / "bridge.db")
    calls: list[Any] = []

    async def fake_login(cfg):
        calls.append("login")

    async def fake_sendcode(cfg):
        calls.append("sendcode")

    async def fake_check(cfg):
        calls.append("check")

    async def fake_status(cfg):
        calls.append("status")

    async def fake_send(cfg, store, url, password=""):
        calls.append(("send", url, password))

    async def fake_round(cfg, store, keywords):
        calls.append(("round", tuple(keywords)))
        return {"sent": 0, "skipped": 0, "failed": 0, "searched": 0}

    async def fake_daemon(cfg, store):
        calls.append("daemon")

    monkeypatch.setattr(bridge, "do_login", fake_login)
    monkeypatch.setattr(bridge, "do_send_code", fake_sendcode)
    monkeypatch.setattr(bridge, "do_check", fake_check)
    monkeypatch.setattr(bridge, "do_status", fake_status)
    monkeypatch.setattr(bridge, "do_send", fake_send)
    monkeypatch.setattr(bridge, "run_round", fake_round)
    monkeypatch.setattr(bridge, "daemon", fake_daemon)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    cfg._links_by_kw = {"k1": _links("u1")}

    asyncio.run(bridge.run(cfg, "login"))
    asyncio.run(bridge.run(cfg, "sendcode"))
    asyncio.run(bridge.run(cfg, "check"))
    asyncio.run(bridge.run(cfg, "status"))
    asyncio.run(bridge.run(cfg, "send", ["u1", "pw"]))
    asyncio.run(bridge.run(cfg, "once"))
    asyncio.run(bridge.run(cfg, "daemon"))
    asyncio.run(bridge.run(cfg, "search"))
    assert "u1" in capsys.readouterr().out
    assert calls == [
        "login", "sendcode", "check", "status", ("send", "u1", "pw"),
        ("round", ("k1",)), "daemon",
    ]


def test_run_ping_and_errors(monkeypatch, tmp_path):
    cfg = _cfg()
    cfg.db_path = str(tmp_path / "bridge.db")
    store = bridge.DedupStore(cfg.db_path)
    store.close()
    asyncio.run(bridge.run(cfg, "ping"))
    cfg.keywords = []
    with pytest.raises(ValueError):
        asyncio.run(bridge.run(cfg, "once"))
    with pytest.raises(ValueError):
        asyncio.run(bridge.run(cfg, "send", []))


# --------------------------------------------------------------------------- #
# logging + main
# --------------------------------------------------------------------------- #
def test_json_formatter():
    fmt = bridge._JsonFormatter()
    rec = logging.LogRecord("bridge", logging.INFO, __file__, 1,
                            "hello %s", ("x",), None)
    data = json.loads(fmt.format(rec))
    assert data["msg"] == "hello x" and data["level"] == "INFO"
    try:
        raise ValueError("boom")
    except ValueError:
        rec.exc_info = sys.exc_info()
    assert "ValueError" in json.loads(fmt.format(rec))["exc"]


def test_setup_logging_formats():
    root = logging.getLogger()
    old = root.handlers[:]
    try:
        bridge._setup_logging(bridge.Config(log_format="json"))
        assert isinstance(root.handlers[0].formatter, bridge._JsonFormatter)
        bridge._setup_logging(bridge.Config(log_format="text"))
        assert not isinstance(root.handlers[0].formatter, bridge._JsonFormatter)
    finally:
        root.handlers = old


def test_main_success_and_errors(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["bridge.py", "ping"])
    monkeypatch.setattr(bridge, "load_env_file", lambda: None)
    monkeypatch.setattr(bridge, "load_config_file", lambda: None)
    monkeypatch.setattr(bridge, "_setup_logging", lambda cfg: None)

    async def ok_run(cfg, command, extra, show_url=False):
        return None

    monkeypatch.setattr(bridge, "run", ok_run)
    assert bridge.main() == 0

    def bad_env(cls):
        raise ValueError("bad config")

    monkeypatch.setattr(bridge.Config, "from_env", classmethod(bad_env))
    assert bridge.main() == 2

    monkeypatch.setattr(bridge.Config, "from_env",
                        classmethod(lambda cls: bridge.Config()))

    async def runtime_error(cfg, command, extra, show_url=False):
        raise RuntimeError("boom")

    monkeypatch.setattr(bridge, "run", runtime_error)
    assert bridge.main() == 2

    async def interrupted(cfg, command, extra, show_url=False):
        raise KeyboardInterrupt

    monkeypatch.setattr(bridge, "run", interrupted)
    assert bridge.main() == 130


def test_make_client_constructs(tmp_path):
    cfg = bridge.Config(api_id=1, api_hash="x",
                        session_path=str(tmp_path / "s"))
    client = bridge.make_client(cfg)
    assert client is not None


def test_do_status_failed_retry_candidates(tmp_path, capsys):
    cfg = _cfg(ack_failed_retry_hours=24, db_path=str(tmp_path / "bridge.db"))
    store = bridge.DedupStore(cfg.db_path)
    store.mark_sent("u1", "kw", "-100")
    store.mark_failed("u1", "-100")
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    store.conn.execute(
        "UPDATE sent SET last_attempt_at = ? WHERE url = 'u1'", (old,))
    store.close()
    asyncio.run(bridge.do_status(cfg))
    data = json.loads(capsys.readouterr().out)
    assert data["retry_candidates"] == 1
    assert data["failed"][0]["url"] == "***"  # redacted by default
    asyncio.run(bridge.do_status(cfg, show_url=True))
    full = json.loads(capsys.readouterr().out)
    assert full["failed"][0]["url"] == "u1"
