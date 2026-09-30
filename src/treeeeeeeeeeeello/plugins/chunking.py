"""Structure-aware chunking of a text into spans that each fit a token budget.

The algorithm is the widely used recursive splitter (LangChain's
RecursiveCharacterTextSplitter with its markdown separators): split at the
coarsest structure present (headings, code fences, paragraphs, lines,
sentences, words), recurse into pieces that are still too long, then merge
neighbours greedily while they fit. It is implemented here because the
libraries that provide it (langchain-text-splitters, chonkie,
semantic-text-splitter) do not install on free-threaded CPython 3.14.

Differences from the library, on purpose:
- works on character offsets, so every chunk is an exact span of its source
  (sub-documents link back to where they came from);
- sizes are measured with the embedding model's own tokenizer (a callable),
  never estimated from characters;
- no overlap: chunks are structural sections, and the card-level views pool
  over all of them.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

# Coarsest first. A cut is made at the end of each match, so headings and code
# fences start the following piece, and paragraph breaks stay with the text before.
SEPARATORS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("heading", re.compile(r"\n(?=#{1,6} )")),
    ("code fence", re.compile(r"\n(?=```)")),
    ("rule", re.compile(r"\n(?=(?:-{3,}|\*{3,}|_{3,})\s*\n)")),
    ("paragraph", re.compile(r"\n[ \t]*\n\s*")),
    ("line", re.compile(r"\n")),
    ("sentence", re.compile(r"(?<=[.!?])\s+")),
    ("word", re.compile(r"\s+")),
)


@dataclass(frozen=True)
class Span:
    start: int
    end: int
    tokens: int


def split(text: str, count: Callable[[str], int], budget: int) -> list[Span]:
    """Spans of `text`, in order, each with count(text[start:end]) <= budget.
    Leading/trailing whitespace is trimmed from spans; whitespace-only text gives []."""
    if budget < 1:
        raise ValueError(f"token budget must be positive, got {budget}")
    measure = lru_cache(maxsize=None)(count)
    out: list[Span] = []
    for start, end in _split(text, 0, len(text), 0, measure, budget):
        start, end = _trim(text, start, end)
        if start < end:
            out.append(Span(start, end, measure(text[start:end])))
    return out


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _split(
    text: str,
    start: int,
    end: int,
    level: int,
    measure: Callable[[str], int],
    budget: int,
) -> list[tuple[int, int]]:
    if measure(text[start:end]) <= budget:
        return [(start, end)]
    if level == len(SEPARATORS):
        return _hard_split(text, start, end, measure, budget)
    _, pattern = SEPARATORS[level]
    cuts = [
        m.end() for m in pattern.finditer(text, start, end) if start < m.end() < end
    ]
    if not cuts:
        return _split(text, start, end, level + 1, measure, budget)
    pieces: list[tuple[int, int]] = []
    for s, e in zip([start, *cuts], [*cuts, end]):
        pieces.extend(_split(text, s, e, level + 1, measure, budget))
    return _merge(text, pieces, measure, budget)


def _merge(
    text: str, pieces: list[tuple[int, int]], measure: Callable[[str], int], budget: int
) -> list[tuple[int, int]]:
    """Join adjacent pieces while the joined span still fits."""
    merged: list[tuple[int, int]] = []
    for s, e in pieces:
        if merged and measure(text[merged[-1][0] : e]) <= budget:
            merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))
    return merged


def _hard_split(
    text: str, start: int, end: int, measure: Callable[[str], int], budget: int
) -> list[tuple[int, int]]:
    """Last resort for a run with no whitespace (e.g. a huge URL or base64):
    the longest prefix that fits, found by binary search, repeatedly."""
    out = []
    while start < end:
        lo, hi = start + 1, end
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if measure(text[start:mid]) <= budget:
                lo = mid
            else:
                hi = mid - 1
        out.append((start, lo))
        start = lo
    return out
