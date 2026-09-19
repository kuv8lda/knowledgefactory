from __future__ import annotations
import json
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional

MAP_DIR = Path(__file__).resolve().parent.parent / ".hermes" / "okf" / "map"
NODES_FILE = MAP_DIR / "nodes.jsonl"
EDGES_FILE = MAP_DIR / "edges.jsonl"


def ensure_map_dirs() -> None:
    MAP_DIR.mkdir(parents=True, exist_ok=True)


def add_node(concept: str, source_url: str, topic: str, confidence: float = 0.5) -> dict:
    ensure_map_dirs()
    concept_norm = concept.strip().lower()
    node = {
        "concept": concept_norm,
        "topic": topic,
        "frequency": 1,
        "sources": [source_url],
        "status": "unvalidated",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    existing = find_node(concept_norm)
    if existing:
        existing["frequency"] += 1
        if source_url not in existing["sources"]:
            existing["sources"].append(source_url)
        existing["updated_at"] = datetime.now(timezone.utc).isoformat()
        return existing

    with NODES_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(node, ensure_ascii=False) + "\n")
    return node


def find_node(concept: str) -> Optional[dict]:
    if not NODES_FILE.exists():
        return None
    concept_norm = concept.strip().lower()
    with NODES_FILE.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            node = json.loads(line)
            if node.get("concept") == concept_norm:
                return node
    return None


def add_edge(source: str, target: str, relation: str, source_url: str) -> None:
    ensure_map_dirs()
    edge = {
        "source": source.strip().lower(),
        "target": target.strip().lower(),
        "relation": relation,
        "source_url": source_url,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    with EDGES_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(edge, ensure_ascii=False) + "\n")


def update_node_status(concept: str, status: str) -> None:
    ensure_map_dirs()
    if not NODES_FILE.exists():
        return
    concept_norm = concept.strip().lower()
    lines = []
    with NODES_FILE.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            node = json.loads(line)
            if node.get("concept") == concept_norm:
                node["status"] = status
                node["updated_at"] = datetime.now(timezone.utc).isoformat()
            lines.append(json.dumps(node, ensure_ascii=False))
    with NODES_FILE.open("w", encoding="utf-8") as f:
        for line in lines:
            f.write(line + "\n")


def load_nodes() -> list[dict]:
    if not NODES_FILE.exists():
        return []
    nodes = []
    with NODES_FILE.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            nodes.append(json.loads(line))
    return nodes


def load_edges() -> list[dict]:
    if not EDGES_FILE.exists():
        return []
    edges = []
    with EDGES_FILE.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            edges.append(json.loads(line))
    return edges
