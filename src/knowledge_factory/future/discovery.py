"""One bounded Crossref metadata lookup for an explicitly submitted public query."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

_DOI = re.compile(r"10\.\d{4,9}/[^\s?#<>]{1,250}\Z", re.I)


def search_public(query: str, client: httpx.Client) -> list[dict[str, Any]]:
    query = query.strip()
    if not 3 <= len(query) <= 300:
        raise ValueError("enter a public search phrase between 3 and 300 characters")
    collected = bytearray()
    with client.stream(
        "GET",
        "https://api.crossref.org/works",
        params={
            "query.bibliographic": query,
            "rows": 15,
            "select": "DOI,title,type,published,reference",
        },
        headers={"Accept": "application/json"},
        follow_redirects=False,
    ) as response:
        response.raise_for_status()
        for block in response.iter_bytes(chunk_size=65536):
            collected.extend(block)
            if len(collected) > 1_000_000:
                raise ValueError("source metadata response exceeded the size bound")
    payload = json.loads(collected)
    if not isinstance(payload, dict) or not isinstance(payload.get("message"), dict):
        raise ValueError("unexpected source metadata response")
    items = payload["message"].get("items")
    if not isinstance(items, list):
        raise ValueError("unexpected source result list")
    result = []
    for item in items[:15]:
        if not isinstance(item, dict):
            continue
        doi = item.get("DOI")
        titles = item.get("title")
        if not isinstance(doi, str) or not _DOI.fullmatch(doi) or not isinstance(titles, list):
            continue
        refs = item.get("reference")
        result.append(
            {
                "doi": doi,
                "url": f"https://doi.org/{doi}",
                "title": titles[0][:400] if titles and isinstance(titles[0], str) else "",
                "document_type": item.get("type"),
                "published": item.get("published"),
                "cited_dois": [
                    ref["DOI"]
                    for ref in (refs[:60] if isinstance(refs, list) else [])
                    if isinstance(ref, dict)
                    and isinstance(ref.get("DOI"), str)
                    and _DOI.fullmatch(ref["DOI"])
                ],
                "access": "metadata",
            }
        )
    return result
