"""Match quotes to original, contiguous cue ranges in one transcript revision."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import groupby
from typing import Protocol

# Keep existing request identities stable, including uncertain provider submissions.
ALGORITHM = "cue-quote-v1"
PROOF_VERSION = "cue-quote-v2"
_WORD = re.compile(r"[+\-\u2212]?\d+(?:[.,]\d+)*|[^\W\d_]+(?:['\u2019][^\W\d_]+)?|[%°]", re.UNICODE)
_NUMBER = re.compile(r"[+\-\u2212]?\d+(?:[.,]\d+)*\Z")
_CLOCK = re.compile(r"(\d{2,4}):([0-5]\d):([0-5]\d)\Z")
_NEGATION = frozenset(
    {
        "no",
        "not",
        "never",
        "without",
        "none",
        "nor",
        "neither",
        "cannot",
        "hardly",
        "не",
        "ни",
        "нет",
        "никогда",
        "без",
        "нельзя",
        "никак",
    }
)
_NUMBER_WORDS = frozenset(
    {
        "zero",
        "one",
        "two",
        "three",
        "four",
        "five",
        "six",
        "seven",
        "eight",
        "nine",
        "ten",
        "eleven",
        "twelve",
        "twenty",
        "hundred",
        "thousand",
        "million",
        "ноль",
        "один",
        "два",
        "две",
        "три",
        "четыре",
        "пять",
        "шесть",
        "семь",
        "восемь",
        "девять",
        "десять",
        "сто",
        "тысяча",
        "миллион",
    }
)
_UNIT = re.compile(
    r"(?:%|°|[kMmunµμ]?(?:g|W|Hz|J|A|V|mol|L|l|Pa)|mm|cm|m|km|ml|mg|kg|"
    r"s|ms|sec|seconds?|min|minutes?|h|hours?|days?|weeks?|лет|минут[аыу]?|секунд[аыу]?|дней|мг|кг)\Z"
)


@dataclass(frozen=True)
class Cue:
    index: int
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class VerifiedQuote:
    first_cue: int
    last_cue: int
    start: float
    end: float
    text: str
    status: str
    similarity: float


@dataclass(frozen=True)
class Token:
    value: str
    raw: str
    start: int
    end: int
    cue: Cue | None


def _tokens(text: str, offset: int = 0, cue: Cue | None = None) -> list[Token]:
    return [
        Token(
            unicodedata.normalize("NFC", match.group())
            .casefold()
            .replace("\u2019", "'")
            .replace("\u2212", "-"),
            match.group(),
            offset + match.start(),
            offset + match.end(),
            cue,
        )
        for match in _WORD.finditer(text)
    ]


def _negative(token: Token) -> bool:
    return token.value in _NEGATION or token.value.endswith("n't")


def _guards(tokens: Sequence[Token]) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    negatives = tuple(token.value for token in tokens if _negative(token))
    numbers = tuple(
        (token.value, following.raw if following and _UNIT.fullmatch(following.raw) else "")
        for i, token in enumerate(tokens)
        if _NUMBER.fullmatch(token.value) or token.value in _NUMBER_WORDS
        for following in [tokens[i + 1] if i + 1 < len(tokens) else None]
    )
    return negatives, numbers


class QuoteText(Protocol):
    @property
    def text(self) -> str: ...


def supports_numeric_details(statement: str, quotes: Sequence[QuoteText]) -> bool:
    """Keep quantitative details grounded in the matched source text."""
    numbers = {detail for quote in quotes for detail in _guards(_tokens(quote.text))[1]}
    return all(detail in numbers for detail in _guards(_tokens(statement))[1])


def _runs(cues: Sequence[Cue]) -> Iterator[tuple[str, list[Token]]]:
    for _, run in groupby(enumerate(cues), key=lambda item: item[1].index - item[0]):
        parts = []
        tokens = []
        offset = 0
        for _, cue in run:
            tokens.extend(_tokens(cue.text, offset, cue))
            parts.append(cue.text)
            offset += len(cue.text) + 1
        yield " ".join(parts), tokens


def _candidate(
    source: str,
    tokens: Sequence[Token],
    start: int,
    end: int,
    score: float,
    *,
    exact: bool,
) -> VerifiedQuote | None:
    first = tokens[start]
    last = tokens[end - 1]
    if first.cue is None or last.cue is None:
        return None
    if not any(_negative(token) for token in tokens[start:end]):
        for previous in tokens[max(0, start - 3) : start]:
            if _negative(previous) and not re.search(r"[.!?;]", source[previous.end : first.start]):
                return None
    return VerifiedQuote(
        first.cue.index,
        last.cue.index,
        first.cue.start,
        last.cue.end,
        source[first.start : last.end],
        "verified" if exact else "verified_fuzzy",
        score,
    )


def verify_quote(quote: str, timestamp: str, cues: Sequence[Cue]) -> VerifiedQuote | None:
    """Use a unique exact match first. Fuzzy matches also require the original time anchor."""
    stamp = _CLOCK.fullmatch(timestamp)
    when = int(stamp[1]) * 3600 + int(stamp[2]) * 60 + int(stamp[3]) if stamp is not None else None
    target = _tokens(quote)
    if not target:
        return None
    values = [token.value for token in target]
    length = len(values)
    runs = list(_runs(cues))
    exact = []
    occurrences = 0
    for source, tokens in runs:
        words = [token.value for token in tokens]
        for start in range(len(words) - length + 1):
            end = start + length
            if words[start:end] == values:
                occurrences += 1
                item = _candidate(source, tokens, start, end, 1, exact=True)
                if item is not None and _guards(tokens[start:end]) == _guards(target):
                    exact.append(item)
    if occurrences:
        if occurrences == 1 and len(exact) == 1:
            return exact[0]
        anchored = [item for item in exact if int(item.start) == when]
        return anchored[0] if len(anchored) == 1 else None

    if when is None or length < 5:
        return None
    target_text = " ".join(values)
    expected_guards = _guards(target)
    candidates = []
    for source, tokens in runs:
        for start, first in enumerate(tokens):
            if first.cue is None or int(first.cue.start) != when:
                continue
            for width in range(max(1, length - 2), length + 3):
                end = start + width
                if end > len(tokens):
                    break
                window = tokens[start:end]
                if _guards(window) != expected_guards:
                    continue
                comparator = SequenceMatcher(
                    None, target_text, " ".join(token.value for token in window), autojunk=False
                )
                if comparator.quick_ratio() < 0.85:
                    continue
                score = comparator.ratio()
                if score >= 0.85:
                    item = _candidate(source, tokens, start, end, score, exact=False)
                    if item is not None:
                        candidates.append(item)
    candidates.sort(key=lambda candidate: candidate.similarity, reverse=True)
    if candidates and (len(candidates) == 1 or candidates[0].similarity > candidates[1].similarity):
        return candidates[0]
    return None


def verify_fragment_quote(
    quote: str, timestamp: str, fragment: Sequence[Cue], cues: Sequence[Cue]
) -> VerifiedQuote | None:
    """Disambiguate across the whole revision but only credit the presented fragment."""
    proof = verify_quote(quote, timestamp, cues)
    if (
        proof is None
        or not fragment
        or proof.first_cue < fragment[0].index
        or proof.last_cue > fragment[-1].index
    ):
        return None
    return proof


@dataclass(frozen=True)
class VerifiedTextQuote:
    """Exact code-point offsets in one original text, with no video-time semantics."""

    start_char: int
    end_char: int
    text: str
    status: str = "verified_exact"


def verify_text_quote(
    quote: str, start_char: int, end_char: int, source: str
) -> VerifiedTextQuote | None:
    """Require exact text at the explicit offsets and preserve surrounding negation.

    Unlike a video quote, a repeated passage is disambiguated by its exact
    character span. Do not invent a timestamp or allow fuzzy reconstruction.
    """
    if (
        type(start_char) is not int
        or type(end_char) is not int
        or not 0 <= start_char < end_char <= len(source)
        or source[start_char:end_char] != quote
    ):
        return None
    tokens = _tokens(source)
    selected = [
        index
        for index, token in enumerate(tokens)
        if token.start >= start_char and token.end <= end_char
    ]
    if not selected or any(
        token.start < start_char < token.end or token.start < end_char < token.end
        for token in tokens
    ):
        return None
    first, last = selected[0], selected[-1]
    if not any(_negative(token) for token in tokens[first : last + 1]):
        for previous in tokens[max(0, first - 3) : first]:
            if _negative(previous) and not re.search(
                r"[.!?;]", source[previous.end : tokens[first].start]
            ):
                return None
    return VerifiedTextQuote(start_char, end_char, quote)
