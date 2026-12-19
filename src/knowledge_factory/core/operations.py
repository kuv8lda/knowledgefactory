"""Durable intents and USD budgets for Personal 1.0 provider operations."""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .sqlite_store import SQLiteStore

OPERATIONS_SCHEMA = (
    """
    CREATE TABLE budget_limits (
        period TEXT PRIMARY KEY,
        limit_nanos INTEGER NOT NULL CHECK(limit_nanos >= 0),
        protected_nanos INTEGER NOT NULL CHECK(protected_nanos BETWEEN 0 AND limit_nanos)
    )
    """,
    """
    CREATE TABLE operations (
        operation_key TEXT PRIMARY KEY,
        period TEXT NOT NULL REFERENCES budget_limits(period),
        stage TEXT NOT NULL,
        model TEXT NOT NULL,
        request_hash TEXT NOT NULL,
        tariff_json TEXT NOT NULL,
        input_units INTEGER NOT NULL,
        output_units INTEGER NOT NULL,
        priority INTEGER NOT NULL CHECK(priority IN (0,1)),
        reserve_nanos INTEGER NOT NULL CHECK(reserve_nanos >= 0),
        actual_nanos INTEGER CHECK(actual_nanos >= 0),
        state TEXT NOT NULL CHECK(state IN ('prepared','unknown','settled','rejected')),
        attempts INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        next_attempt_at REAL NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        receipt_id TEXT UNIQUE,
        result_json TEXT,
        rejection_code INTEGER
    )
    """,
    "CREATE INDEX operations_by_period ON operations(period, state, priority)",
)
_NANOS_PER_DOLLAR = 1_000_000_000
_MAX_MONEY = 1_000_000_000_000_000
_MAX_ATTEMPTS = 3
_RETRY_WINDOW = 600


class BudgetBlockedError(RuntimeError):
    """The operation lacks a known tariff, allocation or sufficient balance."""


class OperationBlockedError(RuntimeError):
    """The requested transition is unsafe or the operation requires reconciliation."""


class ProviderRejectionError(Exception):
    """The provider explicitly refused the request without executing it."""

    def __init__(self, status: int, retry_after: float | None = None) -> None:
        super().__init__(f"provider refused operation ({status})")
        self.status = status
        self.retry_after = retry_after


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def request_fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _money_amount(value: int) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_MONEY:
        raise ValueError("money must be a nonnegative integer number of USD nanodollars")
    return value


def usd_nanos(value: Decimal) -> int:
    if not value.is_finite() or not 0 <= value <= Decimal(_MAX_MONEY) / _NANOS_PER_DOLLAR:
        raise ValueError("invalid USD amount")
    return int((value * _NANOS_PER_DOLLAR).to_integral_value(rounding=ROUND_CEILING))


@dataclass(frozen=True)
class Tariff:
    version: str
    model: str
    input_nanos: int
    output_nanos: int
    units_per_price: int = 1_000_000

    def quote(self, input_units: int, output_units: int) -> int:
        if not self.version or not self.model:
            raise BudgetBlockedError("tariff version and model are required")
        _money_amount(self.input_nanos)
        _money_amount(self.output_nanos)
        if any(type(n) is not int or not 0 <= n < 2**63 for n in (input_units, output_units)):
            raise ValueError("token or character bounds must be nonnegative integers")
        if type(self.units_per_price) is not int or self.units_per_price <= 0:
            raise ValueError("tariff denominator must be a positive integer")
        subtotal = input_units * self.input_nanos + output_units * self.output_nanos
        return _money_amount((subtotal + self.units_per_price - 1) // self.units_per_price)


@dataclass(frozen=True)
class OperationRequest:
    key: str
    stage: str
    request_hash: str
    tariff: Tariff
    input_units: int
    output_units: int
    archive: bool = False
    priority: bool = False


@dataclass(frozen=True)
class Receipt:
    id: str
    actual_nanos: int | None
    result: dict[str, Any]


class OperationLedger:
    def __init__(self, store: SQLiteStore) -> None:
        self.connection = store.connection

    def configure(self, period: str, limit_nanos: int, *, protected_nanos: int = 0) -> None:
        """Set the archive or an explicit UTC calendar-month allocation."""
        if period != "archive" and datetime.strptime(period, "%Y-%m").strftime("%Y-%m") != period:
            raise ValueError("expected archive or an ISO year-month")
        _money_amount(limit_nanos)
        _money_amount(protected_nanos)
        if protected_nanos > limit_nanos or (period == "archive" and protected_nanos):
            raise ValueError("invalid protected daily allocation")
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self.connection.execute(
                "INSERT INTO budget_limits VALUES (?,?,?) ON CONFLICT(period) DO UPDATE SET "
                "limit_nanos=excluded.limit_nanos,protected_nanos=excluded.protected_nanos",
                (period, limit_nanos, protected_nanos),
            )

    def totals(self, period: str) -> dict[str, int]:
        row = self.connection.execute(
            "SELECT coalesce(sum(actual_nanos),0) AS spent, "
            "coalesce(sum(CASE WHEN actual_nanos IS NULL THEN reserve_nanos ELSE 0 END),0)"
            " AS reserved, coalesce(sum(CASE WHEN priority=0 THEN "
            "coalesce(actual_nanos,reserve_nanos) ELSE 0 END),0) AS ordinary "
            "FROM operations WHERE period=? AND state!='rejected'",
            (period,),
        ).fetchone()
        return dict(row)

    def prepare(self, request: OperationRequest, *, now: float | None = None) -> None:
        if not request.key or not request.stage or not request.request_hash:
            raise ValueError("operation key, stage and request fingerprint are required")
        quoted = request.tariff.quote(request.input_units, request.output_units)
        tariff_json = canonical_json(asdict(request.tariff))
        identity = (
            request.stage,
            request.tariff.model,
            request.request_hash,
            tariff_json,
            request.input_units,
            request.output_units,
            int(request.priority),
        )
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            now = time.time() if now is None else now
            period = (
                "archive" if request.archive else datetime.fromtimestamp(now, UTC).strftime("%Y-%m")
            )
            old = self.connection.execute(
                "SELECT stage,model,request_hash,tariff_json,input_units,output_units,priority,period "
                "FROM operations WHERE operation_key=?",
                (request.key,),
            ).fetchone()
            if old is not None:
                if tuple(old)[:-1] != identity or (old["period"] == "archive") != request.archive:
                    raise OperationBlockedError(
                        "operation key already identifies a different request"
                    )
                return
            self._check_restore()
            self._check_limit(period, quoted, request.priority)
            self.connection.execute(
                "INSERT INTO operations (operation_key,period,stage,model,request_hash,tariff_json,"
                "input_units,output_units,priority,reserve_nanos,state,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,'prepared',?,?)",
                (request.key, period, *identity, quoted, now, now),
            )

    def _check_restore(self) -> None:
        if self.connection.execute("SELECT 1 FROM restore_fence LIMIT 1").fetchone():
            raise OperationBlockedError("restore requires external operation reconciliation")

    def _check_limit(self, period: str, additional_nanos: int, priority: bool) -> None:
        limit = self.connection.execute(
            "SELECT limit_nanos,protected_nanos FROM budget_limits WHERE period=?", (period,)
        ).fetchone()
        if limit is None:
            raise BudgetBlockedError("no budget configured for this period")
        totals = self.totals(period)
        if totals["spent"] + totals["reserved"] + additional_nanos > limit["limit_nanos"]:
            raise BudgetBlockedError("insufficient budget")
        if not priority and (
            totals["ordinary"] + additional_nanos > limit["limit_nanos"] - limit["protected_nanos"]
        ):
            raise BudgetBlockedError("daily allocation is protected")
        if self.connection.execute(
            "SELECT 1 FROM operations WHERE actual_nanos > reserve_nanos LIMIT 1"
        ).fetchone():
            raise BudgetBlockedError("provider cost exceeded a reserved bound")

    def _get(self, key: str) -> Any:
        row = self.connection.execute(
            "SELECT * FROM operations WHERE operation_key=?", (key,)
        ).fetchone()
        if row is None:
            raise OperationBlockedError("operation has no prepared intent")
        return row

    def state(self, key: str) -> str:
        return str(self._get(key)["state"])

    def claim_send(self, key: str, *, now: float | None = None) -> Receipt | None:
        """Commit uncertainty before crossing the transport boundary."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            now = time.time() if now is None else now
            row = self._get(key)
            if row["state"] == "settled":
                return Receipt(
                    row["receipt_id"], row["actual_nanos"], json.loads(row["result_json"])
                )
            self._check_restore()
            if row["state"] != "prepared" or row["next_attempt_at"] > now:
                raise OperationBlockedError("operation is not eligible for submission")
            live_period = datetime.fromtimestamp(now, UTC).strftime("%Y-%m")
            if row["period"] not in ("archive", live_period):
                # Reallocate a confirmed unsent operation. Unknown reservations stay in their month.
                self._check_limit(live_period, row["reserve_nanos"], bool(row["priority"]))
            else:
                self._check_limit(row["period"], 0, bool(row["priority"]))
            period = "archive" if row["period"] == "archive" else live_period
            self.connection.execute(
                "UPDATE operations SET period=?,state='unknown',attempts=attempts+1,updated_at=? "
                "WHERE operation_key=?",
                (period, now, key),
            )
        return None

    def settle(self, key: str, receipt: Receipt, *, now: float | None = None) -> None:
        if not receipt.id:
            raise ValueError("provider receipt ID is required")
        actual = _money_amount(receipt.actual_nanos) if receipt.actual_nanos is not None else None
        result = canonical_json(receipt.result)
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            now = time.time() if now is None else now
            row = self._get(key)
            if row["state"] == "settled":
                if (row["receipt_id"], row["result_json"]) != (receipt.id, result):
                    raise OperationBlockedError("receipt conflicts with recorded operation state")
                if row["actual_nanos"] == actual or actual is None:
                    return
                if row["actual_nanos"] is not None:
                    raise OperationBlockedError("confirmed receipt cost cannot be changed")
                self.connection.execute(
                    "UPDATE operations SET actual_nanos=?,updated_at=? WHERE operation_key=?",
                    (actual, now, key),
                )
                return
            if row["state"] != "unknown":
                raise OperationBlockedError("receipt conflicts with recorded operation state")
            if self.connection.execute(
                "SELECT 1 FROM operations WHERE receipt_id=?", (receipt.id,)
            ).fetchone():
                raise OperationBlockedError("receipt is already assigned to an operation")
            self.connection.execute(
                "UPDATE operations SET state='settled',receipt_id=?,actual_nanos=?,result_json=?,"
                "updated_at=? WHERE operation_key=?",
                (receipt.id, actual, result, now, key),
            )

    def charge_confirmed(self, key: str) -> bool:
        row = self._get(key)
        return bool(
            row["state"] == "settled"
            and row["actual_nanos"] is not None
            and row["actual_nanos"] <= row["reserve_nanos"]
            and not row["receipt_id"].startswith("tts-artifact:")
        )

    def reconcile_speech(
        self, key: str, request_hash: str, generation_id: str, actual_nanos: int
    ) -> None:
        """Match a separately checked bill, including audio received without a provider ID."""
        actual = _money_amount(actual_nanos)
        if not generation_id.strip() or len(generation_id) > 256:
            raise ValueError("provider generation ID required")
        receipt_id = f"tts:{generation_id}"
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self._get(key)
            if (
                row["stage"] != "tts"
                or row["state"] != "settled"
                or request_hash != row["request_hash"]
                or (row["actual_nanos"] is not None and row["actual_nanos"] != actual)
                or (
                    row["receipt_id"] != receipt_id
                    and not row["receipt_id"].startswith("tts-artifact:")
                )
                or self.connection.execute(
                    "SELECT 1 FROM operations WHERE receipt_id=? AND operation_key<>?",
                    (receipt_id, key),
                ).fetchone()
            ):
                raise OperationBlockedError("speech bill does not match the recorded intent")
            if row["receipt_id"] != receipt_id or row["actual_nanos"] is None:
                self.connection.execute(
                    "UPDATE operations SET receipt_id=?,actual_nanos=?,updated_at=? "
                    "WHERE operation_key=?",
                    (receipt_id, actual, time.time(), key),
                )

    def reject(
        self, key: str, refusal: ProviderRejectionError, *, now: float | None = None
    ) -> None:
        if refusal.status not in (400, 401, 402, 403, 404, 413, 429):
            raise ValueError("ambiguous failures cannot release a reservation")
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            now = time.time() if now is None else now
            row = self._get(key)
            if row["state"] != "unknown":
                raise OperationBlockedError("operation did not enter the transport boundary")
            delay = 2 ** row["attempts"]
            if refusal.retry_after is not None and math.isfinite(refusal.retry_after):
                delay = max(delay, refusal.retry_after)
            retry_at = now + delay
            retry = (
                refusal.status == 429
                and row["attempts"] < _MAX_ATTEMPTS
                and retry_at <= row["created_at"] + _RETRY_WINDOW
            )
            self.connection.execute(
                "UPDATE operations SET state=?,rejection_code=?,next_attempt_at=?,updated_at=? "
                "WHERE operation_key=?",
                (
                    "prepared" if retry else "rejected",
                    refusal.status,
                    retry_at if retry else 0,
                    now,
                    key,
                ),
            )

    def execute(
        self,
        request: OperationRequest,
        send: Callable[[], Receipt],
        *,
        clock: Callable[[], float] = time.time,
    ) -> Receipt:
        self.prepare(request, now=clock())
        saved = self.claim_send(request.key, now=clock())
        if saved is not None:
            return saved
        try:
            receipt = send()
        except ProviderRejectionError as refusal:
            self.reject(request.key, refusal, now=clock())
            raise
        except Exception:
            raise OperationBlockedError("submission result is unknown") from None
        self.settle(request.key, receipt, now=clock())
        return receipt
