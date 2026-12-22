import asyncio
import json

import pytest

import pansou_bridge as bridge


def test_ping_ok(tmp_path, capsys):
    cfg = bridge.Config(db_path=str(tmp_path / "bridge.db"))
    store = bridge.DedupStore(cfg.db_path)
    store.close()
    bridge.do_ping(cfg)
    assert capsys.readouterr().out.strip() == "PONG"


def test_ping_missing_db(tmp_path):
    cfg = bridge.Config(db_path=str(tmp_path / "nope.db"))
    with pytest.raises(RuntimeError):
        bridge.do_ping(cfg)


def test_status_output(tmp_path, capsys):
    cfg = bridge.Config(db_path=str(tmp_path / "bridge.db"),
                        pending_retry_hours=24)
    store = bridge.DedupStore(cfg.db_path)
    store.mark_sent("u1", "kw", "-100", max_attempts=3, retry_enabled=True)
    store.close()
    asyncio.run(bridge.do_status(cfg))
    data = json.loads(capsys.readouterr().out)
    assert data["total"] == 1
    assert data["by_status"] == {"pending": 1}
    assert data["db_bytes"] > 0
    assert data["retry_candidates"] == 0


def test_cli_help_lists_all_commands():
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    r = subprocess.run([sys.executable, str(root / "bridge.py"), "--help"],
                       capture_output=True, text=True, cwd=str(root))
    assert r.returncode == 0
    for cmd in ("sendcode", "login", "check", "search", "once", "daemon",
                "status", "ping"):
        assert cmd in r.stdout
