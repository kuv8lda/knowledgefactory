"""Stable provider-specific source keys and citation URLs (no network access)."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import StrEnum


class SourceType(StrEnum):
    YOUTUBE = "youtube"
    TELEGRAM = "telegram"


@dataclass(frozen=True)
class SourceIdentity:
    source_type: SourceType
    provider_id: str
    citation_url: str

    @property
    def stable_key(self) -> str:
        # Citation aliases and time offsets are not part of the source identity.
        return f"{self.source_type.value}:{self.provider_id}"


_YOUTUBE_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
_PUBLIC_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{4,31}\Z")


def youtube_source(video_id: str, *, start_sec: float | None = None) -> SourceIdentity:
    if not isinstance(video_id, str) or _YOUTUBE_ID.fullmatch(video_id) is None:
        raise ValueError("invalid YouTube video ID")
    url = f"https://www.youtube.com/watch?v={video_id}"
    if start_sec is not None:
        if (
            type(start_sec) not in (int, float)
            or (isinstance(start_sec, float) and not math.isfinite(start_sec))
            or not 0 <= start_sec <= 2**63 - 1
        ):
            raise ValueError("invalid YouTube citation time")
        url += f"&t={int(start_sec)}s"
    return SourceIdentity(SourceType.YOUTUBE, video_id, url)


def positive_provider_id(value: object) -> int:
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        raise ValueError("invalid positive provider ID")
    return value


def public_username(value: str) -> str:
    """Conservative ordinary public username subset, not a network verification."""
    if not isinstance(value, str):
        raise ValueError("invalid Telegram public username")
    username = value.removeprefix("@")
    if _PUBLIC_USERNAME.fullmatch(username) is None:
        raise ValueError("invalid Telegram public username")
    return username.lower()


def telegram_source(
    channel_id: int, message_id: int, verified_public_username: str
) -> SourceIdentity:
    channel = positive_provider_id(channel_id)
    message = positive_provider_id(message_id)
    username = public_username(verified_public_username)
    return SourceIdentity(
        SourceType.TELEGRAM, f"{channel}:{message}", f"https://t.me/{username}/{message}"
    )
