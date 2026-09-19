#!/usr/bin/env python3
"""Knowledge Factory 2.0 — autonomous daily cycle orchestration."""
from __future__ import annotations

import os
import sys
import json
import logging
from pathlib import Path
from datetime import datetime, timezone
from typing import Any

# Local config
import sys as _sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from knowledge_factory import (
    OKF_DIR, SOURCES_DIR, LOGS_DIR, CHANNELS_FILE, RSS_FILE, STATE_FILE, ERROR_LOG,
    PROXY_HTTP, PROXY_SOCKS, CHUNK_TOKENS, MAX_TRANSCRIPT_CHARS, PRIORITY_TOPIC, MODEL,
    url_sha256, is_processed, mark_processed, save_note, notify_telegram,
    call_llm, chunked_summarize, classify_and_tag, log_error, ensure_dirs,
    process_video_url, process_rss_item, fetch_channel_videos, fetch_rss_items,
    _extract_video_id, _get_title, fetch_subtitles, fetch_transcript, _english_char_ratio,
)
from accounts import load_nous_keys, next_nous_key

logger = logging.getLogger("autonomous_cycle")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


# --- Weekly internet search ---

def weekly_internet_search() -> None:
    """Search for priority topic content via SearXNG-like approach."""
    if not PRIORITY_TOPIC:
        return
    try:
        searx_url = os.getenv("SEARX_URL", "http://localhost:8888")
        query = f"best materials about {PRIORITY_TOPIC} 2026"
        proxies = {"http": PROXY_HTTP, "https": PROXY_HTTP} if PROXY_HTTP else None
        import requests as req
        resp = req.get(f"{searx_url}/search", params={"q": query, "format": "json"}, proxies=proxies, timeout=20)
        resp.raise_for_status()
        results = resp.json().get("results", [])[:5]
        for r in results:
            url = r.get("url", "")
            if not url:
                continue
            sha = url_sha256(url)
            if is_processed(sha):
                continue
            title = r.get("title", "Search result")
            content = r.get("content", "") or title
            summary = chunked_summarize(content)
            if not summary:
                continue
            topic, tags, priority = classify_and_tag(content + "\n\n" + summary)
            path = save_note(topic if topic else "practical_advice", title, url, summary, tags, priority, sha256=sha)
            mark_processed(sha, url, topic)
            logger.info("Saved search: %s", path)
    except Exception as e:
        log_error(f"Weekly search failed: {e}")


# --- Daily cycle ---

def daily_cycle() -> dict[str, Any]:
    ensure_dirs()
    result = {"processed": 0, "saved": 0, "errors": [], "topics": {}}

    channels: list[str] = []
    if CHANNELS_FILE.exists():
        channels = [l.strip() for l in CHANNELS_FILE.read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]

    max_channels = int(os.getenv("KF_CHANNELS", "10"))
    max_videos = int(os.getenv("KF_VIDEOS", "3"))

    # 1) Collect candidates with extracted text
    candidates = []
    for ch in channels[:max_channels]:
        urls = fetch_channel_videos(ch, max_videos)
        for url in urls:
            sha = url_sha256(url)
            if is_processed(sha):
                continue
            try:
                video_id = _extract_video_id(url)
                title = _get_title(video_id, url)
                text, method = fetch_subtitles(video_id, url)
                if not text:
                    text, method = fetch_transcript(video_id, url)
                if text:
                    candidates.append({
                        "url": url,
                        "video_id": video_id,
                        "sha": sha,
                        "title": title,
                        "text": text,
                        "method": method,
                    })
                else:
                    msg = f"No text extracted for {url}"
                    log_error(msg)
                    result["errors"].append(msg)
            except Exception as e:
                msg = f"Candidate failed {url}: {e}"
                log_error(msg)
                result["errors"].append(msg)

    if not candidates:
        notify_telegram("Knowledge Factory: No new knowledge today.")
        logger.info("Cycle complete: %s", json.dumps(result))
        return result

    # 2) Classify all candidates using keyword matching (instant, no LLM calls)
    for item in candidates:
        low = (item["title"] + " " + item["text"][:4000]).lower()
        scores = {t: sum(1 for kw in kws if kw in low) for t, kws in TOPIC_KEYWORDS.items()}
        best_topic = max(scores, key=scores.get) if scores else FALLBACK_TOPIC
        topic = best_topic if scores.get(best_topic, 0) > 0 else FALLBACK_TOPIC
        item["topic"] = topic
        item["tags"] = []
        item["priority"] = 0.5
        logger.info("Classified %s -> topic=%s scores=%s", item["url"][:80], topic, scores)
        if PRIORITY_TOPIC and PRIORITY_TOPIC.lower() in (item["title"] + " " + item["text"]).lower():
            item["priority"] = max(item["priority"], 0.9)

    # 3) Group by topic
    from collections import defaultdict
    batches = defaultdict(list)
    for item in candidates:
        batches[item["topic"]].append(item)

    # 4) Summarize per topic batch in parallel across Nous accounts
    from concurrent.futures import ThreadPoolExecutor, as_completed

    def summarize_topic_batch(topic: str, items: list[dict], account_key: str) -> tuple[str, list[dict]]:
        def _chunk(items_inner: list[dict]) -> list[str]:
            chunks = []
            buf = ""
            for it in items_inner:
                piece = f"Title: {it['title']}\nURL: {it['url']}\nTranscript:\n{it['text']}\n"
                if len(buf) + len(piece) > MAX_TRANSCRIPT_CHARS and buf:
                    chunks.append(buf)
                    buf = ""
                buf += piece + "\n"
            if buf.strip():
                chunks.append(buf)
            return chunks

        chunks = _chunk(items)
        summaries = []
        for c in chunks:
            s = chunked_summarize(f"Topic: {topic}\n\n{c}", account_key=account_key)
            if s:
                summaries.append(s)
        if not summaries:
            return "", items
        if len(summaries) == 1:
            return summaries[0], items
        merged_prompt = PROMPTS["topic_batch_summarize"].format(topic=topic, items="\n\n".join(summaries))
        return call_llm(merged_prompt, temperature=0.2, max_tokens=1200, account_key=account_key), items

    keys = load_nous_keys()
    topic_list = list(batches.items())

    for idx, (topic, items) in enumerate(topic_list):
        account_key = keys[idx % len(keys)] if keys else ""
        try:
            batch_summary, used_items = summarize_topic_batch(topic, items, account_key)
            if not batch_summary:
                continue
            path = save_note(
                topic=topic,
                title=f"{topic.replace('_', ' ').title()} batch — {len(used_items)} videos",
                url="",
                summary=batch_summary,
                tags=sorted({t for it in used_items for t in it.get("tags", [])})[:10],
                priority=max(it.get("priority", 0.5) for it in used_items),
                sha256=url_sha256("|".join(it["url"] for it in used_items)),
            )
            for it in used_items:
                mark_processed(it["sha"], it["url"], topic)
            result["saved"] += 1
            result["processed"] += len(used_items)
            result["topics"][topic] = result["topics"].get(topic, 0) + len(used_items)
        except Exception as e:
            msg = f"Topic batch failed for {topic}: {e}"
            log_error(msg)
            result["errors"].append(msg)

    # 5) Notify
    if result["errors"]:
        error_summary = "\n".join(result["errors"][:5])
        notify_telegram(f"Knowledge Factory: processed {result['processed']}, saved {result['saved']}.\nFailures:\n{error_summary}")
    elif result["saved"] == 0:
        notify_telegram("Knowledge Factory: No new knowledge today.")
    else:
        top_topics = sorted(result["topics"].items(), key=lambda x: x[1], reverse=True)[:3]
        topic_str = ", ".join(f"{t}:{c}" for t, c in top_topics)
        notify_telegram(f"Knowledge Factory: Processed {result['processed']} items. New summaries: {result['saved']}.\nTopics: {topic_str}")

    logger.info("Cycle complete: %s", json.dumps(result))
    return result


def main() -> int:
    cycle_type = sys.argv[1] if len(sys.argv) > 1 else "cycle"
    if cycle_type == "cycle":
        daily_cycle()
        return 0
    elif cycle_type == "video":
        url = sys.argv[2] if len(sys.argv) > 2 else ""
        if not url:
            logger.error("Usage: %s video <url>", sys.argv[0])
            return 1
        ok = process_video_url(url)
        logger.info("Video processed: %s", ok)
        return 0 if ok else 1
    elif cycle_type == "rss":
        url = sys.argv[2] if len(sys.argv) > 2 else ""
        if not url:
            logger.error("Usage: %s rss <url>", sys.argv[0])
            return 1
        ok = process_rss_item({"url": url, "title": "Manual RSS", "text": ""})
        logger.info("RSS processed: %s", ok)
        return 0 if ok else 1
    else:
        logger.error("Unknown command: %s", cycle_type)
        return 1


if __name__ == "__main__":
    sys.exit(main())
