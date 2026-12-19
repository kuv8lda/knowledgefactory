"""Validate English MP3s and deliver one frozen issue in durable, one-POST steps."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import httpx
from imageio_ffmpeg import get_ffmpeg_exe

from ..core.operations import (
    BudgetBlockedError,
    OperationBlockedError,
    OperationLedger,
    OperationRequest,
    ProviderRejectionError,
    Receipt,
    Tariff,
    canonical_json,
    request_fingerprint,
)

if TYPE_CHECKING:
    from ..core.sqlite_store import SQLiteStore

MP3_MAX_BYTES = 5_000_000
_DECODE_RATE = 8_000
_PAGE = re.compile(r"https://telegra\.ph/[A-Za-z0-9_-]{1,256}\Z")
_VIDEO_LINK = re.compile(r"https://www\.youtube\.com/watch\?v=[A-Za-z0-9_-]{11}&t=[0-9]+s\Z")
_ISSUE_ID = re.compile(r"[a-f0-9]{64}\Z")


@dataclass(frozen=True, kw_only=True)
class SpeechRoute(Tariff):
    """Reviewed account terms. Never load this approval from an operator price proposal."""

    voice: str
    speed: float | None
    unit: str
    max_input: int
    expires_at: float
    provider: str = "deepinfra"
    format: str = "mp3"


# No live contract has been verified. Tests install a temporary synthetic contract.
REVIEWED_SPEECH: SpeechRoute | None = None


def _speech_terms(
    model: str, voice: str, speed: float | None, script: str, tariff: Tariff | None = None
) -> SpeechRoute:
    route = REVIEWED_SPEECH
    if (
        route is None
        or route.model != model
        or route.provider != "deepinfra"
        or route.format != "mp3"
        or route.unit != "unicode_codepoint"
        or route.voice != voice
        or route.speed != speed
        or not route.expires_at > time.time()
        or not 0 < len(script) <= route.max_input
        or route.input_nanos <= 0
        or route.output_nanos != 0
    ):
        raise BudgetBlockedError("no verified speech route or bound for this input")
    if tariff is not None and any(
        getattr(route, field) != value for field, value in asdict(tariff).items()
    ):
        raise BudgetBlockedError("speech price differs from reviewed terms")
    return route


@dataclass(frozen=True)
class AudioReply:
    id: str
    mp3: bytes
    actual_nanos: int | None = None


class DeliveryTransport(Protocol):
    def synthesize(self, model: str, voice: str, script: str) -> AudioReply: ...
    def create_page(self, title: str, nodes: list[dict[str, Any]]) -> str: ...
    def send_audio(self, recipient: str, path: Path, caption: str, title: str) -> int: ...


def decoded_duration(path: Path) -> float:
    if not 0 < path.stat().st_size <= MP3_MAX_BYTES:
        raise ValueError("MP3 size is outside the publication bound")
    result = subprocess.run(
        [
            str(get_ffmpeg_exe()),
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-f",
            "mp3",
            "-i",
            str(path),
            "-vn",
            "-sn",
            "-dn",
            "-threads",
            "1",
            "-t",
            "421",
            "-ac",
            "1",
            "-ar",
            str(_DECODE_RATE),
            "-f",
            "s16le",
            "pipe:1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=30,
    )
    if result.returncode or not result.stdout:
        raise ValueError("MP3 decoding failed")
    return len(result.stdout) / (2 * _DECODE_RATE)


def verified_audio(path: Path) -> float:
    seconds = decoded_duration(path)
    if not 300 <= seconds <= 420:
        raise ValueError("the MP3 must decode to between 300 and 420 seconds")
    return seconds


def _atomic_audio(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def page_nodes(public: dict[str, Any]) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for card in public["cards"]:
        nodes.extend(
            [
                {"tag": "h3", "children": [card["name"]]},
                {"tag": "p", "children": [card["structure"]]},
                {"tag": "p", "children": [f"Condition: {card['condition']}"]},
                {"tag": "p", "children": [f"Limit: {card['limit']}"]},
            ]
        )
        for evidence in [card["evidence"], *card.get("additional_evidence", [])]:
            if evidence["verified"] not in (
                "verified",
                "verified_fuzzy",
            ) or not _VIDEO_LINK.fullmatch(evidence["url"]):
                raise ValueError("public issue contains evidence without an approved source link")
            nodes.append({"tag": "blockquote", "children": [evidence["text"]]})
            link = {
                "tag": "a",
                "attrs": {"href": evidence["url"]},
                "children": [f"Source at {evidence['start']:.1f} seconds"],
            }
            nodes.append({"tag": "p", "children": [link]})
    if not nodes:
        raise ValueError("issue has no verified public material")
    question = public.get("question", public.get("transfer_question"))
    if isinstance(question, str) and question:
        nodes.append({"tag": "p", "children": [question]})
    return nodes


class DeliveryWorker:
    def __init__(
        self,
        queue: SQLiteStore,
        transport: DeliveryTransport,
        directory: Path,
        *,
        speech_speed: float | None = None,
    ) -> None:
        self.connection = queue.connection
        self.ledger = OperationLedger(queue)
        self.transport = transport
        self.directory = directory
        self.speech_speed = speech_speed
        self.speech_parameters = [] if speech_speed is None else [speech_speed]

    def step(self, issue_id: str, recipient: str, voice: str, tariff: Tariff) -> str:
        if (
            not _ISSUE_ID.fullmatch(issue_id)
            or not re.fullmatch(r"-?\d{1,20}", recipient)
            or not voice
        ):
            raise ValueError("issue ID, numeric Telegram recipient and voice are required")
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            issue = self.connection.execute(
                "SELECT * FROM daily_digests WHERE issue_id=?", (issue_id,)
            ).fetchone()
            if issue is None:
                raise OperationBlockedError("daily issue is missing")
            target = request_fingerprint([recipient, voice, tariff.model, *self.speech_parameters])
            self.connection.execute(
                "INSERT INTO delivery_jobs(issue_id,target_hash) VALUES (?,?) ON CONFLICT DO NOTHING",
                (issue_id, target),
            )
            job = self.connection.execute(
                "SELECT * FROM delivery_jobs WHERE issue_id=?", (issue_id,)
            ).fetchone()
            if job["target_hash"] != target:
                raise OperationBlockedError("delivery target differs from the frozen issue")
            terms = None
            if job["audio_sha"] is None:
                terms = _speech_terms(
                    tariff.model, voice, self.speech_speed, issue["script"], tariff
                )
        if job["message_id"] is not None:
            return "delivered"
        path = self.directory / f"{issue_id}.mp3"
        title = f"Knowledge Factory | {issue['local_date']}"
        if terms is not None:
            script = issue["script"]
            expected = json.loads(issue["public_json"]).get("script_hash")
            if expected is not None and expected != request_fingerprint(script):
                raise OperationBlockedError("frozen script changed")
            intent = OperationRequest(
                f"{issue_id}:tts",
                "tts",
                request_fingerprint([voice, script, *self.speech_parameters]),
                terms,
                len(script),
                0,
                priority=True,
            )
            receipt = self.ledger.execute(
                intent, lambda: self._audio(path, tariff.model, voice, script)
            )
            proof = receipt.result
            if proof.get("invalid"):
                return "invalid_audio"
            self._assert_audio(path, proof["sha256"])
            with self.connection:
                self.connection.execute(
                    "UPDATE delivery_jobs SET audio_sha=?,audio_seconds=? WHERE issue_id=?",
                    (proof["sha256"], proof["seconds"], issue_id),
                )
            return "audio"
        self._assert_audio(path, job["audio_sha"])
        if not self.ledger.charge_confirmed(f"{issue_id}:tts"):
            raise OperationBlockedError("audio charge requires reconciliation")
        if job["page_url"] is None:
            nodes = page_nodes(json.loads(issue["public_json"]))
            intent = OperationRequest(
                f"{issue_id}:page",
                "telegraph",
                request_fingerprint([title, nodes]),
                Tariff("telegraph-v1", "createPage", 0, 0),
                0,
                0,
                priority=True,
            )
            receipt = self.ledger.execute(intent, lambda: self._page(title, nodes))
            with self.connection:
                self.connection.execute(
                    "UPDATE delivery_jobs SET page_url=? WHERE issue_id=?",
                    (receipt.result["url"], issue_id),
                )
            return "page"
        link = job["page_url"]
        if not _PAGE.fullmatch(link):
            raise OperationBlockedError("stored Telegraph URL is invalid")
        caption = f"Transcript quotes and reading sources\n{link}"
        intent = OperationRequest(
            f"{issue_id}:telegram",
            "telegram",
            request_fingerprint([recipient, job["audio_sha"], caption, title]),
            Tariff("telegram-v1", "sendAudio", 0, 0),
            0,
            0,
            priority=True,
        )
        receipt = self.ledger.execute(
            intent, lambda: self._telegram(recipient, path, caption, title)
        )
        with self.connection:
            self.connection.execute(
                "UPDATE delivery_jobs SET message_id=? WHERE issue_id=?",
                (receipt.result["message_id"], issue_id),
            )
        return "delivered"

    def _audio(self, path: Path, model: str, voice: str, script: str) -> Receipt:
        response = self.transport.synthesize(model, voice, script)
        return self._audio_receipt(path, response)

    @staticmethod
    def _audio_receipt(path: Path, response: AudioReply) -> Receipt:
        sha = hashlib.sha256(response.mp3).hexdigest()
        receipt_id = f"tts:{response.id}" if response.id else f"tts-artifact:{path.stem}:{sha}"
        actual = response.actual_nanos if response.id else None
        if not 0 < len(response.mp3) <= MP3_MAX_BYTES:
            return Receipt(receipt_id, actual, {"invalid": True})
        _atomic_audio(path, response.mp3)
        try:
            seconds = verified_audio(path)
        except (ValueError, subprocess.TimeoutExpired):
            return Receipt(receipt_id, actual, {"invalid": True})
        return Receipt(
            receipt_id,
            actual,
            {"sha256": sha, "seconds": seconds},
        )

    def confirm_audio(self, issue_id: str, reply: AudioReply) -> None:
        """Attach independently recovered provider audio to a known uncertain operation."""
        key = f"{issue_id}:tts"
        if not _ISSUE_ID.fullmatch(issue_id) or self.ledger.state(key) != "unknown":
            raise OperationBlockedError("audio operation does not require reconciliation")
        proof = self._audio_receipt(self.directory / f"{issue_id}.mp3", reply)
        self.ledger.settle(key, proof)

    def confirm_page(self, issue_id: str, url: str) -> None:
        """Attach a page after confirming that it belongs to this issue."""
        if not _PAGE.fullmatch(url):
            raise ValueError("invalid Telegraph page")
        self.ledger.settle(f"{issue_id}:page", Receipt(f"telegraph:{url}", 0, {"url": url}))

    def confirm_audio_message(
        self, issue_id: str, recipient: str, voice: str, model: str, message_id: int
    ) -> None:
        """Record an independently verified outgoing Telegram Audio receipt."""
        row = self.connection.execute(
            "SELECT target_hash,page_url,message_id FROM delivery_jobs WHERE issue_id=?",
            (issue_id,),
        ).fetchone()
        if (
            row is None
            or row[0] != request_fingerprint([recipient, voice, model, *self.speech_parameters])
            or not row["page_url"]
            or row["message_id"] not in (None, message_id)
            or type(message_id) is not int
            or message_id <= 0
        ):
            raise OperationBlockedError(
                "Telegram reconciliation does not match the delivery target"
            )
        self.ledger.settle(
            f"{issue_id}:telegram",
            Receipt(f"telegram:{recipient}:{message_id}", 0, {"message_id": message_id}),
        )

        # A fenced worker cannot advance the local job, including for yesterday's issue.
        # Repeating this same confirmation after a crash reuses the settled receipt.
        with self.connection:
            self.connection.execute(
                "UPDATE delivery_jobs SET message_id=? WHERE issue_id=? AND message_id IS NULL",
                (message_id, issue_id),
            )

    @staticmethod
    def _assert_audio(path: Path, expected: str) -> None:
        if not path.is_file() or path.stat().st_size > MP3_MAX_BYTES:
            raise OperationBlockedError("confirmed audio artifact is absent or invalid")
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise OperationBlockedError("confirmed audio checksum differs")

    def _page(self, title: str, nodes: list[dict[str, Any]]) -> Receipt:
        url = self.transport.create_page(title, nodes)
        if not _PAGE.fullmatch(url):
            raise ValueError("provider did not return a confirmed Telegraph page")
        return Receipt(f"telegraph:{url}", 0, {"url": url})

    def _telegram(self, recipient: str, path: Path, caption: str, title: str) -> Receipt:
        message_id = self.transport.send_audio(recipient, path, caption, title)
        if type(message_id) is not int or message_id <= 0:
            raise ValueError("provider did not return a confirmed Telegram Audio receipt")
        return Receipt(f"telegram:{recipient}:{message_id}", 0, {"message_id": message_id})


class HttpDeliveryTransport:
    def __init__(
        self,
        client: httpx.Client,
        *,
        speech_key: str,
        telegraph_token: str,
        telegram_token: str,
        speech_speed: float | None = None,
    ) -> None:
        self.client = client
        self.speech_key = speech_key
        self.telegraph_token = telegraph_token
        self.telegram_token = telegram_token
        self.speech_speed = speech_speed

    @staticmethod
    def _status(status: int) -> None:
        if status in (400, 401, 402, 403, 404, 413):
            raise ProviderRejectionError(status)
        if status != 200:
            raise ValueError("delivery response is indeterminate")

    def synthesize(self, model: str, voice: str, script: str) -> AudioReply:
        route = _speech_terms(model, voice, self.speech_speed, script)
        body: dict[str, Any] = {
            "provider": {"only": [route.provider], "allow_fallbacks": False},
            "model": model,
            "input": script,
            "voice": voice,
            "response_format": "mp3",
        }
        if self.speech_speed is not None:
            body["speed"] = self.speech_speed
        with self.client.stream(
            "POST",
            "https://openrouter.ai/api/v1/audio/speech",
            headers={"Authorization": f"Bearer {self.speech_key}"},
            json=body,
            follow_redirects=False,
        ) as response:
            self._status(response.status_code)
            data = bytearray()
            for block in response.iter_bytes(chunk_size=65536):
                data.extend(block)
                if len(data) > MP3_MAX_BYTES:
                    raise ValueError("speech artifact exceeds delivery size limit")
            receipt_id = response.headers.get("x-generation-id")
            return AudioReply(receipt_id or "", bytes(data))

    def create_page(self, title: str, nodes: list[dict[str, Any]]) -> str:
        response = self.client.post(
            "https://api.telegra.ph/createPage",
            follow_redirects=False,
            data={
                "access_token": self.telegraph_token,
                "title": title,
                "content": canonical_json(nodes),
            },
        )
        self._status(response.status_code)
        body = response.json()
        if body.get("ok") is not True:
            raise ValueError("Telegraph response is indeterminate")
        return str(body["result"]["url"])

    def send_audio(self, recipient: str, path: Path, caption: str, title: str) -> int:
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", self.telegram_token):
            raise ValueError("Telegram credential format is invalid")
        with path.open("rb") as audio:
            response = self.client.post(
                f"https://api.telegram.org/bot{self.telegram_token}/sendAudio",
                data={"chat_id": recipient, "caption": caption, "title": title},
                files={"audio": ("knowledge-factory.mp3", audio, "audio/mpeg")},
                follow_redirects=False,
            )
        self._status(response.status_code)
        body = response.json()
        if body.get("ok") is not True or str(body["result"]["chat"]["id"]) != recipient:
            raise ValueError("Telegram response does not confirm the intended recipient")
        message_id = body["result"]["message_id"]
        if type(message_id) is not int or "audio" not in body["result"]:
            raise ValueError("Telegram Audio receipt is invalid")
        return message_id
