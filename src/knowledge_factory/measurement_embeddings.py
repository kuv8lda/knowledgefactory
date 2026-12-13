"""Sequential, budget-fenced OpenRouter embeddings for the Sprint 1 sample."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

from .measurement import digest, resources, save_json, verify_sample

MODEL = "openai/text-embedding-3-small"


def chunks(text: str) -> Iterator[str]:
    """UTF-8 byte bound upper-bounds byte-level BPE tokens without truncation."""
    buffer: list[str] = []
    size = 0
    for character in text:
        length = len(character.encode())
        if size + length > 6000:
            yield "".join(buffer)
            buffer, size = [], 0
        buffer.append(character)
        size += length
    if buffer:
        yield "".join(buffer)


def measure_embeddings(
    queue: Path,
    output: Path,
    *,
    sample_ids: Sequence[str],
    embed: Callable[[str], dict[str, Any]],
    price: Decimal,
    budget: Decimal = Decimal("1"),
) -> dict[str, Any]:
    """Persist intent before POST. Any uncertain result blocks automatic resume."""
    if not budget.is_finite() or not 0 < budget <= 1:
        raise ValueError("budget must be positive and at most $1")
    if not price.is_finite() or price < 0:
        raise ValueError("invalid price")
    queue, output = queue.resolve(strict=True), output.resolve()
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(output, 0o700)
    # Changing output must not create a fresh budget or bypass unknown receipts.
    authority = queue.parent / ".embedding-authorization.json"
    with (
        (queue.parent / ".embedding-authorization.lock").open("a") as source_lock,
        (output / "embedding.lock").open("a") as lock,
    ):
        try:
            fcntl.flock(source_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("embedding measurement already running") from error
        binding = {"output": str(output)}
        if authority.exists():
            if json.loads(authority.read_text()) != binding:
                raise ValueError("embedding authorization belongs to another output")
        else:
            save_json(authority, binding)
            directory = os.open(queue.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        return _measure_locked(queue, output, embed, price, budget, sample_ids)


def _measure_locked(
    queue: Path,
    output: Path,
    embed: Callable[[str], dict[str, Any]],
    price: Decimal,
    budget: Decimal,
    sample_ids: Sequence[str],
) -> dict[str, Any]:
    import numpy as np

    started = time.monotonic()
    with (
        closing(sqlite3.connect(f"file:{queue}?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(output / "receipts.sqlite3")) as ledger,
    ):
        source.row_factory = sqlite3.Row
        source.execute("BEGIN")
        inventory = source.execute(
            "SELECT video_id,status,payload_json FROM queue ORDER BY video_id"
        ).fetchall()
        if (
            not sample_ids
            or len(sample_ids) > 500
            or len(set(sample_ids)) != len(sample_ids)
            or {row["video_id"] for row in inventory} != set(sample_ids)
        ):
            raise ValueError("queue does not match verified sample")
        if any(row["status"] not in ("fetched", "failed") for row in inventory):
            raise ValueError("fetch sample must finish before embeddings")
        source_identity = hashlib.sha256(
            json.dumps([tuple(row) for row in inventory]).encode()
        ).hexdigest()
        ledger.execute("PRAGMA synchronous=FULL")
        ledger.execute(
            "CREATE TABLE IF NOT EXISTS receipts (key TEXT PRIMARY KEY, state TEXT, reserve TEXT, cost TEXT, tokens INTEGER, vector TEXT)"
        )
        ledger.commit()
        contract = {
            "model": MODEL,
            "price_usd_per_million": str(price),
            "budget_usd": str(budget),
            "source_identity": source_identity,
        }
        contract_path = output / "contract.json"
        if contract_path.exists() and json.loads(contract_path.read_text()) != contract:
            raise ValueError("embedding contract changed")
        save_json(contract_path, contract)
        if ledger.execute("SELECT 1 FROM receipts WHERE state='unknown'").fetchone():
            raise RuntimeError("unknown submission; reconcile before resuming")
        spent = sum(
            (
                Decimal(row[0])
                for row in ledger.execute("SELECT coalesce(cost,reserve) FROM receipts")
            ),
            Decimal(0),
        )
        vectors, video_ids = [], []
        for item in source.execute(
            "SELECT video_id,payload_json FROM queue WHERE status='fetched' ORDER BY rowid"
        ):
            payload = json.loads(item["payload_json"])
            if payload.get("transcript_status") != "ready":
                continue
            cues = source.execute(
                "SELECT text FROM cues WHERE video_id=? AND transcript_sha256=? ORDER BY cue_index",
                (item["video_id"], payload["transcript_sha256"]),
            )
            text = " ".join(row[0] for row in cues)
            parts, weights = [], []
            for text_chunk in chunks(text):
                key = hashlib.sha256((MODEL + item["video_id"] + text_chunk).encode()).hexdigest()
                receipt = ledger.execute(
                    "SELECT vector FROM receipts WHERE key=?", (key,)
                ).fetchone()
                weight = len(text_chunk.encode())
                if receipt:
                    vector = json.loads(receipt[0])
                else:
                    reserve = Decimal(weight + 100) * price / Decimal(1_000_000) * Decimal("1.20")
                    if spent + reserve > budget:
                        raise ValueError("budget exhausted before request")
                    with ledger:
                        ledger.execute(
                            "INSERT INTO receipts VALUES (?, 'unknown', ?, NULL, NULL, NULL)",
                            (key, str(reserve)),
                        )
                    spent += reserve
                    try:
                        response = embed(text_chunk)
                        vector = response["data"][0]["embedding"]
                        vector_array = np.asarray(vector, dtype="float32")
                        if (
                            vector_array.ndim != 1
                            or not vector_array.size
                            or not np.isfinite(vector_array).all()
                        ):
                            raise ValueError("invalid embedding")
                        usage = response["usage"]
                        tokens = usage["prompt_tokens"]
                        if not isinstance(tokens, int) or not 0 <= tokens <= weight + 100:
                            raise ValueError("unexpected usage")
                        cost = (
                            Decimal(str(usage["cost"])) if usage.get("cost") is not None else None
                        )
                        if cost is not None and (not cost.is_finite() or not 0 <= cost <= reserve):
                            raise ValueError("cost exceeded reserved bound")
                    except Exception:
                        raise RuntimeError(
                            "unknown submission; reconcile before resuming"
                        ) from None
                    with ledger:
                        ledger.execute(
                            "UPDATE receipts SET state='done', cost=?, tokens=?, vector=? WHERE key=?",
                            (
                                str(cost) if cost is not None else None,
                                tokens,
                                json.dumps(vector),
                                key,
                            ),
                        )
                    if cost is not None:
                        spent += cost - reserve
                parts.append(vector)
                weights.append(weight)
            if parts:
                mean = np.average(np.asarray(parts, dtype="float32"), axis=0, weights=weights)
                norm = np.linalg.norm(mean)
                if not np.isfinite(norm) or norm == 0:
                    raise ValueError("invalid pooled vector")
                vectors.append((mean / norm).astype("float32"))
                video_ids.append(item["video_id"])
        matrix = np.asarray(vectors, dtype="float32")
        matrix_path = output / "vectors.npy"
        np.save(matrix_path, matrix, allow_pickle=False)
        save_json(
            matrix_path.with_suffix(".provenance.json"),
            {
                "matrix_sha256": digest(matrix_path),
                "model": MODEL,
                "normalization": "L2 of byte-weighted chunk mean",
                "video_ids": video_ids,
            },
        )
        receipts = ledger.execute(
            "SELECT tokens,cost,reserve FROM receipts WHERE state='done'"
        ).fetchall()
        reported = sum((Decimal(row[1]) for row in receipts if row[1] is not None), Decimal(0))
        all_reported = bool(receipts) and all(row[1] is not None for row in receipts)
        total_tokens = sum(row[0] for row in receipts)
        return {
            "model": MODEL,
            "videos": len(video_ids),
            "chunks": len(receipts),
            "tokens": total_tokens,
            "provider_reported_cost_usd": str(reported) if all_reported else None,
            "tariff_estimate_usd": str(Decimal(total_tokens) * price / Decimal(1_000_000)),
            "budget_exposure_usd": str(spent),
            "authorized_budget_usd": str(budget),
            "seconds": time.monotonic() - started,
            "resources": resources(),
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", type=Path, required=True)
    parser.add_argument("--sample", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pricing-snapshot", type=Path, required=True)
    parser.add_argument("--live", action="store_true", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    from .core.config import AppSettings
    from .core.llm import LlmClient

    models = json.loads(args.pricing_snapshot.read_text())["data"]
    model = next(value for value in models if value["id"] == MODEL)
    price = Decimal(model["pricing"]["prompt"]) * 1_000_000
    # Only the runtime-injected OpenRouter key is consumed, never the env file itself.
    settings = AppSettings.model_construct(
        openrouter_api_key=os.environ.get("OPENROUTER_API_KEY", "")
    )
    sample_ids = verify_sample(args.sample, args.manifest, args.report)
    client = LlmClient(settings)
    try:
        result = measure_embeddings(
            args.queue,
            args.output,
            sample_ids=sample_ids,
            embed=lambda text: client.embed(text, model=MODEL),
            price=price,
        )
    finally:
        client.client.close()
    save_json(args.output / "embedding-summary.json", result)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
