"""Telegram Bot API publishing."""

from __future__ import annotations

import html
import logging
import re
import time

import httpx

from ..core import paths, storage
from ..core.config import AppSettings

logger = logging.getLogger(__name__)


def _markdown_to_telegram_html(md: str) -> str:
    """Convert a small, escaped Markdown subset to Telegram HTML."""
    pattern = re.compile(
        r"`([^`\n]+)`|\[([^\]\n]+)\]\((https?://[^\s)]+)\)|\*\*([^*\n]+)\*\*|\*([^*\n]+)\*"
    )
    parts: list[str] = []
    pos = 0
    for match in pattern.finditer(md):
        parts.append(html.escape(md[pos : match.start()]))
        code, label, url, bold, italic = match.groups()
        if code is not None:
            parts.append(f"<code>{html.escape(code)}</code>")
        elif label is not None:
            parts.append(f'<a href="{html.escape(url, quote=True)}">{html.escape(label)}</a>')
        elif bold is not None:
            parts.append(f"<b>{html.escape(bold)}</b>")
        else:
            parts.append(f"<i>{html.escape(italic)}</i>")
        pos = match.end()
    parts.append(html.escape(md[pos:]))
    return "".join(parts)


def send_to_telegram(text: str, url: str, settings: AppSettings) -> bool:
    if storage.is_telegram_sent(url):
        logger.info("Telegram message already sent: %s", url)
        return True
    ambiguous = paths.state_dir() / "telegram_ambiguous.jsonl"
    if any(
        row.get("url_sha256") == storage.url_sha256(url) for row in storage.load_jsonl(ambiguous)
    ):
        logger.warning("Telegram delivery requires manual verification: %s", url)
        return False
    token = settings.telegram_bot_token or settings.telegram.bot_token
    chat = settings.telegram_channel_id or settings.telegram.channel_id
    if not token or not chat:
        logger.warning("Telegram credentials not configured")
        return False

    def uncertain(error: str) -> bool:
        storage.append_jsonl(
            ambiguous,
            {
                "url_sha256": storage.url_sha256(url),
                "url": url,
                "error": error,
                "attempted_at": storage._utcnow_iso(),
            },
        )
        if settings.telegram.admin_chat_id:
            try:
                httpx.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={
                        "chat_id": settings.telegram.admin_chat_id,
                        "text": f"⚠️ Неоднозначная отправка: {url}. Проверьте канал вручную.",
                    },
                    timeout=10,
                )
            except httpx.RequestError:
                logger.warning("Telegram admin alert failed")
        return False

    for attempt in range(4):
        try:
            response = httpx.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat, "text": text, "parse_mode": "HTML"},
                timeout=30,
            )
            if response.status_code == 429 or response.status_code >= 500:
                if attempt < 3:
                    time.sleep(2**attempt)
                    continue
                return False
            if response.status_code != 200:
                return False
            try:
                payload = response.json()
                message_id = payload.get("result", {}).get("message_id")
            except (ValueError, AttributeError):
                return uncertain("Invalid Telegram response")
            if payload.get("ok") and isinstance(message_id, int):
                storage.mark_telegram_sent(url, message_id, str(chat))
                return True
            if payload.get("ok"):
                return uncertain("Missing message_id")
            return False
        except httpx.ConnectError:
            if attempt < 3:
                time.sleep(2**attempt)
                continue
            return False
        except httpx.RequestError as exc:
            return uncertain(type(exc).__name__)
    return False
