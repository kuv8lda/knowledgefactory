"""One restartable OpenRouter Batch with bounded results pages and explicit billing."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

import httpx

from .operations import (
    OperationBlockedError,
    OperationLedger,
    OperationRequest,
    ProviderRejectionError,
    Receipt,
    Tariff,
    canonical_json,
    request_fingerprint,
    usd_nanos,
)

if TYPE_CHECKING:
    from .sqlite_store import SQLiteStore

BATCH_SCHEMA = (
    """
    CREATE TABLE batches (
        batch_key TEXT PRIMARY KEY,
        body_hash TEXT NOT NULL,
        model TEXT NOT NULL,
        endpoint TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('prepared','submitted','read','settled','rejected')),
        provider_id TEXT UNIQUE,
        cursor TEXT,
        expires_at REAL,
        next_poll_at REAL NOT NULL DEFAULT 0,
        read_failures INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE UNIQUE INDEX one_active_batch ON batches((1)) "
    "WHERE state IN ('prepared','submitted','read')",
    """
    CREATE TABLE batch_items (
        batch_key TEXT NOT NULL REFERENCES batches(batch_key),
        custom_id TEXT NOT NULL,
        result_json TEXT,
        PRIMARY KEY(batch_key,custom_id)
    )
    """,
    """
    CREATE TABLE batch_pages (
        batch_key TEXT NOT NULL REFERENCES batches(batch_key),
        cursor TEXT NOT NULL,
        PRIMARY KEY(batch_key,cursor)
    )
    """,
)
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_MAX_BYTES = 4 * 1024 * 1024
_ENDPOINTS = {"/v1/chat/completions", "/v1/embeddings"}


@dataclass(frozen=True)
class BatchItem:
    custom_id: str
    body: dict[str, Any]


def _body(endpoint: str, model: str, items: list[BatchItem]) -> tuple[dict[str, Any], int, int]:
    if endpoint not in _ENDPOINTS or not model or not 1 <= len(items) <= 100:
        raise ValueError("unsupported batch endpoint, model, or item count")
    requests = []
    seen: set[str] = set()
    output = 0
    for item in sorted(items, key=lambda row: row.custom_id):
        if not _ID.fullmatch(item.custom_id) or item.custom_id in seen:
            raise ValueError("batch custom IDs must be unique and URL-safe")
        seen.add(item.custom_id)
        if endpoint == "/v1/chat/completions":
            cap = item.body.get("max_tokens")
            if type(cap) is not int or not 1 <= cap <= 8192 or not item.body.get("messages"):
                raise ValueError("each chat item requires messages and a bounded output")
            output += cap
            allowed = {"max_tokens", "messages", "temperature", "response_format"}
        else:
            if not isinstance(item.body.get("input"), str) or not item.body["input"]:
                raise ValueError("each embedding item requires one nonempty text")
            allowed = {"input", "encoding_format"}
        if item.body.keys() - allowed:
            raise ValueError("unsupported field in batch item")
        requests.append({"custom_id": item.custom_id, "body": item.body})
    body = {"model": model, "endpoint": endpoint, "requests": requests}
    size = len(canonical_json(body).encode())
    if size > 1_000_000:
        raise ValueError("batch request exceeds the worker byte limit")
    return body, size + 128 * len(requests), output


class BatchWorker:
    def __init__(self, queue: SQLiteStore, transport: httpx.Client) -> None:
        self.connection = queue.connection
        self.ledger = OperationLedger(queue)
        self.transport = transport

    def _batch(self, key: str) -> sqlite3.Row:
        row = self.connection.execute("SELECT * FROM batches WHERE batch_key=?", (key,)).fetchone()
        if row is None:
            raise OperationBlockedError("batch does not exist")
        return cast(sqlite3.Row, row)

    def _request(
        self,
        method: str,
        path: str,
        *,
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any], str | None]:
        with self.transport.stream(method, path, json=data, params=params) as response:
            retry_after = response.headers.get("Retry-After")
            if not 200 <= response.status_code < 300:
                return response.status_code, {}, retry_after
            body = bytearray()
            for block in response.iter_bytes(chunk_size=65536):
                body.extend(block)
                if len(body) > _MAX_BYTES:
                    raise ValueError("batch response exceeds the page byte limit")
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError("batch response is not a JSON object")
            return response.status_code, payload, retry_after

    def submit(
        self,
        key: str,
        endpoint: str,
        items: list[BatchItem],
        tariff: Tariff,
        *,
        archive: bool = True,
        now: float | None = None,
    ) -> str:
        now = time.time() if now is None else now
        body, in_bound, out_bound = _body(endpoint, tariff.model, items)
        fingerprint = request_fingerprint(body)
        request = OperationRequest(
            f"batch:{key}", "batch", fingerprint, tariff, in_bound, out_bound, archive=archive
        )
        request.tariff.quote(in_bound, out_bound)
        if not _ID.fullmatch(key):
            raise ValueError("invalid local batch key")
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute(
                "SELECT body_hash,state,provider_id FROM batches WHERE batch_key=?", (key,)
            ).fetchone()
            if row is None:
                if self.connection.execute(
                    "SELECT 1 FROM batches WHERE state IN ('prepared','submitted','read')"
                ).fetchone():
                    raise OperationBlockedError("another batch still needs reconciliation")
                self.connection.execute(
                    "INSERT INTO batches(batch_key,body_hash,model,endpoint,state) "
                    "VALUES (?,?,?,?,'prepared')",
                    (key, fingerprint, tariff.model, endpoint),
                )
                self.connection.executemany(
                    "INSERT INTO batch_items(batch_key,custom_id) VALUES (?,?)",
                    ((key, item.custom_id) for item in items),
                )
            elif row["body_hash"] != fingerprint:
                raise OperationBlockedError("batch inputs changed")
            elif row["provider_id"]:
                return str(row["provider_id"])
            elif row["state"] != "prepared":
                raise OperationBlockedError("batch is not eligible for submission")
        self.ledger.prepare(request, now=now)
        if self.ledger.state(request.key) == "rejected":
            with self.connection:
                self.connection.execute(
                    "UPDATE batches SET state='rejected' WHERE batch_key=?", (key,)
                )
            raise OperationBlockedError("batch submission was rejected")
        self.ledger.claim_send(request.key, now=now)
        try:
            status, received, retry = self._request("POST", "batches", data=body)
        except (httpx.HTTPError, ValueError):
            raise OperationBlockedError("batch submission result is unknown") from None
        if status in (400, 401, 402, 403, 404, 413, 429):
            refusal = ProviderRejectionError(status, _delay(retry, default=60))
            self.ledger.reject(request.key, refusal, now=now)
            if self.ledger.state(request.key) == "rejected":
                with self.connection:
                    self.connection.execute(
                        "UPDATE batches SET state='rejected' WHERE batch_key=?", (key,)
                    )
            raise refusal
        provider_id = received.get("id")
        if (
            status != 202
            or not isinstance(provider_id, str)
            or not _ID.fullmatch(provider_id)
            or received.get("model") != tariff.model
            or received.get("endpoint") != endpoint
        ):
            raise OperationBlockedError("batch submission result is unknown")
        expires_at = received.get("expires_at")
        deadline = min(now + 96 * 3600, expires_at) if isinstance(expires_at, int) else now + 86400
        with self.connection:
            self.connection.execute(
                "UPDATE batches SET state='submitted',provider_id=?,expires_at=? WHERE batch_key=?",
                (provider_id, deadline, key),
            )
        return provider_id

    def attach_confirmed(
        self, key: str, metadata: dict[str, Any], *, confirmed_body_hash: str, now: float
    ) -> None:
        """Recover a missing ID only after the actual remote request was verified."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            batch = self._batch(key)
            provider_id = metadata.get("id")
            if (
                batch["state"] != "prepared"
                or self.ledger.state(f"batch:{key}") != "unknown"
                or batch["body_hash"] != confirmed_body_hash
                or batch["model"] != metadata.get("model")
                or batch["endpoint"] != metadata.get("endpoint")
                or not isinstance(provider_id, str)
                or not _ID.fullmatch(provider_id)
            ):
                raise OperationBlockedError("external metadata cannot confirm the prepared batch")
            self.connection.execute(
                "UPDATE batches SET state='submitted',provider_id=?,expires_at=? WHERE batch_key=?",
                (provider_id, now + 86400, key),
            )

    def poll_page(self, key: str, *, now: float | None = None) -> str:
        now = time.time() if now is None else now
        batch = self._batch(key)
        if batch["state"] in ("read", "settled"):
            return str(batch["state"])
        if batch["state"] != "submitted":
            raise OperationBlockedError("provider batch ID is unavailable")
        if batch["read_failures"] >= 5 or now > batch["expires_at"] + 600:
            raise OperationBlockedError("batch polling needs reconciliation")
        if now < batch["next_poll_at"]:
            return "waiting"
        cursor = batch["cursor"]
        params: dict[str, Any] = {"limit": 100}
        if cursor is not None:
            params["cursor"] = cursor
        try:
            status, page, retry = self._request(
                "GET",
                f"batches/{batch['provider_id']}/results",
                params=params,
            )
        except (httpx.HTTPError, ValueError):
            status, page, retry = 503, {}, None
        if status == 409 or status == 429 or status >= 500:
            with self.connection:
                self.connection.execute(
                    "UPDATE batches SET next_poll_at=?,read_failures=read_failures+? "
                    "WHERE batch_key=? AND state='submitted' AND cursor IS ?",
                    (now + _delay(retry, default=60), int(status != 409), key, cursor),
                )
            return "waiting"
        if status != 200:
            raise OperationBlockedError(f"batch results unavailable ({status})")
        return self._record_page(key, cursor, page)

    def _record_page(self, key: str, cursor: str | None, page: dict[str, Any]) -> str:
        rows, more, next_cursor = page.get("data"), page.get("has_more"), page.get("next_cursor")
        if (
            not isinstance(rows, list)
            or type(more) is not bool
            or (
                more
                and (not isinstance(next_cursor, str) or not next_cursor or len(next_cursor) > 1024)
            )
            or (not more and next_cursor is not None)
        ):
            raise OperationBlockedError("invalid batch pagination response")
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            batch = self._batch(key)
            if batch["state"] != "submitted" or batch["cursor"] != cursor:
                return str(batch["state"])
            self.connection.execute("INSERT INTO batch_pages VALUES (?,?)", (key, cursor or ""))
            if (
                more
                and self.connection.execute(
                    "SELECT 1 FROM batch_pages WHERE batch_key=? AND cursor=?", (key, next_cursor)
                ).fetchone()
            ):
                raise OperationBlockedError("batch pagination cursor repeated")
            for item in rows:
                if not isinstance(item, dict) or not isinstance(item.get("custom_id"), str):
                    raise OperationBlockedError("batch row lacks a custom ID")
                success = item.get("response")
                error = item.get("error")
                if isinstance(success, dict) and error is None:
                    if success.get("status_code") != 200 or not isinstance(
                        success.get("body"), dict
                    ):
                        raise OperationBlockedError("batch row has an invalid response body")
                    result = {"response": success["body"]}
                elif isinstance(error, dict) and success is None:
                    result = {"error": "provider_item_failed"}
                else:
                    raise OperationBlockedError("batch row has ambiguous result state")
                changed = self.connection.execute(
                    "UPDATE batch_items SET result_json=? WHERE batch_key=? AND custom_id=? "
                    "AND result_json IS NULL",
                    (canonical_json(result), key, item["custom_id"]),
                )
                if changed.rowcount != 1:
                    raise OperationBlockedError("duplicate or unexpected custom ID")
            if (
                not more
                and self.connection.execute(
                    "SELECT 1 FROM batch_items WHERE batch_key=? AND result_json IS NULL", (key,)
                ).fetchone()
            ):
                raise OperationBlockedError("final batch page omitted request IDs")
            state = "submitted" if more else "read"
            self.connection.execute(
                "UPDATE batches SET cursor=?,state=?,next_poll_at=0,read_failures=0 WHERE batch_key=?",
                (next_cursor, state, key),
            )
            return state

    def results(self, key: str) -> dict[str, Any]:
        return {
            row[0]: json.loads(row[1])
            for row in self.connection.execute(
                "SELECT custom_id,result_json FROM batch_items WHERE batch_key=? "
                "AND result_json IS NOT NULL ORDER BY custom_id",
                (key,),
            )
        }

    def reconcile_known(
        self, key: str, *, byok_invoice: Decimal | None = None, allow_pending_cost: bool = False
    ) -> None:
        """Find the exact provider ID in the metadata-only listing."""
        batch = self._batch(key)
        if batch["state"] not in ("read", "settled"):
            raise OperationBlockedError("batch results are not complete")
        params: dict[str, Any] = {"limit": 100}
        seen: set[str] = set()
        for _ in range(5):
            status, payload, _ = self._request("GET", "batches", params=params)
            data = payload.get("data")
            if status != 200 or not isinstance(data, list):
                raise OperationBlockedError("batch billing metadata is unavailable")
            for entry in data:
                if isinstance(entry, dict) and entry.get("id") == batch["provider_id"]:
                    self.settle(
                        key,
                        entry,
                        byok_invoice=byok_invoice,
                        allow_pending_cost=allow_pending_cost,
                    )
                    return
            cursor = payload.get("last_id")
            if not payload.get("has_more") or not isinstance(cursor, str) or cursor in seen:
                break
            seen.add(cursor)
            params["after"] = cursor
        raise OperationBlockedError("batch billing metadata was not located")

    def settle(
        self,
        key: str,
        metadata: dict[str, Any],
        *,
        byok_invoice: Decimal | None = None,
        allow_pending_cost: bool = False,
    ) -> None:
        """Use confirmed batch metadata and, for BYOK, the upstream invoice amount."""
        batch = self._batch(key)
        if (
            batch["state"] not in ("read", "settled")
            or metadata.get("id") != batch["provider_id"]
            or metadata.get("model") != batch["model"]
            or metadata.get("endpoint") != batch["endpoint"]
            or metadata.get("status") != "completed"
        ):
            raise OperationBlockedError("batch metadata does not confirm this completed job")
        usage = metadata.get("usage")
        if (
            not isinstance(usage, dict)
            or "cost" not in usage
            or type(usage.get("is_byok")) is not bool
        ):
            raise OperationBlockedError("batch settlement has no confirmed usage")
        broker_fee = usd_nanos(Decimal(str(usage["cost"])))
        fee: int | None = broker_fee
        if usage["is_byok"]:
            if byok_invoice is None:
                if not allow_pending_cost:
                    raise OperationBlockedError("upstream BYOK invoice is required")
                fee = None
            else:
                fee = broker_fee + usd_nanos(byok_invoice)
        self.ledger.settle(
            f"batch:{key}",
            Receipt(f"openrouter-batch:{batch['provider_id']}", fee, {"byok": usage["is_byok"]}),
        )
        with self.connection:
            self.connection.execute("UPDATE batches SET state='settled' WHERE batch_key=?", (key,))

    def completed_item(self, key: str, custom_id: str) -> Receipt:
        batch = self._batch(key)
        if batch["state"] != "settled":
            raise OperationBlockedError("batch is awaiting completion")
        entry = self.results(key).get(custom_id, {})
        if "response" not in entry:
            raise OperationBlockedError("batch item was not successfully executed")
        saved = self.ledger.claim_send(f"batch:{key}")
        if saved is None:
            raise OperationBlockedError("batch receipt is unavailable")
        return Receipt(saved.id, saved.actual_nanos, entry["response"])


def _delay(value: str | None, *, default: float) -> float:
    if value is None:
        return default
    try:
        seconds = float(value)
    except ValueError:
        return default
    if not 0 <= seconds < float("inf"):
        return default
    return max(1.0, seconds)
