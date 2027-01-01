"""R25 synthetic Telegram Desktop export boundary and legacy citation regression."""

import hashlib
import json
from datetime import UTC, datetime

import pytest

from knowledge_factory.core.source_identity import SourceType, telegram_source, youtube_source
from knowledge_factory.ingest import telegram_export
from knowledge_factory.pipeline.digest import Source


def _message(message_id=7, text="A public test message", **extra):
    return {
        "type": "message",
        "id": message_id,
        "date_unixtime": "1798761600",
        "text": text,
        **extra,
    }


def _channel(messages, **extra):
    return json.dumps(
        {
            "name": "Synthetic channel",
            "type": "public_channel",
            "id": 987654321,
            "messages": messages,
            **extra,
        },
        ensure_ascii=False,
    ).encode()


def _parse(raw, *, verified_public_username="DemoNews", verified_channel_id=987654321):
    return telegram_export.parse_public_channel_export(
        raw,
        verified_public_username=verified_public_username,
        verified_channel_id=verified_channel_id,
    )


@pytest.mark.parametrize("with_alias", [False, True])
def test_export_numeric_id_must_match_the_verified_source_record(with_alias):
    fields = {"username": "DemoNews"} if with_alias else {}
    raw = _channel([_message()], **fields)
    records = _parse(raw, verified_channel_id=987654321)
    assert records[0].identity.stable_key == "telegram:987654321:7"
    with pytest.raises(ValueError, match="verified channel ID"):
        _parse(raw, verified_channel_id=987654322)


def test_public_text_only_round_trip_and_exact_revision():
    raw = _channel(
        [
            _message(
                8,
                [
                    "First line.\n",
                    {"type": "bold", "text": "Visible"},
                    {"type": "text_link", "text": " link", "href": "https://example.invalid/meta"},
                ],
                from_id="PRIVATE_SYNTHETIC_SENDER",
                file="PRIVATE_SYNTHETIC_FILE",
            ),
            {
                "type": "service",
                "id": 5,
                "action": "PRIVATE_SYNTHETIC_SERVICE",
                "text": "must not import",
            },
            _message(7, "Plain Unicode: привет."),
            _message(9, "", photo="PRIVATE_SYNTHETIC_PHOTO"),
        ]
    )
    records = _parse(raw, verified_public_username="@DemoNews")
    assert len(records) == 2
    plain, rich = records
    assert plain.identity.source_type == SourceType.TELEGRAM
    assert plain.identity.stable_key == "telegram:987654321:7"
    assert plain.identity.citation_url == "https://t.me/demonews/7"
    assert plain.text == "Plain Unicode: привет."
    assert plain.published_at == datetime.fromtimestamp(1798761600, tz=UTC)
    assert rich.identity.stable_key == "telegram:987654321:8"
    assert rich.text == "First line.\nVisible link"
    assert rich.revision_sha256 == hashlib.sha256(rich.text.encode()).hexdigest()
    assert "PRIVATE_SYNTHETIC" not in repr(records)
    assert "example.invalid/meta" not in repr(records)


def test_stable_message_key_survives_alias_change_but_not_channel_or_message_change():
    first = telegram_source(987654321, 7, "DemoNews")
    renamed = telegram_source(987654321, 7, "RenamedNews")
    other_channel = telegram_source(987654322, 7, "OtherNews")
    other_message = telegram_source(987654321, 8, "DemoNews")
    assert first.stable_key == renamed.stable_key
    assert first.citation_url != renamed.citation_url
    assert len({first.stable_key, other_channel.stable_key, other_message.stable_key}) == 3


def test_identical_duplicate_is_collapsed_but_conflicting_revision_fails_closed():
    original = _message(13, "Exact public text.")
    records = _parse(
        _channel([original, original]), verified_public_username="DemoNews"
    )
    assert len(records) == 1
    edited = _message(13, "Edited public text.")
    changed = _parse(
        _channel([edited]), verified_public_username="DemoNews"
    )[0]
    assert records[0].identity.stable_key == changed.identity.stable_key
    assert records[0].revision_sha256 != changed.revision_sha256
    with pytest.raises(ValueError, match="conflicting duplicate"):
        _parse(
            _channel([original, edited]), verified_public_username="DemoNews"
        )


@pytest.mark.parametrize(
    "root",
    [
        _channel([], type="private_channel"),
        _channel([], type="personal_chat"),
        _channel([], type="private_supergroup"),
        b'{"chats":{"list":[]}}',
        _channel([], id=True),
        _channel([], id=-1),
        _channel([], username="WrongAlias"),
        b'{"type":"public_channel","id":1,"id":2,"messages":[]}',
        b'{"type":"public_channel","id":NaN,"messages":[]}',
        b"\xff",
    ],
)
def test_wrong_scope_and_malformed_roots_fail_closed(root):
    with pytest.raises(ValueError):
        _parse(root, verified_public_username="DemoNews")


@pytest.mark.parametrize(
    "message",
    [
        _message(True),
        _message(-1),
        _message(3, date_unixtime="not-a-timestamp"),
        _message(3, date_unixtime=True),
        _message(3, text={"secret": "PRIVATE_SYNTHETIC"}),
        _message(3, text=[{"type": "bold", "text": {"secret": "PRIVATE_SYNTHETIC"}}]),
        _message(3, text=[{"text": "visible but no entity type"}]),
        _message(3, text="bad\x00text"),
        {"type": "unexpected", "text": "not a supported record"},
    ],
)
def test_malformed_public_message_fails_without_exposing_raw_record(message):
    with pytest.raises(ValueError) as found:
        _parse(
            _channel([_message(), message]), verified_public_username="DemoNews"
        )
    assert "PRIVATE_SYNTHETIC" not in str(found.value)


@pytest.mark.parametrize(
    "username", ["", "ab", "https://t.me/DemoNews", "Demo/News", "Demo?News", "@@DemoNews"]
)
def test_username_validation(username):
    with pytest.raises(ValueError):
        _parse(_channel([]), verified_public_username=username)


def test_input_limits_reject_instead_of_truncating(monkeypatch):
    raw = _channel([_message()])
    monkeypatch.setattr(telegram_export, "MAX_EXPORT_BYTES", len(raw) - 1)
    with pytest.raises(ValueError, match="export size"):
        _parse(raw, verified_public_username="DemoNews")
    monkeypatch.setattr(telegram_export, "MAX_EXPORT_BYTES", len(raw) * 5)
    monkeypatch.setattr(telegram_export, "MAX_MESSAGES", 1)
    with pytest.raises(ValueError, match="message limit"):
        _parse(
            _channel([_message(1), _message(2)]), verified_public_username="DemoNews"
        )
    monkeypatch.setattr(telegram_export, "MAX_TEXT_BYTES", 3)
    with pytest.raises(ValueError, match="text limit"):
        _parse(
            _channel([_message(1, "long")]), verified_public_username="DemoNews"
        )


def test_youtube_citation_matches_existing_digest_contract():
    identity = youtube_source("abcdefghijk", start_sec=13.9)
    assert identity.source_type == SourceType.YOUTUBE
    assert identity.stable_key == "youtube:abcdefghijk"
    assert identity.citation_url == "https://www.youtube.com/watch?v=abcdefghijk&t=13s"
    untimed_url = youtube_source("abcdefghijk").citation_url
    assert untimed_url == "https://www.youtube.com/watch?v=abcdefghijk"
    legacy = Source("abcdefghijk", "proof", 13.9, 17.0, "verified", 0, "cluster", None, "revision")
    assert legacy.url == identity.citation_url
    assert telegram_source(987654321, 7, "DemoNews").stable_key != identity.stable_key


@pytest.mark.parametrize("start", [-1.0, float("inf"), float("nan"), True])
def test_invalid_youtube_time_is_rejected(start):
    with pytest.raises(ValueError):
        youtube_source("abcdefghijk", start_sec=start)
