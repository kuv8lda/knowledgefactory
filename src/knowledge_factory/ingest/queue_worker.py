"""Inventory collection and finite, fenced fetch steps for the SQLite worker."""

from __future__ import annotations

import hashlib
import sys
from dataclasses import asdict
from itertools import chain
from typing import TYPE_CHECKING

from ..core.sqlite_store import Claim, LostLeaseError, SQLiteStore
from .youtube import VideoCandidate, VideoMetadata

if TYPE_CHECKING:
    from ..core.config import AppSettings


def collect_queue_sources(settings: AppSettings, queue: SQLiteStore, window: int | None) -> bool:
    from .manifest import channel_fingerprint, scan_channel_inventory
    from .youtube import iter_manual_videos

    for candidate in iter_manual_videos(settings):
        queue.enqueue(candidate.video_id, channel=candidate.source_channel)
    channels = settings.load_sources_yaml().youtube_channels
    healthy = True
    for channel in channels[: settings.processing.max_channels_per_run]:
        with scan_channel_inventory(
            channel, queue.path.parent / "channel-scans", window_size=window
        ) as scan:
            if scan.is_complete:
                ids = iter(scan.video_ids)
                first_id = next(ids, None)
                queue.checkpoint_channel_scan(
                    channel,
                    channel_fingerprint(channel),
                    chain(() if first_id is None else (first_id,), ids),
                    complete=True,
                    cursor=first_id,
                )
            else:
                for video_id in scan.video_ids:
                    queue.enqueue(video_id, channel=channel)
            if scan.error:
                print("[SCAN incomplete] inventory returned an error", file=sys.stderr)
                healthy = False
    return healthy


def fetch_queue_step(
    settings: AppSettings, queue: SQLiteStore, claim: Claim
) -> tuple[VideoCandidate, VideoMetadata, str] | None:
    from .youtube import fetch_cued_transcript, get_video_metadata

    item = queue.get(claim.video_id)
    if item is None:
        raise LostLeaseError("claimed video is missing")
    candidate = VideoCandidate(
        item["url"],
        claim.video_id,
        "channel" if item["source_channel"] else "manual",
        item["source_channel"],
    )
    try:
        metadata = get_video_metadata(candidate.url, settings)
        if metadata is None:
            raise RuntimeError("video metadata unavailable")
        fetched = fetch_cued_transcript(candidate.url, settings)
    except Exception as error:
        queue.retry(claim, "unknown", error_class=getattr(error, "error_class", "unknown"))
        return None

    payload = {
        "transcript_status": fetched.status,
        "error_class": fetched.error_class,
        "partial_success": fetched.partial_success,
        "transcript_sha256": hashlib.sha256(fetched.raw.encode("utf-8")).hexdigest(),
        "raw_subtitles": fetched.raw,
        "subtitle_format": fetched.format,
        "metadata": {
            **asdict(metadata),
            "published_at": metadata.published_at.isoformat() if metadata.published_at else None,
        },
    }
    queue.checkpoint_fetch(claim, payload, [asdict(cue) for cue in fetched.cues])
    return candidate, metadata, fetched.status
