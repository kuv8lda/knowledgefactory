from __future__ import annotations
import json
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional

from knowledge_map import (
    MAP_DIR,
    NODES_FILE,
    load_nodes,
    update_node_status,
)

HYPOTHESES_FILE = MAP_DIR / "hypotheses.jsonl"
DIGEST_FILE = MAP_DIR / "weekly_digest.md"


def generate_hypotheses() -> list[dict]:
    nodes = load_nodes()
    unvalidated = [n for n in nodes if n.get("status") == "unvalidated"]
    unvalidated.sort(key=lambda n: n.get("frequency", 0), reverse=True)
    top = unvalidated[:10]
    hypotheses = []
    for node in top:
        hypothesis = {
            "concept": node["concept"],
            "topic": node.get("topic", "general"),
            "frequency": node.get("frequency", 0),
            "sources": node.get("sources", [])[:3],
            "hypothesis": f"Based on {node.get('frequency', 0)} sources, test whether: {node['concept']} holds in your experience this week.",
            "experiment": f"Observe {node['concept']} in 3 real interactions this week and note outcomes.",
            "status": "pending",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        hypotheses.append(hypothesis)
    return hypotheses


def save_hypotheses() -> list[dict]:
    hypotheses = generate_hypotheses()
    with HYPOTHESES_FILE.open("a", encoding="utf-8") as f:
        for h in hypotheses:
            f.write(json.dumps(h, ensure_ascii=False) + "\n")
    return hypotheses


def load_hypotheses() -> list[dict]:
    if not HYPOTHESES_FILE.exists():
        return []
    hypotheses = []
    with HYPOTHESES_FILE.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            hypotheses.append(json.loads(line))
    return hypotheses


def update_hypothesis_status(concept: str, status: str) -> None:
    if not HYPOTHESES_FILE.exists():
        return
    lines = []
    with HYPOTHESES_FILE.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            h = json.loads(line)
            if h.get("concept") == concept:
                h["status"] = status
                h["updated_at"] = datetime.now(timezone.utc).isoformat()
            lines.append(json.dumps(h, ensure_ascii=False))
    with HYPOTHESES_FILE.open("w", encoding="utf-8") as f:
        for line in lines:
            f.write(line + "\n")
    update_node_status(concept, status)


def report_result(concept: str, result: str) -> None:
    status = "validated" if result.lower() in ("confirmed", "true", "yes") else "rejected"
    if result.lower() == "tension":
        status = "tension"
    update_hypothesis_status(concept, status)
    print(f"Updated '{concept}' to status: {status}")


def generate_weekly_digest() -> str:
    nodes = load_nodes()
    hypotheses = load_hypotheses()
    edges = []

    edges_file = MAP_DIR / "edges.jsonl"
    if edges_file.exists():
        with edges_file.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                edges.append(json.loads(line))

    top_concepts = sorted(nodes, key=lambda n: n.get("frequency", 0), reverse=True)[:10]
    tensions = [e for e in edges if e.get("relation") == "contradicts"][:5]
    pending = [h for h in hypotheses if h.get("status") == "pending"][:5]

    lines = [
        f"# Weekly Knowledge Digest — {datetime.now(timezone.utc).strftime('%Y-%m-%d')}",
        "",
        "## Top Concepts This Week",
        "",
    ]
    for node in top_concepts:
        lines.append(f"- **{node['concept']}** (freq: {node.get('frequency', 0)}, topic: {node.get('topic', 'unknown')})")

    lines.extend([
        "",
        "## Tensions & Contradictions",
        "",
    ])
    if tensions:
        for t in tensions:
            lines.append(f"- `{t['source']}` contradicts `{t['target']}` ({t.get('source_url', '')})")
    else:
        lines.append("- No major tensions detected.")

    lines.extend([
        "",
        "## Hypotheses to Test",
        "",
    ])
    if pending:
        for h in pending:
            lines.append(f"- **{h['concept']}**: {h['hypothesis']}")
            lines.append(f"  - Experiment: {h['experiment']}")
    else:
        lines.append("- No pending hypotheses.")

    lines.extend([
        "",
        "## Map Changes",
        "",
        f"- Total nodes: {len(nodes)}",
        f"- Total edges: {len(edges)}",
        f"- Pending hypotheses: {len(pending)}",
        "",
    ])

    digest = "\n".join(lines)
    DIGEST_FILE.write_text(digest, encoding="utf-8")
    return digest


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "report":
        if len(sys.argv) < 4:
            print("Usage: python3 hypotheses.py report <concept> <result>")
            sys.exit(1)
        report_result(sys.argv[2], sys.argv[3])
    elif len(sys.argv) > 1 and sys.argv[1] == "digest":
        print(generate_weekly_digest())
    elif len(sys.argv) > 1 and sys.argv[1] == "generate":
        save_hypotheses()
        print(generate_weekly_digest())
    else:
        print("Commands: report <concept> <result>, digest, generate")
