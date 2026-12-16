from unittest.mock import Mock

import httpx

from knowledge_factory.core.config import AppSettings
from knowledge_factory.publish.telegram import _markdown_to_telegram_html, send_to_telegram


def test_markdown_escapes_and_formats():
    assert _markdown_to_telegram_html("a & **b** *c* `x<y` [a](https://x.test/?a=1&b=2)") == (
        'a &amp; <b>b</b> <i>c</i> <code>x&lt;y</code> <a href="https://x.test/?a=1&amp;b=2">a</a>'
    )


def test_send_retries_429(monkeypatch, tmp_path):
    monkeypatch.setattr("knowledge_factory.core.paths.state_dir", lambda: tmp_path)
    settings = AppSettings(TELEGRAM_BOT_TOKEN="secret", TELEGRAM_CHANNEL_ID="@channel")
    response = httpx.Response(429, request=httpx.Request("POST", "https://example.org"))
    success = httpx.Response(
        200,
        json={"ok": True, "result": {"message_id": 1}},
        request=httpx.Request("POST", "https://example.org"),
    )
    post = Mock(side_effect=[response, success])
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr("knowledge_factory.publish.telegram.time.sleep", lambda _: None)
    assert send_to_telegram("hi", "https://example.org/video", settings)
    assert post.call_count == 2


def test_idempotent(monkeypatch, tmp_path):
    monkeypatch.setattr("knowledge_factory.core.paths.state_dir", lambda: tmp_path)
    post = Mock(return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 42}}))
    monkeypatch.setattr(httpx, "post", post)
    settings = AppSettings(TELEGRAM_BOT_TOKEN="token", TELEGRAM_CHANNEL_ID="channel")
    assert send_to_telegram("hello", "https://example.com/1", settings)
    assert send_to_telegram("hello", "https://example.com/1", settings)
    assert post.call_count == 1


def test_timeout_is_ambiguous(monkeypatch, tmp_path):
    monkeypatch.setattr("knowledge_factory.core.paths.state_dir", lambda: tmp_path)
    post = Mock(side_effect=httpx.ReadTimeout("timeout"))
    monkeypatch.setattr(httpx, "post", post)
    settings = AppSettings(TELEGRAM_BOT_TOKEN="token", TELEGRAM_CHANNEL_ID="channel")
    assert not send_to_telegram("hello", "https://example.com/1", settings)
    assert not send_to_telegram("hello", "https://example.com/1", settings)
    assert post.call_count == 1
    assert "ReadTimeout" in (tmp_path / "telegram_ambiguous.jsonl").read_text()


def test_server_error_retries(monkeypatch, tmp_path):
    monkeypatch.setattr("knowledge_factory.core.paths.state_dir", lambda: tmp_path)
    post = Mock(return_value=httpx.Response(500))
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr("knowledge_factory.publish.telegram.time.sleep", lambda _: None)
    settings = AppSettings(TELEGRAM_BOT_TOKEN="token", TELEGRAM_CHANNEL_ID="channel")
    assert not send_to_telegram("hello", "https://example.com/1", settings)
    assert post.call_count == 4
    assert not (tmp_path / "telegram_ambiguous.jsonl").exists()


def test_mark_sent_cli(monkeypatch, tmp_path):
    import json

    from knowledge_factory.__main__ import main
    from knowledge_factory.core import storage

    monkeypatch.setattr("knowledge_factory.core.paths.state_dir", lambda: tmp_path)
    monkeypatch.setattr("knowledge_factory.core.paths.ensure_all_dirs", lambda: None)
    url = "https://example.com/1"
    (tmp_path / "telegram_ambiguous.jsonl").write_text(
        json.dumps({"url_sha256": storage.url_sha256(url)})
    )
    assert main(["mark-sent", url]) == 0
    assert storage.is_telegram_sent(url)
    assert not storage.load_jsonl(tmp_path / "telegram_ambiguous.jsonl")
