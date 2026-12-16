"""Offline contracts for typed subtitle-fetch outcomes and measurement persistence."""

from pathlib import Path

import pytest

from knowledge_factory.core.config import AppSettings, TranscriptionSettings
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.ingest import youtube
from knowledge_factory.measurement import measure_fetch


@pytest.mark.parametrize(
    ("returncode", "stderr", "expected"),
    [
        (1, "ERROR: HTTP Error 429: Too Many Requests", "http_429"),
        (1, "ERROR: HTTP Error 403: Forbidden", "http_403"),
        (124, "timeout", "timeout"),
        (1, "Sign in to confirm you're not a bot", "auth_failed"),
        (0, "There are no subtitles for the requested languages", "no_subtitles"),
        (1, "unrelated yt-dlp failure", "unknown"),
    ],
)
def test_classify_subtitle_error_distinguishes_observed_failures(returncode, stderr, expected):
    assert youtube.classify_subtitle_error(returncode, stderr) == expected


def test_nonzero_no_subtitles_message_is_not_a_no_subtitles_result():
    def download(*_args, **_kwargs):
        return 1, "", "There are no subtitles for the requested languages"

    with pytest.raises(youtube.SubtitleFetchError) as caught:
        youtube.fetch_cued_transcript(
            "abcdefghijk", AppSettings.model_construct(), download=download
        )

    assert caught.value.error_class == "unknown"


@pytest.mark.parametrize(
    ("one_track_at_a_time", "rate_limited", "expected_tracks"),
    [
        (True, False, ["ru-orig", "ru"]),
        (True, True, ["ru-orig"]),
        (False, False, ["ru-orig,ru,en-orig,en"]),
    ],
)
def test_fetch_one_track_at_a_time_uses_exact_tracks_and_stops(
    one_track_at_a_time, rate_limited, expected_tracks
):
    settings = AppSettings.model_construct(
        transcription=TranscriptionSettings(languages=["ru-orig", "ru", "en-orig", "en"])
    )
    tracks = []

    def download(args, _settings, timeout):
        assert timeout == 300
        track = args[args.index("--sub-langs") + 1]
        tracks.append(track)
        if rate_limited:
            return 1, "", "HTTP Error 429: Too Many Requests"
        if track == "ru" or not one_track_at_a_time:
            output = Path(args[args.index("-o") + 1])
            Path(str(output).replace("%(ext)s", "bad.vtt")).write_text(
                "WEBVTT\n\n00:00:03.000 --> 00:00:01.000\nbad\n"
            )
            Path(str(output).replace("%(ext)s", "ru.vtt")).write_text(
                "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nfresh words\n"
            )
        return 0, "", ""

    if rate_limited:
        with pytest.raises(youtube.SubtitleFetchError) as caught:
            youtube.fetch_cued_transcript(
                "abcdefghijk",
                settings,
                one_track_at_a_time=one_track_at_a_time,
                download=download,
            )
        assert caught.value.error_class == "http_429"
    else:
        transcript = youtube.fetch_cued_transcript(
            "abcdefghijk",
            settings,
            one_track_at_a_time=one_track_at_a_time,
            download=download,
        )
        assert transcript.status == "ready_with_warning"
        assert transcript.partial_success is True
        assert transcript.error_class == "parse_error"
        assert [cue.text for cue in transcript.cues] == ["fresh words"]
    assert tracks == expected_tracks


@pytest.mark.parametrize("has_cues", [False, True])
def test_zero_exit_with_explicit_429_stops_or_preserves_warning(has_cues):
    calls = []

    def download(args, settings, timeout):
        calls.append(args)
        if has_cues:
            Path(args[args.index("-o") + 1].replace("%(ext)s", "ru.vtt")).write_text(
                "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nfresh words\n"
            )
        return 0, "", "ERROR: HTTP Error 429: Too Many Requests"

    if has_cues:
        got = youtube.fetch_cued_transcript(
            "abcdefghijk",
            AppSettings.model_construct(),
            download=download,
            one_track_at_a_time=True,
        )
        assert got.status == "ready_with_warning"
        assert got.error_class == "http_429"
    else:
        with pytest.raises(youtube.SubtitleFetchError) as caught:
            youtube.fetch_cued_transcript(
                "abcdefghijk",
                AppSettings.model_construct(),
                download=download,
                one_track_at_a_time=True,
            )
        assert caught.value.error_class == "http_429"
    assert len(calls) == 1


def test_all_malformed_subtitles_raise_a_typed_parse_error():
    def download(args, _settings, timeout):
        assert timeout == 300
        output = Path(args[args.index("-o") + 1])
        Path(str(output).replace("%(ext)s", "ru.vtt")).write_text(
            "WEBVTT\n\n00:00:03.000 --> 00:00:01.000\nbad\n"
        )
        return 0, "", ""

    with pytest.raises(youtube.SubtitleFetchError) as caught:
        youtube.fetch_cued_transcript(
            "abcdefghijk", AppSettings.model_construct(), download=download
        )

    assert isinstance(caught.value, ValueError)
    assert caught.value.error_class == "parse_error"


def test_measure_fetch_persists_typed_partial_outcomes_and_does_not_refetch(tmp_path):
    ids = ["abcdefghijk", "lmnopqrstuv", "wxyzABCDEFG"]
    calls = []
    settings = AppSettings.model_construct()

    def fetch(url):
        calls.append(url)
        video_id = url[-11:]
        if video_id == ids[0]:
            return youtube.CuedTranscript(
                "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nfresh words\n",
                "vtt",
                (youtube.TranscriptCue(0, 1, 3, "fresh words"),),
                error_class="parse_error",
            )
        if video_id == ids[1]:
            return youtube.CuedTranscript("", "vtt", ())
        return youtube.fetch_cued_transcript(
            url,
            settings,
            download=lambda *_args, **_kwargs: (
                1,
                "",
                "HTTP Error 429: Too Many Requests",
            ),
        )

    ticks = iter(range(20))
    result = measure_fetch(tmp_path, ids, fetcher=fetch, clock=lambda: next(ticks))

    assert result["ready"] == 0
    assert result["ready_with_warning"] == 1
    assert result["usable_ready"] == 1
    assert result["no_subs"] == 1
    assert result["errors"] == 1
    assert result["error_classes"] == {"http_429": 1, "parse_error": 1}
    with SQLiteStore(tmp_path / "queue.sqlite3") as store:
        partial = store.get(ids[0])["payload"]
        empty = store.get(ids[1])["payload"]
        failed = store.get(ids[2])
        assert partial["transcript_status"] == "ready_with_warning"
        assert partial["error_class"] == "parse_error"
        assert partial["partial_success"] is True
        assert empty["transcript_status"] == "no_subs"
        assert empty["error_class"] is None
        assert empty["partial_success"] is False
        assert failed["status"] == "failed"
        assert failed["payload"]["error_class"] == "http_429"

    resumed = measure_fetch(tmp_path, ids, fetcher=fetch, clock=lambda: next(ticks))
    assert resumed["error_classes"] == result["error_classes"]
    assert len(calls) == len(ids)
