"""Local command boundaries for optional research and owner memory."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import TYPE_CHECKING, cast

import httpx

from ..core.paths import get_home
from . import private, research
from .discovery import search_public

if TYPE_CHECKING:
    from argparse import ArgumentParser, Namespace
    from typing import Literal


def _run(args: Namespace) -> int:
    root = get_home(create=False) / "config.local"
    try:
        if args.command == "research":
            path = root / "research.sqlite3"
            if args.action == "submit":
                response: object = research.enqueue(
                    path, research.Request.model_validate_json(Path(args.value).read_text())
                )
            elif args.action == "web":
                with httpx.Client(timeout=15) as client:
                    response = search_public(args.value, client)
            elif args.action == "corpus":
                response = research.search_corpus(
                    root.parent / "data/state/queue.sqlite3", args.value
                )
            else:
                response = research.dossier(path, args.value)
        else:
            path = root / "pdi.sqlite3"
            if args.action == "save":
                response = {
                    "revision": private.save(
                        path,
                        private.Record.model_validate_json(Path(args.value).read_text()),
                        approved=args.approve,
                    )
                }
            elif args.action == "show":
                response = private.inspect_record(path, args.value)
            elif args.action == "guide":
                if args.value not in ("record", "understand", "practice"):
                    raise ValueError("unknown guidance intent")
                response = private.guidance(
                    cast("Literal['record', 'understand', 'practice']", args.value),
                    independent=args.independent,
                )
            else:
                response = {"removed": private.delete(path, args.value)}
        print(json.dumps(response, ensure_ascii=False))
        return 0
    except (OSError, sqlite3.Error, ValueError, httpx.HTTPError):
        print(
            "Local request could not be completed. Check the input, permissions and record state.",
            file=sys.stderr,
        )
        return 2


def register(parser: ArgumentParser, name: str) -> None:
    actions = (
        ("submit", "show", "corpus", "web")
        if name == "research"
        else ("save", "show", "delete", "guide")
    )
    parser.add_argument("action", choices=actions)
    parser.add_argument("value", help="Input JSON file or record ID")
    if name == "pdi":
        parser.add_argument(
            "--independent", action="store_true", help="Use fewer hints in practice"
        )
        parser.add_argument(
            "--approve", action="store_true", help="Confirm an experiment or stable assessment"
        )
    parser.set_defaults(func=_run)
