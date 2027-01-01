"""Parse a bounded single-channel Telegram Desktop JSON export without external access.

The caller supplies the numeric channel ID and public username from one
independently verified source record. A local export cannot prove publicity or alias ownership. This
normalizer deliberately does not enqueue records, fetch media, open links,
read other chats, send messages or call any provider.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, NoReturn

from ..core.source_identity import (
    SourceIdentity,
    positive_provider_id,
    public_username,
    telegram_source,
)

MAX_EXPORT_BYTES = 8 * 1024 * 1024
MAX_MESSAGES = 20_000
MAX_TEXT_BYTES = 128 * 1024
_EPOCH = re.compile(r"[0-9]{1,12}\Z")


@dataclass(frozen=True)
class ImportedTelegramMessage:
    identity: SourceIdentity
    published_at: datetime
    text: str
    revision_sha256: str


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate export field")
        result[key] = value
    return result


def _invalid_constant(_: str) -> NoReturn:
    raise ValueError("invalid JSON numeric constant")


def _text(value: object) -> tuple[str, bytes]:
    """Keep only the visible text of the plain or rich-text representation."""
    if isinstance(value, str):
        result = value
    elif isinstance(value, list):
        fragments: list[str] = []
        for part in value:
            if isinstance(part, str):
                fragments.append(part)
            elif (
                isinstance(part, dict)
                and isinstance(part.get("type"), str)
                and part["type"]
                and isinstance(part.get("text"), str)
            ):
                fragments.append(part["text"])
            else:
                raise ValueError("invalid public message text")
        result = "".join(fragments)
    else:
        raise ValueError("invalid public message text")
    if "\x00" in result:
        raise ValueError("invalid public message text")
    try:
        encoded = result.encode("utf-8")
    except UnicodeError:
        raise ValueError("invalid public message text") from None
    if len(encoded) > MAX_TEXT_BYTES:
        raise ValueError("public message text limit exceeded")
    return result, encoded


def _published_at(value: object) -> datetime:
    # Desktop's date field may contain local time without timezone.
    # Require its independent Unix timestamp; do not infer a timezone.
    if type(value) is int:
        seconds = value
    elif isinstance(value, str) and _EPOCH.fullmatch(value) is not None:
        seconds = int(value)
    else:
        raise ValueError("invalid public message timestamp")
    if not 0 <= seconds <= 253402300799:
        raise ValueError("invalid public message timestamp")
    try:
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (ValueError, OverflowError, OSError):
        raise ValueError("invalid public message timestamp") from None


def parse_public_channel_export(
    raw: bytes, *, verified_channel_id: int, verified_public_username: str
) -> tuple[ImportedTelegramMessage, ...]:
    """Normalize one public-channel export or reject it without a partial result.

    Accepted envelope: type=public_channel, positive numeric id, messages[]
    and optional matching username. Both independently verified channel ID and
    username are required because Desktop exports can omit the username. Arbitrary
    whole-account exports (including chats.list), private channels, groups and direct
    chats are not accepted.
    """
    expected_channel_id = positive_provider_id(verified_channel_id)
    username = public_username(verified_public_username)
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_EXPORT_BYTES:
        raise ValueError("Telegram export size is invalid")
    try:
        root = json.loads(
            raw.decode("utf-8-sig"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_invalid_constant,
        )
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError("invalid Telegram export JSON") from None
    if not isinstance(root, dict) or root.get("type") != "public_channel":
        raise ValueError("expected one explicitly public Telegram channel export")
    channel_id = positive_provider_id(root.get("id"))
    if channel_id != expected_channel_id:
        raise ValueError("Telegram export ID differs from the verified channel ID")
    if "username" in root and public_username(root["username"]) != username:
        raise ValueError("Telegram export username differs from the verified alias")
    messages = root.get("messages")
    if not isinstance(messages, list):
        raise ValueError("invalid public channel messages")
    if len(messages) > MAX_MESSAGES:
        raise ValueError("Telegram export message limit exceeded")
    records: dict[int, ImportedTelegramMessage] = {}
    for item in messages:
        if not isinstance(item, dict):
            raise ValueError("invalid public message record")
        if item.get("type") == "service":
            continue
        if item.get("type") != "message":
            raise ValueError("invalid public message record")
        text, encoded = _text(item.get("text", ""))
        if not text.strip():
            # Attachments without public text provide no evidence for this adapter.
            continue
        message_id = positive_provider_id(item.get("id"))
        record = ImportedTelegramMessage(
            identity=telegram_source(channel_id, message_id, username),
            published_at=_published_at(item.get("date_unixtime")),
            text=text,
            revision_sha256=hashlib.sha256(encoded).hexdigest(),
        )
        previous = records.get(message_id)
        if previous is not None and previous != record:
            raise ValueError("conflicting duplicate public message in Telegram export")
        records[message_id] = record
    return tuple(record for _, record in sorted(records.items()))
