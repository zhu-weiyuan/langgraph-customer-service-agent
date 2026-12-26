"""Strip internal RAG citation markers from user-facing replies.

The model may still echo retrieval numbers such as ``[3]`` or ``[3][4]`` even
when instructed not to.  Keep the full ``rag_results`` metadata for observability,
but never expose those internal markers in the chat reply or SSE token stream.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# ``[1]``, ``[3][4]``, ``[1,2]``, ``[1-3]`` and full-width ``【1】`` variants.
_CITATION_RE = re.compile(
    r"\[[ \t]*\d+(?:[ \t]*[,，、\-–—][ \t]*\d+)*[ \t]*\]"
    r"|【[ \t]*\d+(?:[ \t]*[,，、\-–—][ \t]*\d+)*[ \t]*】"
)
_PARTIAL_CITATION_RE = re.compile(r"[\[【][ \t]*[\d,，、\-–— \t]*$")
_TRAILING_OPENER_RE = re.compile(r"[\[【][^\[【\]】]*$")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"[ \t]+([，。；：！？、,.!?;:])")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")


def _clean_spacing(text: str) -> str:
    text = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", text)
    return _MULTI_SPACE_RE.sub(" ", text)


def strip_citation_markers(text: str) -> str:
    """Remove bracketed numeric citation markers from a complete reply."""
    if not text:
        return text or ""
    cleaned = _CITATION_RE.sub("", str(text))
    return _clean_spacing(cleaned)


class StreamingCitationFilter:
    """Streaming-safe citation marker filter for SSE token chunks.

    A marker may be split across tokens (``[`` + ``3`` + ``]``), so a possible
    citation opener at the tail is buffered until either the closing bracket
    arrives or more non-citation text proves it is ordinary text.  Call
    :meth:`flush` once after the provider stream ends.
    """

    def __init__(self) -> None:
        self._buffer = ""

    def feed(self, chunk: str) -> str:
        self._buffer += str(chunk or "")
        if not self._buffer:
            return ""

        self._buffer = _CITATION_RE.sub("", self._buffer)
        match = _TRAILING_OPENER_RE.search(self._buffer)
        if match and _PARTIAL_CITATION_RE.fullmatch(match.group(0)):
            ready = self._buffer[: match.start()]
            self._buffer = match.group(0)
        else:
            ready = self._buffer
            self._buffer = ""
        return _clean_spacing(ready) if ready else ""

    def flush(self) -> str:
        leftover = _CITATION_RE.sub("", self._buffer)
        leftover = _PARTIAL_CITATION_RE.sub("", leftover)
        self._buffer = ""
        return _clean_spacing(leftover) if leftover else ""


def iter_filtered_tokens(chunks: Iterable[str]) -> Iterable[str]:
    """Yield citation-free chunks and flush any buffered tail at the end."""
    citation_filter = StreamingCitationFilter()
    for chunk in chunks:
        filtered = citation_filter.feed(chunk)
        if filtered:
            yield filtered
    tail = citation_filter.flush()
    if tail:
        yield tail
