"""Knowledge Factory 2.0 — thin I/O layer, Hermes is the brain."""
from __future__ import annotations

import logging
import os
import re
import json
import hashlib
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

# Paths
BASE_DIR = Path(__file__).resolve().parent.parent
OKF_DIR = BASE_DIR / ".hermes" / "okf"
SOURCES_DIR = BASE_DIR / ".hermes" / "sources"
LOGS_DIR = BASE_DIR / ".hermes" / "logs"
CHANNELS_FILE = SOURCES_DIR / "youtube_channels.txt"
RSS_FILE = SOURCES_DIR / "rss_feeds.txt"
STATE_FILE = BASE_DIR / ".hermes" / "state" / "processed_urls.jsonl"
ERROR_LOG = LOGS_DIR / "errors.log"

# Network
PROXY_HTTP = os.getenv("HTTPS_PROXY", "http://127.0.0.1:10809")
PROXY_SOCKS = os.getenv("HTTP_PROXY", "http://127.0.0.1:10809")

# LLM / Hermes Portal
HERMES_PORTAL_URL = os.getenv("HERMES_PORTAL_URL", "https://inference-api.nousresearch.com/v1/chat/completions")
HERMES_AGENT_KEY = ""
MODEL = os.getenv("KF_MODEL", "stepfun/step-3.7-flash:free")

# Account rotation for free Nous Portal plan
_NOUS_KEYS: list[str] = []


def load_nous_keys() -> list[str]:
    global _NOUS_KEYS
    if _NOUS_KEYS:
        return _NOUS_KEYS
    keys: list[str] = []
    env_keys = os.getenv("NOUS_KEYS", "").strip()
    if env_keys:
        keys.extend([k.strip() for k in env_keys.split(",") if k.strip()])
    key_file = Path(__file__).resolve().parent.parent / ".hermes" / "nous_keys.json"
    if key_file.exists():
        try:
            data = json.loads(key_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                keys.extend([k.strip() for k in data if isinstance(k, str) and k.strip()])
            elif isinstance(data, dict):
                for v in data.values():
                    if isinstance(v, str) and v.strip():
                        keys.append(v.strip())
        except Exception:
            pass
    seen: set[str] = set()
    unique: list[str] = []
    for k in keys:
        if k not in seen:
            seen.add(k)
            unique.append(k)
    _NOUS_KEYS = unique
    return _NOUS_KEYS


def next_nous_key(prefix: str = "nous") -> str:
    keys = load_nous_keys()
    if not keys:
        raise RuntimeError(
            "No Nous Portal keys found. Set NOUS_KEYS or create ~/.hermes/nous_keys.json."
        )
    h = hashlib.sha1((prefix + datetime.now(timezone.utc).strftime("%Y%m%d%H")).encode()).hexdigest()
    return keys[int(h, 16) % len(keys)]

# Processing limits
CHUNK_TOKENS = 3000
CHUNK_OVERLAP = 200
MAX_TRANSCRIPT_CHARS = 200000
PRIORITY_TOPIC = os.getenv("CURRENT_PRIORITY", "").strip()

# Topic keywords for fast classification
TOPIC_KEYWORDS: dict[str, list[str]] = {
    "relationships": ["love", "family", "partner", "marriage", "relationship", "dating", "spouse", "romantic", "trust", "empathy", "jealousy", "attachment", "breakup", "intimacy"],
    "social_skills": ["conversation", "charisma", "confidence", "humor", "listening", "boundaries", "small talk", "group", "connection", "influence", "presence", "company", "social gathering", "soul of the company", "stranger", "networking"],
    "hobbies": ["hobby", "craft", "instrument", "painting", "drawing", "sport", "game", "outdoor", "collect", "photography", "music", "creative", "diy", "leisure", "activity", "pastime"],
    "practical_advice": ["habit", "routine", "decision", "money", "time", "productivity", "career", "focus", "discipline", "goal", "sleep", "stress", "mindset", "planning", "tools", "problem solving"],
}
FALLBACK_TOPIC = "general"
STRICT_OFFTOPIC = False
OFFTOPIC_TOPICS = {"finance", "crypto", "stock market", "trading", "social media", "marketing", "news", "politics", "gaming", "entertainment", "celebrity", "memes", "tech reviews", "unboxing", "pranks", "short", "shorts", "tiktok", "reaction"}

PROMPTS = {
    "stacked_summarize": """You are a knowledge extraction assistant. Summarize the following text in the EXACT structure below. Write in English only. Be factual, concise, and preserve key numbers, names, and conclusions.

TEXT:
{text}

OUTPUT STRUCTURE:
## Executive Takeaway
1 paragraph capturing the single most useful idea.

## Source Claims
- bullet claims from the source

## World Knowledge
- broader established context

## Mechanisms
- why it works / underlying mechanisms

## Practical Tools
- actionable techniques

## Action Plan
1. numbered step
2. numbered step
3. numbered step

## Quotes
- short quotes if present, else "None identified."

## Evidence and Uncertainty
- note evidential strength and limits

## Limits
- where this may not apply

## Skeptic review
### Material Issues
- material issues or "No material issue identified."
### Unsupported Claims
- unsupported claims or "No unsupported claims identified."
### Corrections
- corrections or "None needed."
### Verification Questions
- verification questions or "No material verification questions identified."
### Verdict
- short reliability verdict
""",
    "chunk_summarize": """Summarize this excerpt in 3-4 bullets. Preserve key facts, numbers, and names. Write in English only.

TEXT:
{text}
""",
    "translate_to_en": """Translate the text below to English. Output ONLY the English translation. No thinking out loud. No meta-commentary. No notes. No preamble.

TEXT:
{text}

TRANSLATION:
""",
    "classify_and_tag": """You are a topic classifier. Analyze the text below and return ONLY a JSON object with:
- topic: one of relationships, social_skills, hobbies, practical_advice, or general
- tags: array of 3-7 concise English tags
- priority: float 0.0-1.0

CRITICAL RULES:
1. Output ONLY the JSON object. No reasoning, no explanation, no chain-of-thought, no preamble.
2. Do not explain your choice.
3. Do not list options.
4. Do not use markdown code blocks.
5. Start your response with a single {{ and end with a single }}.

TEXT:
{text}

Return JSON only. No other text.
""",
    "batch_classify": """You are a batch topic classifier. Classify each item below into ONE topic: relationships, social_skills, hobbies, practical_advice, or general.
For each item, return: topic, tags (3-7 concise keywords), priority (0.0-1.0 relevance).

Return ONLY a JSON array in the same order as the input items.
Example: [{{"topic": "relationships", "tags": [...], "priority": 0.8}}, ...]

Items:
{items}
""",
    "topic_batch_summarize": """You are a topic curator. Summarize these related notes into a concise knowledge brief.

CRITICAL RULES:
1. OUTPUT MUST BE IN ENGLISH ONLY. If any transcript is in another language, translate it to English as part of the summary.
2. Merge insights across all videos, do not summarize each separately.
3. Keep it concise and actionable.

TOPIC: {topic}

ITEMS:
{items}

Return:
1. Executive Takeaway
2. Common Patterns
3. Practical Tools
4. Action Plan
5. Verification Questions
""",
    "extract_patterns": """You are a research assistant. From the following transcript(s), extract PATTERNS, not summaries.

For each distinct pattern, provide JSON with:
- concept
- type: concept | contradiction | repetition | common_mistake | common_truth
- description
- related_concepts
- relation: supports | contradicts | explains | example_of
- confidence: 0.0-1.0

Return a JSON array only. No markdown. No reasoning. No chain-of-thought. No preamble.

TRANSCRIPTS:
{text}
""",
}


def ensure_dirs() -> None:
    OKF_DIR.mkdir(parents=True, exist_ok=True)
    SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)


def log_error(msg: str) -> None:
    ensure_dirs()
    line = f"{datetime.now(timezone.utc).isoformat()} {msg}\n"
    with open(ERROR_LOG, "a", encoding="utf-8") as f:
        f.write(line)


def url_sha256(url: str) -> str:
    normalized = re.sub(r"https?://(www\.)?", "", url).rstrip("/")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def is_processed(sha: str) -> bool:
    if not STATE_FILE.exists():
        return False
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip().startswith(sha):
                return True
    return False


def mark_processed(sha: str, url: str, topic: str) -> None:
    ensure_dirs()
    with open(STATE_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps({"sha256": sha, "url": url, "topic": topic, "ts": datetime.now(timezone.utc).isoformat()}) + "\n")


def _load_hermes_agent_key() -> str:
    """Load Nous Portal bearer token from Hermes auth state."""
    env_key = os.getenv("HERMES_AGENT_KEY", "").strip()
    if env_key:
        return env_key
    auth_path = Path.home() / ".hermes" / "auth.json"
    if auth_path.exists():
        try:
            data = json.loads(auth_path.read_text(encoding="utf-8"))
            providers = data.get("providers", {})
            nous = providers.get("nous", {})
            key = ""
            for field in ("agent_key", "access_token"):
                candidate = nous.get(field, "").strip()
                if candidate:
                    key = candidate
                    break
            return key
        except Exception:
            pass
    return ""


def call_llm(prompt: str, temperature: float = 0.3, max_tokens: int = 1200, account_key: str = "") -> str:
    """Call Nous Portal / OpenAI-compatible endpoint using Hermes stored credentials or rotated Nous keys."""
    api_key = account_key or _load_hermes_agent_key()
    if not api_key:
        raise RuntimeError(
            "Nous Portal token not found. Run 'hermes auth add nous', set HERMES_AGENT_KEY, or configure NOUS_KEYS."
        )
    import requests as req

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    proxies = {"http": PROXY_HTTP, "https": PROXY_HTTP} if PROXY_HTTP else None
    resp = req.post(HERMES_PORTAL_URL, headers=headers, json=payload, timeout=60, proxies=proxies)
    resp.raise_for_status()
    data = resp.json()
    message = data["choices"][0]["message"]
    content = message.get("content")
    if not content:
        content = message.get("reasoning", "").strip()
    return content.strip()


def chunked_summarize(text: str, topic_hint: str = FALLBACK_TOPIC, account_key: str = "") -> str:
    """Stack-based summarization: chunk -> chunk summaries -> final summary."""
    if len(text) <= CHUNK_TOKENS * 4:
        prompt = PROMPTS["stacked_summarize"].format(text=text[: MAX_TRANSCRIPT_CHARS])
        return call_llm(prompt, account_key=account_key)

    # Split into overlapping chunks
    chunks = []
    start = 0
    while start < len(text):
        end = start + CHUNK_TOKENS * 4
        chunk = text[start:end]
        chunks.append(chunk)
        start = end - CHUNK_OVERLAP * 4
        if start >= len(text):
            break

    # Summarize each chunk
    chunk_summaries = []
    for chunk in chunks:
        if not chunk.strip():
            continue
        prompt = PROMPTS["chunk_summarize"].format(text=chunk[: MAX_TRANSCRIPT_CHARS // max(len(chunks), 1)])
        try:
            s = call_llm(prompt, temperature=0.2, max_tokens=600, account_key=account_key)
            chunk_summaries.append(s)
        except Exception:
            continue

    if not chunk_summaries:
        return ""

    # Final synthesis
    combined = "\n\n".join(chunk_summaries)
    prompt = PROMPTS["stacked_summarize"].format(text=combined)
    return call_llm(prompt, account_key=account_key)


def classify_and_tag(text: str, account_key: str = "") -> tuple[str, list[str], float]:
    """Returns (topic, tags, priority)."""
    topics_list = ", ".join(sorted(TOPIC_KEYWORDS.keys()))
    prompt = PROMPTS["classify_and_tag"].format(
        topics=topics_list,
        priority_topic=PRIORITY_TOPIC or "none",
        text=text[:15000],
    )
    raw = call_llm(prompt, temperature=0.1, max_tokens=400, account_key=account_key)
    logger.debug("classify_and_tag raw response FULL: %r", raw)
    logger.debug("classify_and_tag raw response first 500: %r", raw[:500])

    # Try to extract JSON
    topic = FALLBACK_TOPIC
    tags: list[str] = []
    priority = 0.5

    try:
        # Find JSON in response
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if not m:
            raise ValueError("no JSON object found in classify_and_tag response")
        obj = json.loads(m.group(0))
        topic = obj.get("topic", FALLBACK_TOPIC)
        if topic not in TOPIC_KEYWORDS and topic != FALLBACK_TOPIC:
            topic = FALLBACK_TOPIC
        tags = obj.get("tags", [])
        if not isinstance(tags, list):
            tags = [str(tags)]
        priority = float(obj.get("priority", 0.5))
        priority = max(0.0, min(1.0, priority))
        if topic == FALLBACK_TOPIC and tags:
            candidate = str(tags[0]).lower().strip()
            candidate = re.sub(r"\s+", "_", candidate)
            for t, kws in TOPIC_KEYWORDS.items():
                for kw in kws:
                    if candidate == kw.lower().strip() or kw.lower().strip() in candidate or candidate in kw.lower().strip():
                        topic = t
                        break
    except Exception:
        # Fallback: keyword matching
        low = text.lower()
        scores = {t: sum(1 for kw in kws if kw in low) for t, kws in TOPIC_KEYWORDS.items()}
        topic = max(scores, key=scores.get) if any(scores.values()) else FALLBACK_TOPIC
        tags = [topic] if topic != FALLBACK_TOPIC else []

    # Skip genuinely off-topic content instead of dumping into general
    if not topic or topic.strip() == "":
        topic = FALLBACK_TOPIC

    # Boost priority if matches CURRENT_PRIORITY
    if PRIORITY_TOPIC and topic == PRIORITY_TOPIC:
        priority = max(priority, 0.8)

    return topic, tags, priority


def save_note(topic: str, title: str, url: str, summary: str, tags: list[str], priority: float, sha256: str) -> Path:
    ensure_dirs()
    topic_dir = OKF_DIR / topic
    topic_dir.mkdir(parents=True, exist_ok=True)
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    safe_title = re.sub(r"[^a-zA-Z0-9_-]", "_", title)[:80]
    fname = f"{date_str}_{sha256}_{safe_title}.md"
    path = topic_dir / fname

    frontmatter = f"""---
title: "{title}"
source_url: '{url}'
source_type: youtube
source_mode: subscribed_channel
channel_name: ''
channel_id: ''
published_at: ''
processed_at: '{datetime.now(timezone.utc).isoformat()}'
date: {date_str}
topic: {topic}
subtopic: ''
priority: {priority}
confidence: medium
review_required: false
status: completed
tags: {json.dumps(tags)}
source: {url}
transcript_path: ''
---

# {title}

{summary}

## Похожие заметки
- [[EXAMPLE]]

## Источник
- Видео: {url}
"""
    path.write_text(frontmatter, encoding="utf-8")
    return path


def notify_telegram(text: str) -> None:
    """Send Telegram notification via Hermes gateway if available."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    try:
        import requests as req
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {"chat_id": chat, "text": text, "parse_mode": "Markdown"}
        req.post(url, json=payload, timeout=10)
    except Exception:
        pass
