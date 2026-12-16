"""Сбор RSS фидов."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

from ..core import storage as _storage
from ..core.config import AppSettings, get_settings

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RssItem:
    url: str
    title: str
    text: str
    published_at: datetime | None = None
    source: str = ""


def _coerce_dt(entry: object) -> datetime | None:
    try:
        struct = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
        if struct:
            import time as _time

            return datetime.fromtimestamp(_time.mktime(struct), tz=UTC)
    except Exception:
        pass
    raw = getattr(entry, "published", None) or getattr(entry, "updated", None)
    if isinstance(raw, str):
        try:
            from email.utils import parsedate_to_datetime

            return parsedate_to_datetime(raw).astimezone(UTC)
        except Exception:
            return None
    return None


def fetch_rss_items(
    feed_url: str, max_items: int, settings: AppSettings | None = None
) -> list[RssItem]:
    settings = settings or get_settings()
    try:
        import feedparser
    except Exception as e:
        logger.warning("feedparser не установлен: %s", e)
        return []
    try:
        import httpx

        proxy = settings.https_proxy if feed_url.startswith("https:") else settings.http_proxy
        with httpx.Client(proxy=proxy or None, follow_redirects=True, timeout=30) as client:
            response = client.get(feed_url, headers={"User-Agent": "KnowledgeFactory/1.0"})
            response.raise_for_status()
        feed = feedparser.parse(response.content)
    except Exception as e:
        logger.error("RSS fetch failed %s: %s", feed_url, e)
        return []
    items: list[RssItem] = []
    for entry in feed.entries[:max_items]:
        url = str(getattr(entry, "link", "") or "").strip()
        if not url:
            continue
        title = str(getattr(entry, "title", "Untitled") or "Untitled").strip()
        summary = (
            str(getattr(entry, "summary", "") or "")
            or str(getattr(entry, "description", "") or "")
            or str(getattr(entry, "content", [""]) or "")
        )
        items.append(
            RssItem(
                url=url,
                title=title,
                text=summary,
                published_at=_coerce_dt(entry),
                source=feed_url,
            )
        )
    logger.info("RSS %s: %d элементов", feed_url, len(items))
    return items


def iter_rss_items(settings: AppSettings | None = None) -> Iterator[RssItem]:
    settings = settings or get_settings()
    src = settings.load_sources_yaml()
    feeds = list(src.rss_feeds or [])
    if not feeds:
        return
    max_items = max(1, int(settings.processing.max_videos_per_channel or 5))
    processed_shas = _storage.load_processed()
    for feed in feeds:
        for item in fetch_rss_items(feed, max_items, settings):
            sha = _storage.url_sha256(item.url)
            if sha in processed_shas:
                continue
            yield item


__all__ = ["RssItem", "fetch_rss_items", "iter_rss_items"]
