"""CLI entry point: python -m knowledge_factory ... или kf ..."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import UTC
from pathlib import Path
from typing import Any

from . import __version__
from .core import paths as _paths
from .core import storage as _storage
from .core.config import AppSettings

logger: Any = None  # lazy-setup


def _setup_logger_if_needed(settings: AppSettings | None = None) -> None:
    global logger
    from .core.config import get_settings

    settings = settings or get_settings()
    from .utils.logging import setup_logging

    setup_logging(settings=settings)
    import logging as _logging

    logger = _logging.getLogger("knowledge_factory")


def _rich(*, force: bool = False) -> tuple[Any, Any, Any]:
    """Импортируем rich, если доступен."""
    try:
        import rich
        from rich.console import Console
        from rich.table import Table

        return rich, Console(), Table
    except Exception:
        if force:
            raise
        return None, None, None


# ---- CLI commands ----


def _cmd_status(args: argparse.Namespace) -> int:
    _setup_logger_if_needed()
    from .core.config import get_settings

    processed = _storage.load_processed()
    no_sub = _storage.load_no_subtitles()
    learned = _storage.load_learned_tags()
    digests_dir = _paths.digests_dir()
    digest_files = (
        sorted([p for p in digests_dir.glob("*.md") if p.name != "index.md"], reverse=True)
        if digests_dir.exists()
        else []
    )
    trans_count = (
        sum(1 for _ in _paths.transcripts_dir().glob("*.json"))
        if _paths.transcripts_dir().exists()
        else 0
    )
    src = get_settings().load_sources_yaml()
    manual_count = len(get_settings().load_manual_urls())

    _, console, table_class = _rich()
    if console is not None and table_class is not None:
        t = table_class(title="Knowledge Factory status")
        t.add_column("Метрика", style="bold")
        t.add_column("Значение", justify="right")
        t.add_row("Каналов в sources.yaml", str(len(src.youtube_channels or [])))
        t.add_row("Отдельных видео (manual)", str(manual_count))
        t.add_row("RSS фидов", str(len(src.rss_feeds or [])))
        t.add_row("Обработано видео (processed_urls)", str(len(processed)))
        t.add_row("Сохранённых транскриптов", str(trans_count))
        t.add_row("Видео без субтитров", str(len(no_sub)))
        t.add_row("Предложенных новых тегов", str(len(learned)))
        t.add_row("Дайджестов в data/digests/", str(len(digest_files)))
        if digest_files:
            recent = "\n".join(str(p.name) for p in digest_files[:5])
            t.add_row("Последние дайджесты", recent)
        console.print(t)
    else:
        print("status:")
        print(f"  youtube_channels        = {len(src.youtube_channels or [])}")
        print(f"  manual_urls             = {manual_count}")
        print(f"  rss_feeds               = {len(src.rss_feeds or [])}")
        print(f"  processed_urls          = {len(processed)}")
        print(f"  transcripts (saved)     = {trans_count}")
        print(f"  no_subtitles            = {len(no_sub)}")
        print(f"  learned_tags (proposed) = {len(learned)}")
        print(f"  digest files            = {len(digest_files)}")
        for p in digest_files[:5]:
            print(f"    {p.name}")
    return 0


def _cmd_queue_status(args: argparse.Namespace) -> int:
    """Show durable SQLite queue health without exposing transcript payloads."""
    from .core.sqlite_store import SQLiteStore

    db = (
        Path(args.database).expanduser()
        if args.database
        else _paths.get_home(create=False) / "data" / "state" / "queue.sqlite3"
    )
    if not db.is_file():
        print(f"queue database not found: {db}", file=sys.stderr)
        return 2
    try:
        with SQLiteStore(db, read_only=True) as queue:
            summary = queue.status_summary()
    except (sqlite3.Error, ValueError, OSError):
        print("queue database unreadable or incompatible", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    print(f"queue: {db}")
    print(f"total: {summary['total']}")
    print("statuses:")
    for status, count in summary["by_status"].items():
        print(f"  {status}: {count}")
    print(f"retries: {summary['retries']}")
    print(f"active_leases: {summary['active_leases']}")
    print(f"expired_leases: {summary['expired_leases']}")
    for reason, count in summary["skips"].items():
        print(f"skipped {reason}: {count}")
    print(
        f"external_states: {json.dumps(summary['external_states'], ensure_ascii=False, sort_keys=True)}"
    )
    if summary["errors"]:
        print("recent_errors:")
        for error in summary["errors"]:
            print(f"  {error['video_id']} [{error['status']}]: {error['error']}")
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    from .core.config import get_settings

    s = get_settings()
    model = s.model_dump(mode="json")
    for key in ("openrouter_api_key", "telegram_bot_token", "http_proxy", "https_proxy"):
        model[key] = "***" if model[key] else None
    model["telegram"]["bot_token"] = "***" if s.telegram.bot_token else None
    try:
        import yaml

        print(yaml.safe_dump(model, allow_unicode=True, sort_keys=False))
    except Exception:
        print(json.dumps(model, ensure_ascii=False, indent=2))
    return 0


def _cmd_missing(args: argparse.Namespace) -> int:
    _setup_logger_if_needed()
    out = _storage.export_no_subtitles_txt()
    rows = _storage.load_no_subtitles()
    print(f"Экспортировано {len(rows)} URL без субтитров: {out}")
    return 0


def _cmd_import(args: argparse.Namespace) -> int:
    _setup_logger_if_needed()
    from .core.config import get_settings

    _ = get_settings
    path = Path(args.file).expanduser().resolve()
    if not path.exists():
        print(f"Ошибка: файл не найден {path}", file=sys.stderr)
        return 2
    imported = 0
    skipped = 0
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        s = line.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except Exception as e:
            print(f"Строка {lineno}: не JSON — пропуск ({e})", file=sys.stderr)
            skipped += 1
            continue
        url = str(rec.get("url") or "").strip()
        transcript = str(rec.get("transcript") or "").strip()
        if not url or not transcript:
            print(f"Строка {lineno}: пустой url/transcript — пропуск", file=sys.stderr)
            skipped += 1
            continue
        # Извлекаем video_id, достаём метаданные если есть
        from .ingest.youtube import extract_video_id, get_video_metadata

        video_id = extract_video_id(url)
        meta: dict[str, Any] = {"url": url}
        existing = _storage.load_transcript(video_id)
        if existing:
            for k in ("title", "channel_name", "duration_s", "published_at"):
                if existing.get(k) is not None:
                    meta[k] = existing[k]
        if "title" not in meta:
            try:
                md = get_video_metadata(url)
            except Exception:
                md = None
            if md is not None:
                meta["title"] = md.title
                meta["channel_name"] = md.channel_name
                meta["duration_s"] = md.duration_s
                meta["published_at"] = md.published_at.isoformat() if md.published_at else ""
        _storage.save_transcript(
            video_id,
            transcript,
            url=meta["url"],
            title=meta.get("title") or "",
            channel_name=meta.get("channel_name") or "",
            duration_s=int(meta.get("duration_s") or 0),
            published_at=meta.get("published_at") or "",
        )
        _storage.remove_no_subtitle(url)
        processed_before = set(_storage.load_processed())
        if _storage.url_sha256(url) not in processed_before:
            # Транскрипт есть; аннотация идёт отдельно при следующем kf run.
            pass
        imported += 1
    print(f"Импортировано транскриптов: {imported}, пропущено: {skipped}")
    return 0 if skipped == 0 else 1


def _cmd_filter(args: argparse.Namespace) -> int:
    _setup_logger_if_needed()
    from .pipeline.filter import main as filter_main

    rest = args.rest or []
    return filter_main(rest)


def _iter_videos_for_run(
    settings: AppSettings,
    limit: int | None = None,
    *,
    queue: Any = None,
    scan_window: int | None = None,
) -> Any:
    """Yield legacy candidates, or durably complete one queue fetch step at a time."""
    if queue is not None:
        from uuid import uuid4

        from .ingest.queue_worker import collect_queue_sources, fetch_queue_step

        if limit is not None and limit < 0:
            raise ValueError("limit must be nonnegative")
        if limit == 0:
            return
        if scan_window is not None and scan_window <= 0:
            raise ValueError("scan_window must be positive")
        collect_queue_sources(settings, queue, scan_window)
        owner = f"fetch-{uuid4().hex}"
        attempts = 0
        while limit is None or attempts < limit:
            claim = queue.claim(owner, status="pending")
            if claim is None:
                break
            attempts += 1
            result = fetch_queue_step(settings, queue, claim)
            if result is not None:
                yield result
        return

    from .ingest.youtube import (
        dedupe_processed,
        fetch_transcript,
        get_video_metadata,
        iter_all_videos,
    )

    if not isinstance(settings, object):  # type guard only
        pass

    candidates = list(iter_all_videos(settings))
    if limit is not None:
        # Ограничиваем только уникальные ещё не обработанные
        pass
    deduped = dedupe_processed(candidates)
    if limit is not None:
        deduped = deduped[: int(limit)]
    for c in deduped:
        # RSS пока отдельно (в _run_pipeline_full ниже)
        try:
            meta = get_video_metadata(c.url, settings)
        except Exception as e:
            if logger is not None:
                logger.warning("Не удалось получить метаданные для %s: %s", c.url, e)
            meta = None
        if meta is None:
            if logger is not None:
                logger.warning("Метаданные пусты, пропускаем %s", c.url)
            continue
        transcript = ""
        try:
            whisper_failed: list[bool] = []
            whisper_skipped: list[bool] = []
            transcript = fetch_transcript(
                c.url,
                settings,
                whisper_failed=whisper_failed,
                duration_s=meta.duration_s,
                whisper_skipped=whisper_skipped,
            )
            if whisper_skipped:
                yield c, meta, "__whisper_skipped_too_long__"
                continue
            if whisper_failed:
                yield c, meta, None
                continue
        except Exception as e:
            if logger is not None:
                logger.warning("Ошибка транскрипции %s: %s", c.url, e)
        yield c, meta, transcript


def _run_pipeline_full(settings: AppSettings, *, dry_run: bool, limit: int | None = None) -> int:
    """kf run (dry_run=False) или kf test (dry_run=True, read-only stdout)."""
    from .ingest.youtube import VideoWithTranscript
    from .pipeline.publish import (
        DigestEntry,
        annotated_to_digest_entry,
        merge_and_write_digest,
        rebuild_index,
    )
    from .pipeline.tag import AnnotatedVideo, annotate_many

    if not dry_run:
        _setup_logger_if_needed(settings)

    # 1. YouTube (сначала проверяем существующие транскрипты в data/transcripts/*.json)
    pending: list[VideoWithTranscript] = []
    seen_urls = _storage.load_processed()
    no_sub_count = 0
    digest_entries: list[DigestEntry] = []
    from .ingest.youtube import VideoCandidate  # noqa: F401

    for c, meta, transcript in _iter_videos_for_run(settings, limit=limit):
        seen_urls.add(_storage.url_sha256(c.url))
        # Переиспользование существующего транскрипта (kf import или предыдущий прогон)
        existing = None
        try:
            existing = _storage.load_transcript(c.video_id)
        except Exception as e:
            logger and logger.warning("load_transcript ошибка %s: %s", c.video_id, e)
        if existing and str(existing.get("transcript") or "").strip():
            ex_meta = meta
            if existing.get("title"):
                # Предпочитаем метаданные из существующего файла (могут быть точнее после kf import)
                import copy as _copy

                ex_meta = _copy.copy(meta)
                try:
                    ex_meta.title = str(existing.get("title") or meta.title)
                    ex_meta.channel_name = str(existing.get("channel_name") or meta.channel_name)
                    ex_meta.duration_s = (
                        int(existing["duration_s"])
                        if existing.get("duration_s") is not None
                        else meta.duration_s
                    )
                    from datetime import datetime as _dt

                    if existing.get("published_at"):
                        try:
                            s = str(existing["published_at"])
                            if s.endswith("Z"):
                                s = s[:-1] + "+00:00"
                            ex_meta.published_at = _dt.fromisoformat(s).astimezone(UTC)
                        except Exception:
                            pass
                except Exception:
                    pass
            transcript = str(existing["transcript"])
            if logger is not None:
                logger.info("Reuse существующий транскрипт: %s", c.video_id)
            elif dry_run:
                print(f"[REUSE TRANSCRIPT] {c.url}  ({len(transcript)} симв)")
        if not transcript or transcript == "__whisper_skipped_too_long__" or len(transcript) < 60:
            no_sub_count += 1
            reason = (
                "whisper_skipped_too_long"
                if transcript == "__whisper_skipped_too_long__"
                else "whisper_failed"
                if transcript is None
                else "no_subtitles"
                if not transcript
                else "transcript_unavailable"
            )
            if not dry_run:
                _storage.add_no_subtitle(
                    url=c.url,
                    channel=(meta.channel_name or c.source_channel),
                    title=meta.title,
                    reason=reason,
                )
                logger and logger.info("no_subtitles: %s (%s)", c.video_id, reason)
            else:
                print(f"[NO SUB] {c.url}  channel={meta.channel_name!r}  title={meta.title!r}")
            continue
        # Сохраняем транскрипт (только для новых или если нет существующего)
        if not dry_run and not existing:
            _storage.save_transcript(
                c.video_id,
                transcript,
                url=c.url,
                title=meta.title or "",
                channel_name=meta.channel_name or "",
                duration_s=int(meta.duration_s or 0),
                published_at=meta.published_at.isoformat() if meta.published_at else "",
                meta={
                    "source_type": c.source_type,
                    "source_channel": c.source_channel,
                },
            )
        pending.append(
            VideoWithTranscript(
                url=c.url,
                video_id=c.video_id,
                transcript=transcript,
                title=meta.title,
                channel_name=meta.channel_name,
                duration_s=meta.duration_s,
                published_at=meta.published_at,
            )
        )
        if logger is not None:
            logger.info("Транскрипт готов: %s (%d симв)", c.video_id, len(transcript))
        elif dry_run:
            tag = "[TRANSCRIPT OK]" if not existing else "[REUSE TRANSCRIPT]"
            print(f"{tag} {c.url}  ({len(transcript)} симв)  {meta.title}")

    # 2. RSS (если есть)
    from .ingest.rss import iter_rss_items

    rss_enabled = settings.sources.rss_enabled
    if rss_enabled is None:
        rss_enabled = settings.rss.enabled
    for item in iter_rss_items(settings) if rss_enabled else ():
        item_sha = _storage.url_sha256(item.url)
        if item_sha in seen_urls:
            continue
        seen_urls.add(item_sha)
        if limit is not None and len(pending) >= int(limit):
            break
        text = (item.text or item.title or "").strip()
        if len(text) < 60:
            continue
        vid = f"rss_{_storage.url_sha256(item.url)}"
        pending.append(
            VideoWithTranscript(
                url=item.url,
                video_id=vid,
                transcript=text,
                title=item.title,
                channel_name="RSS",
                duration_s=None,
                published_at=item.published_at,
            )
        )

    # 3. Tag + Annotate (1 LLM/video, или для dry_run — mock, если ключа нет)
    topics = settings.load_topics()
    annotated: list[AnnotatedVideo] = []
    if pending:
        need_llm = True
        llm = None
        if dry_run:
            try:
                from .core.llm import LlmClient

                settings.require_openrouter_key()
                llm = LlmClient(settings)
            except Exception as e:
                # dry-run: если нет ключа — не падаем, делаем заглушку
                print(f"[DRY-RUN] LLM недоступен: {e}")
                need_llm = False
                for v in pending:
                    excerpt = (v.transcript or "").replace("\n", " ")[:200].strip()
                    annotated.append(
                        AnnotatedVideo(
                            url=v.url,
                            video_id=v.video_id,
                            title=v.title,
                            channel_name=v.channel_name,
                            duration_s=v.duration_s,
                            published_at=v.published_at,
                            annotation=f"(dry-run, без LLM) {excerpt}",
                            tags=["dry-run"],
                            new_tags=[],
                        )
                    )
        else:
            from .core.llm import LlmClient

            settings.require_openrouter_key()
            llm = LlmClient(settings)
        if need_llm and not annotated:
            assert llm is not None
            annotated = annotate_many(pending, topics=topics, llm=llm)

    # 4. Publish
    for ann in annotated:
        de = annotated_to_digest_entry(
            url=ann.url,
            channel_name=ann.channel_name,
            duration_s=ann.duration_s,
            published_at=ann.published_at,
            annotation=ann.annotation,
            tags=ann.tags,
            title=ann.title,
        )
        digest_entries.append(de)
        if dry_run:
            tags_str = ", ".join(f"`{t}`" for t in ann.tags) if ann.tags else "(нет)"
            duration = ann.duration_s // 60 if ann.duration_s else "?"
            published = (
                ann.published_at.date().isoformat()
                if hasattr(ann.published_at, "date")
                else (ann.published_at or "—")
            )
            print(
                f"[ANNOTATED] {ann.url}\n"
                f"  {ann.channel_name or '—'} · {duration} мин · {published}\n"
                f"  {ann.annotation}\n"
                f"  Теги: {tags_str}"
            )
    if not dry_run and digest_entries:
        from .pipeline.publish import telegram_message
        from .publish.telegram import send_to_telegram

        merge_and_write_digest(digest_entries)
        rebuild_index()
        telegram_enabled = bool(
            (settings.telegram_bot_token or settings.telegram.bot_token)
            and (settings.telegram_channel_id or settings.telegram.channel_id)
        )
        failed = False
        for ann in annotated:
            if telegram_enabled and not send_to_telegram(telegram_message(ann), ann.url, settings):
                failed = True
                continue
            _storage.mark_processed(
                ann.url,
                _storage.url_sha256(ann.url),
                meta={
                    "prompt_version": "v1",
                    "title": ann.title,
                    "tags": ann.tags,
                    "new_tags": ann.new_tags,
                    "video_id": ann.video_id,
                },
            )
            _storage.remove_no_subtitle(ann.url)
        if failed:
            return 1

    # Итог
    total_pending = len(pending)
    if logger is not None:
        logger.info(
            "Итог прогона: candidates_with_transcript=%d, no_subtitles=%d, annotated=%d",
            total_pending,
            no_sub_count,
            len(annotated),
        )
    else:
        print(
            f"Итог dry-run: транскриптов {total_pending}, "
            f"без субтитров {no_sub_count}, аннотаций {len(annotated)}"
        )
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    from .core.config import get_settings
    from .pipeline.worker import exclusive_worker, run_personal

    settings = get_settings()
    _setup_logger_if_needed(settings)
    limit = getattr(args, "limit", None)
    if args.legacy:
        from .core.sqlite_store import SQLiteStore

        with exclusive_worker(_paths.state_dir() / "factory.lock"):
            database = _paths.state_dir() / "queue.sqlite3"
            if database.is_file():
                with SQLiteStore(database) as queue:
                    if queue.connection.execute("SELECT 1 FROM restore_fence LIMIT 1").fetchone():
                        raise RuntimeError("restore requires external operation reconciliation")
            return _run_pipeline_full(settings, dry_run=False, limit=limit)
    if getattr(args, "fetch_only", False):
        from .core.sqlite_store import SQLiteStore

        window = args.scan_window
        if window is None and not args.full_inventory:
            window = settings.processing.scan_window
        with (
            exclusive_worker(_paths.state_dir() / "factory.lock"),
            SQLiteStore(_paths.state_dir() / "queue.sqlite3") as queue,
        ):
            for candidate, _, status in _iter_videos_for_run(
                settings, limit=limit, queue=queue, scan_window=window
            ):
                print(f"[FETCH {status}] {candidate.video_id}")
        return 0
    return run_personal(
        settings,
        service=args.service,
        limit=limit,
        plan_path=Path(args.plan) if args.plan else None,
    )


def _cmd_test(args: argparse.Namespace) -> int:
    from .core.config import get_settings

    settings = get_settings()
    # Не пишем логи в файл? Оставим logger stdout WARNING+.
    limit = args.limit if args.limit is not None else settings.processing.dry_run_videos or 10
    # Не инициализируем setup_logging с RotatingFile — чтобы было read-only.
    import logging as _l

    _l.basicConfig(level=_l.INFO, format="%(asctime)s %(levelname)s %(message)s")
    globals()["logger"] = _l.getLogger("knowledge_factory")
    return _run_pipeline_full(settings, dry_run=True, limit=limit)


def _cmd_wave(args: argparse.Namespace) -> int:
    from dataclasses import asdict

    from .core.sqlite_store import SQLiteStore
    from .pipeline.waves import freeze_wave

    with SQLiteStore(_paths.state_dir() / "queue.sqlite3") as queue:
        summary = freeze_wave(queue, args.wave_id, seed=args.seed, size=args.capacity)
    print(json.dumps(asdict(summary), sort_keys=True))
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    from imageio_ffmpeg import get_ffmpeg_exe

    from .pipeline.worker import load_plan

    root = _paths.get_home(create=False)
    target = Path(args.plan) if args.plan else root / "config.local" / "personal.json"
    plan = load_plan(target)
    cgroup = Path("/sys/fs/cgroup")
    limits = {
        key: (cgroup / key).read_text().strip() if (cgroup / key).is_file() else None
        for key in ("cpu.max", "memory.max", "memory.swap.max")
    }
    print(
        json.dumps(
            {
                "database_present": (root / "data/state/queue.sqlite3").is_file(),
                "plan_present": target.is_file(),
                "profile_present": (root / "config.local/attention.json").is_file(),
                "ffmpeg_present": Path(get_ffmpeg_exe()).is_file(),
                "collect_enabled": plan.collect,
                "delivery_enabled": plan.delivery,
                "fragment_transport": plan.fragment_transport,
                "priced_phases": sorted(plan.prices),
                "cgroup": limits,
            },
            sort_keys=True,
        )
    )
    return 0


def _cmd_transcript(args: argparse.Namespace) -> int:
    from .core.sqlite_store import SQLiteStore

    root = _paths.get_home(create=False)
    path = Path(args.database) if args.database else root / "data" / "state" / "queue.sqlite3"
    with SQLiteStore(path, read_only=True) as db:
        row = db.connection.execute(
            "SELECT script FROM daily_digests WHERE local_date=?", (args.date,)
        ).fetchone()
        if row is None:
            raise ValueError("no frozen issue on that date")
        sys.stdout.write(row["script"])
    return 0


def _cmd_backup(args: argparse.Namespace) -> int:
    from .ops.backup import create_backup

    source = Path(args.database) if args.database else _paths.state_dir() / "queue.sqlite3"
    snapshot = create_backup(source, Path(args.destination))
    print(json.dumps({"sha256": snapshot.sha256, "counts": snapshot.counts}, sort_keys=True))
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    from .ops.backup import restore_backup

    snapshot = restore_backup(Path(args.snapshot), Path(args.destination))
    print(json.dumps({"sha256": snapshot.sha256, "counts": snapshot.counts}, sort_keys=True))
    return 0


def _cmd_reconcile(args: argparse.Namespace) -> int:
    from .ops.recovery import RecoveryBlockedError, reconcile, refence
    from .pipeline.worker import exclusive_worker

    directory = Path(args.directory)
    if not directory.is_dir():
        raise ValueError("restored directory required")
    if args.refence:
        if args.approve or args.history:
            raise ValueError("refence is a separate action")
        with exclusive_worker(directory / "factory.lock"):
            refence(directory)
        print("fenced")
        return 0
    if not args.history:
        print("BLOCKED independent history required", file=sys.stderr)
        return 1
    history_path = Path(args.history)
    if history_path.is_symlink() or history_path.stat().st_mode & 0o077:
        raise ValueError("history must be private")
    history = json.loads(history_path.read_text())
    try:
        if args.approve is None:
            print(reconcile(directory, history))
        else:
            with exclusive_worker(directory / "factory.lock"):
                reconcile(directory, history, approve=args.approve)
            print("reconciled")
    except RecoveryBlockedError as error:
        print(f"BLOCKED {error}", file=sys.stderr)
        return 1
    return 0


def _cmd_worker_exit(args: argparse.Namespace) -> int:
    import os

    from .ops.monitor import record_exit

    record_exit(
        Path(os.environ["KF_EVENT_DIR"]),
        os.environ["SERVICE_RESULT"],
        os.environ["INVOCATION_ID"],
    )
    return 0


def _cmd_monitor(args: argparse.Namespace) -> int:
    import os
    import subprocess
    import time

    import httpx

    from .ops.monitor import collect_alerts, notify_once, projected_alerts

    if args.interval <= 0:
        raise ValueError("monitor interval must be positive")
    root = _paths.get_home(create=False)
    state = root / "data" / "state"
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    recipient = os.environ.get("KF_ALERT_CHAT_ID", "")
    if args.telegram and (not token or not recipient):
        raise ValueError("alert delivery needs configured Telegram credentials")

    def send(event: str) -> None:
        print(f"factory alert {event}", flush=True)
        if args.telegram:
            response = httpx.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": recipient, "text": f"Knowledge Factory alert: {event}"},
                timeout=15,
                follow_redirects=False,
            )
            response.raise_for_status()

    while True:
        service_result = None
        try:
            state_result = subprocess.run(
                ["systemctl", "show", "factory-worker.service", "--property=Result", "--value"],
                capture_output=True,
                check=False,
                text=True,
                timeout=5,
            )
            if state_result.returncode == 0:
                service_result = state_result.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
        directory = os.environ.get("KF_EVENT_DIR")
        events = (
            projected_alerts(Path(directory), service_result)
            if directory
            else collect_alerts(state / "queue.sqlite3", root, service_result=service_result)
        )
        notify_once(state / "monitor.sqlite3", events, send)
        if args.once:
            return 0
        time.sleep(args.interval)


def _cmd_mark_sent(args: argparse.Namespace) -> int:
    from .core.config import get_settings

    settings = get_settings()
    chat = settings.telegram_channel_id or settings.telegram.channel_id
    if not _storage.is_telegram_sent(args.url):
        _storage.mark_telegram_sent(args.url, None, str(chat))
    _storage.clear_telegram_ambiguous(args.url)
    print(f"Отмечено как отправленное: {args.url}")
    return 0


# ---- Parser ----


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="kf",
        description="Knowledge Factory — навигатор по знаниям (YouTube + RSS).",
    )
    p.add_argument("--version", action="version", version=f"kf {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    from .future.cli import register

    register(sub.add_parser("research", help="Local research dossiers"), "research")
    register(sub.add_parser("pdi", help="Private owner memory"), "pdi")

    sp = sub.add_parser("mark-sent", help="Подтвердить отправку после ручной проверки")
    sp.add_argument("url")
    sp.set_defaults(func=_cmd_mark_sent)

    sp = sub.add_parser("run", help="Run the Personal SQLite pipeline")
    sp.add_argument(
        "--limit", type=int, default=None, help="Ограничить количество обрабатываемых видео"
    )
    inventory = sp.add_mutually_exclusive_group()
    inventory.add_argument("--scan-window", type=int, help="Fetch-only channel scan window")
    inventory.add_argument(
        "--full-inventory",
        action="store_true",
        help="Explicitly scan the complete channel inventory",
    )
    mode = sp.add_mutually_exclusive_group()
    mode.add_argument(
        "--fetch-only",
        action="store_true",
        help="Persist timed YouTube subtitles in SQLite without LLM or publication",
    )
    mode.add_argument("--legacy", action="store_true", help="Use the previous JSONL pipeline")
    mode.add_argument("--service", action="store_true", help="Run regular SQLite cycles")
    sp.add_argument("--plan", help="Private Personal operation plan")
    sp.set_defaults(func=_cmd_run)

    sp = sub.add_parser("test", help="Dry-run: обработать N видео в stdout, БЕЗ записи data/")
    sp.add_argument("--limit", type=int, default=None)
    sp.set_defaults(func=_cmd_test)

    sp = sub.add_parser("status", help="Показать статистику проекта")
    sp.set_defaults(func=_cmd_status)

    sp = sub.add_parser("queue-status", help="Показать состояние SQLite-очереди")
    sp.add_argument("--database", help="Путь к queue.sqlite3")
    sp.add_argument("--json", action="store_true", help="Вывести машиночитаемый JSON")
    sp.set_defaults(func=_cmd_queue_status)

    sp = sub.add_parser("wave", help="Freeze a selection from completed Quick annotations")
    sp.add_argument("wave_id")
    sp.add_argument("--seed", required=True)
    sp.add_argument("--capacity", type=int, default=5000)
    sp.set_defaults(func=_cmd_wave)

    sp = sub.add_parser(
        "doctor", help="Inspect local Personal configuration without provider calls"
    )
    sp.add_argument("--plan")
    sp.set_defaults(func=_cmd_doctor)

    sp = sub.add_parser("transcript", help="Read the private frozen narration for a local date")
    sp.add_argument("date", help="YYYY-MM-DD")
    sp.add_argument("--database")
    sp.set_defaults(func=_cmd_transcript)

    sp = sub.add_parser("backup", help="Create a private SQLite online backup")
    sp.add_argument("destination")
    sp.add_argument("--database")
    sp.set_defaults(func=_cmd_backup)

    sp = sub.add_parser("restore", help="Restore a private backup into a new directory")
    sp.add_argument("snapshot")
    sp.add_argument("destination")
    sp.set_defaults(func=_cmd_restore)

    sp = sub.add_parser("reconcile", help="Preview or approve an offline restore audit")
    sp.add_argument("directory")
    sp.add_argument("--history")
    decision = sp.add_mutually_exclusive_group()
    decision.add_argument("--approve", metavar="PREVIEW_SHA256")
    decision.add_argument("--refence", action="store_true")
    sp.set_defaults(func=_cmd_reconcile)

    sp = sub.add_parser("worker-exit", help="Persist a systemd worker stop event")
    sp.set_defaults(func=_cmd_worker_exit)

    sp = sub.add_parser("monitor", help="Observe worker health and deduplicate alerts")
    sp.add_argument("--once", action="store_true")
    sp.add_argument("--interval", type=float, default=30)
    sp.add_argument("--telegram", action="store_true")
    sp.set_defaults(func=_cmd_monitor)

    sp = sub.add_parser("config", help="Вывести текущую конфигурацию")
    sp.set_defaults(func=_cmd_config)

    sp = sub.add_parser("missing", help="Экспорт списка видео без субтитров")
    sp.set_defaults(func=_cmd_missing)

    sp = sub.add_parser(
        "import", help="Импортировать JSONL с ручными транскриптами {url, transcript}"
    )
    sp.add_argument("file", help="Путь к JSONL-файлу")
    sp.set_defaults(func=_cmd_import)

    sp = sub.add_parser("filter", help="Stage2 LLM-фильтр источников (полезно ли за 30 дней)")
    sp.add_argument("rest", nargs=argparse.REMAINDER, help="аргументы для kf filter --help")
    sp.set_defaults(func=_cmd_filter)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command not in ("pdi", "research") and args.func not in (
            _cmd_queue_status,
            _cmd_transcript,
            _cmd_backup,
            _cmd_restore,
            _cmd_reconcile,
            _cmd_worker_exit,
            _cmd_monitor,
            _cmd_doctor,
        ):
            _paths.ensure_all_dirs()
        rc = args.func(args)
        return int(rc) if isinstance(rc, int) else 0
    except KeyboardInterrupt:
        print("\nПрервано пользователем", file=sys.stderr)
        return 130
    except Exception as e:
        # Provider and configuration exceptions can include credentials or private input.
        print(f"FATAL: {args.command} failed ({type(e).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
