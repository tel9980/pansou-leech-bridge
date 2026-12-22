import os

import pytest

import pansou_bridge as bridge


def test_split_and_bool():
    assert bridge._split("a, b ,,c") == ["a", "b", "c"]
    assert bridge._split("") == []
    assert bridge._split(None) == []
    assert bridge._bool("true") is True
    assert bridge._bool("YES") is True
    assert bridge._bool("0") is False
    assert bridge._bool("", default=True) is True


def test_parse_proxy_variants():
    tp, rp = bridge._parse_proxy(None)
    assert tp is None and rp is None

    tp, rp = bridge._parse_proxy("socks5://user:pass@1.2.3.4:1080")
    assert tp == ("socks5", "1.2.3.4", 1080, "user", "pass")
    assert rp == {"http": "socks5://user:pass@1.2.3.4:1080",
                  "https": "socks5://user:pass@1.2.3.4:1080"}

    tp, _ = bridge._parse_proxy("socks5h://1.2.3.4:1080")
    assert tp is not None
    assert tp[0] == "socks5"

    tp, _ = bridge._parse_proxy("http://127.0.0.1")
    assert tp == ("http", "127.0.0.1", 80, None, None)

    with pytest.raises(ValueError):
        bridge._parse_proxy("not-a-url")


def test_load_env_file(tmp_path, monkeypatch):
    env_file = tmp_path / "sample.env"
    env_file.write_text(
        "# comment\n"
        "FOO=bar # inline\n"
        'QUOTED="hello world"\n'
        "SINGLE='abc'\n"
        "EMPTY=\n",
        encoding="utf-8",
    )
    for key in ("FOO", "QUOTED", "SINGLE", "EMPTY"):
        monkeypatch.delenv(key, raising=False)
    bridge.load_env_file(str(env_file))
    assert os.environ["FOO"] == "bar"
    assert os.environ["QUOTED"] == "hello world"
    assert os.environ["SINGLE"] == "abc"
    assert os.environ["EMPTY"] == ""

    monkeypatch.setenv("FOO", "real-env")
    bridge.load_env_file(str(env_file))
    assert os.environ["FOO"] == "real-env"


def test_load_env_file_missing_is_noop(tmp_path):
    bridge.load_env_file(str(tmp_path / "nope.env"))  # must not raise


def test_config_from_env(monkeypatch):
    monkeypatch.setenv("PANSOU_URL", "http://pansou:8888/")
    monkeypatch.setenv("KEYWORDS", "a,b")
    monkeypatch.setenv("MAX_PER_RUN", "5")
    monkeypatch.setenv("SEND_INTERVAL_SEC", "1.5")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("PENDING_RETRY_HOURS", "12")
    monkeypatch.setenv("MAX_ATTEMPTS", "4")
    monkeypatch.setenv("DEDUP_TTL_DAYS", "30")
    monkeypatch.setenv("ALERT_AFTER_FAILED_ROUNDS", "2")
    monkeypatch.setenv("BOT_COMMAND_TEMPLATE", "/mirror {url} {password}")
    cfg = bridge.Config.from_env()
    assert cfg.pansou_url == "http://pansou:8888"
    assert cfg.keywords == ["a", "b"]
    assert cfg.max_per_run == 5
    assert cfg.send_interval == 1.5
    assert cfg.dry_run is True
    assert cfg.pending_retry_hours == 12
    assert cfg.max_attempts == 4
    assert cfg.dedup_ttl_days == 30
    assert cfg.alert_after_failed_rounds == 2
    assert cfg.bot_command_template == "/mirror {url} {password}"


def test_validate_for_send():
    cfg = bridge.Config()
    with pytest.raises(ValueError):
        cfg.validate_for_send()
    cfg = bridge.Config(target_chat="-100", api_id=1, api_hash="x")
    cfg.validate_for_send()  # no raise
    cfg = bridge.Config(target_chat="-100", session_string="s")
    cfg.validate_for_send()


def test_build_command_default_and_template():
    cfg = bridge.Config(bot_command="/mirror")
    link = {"url": "https://pan.baidu.com/s/x", "password": "abcd",
            "type": "baidu", "note": "movie"}
    assert bridge.build_command(cfg, link) == "/mirror https://pan.baidu.com/s/x"

    cfg.bot_command_template = "/mirror {url} {password}"
    assert (bridge.build_command(cfg, link)
            == "/mirror https://pan.baidu.com/s/x abcd")

    cfg.bot_command_template = "/mirror {url} p={password}"
    cfg.bot_command = "/leech"
    assert (bridge.build_command(cfg, link)
            == "/mirror https://pan.baidu.com/s/x p=abcd")

    cfg.bot_command_template = "{command} {url}"
    assert (bridge.build_command(cfg, link)
            == "/leech https://pan.baidu.com/s/x")

    cfg.bot_command_template = "{bogus} {url}"
    with pytest.raises(ValueError):
        bridge.build_command(cfg, link)
