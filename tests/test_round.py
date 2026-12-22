import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pansou_bridge as bridge


class FakeClient:
    def __init__(self, fail_substr=None):
        self.sent = []
        self.fail_substr = fail_substr

    async def connect(self):
        return None

    async def is_user_authorized(self):
        return True

    async def get_entity(self, chat):
        return object()

    async def send_message(self, chat, text):
        if self.fail_substr and self.fail_substr in text:
            raise RuntimeError("send boom")
        self.sent.append((chat, text))

    async def disconnect(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakePansou:
    def __init__(self, cfg):
        self.cfg = cfg

    def search(self, keyword):
        return getattr(self.cfg, "_links_by_kw", {}).get(keyword, [])


def _cfg(**kw):
    base: dict[str, Any] = dict(
        keywords=["k1"],
        max_per_run=10,
        send_interval=0,
        target_chat="-100",
        api_id=1,
        api_hash="x",
    )
    base.update(kw)
    return bridge.Config(**base)


def _store(tmp_path):
    return bridge.DedupStore(str(tmp_path / "bridge.db"))


def _links(*urls):
    return [{"url": u, "password": "", "type": "baidu", "note": ""} for u in urls]


def test_round_sends_and_dedupes(monkeypatch, tmp_path):
    cfg = _cfg()
    cfg._links_by_kw = {"k1": _links("u1", "u2", "u3")}
    store = _store(tmp_path)
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert stats["sent"] == 3
        assert stats["failed"] == 0
        assert [t for _, t in fake.sent] == [
            "/mirror u1", "/mirror u2", "/mirror u3"]

        # second round: everything already sent
        stats2 = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert stats2["sent"] == 0
        assert stats2["skipped"] == 3
    finally:
        store.close()


def test_round_budget_is_shared_across_keywords(monkeypatch, tmp_path):
    cfg = _cfg(keywords=["k1", "k2"], max_per_run=3)
    cfg._links_by_kw = {"k1": _links("a1", "a2"), "k2": _links("b1", "b2")}
    store = _store(tmp_path)
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1", "k2"]))
        assert stats["sent"] == 3
        assert len(fake.sent) == 3
    finally:
        store.close()


def test_round_failed_send_not_marked(monkeypatch, tmp_path):
    cfg = _cfg()
    cfg._links_by_kw = {"k1": _links("u1", "bad", "u3")}
    store = _store(tmp_path)
    fake = FakeClient(fail_substr="bad")
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert {k: stats[k] for k in ("sent", "skipped", "failed", "searched")} == {
            "sent": 2, "skipped": 0, "failed": 1, "searched": 3}
        # failed link is not recorded, so the next round retries it
        assert store.should_skip("bad", 3, 0) == (False, "")
    finally:
        store.close()


def test_dry_run_never_touches_telegram(monkeypatch, tmp_path):
    cfg = _cfg(dry_run=True)
    cfg._links_by_kw = {"k1": _links("u1", "u2")}
    store = _store(tmp_path)
    monkeypatch.setattr(
        bridge, "make_client",
        lambda cfg: (_ for _ in ()).throw(AssertionError("must not connect")),
    )
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert stats["sent"] == 2
        assert store.count() == 0  # dry-run does not write the dedup store
    finally:
        store.close()


def test_round_retry_after_window(monkeypatch, tmp_path):
    cfg = _cfg(pending_retry_hours=24, max_attempts=3)
    cfg._links_by_kw = {"k1": _links("u1")}
    store = _store(tmp_path)
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        # fresh: skipped
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert stats["sent"] == 0 and stats["skipped"] == 1

        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        store.conn.execute(
            "UPDATE sent SET last_attempt_at = ? WHERE url = 'u1'", (old,))
        store.conn.commit()
        stats = asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert stats["sent"] == 1
        assert len(fake.sent) == 2
    finally:
        store.close()


def test_round_uses_command_template(monkeypatch, tmp_path):
    cfg = _cfg(bot_command_template="/mirror {url} {password}")
    cfg._links_by_kw = {
        "k1": [{"url": "u1", "password": "abcd", "type": "baidu", "note": ""}],
    }
    store = _store(tmp_path)
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    monkeypatch.setattr(bridge, "PansouClient", FakePansou)
    try:
        asyncio.run(bridge.run_round(cfg, store, ["k1"]))
        assert fake.sent[0][1] == "/mirror u1 abcd"
    finally:
        store.close()


def test_send_alert(monkeypatch):
    cfg = _cfg()
    fake = FakeClient()
    monkeypatch.setattr(bridge, "make_client", lambda cfg: fake)
    asyncio.run(bridge.send_alert(cfg, "hello"))
    assert fake.sent == [("-100", "hello")]


def test_send_alert_never_raises(monkeypatch):
    cfg = _cfg()
    monkeypatch.setattr(
        bridge, "make_client",
        lambda cfg: (_ for _ in ()).throw(RuntimeError("no network")),
    )
    asyncio.run(bridge.send_alert(cfg, "hello"))  # must not raise
