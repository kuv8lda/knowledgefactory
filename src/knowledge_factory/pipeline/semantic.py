"""Versioned embeddings and HDBSCAN over complete texts selected by a wave."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np
import numpy.typing as npt
from sklearn.cluster import HDBSCAN
from threadpoolctl import threadpool_limits

from ..core.operations import (
    BudgetBlockedError,
    OperationBlockedError,
    OperationLedger,
    OperationRequest,
    ProviderRejectionError,
    Tariff,
    canonical_json,
    request_fingerprint,
)
from ..measurement_embeddings import chunks
from .quick import TEXT_VERSION, cue_text_hash, normalized_cue_text

if TYPE_CHECKING:
    from ..core.llm import LlmClient
    from ..core.sqlite_store import Claim, SQLiteStore

EMBEDDING_VERSION = "embed-byte6000-l2-v1"
CLUSTER_VERSION = "hdbscan-euclidean-kdtree-v1"
FloatVector = npt.NDArray[np.float32]


@dataclass(frozen=True)
class Membership:
    video_id: str
    representative_id: str
    noise: bool


def _checked_vector(data: Any, dimensions: int) -> FloatVector:
    if not isinstance(data, (list, tuple, np.ndarray)):
        raise ValueError("embedding must be a numeric sequence")
    if np.asarray(data).dtype.kind not in "fiu":
        raise ValueError("embedding values must be numeric")
    with np.errstate(over="ignore", invalid="ignore"):
        vector = np.asarray(data, dtype=np.float32)
    if vector.shape != (dimensions,) or not np.isfinite(vector).all() or not np.any(vector):
        raise ValueError("embedding has invalid dimensions, values, or norm")
    return vector


def cluster_vectors(
    vectors: Mapping[str, Sequence[float] | FloatVector], dimensions: int, *, min_size: int = 5
) -> tuple[Membership, ...]:
    if type(dimensions) is not int or not 1 <= dimensions <= 8192 or min_size < 2:
        raise ValueError("invalid vector dimensions or minimum cluster size")
    if not vectors:
        return ()
    ids = sorted(vectors)
    matrix = np.stack([_checked_vector(vectors[video_id], dimensions) for video_id in ids])
    if len(ids) < min_size:
        return tuple(Membership(video_id, video_id, True) for video_id in ids)
    with threadpool_limits(limits=1):
        labels = HDBSCAN(
            min_cluster_size=min_size, metric="euclidean", algorithm="kd_tree", n_jobs=1
        ).fit_predict(matrix)
    assigned: list[Membership] = []
    clusters: dict[int, list[int]] = defaultdict(list)
    for i, label in enumerate(labels):
        if label == -1:
            assigned.append(Membership(ids[i], ids[i], True))
        else:
            clusters[int(label)].append(i)
    for members in clusters.values():
        group = matrix[members]
        center = group.mean(axis=0, dtype=np.float64)
        distances = np.sum((group - center) ** 2, axis=1)
        representative = ids[members[int(np.argmin(distances))]]
        assigned.extend(Membership(ids[i], representative, False) for i in members)
    return tuple(sorted(assigned, key=lambda member: member.video_id))


def exact_sources(queue: SQLiteStore, text_sha256: str) -> tuple[str, ...]:
    """Keep every source ID; its cue times always come from that video's revision."""
    return tuple(
        row[0]
        for row in queue.connection.execute(
            "SELECT video_id FROM queue WHERE payload_json ->> '$.quick.text_sha256'=? "
            "AND payload_json ->> '$.quick.text_version'=? ORDER BY video_id",
            (text_sha256, TEXT_VERSION),
        )
    )


def embed_step(
    queue: SQLiteStore,
    ledger: OperationLedger,
    client: LlmClient,
    claim: Claim,
    tariff: Tariff,
    dimensions: int,
    *,
    archive: bool = True,
) -> None:
    if claim.status != "quick_done" or not 1 <= dimensions <= 8192:
        raise ValueError("embedding requires Quick completion and valid dimensions")
    text = normalized_cue_text(str(row["text"]) for row in queue.load_cues(claim.video_id))
    if not text or cue_text_hash(text) != claim.payload["quick"]["text_sha256"]:
        raise ValueError("stored cue text does not match the Quick revision")
    identity = (cue_text_hash(text), tariff.model, dimensions, EMBEDDING_VERSION)
    existing = queue.connection.execute(
        "SELECT 1 FROM document_embeddings WHERE text_sha256=? AND model=? AND dimensions=? "
        "AND version=?",
        identity,
    ).fetchone()
    if existing is None:
        accumulator = np.zeros(dimensions, dtype=np.float64)
        try:
            for fragment in chunks(text):
                params = {"model": tariff.model, "input": fragment, "encoding_format": "float"}
                fingerprint = request_fingerprint(["embed", params])
                request = OperationRequest(
                    f"{EMBEDDING_VERSION}:{dimensions}:{fingerprint}",
                    "embedding",
                    fingerprint,
                    tariff,
                    len(canonical_json(params).encode()) + 128,
                    0,
                    archive=archive,
                )
                receipt = client.managed_embed(ledger, request, params)
                vector = _checked_vector(receipt.result["data"][0]["embedding"], dimensions)
                accumulator += vector.astype(np.float64) * len(fragment.encode())
        except (BudgetBlockedError, OperationBlockedError, ProviderRejectionError):
            queue.release(claim, delay_seconds=60)
            return
        except (IndexError, KeyError, TypeError, ValueError):
            queue.retry(claim, "parse_error", max_retries=1)
            return
        norm = np.linalg.norm(accumulator)
        if not np.isfinite(norm) or norm <= 0:
            queue.retry(claim, "parse_error", max_retries=1)
            return
        encoded = (accumulator / norm).astype("<f4").tobytes()
        with queue.connection:
            queue.connection.execute(
                "INSERT INTO document_embeddings VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
                (*identity, encoded),
            )
    queue.checkpoint(claim, "fetched_full", {"embedding_version": EMBEDDING_VERSION})


def cluster_wave(
    queue: SQLiteStore, wave_id: str, model: str, dimensions: int, *, min_size: int = 5
) -> str:
    run_id = request_fingerprint(
        [wave_id, model, dimensions, EMBEDDING_VERSION, CLUSTER_VERSION, min_size]
    )
    if queue.connection.execute("SELECT 1 FROM cluster_runs WHERE run_id=?", (run_id,)).fetchone():
        return run_id
    if not queue.connection.execute("SELECT 1 FROM waves WHERE wave_id=?", (wave_id,)).fetchone():
        raise ValueError("selection wave does not exist")
    vectors: dict[str, FloatVector] = {}
    for row in queue.connection.execute(
        "SELECT c.video_id,e.vector FROM wave_candidates c LEFT JOIN document_embeddings e "
        "ON c.text_sha256=e.text_sha256 AND e.model=? AND e.dimensions=? AND e.version=? "
        "WHERE c.wave_id=? AND c.selected=1 ORDER BY c.video_id",
        (model, dimensions, EMBEDDING_VERSION, wave_id),
    ):
        if row["vector"] is None:
            raise OperationBlockedError("selected wave still lacks compatible embeddings")
        vectors[row["video_id"]] = np.frombuffer(row["vector"], dtype="<f4")
    members = cluster_vectors(vectors, dimensions, min_size=min_size)
    with queue.connection:
        queue.connection.execute("BEGIN IMMEDIATE")
        inserted = queue.connection.execute(
            "INSERT INTO cluster_runs VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            (run_id, wave_id, model, dimensions, EMBEDDING_VERSION, CLUSTER_VERSION, min_size),
        )
        if inserted.rowcount:
            queue.connection.executemany(
                "INSERT INTO cluster_members VALUES (?,?,?,?)",
                ((run_id, m.video_id, m.representative_id, int(m.noise)) for m in members),
            )
    return run_id
