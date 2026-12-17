"""Cut a document's normalised text into chunks for search.

Structure first: a Markdown heading line ("# Refunds") starts a new section, and no
chunk crosses a section. Within a section, paragraphs are packed into chunks of about
`target_tokens`, with the last `overlap_tokens` of one chunk repeated at the start of
the next so a sentence near a boundary is findable from either side. A paragraph too
long for one chunk is split at sentence ends, and a sentence too long at the last space
before the limit.

Sizes are approximate tokens: about 4 characters each (bge's own tokenizer would mean
loading the model just to count). Each chunk is an exact slice of the text,
text[char_start:char_end], so its offsets always point at what it says; the heading
it sits under is kept beside it, not inside it.
"""

import math
import re
from dataclasses import dataclass

CHARS_PER_TOKEN = 4
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


@dataclass(frozen=True)
class Chunk:
    ordinal: int
    text: str
    heading: str | None
    char_start: int
    char_end: int


@dataclass(frozen=True)
class _Piece:
    start: int
    end: int


def tokens(chars: int) -> int:
    return math.ceil(chars / CHARS_PER_TOKEN)


def chunk(text: str, *, target_tokens: int, overlap_tokens: int) -> list[Chunk]:
    if overlap_tokens >= target_tokens:
        raise ValueError("overlap must be smaller than the chunk target")
    limit = target_tokens * CHARS_PER_TOKEN
    chunks: list[Chunk] = []
    for heading, paragraphs in _sections(text):
        pieces = [p for para in paragraphs for p in _split(text, para, limit)]
        for start, end in _pack(pieces, limit, overlap_tokens * CHARS_PER_TOKEN):
            chunks.append(Chunk(len(chunks), text[start:end], heading, start, end))
    return chunks


def _sections(text: str) -> list[tuple[str | None, list[_Piece]]]:
    """(heading, paragraphs) in order. Paragraphs are runs of non-blank lines; a
    heading line ends the section before it."""
    sections: list[tuple[str | None, list[_Piece]]] = [(None, [])]
    offset = 0
    for block in re.split(r"(\n\s*\n)", text):
        start = offset
        offset += len(block)
        if not block.strip() or block.startswith("\n"):
            continue
        # A heading can sit directly above its first paragraph, with no blank line.
        line_start = start
        para_start = None
        for line in block.split("\n"):
            line_end = line_start + len(line)
            match = _HEADING.match(line)
            if match:
                if para_start is not None:
                    sections[-1][1].append(_Piece(para_start, line_start - 1))
                    para_start = None
                sections.append((match.group(2).strip(), []))
            elif line.strip() and para_start is None:
                para_start = line_start
            line_start = line_end + 1
        if para_start is not None:
            sections[-1][1].append(_Piece(para_start, offset))
    return [(heading, paras) for heading, paras in sections if paras]


def _split(text: str, para: _Piece, limit: int) -> list[_Piece]:
    """The paragraph whole if it fits a chunk, else its sentences, else cuts at spaces."""
    if para.end - para.start <= limit:
        return [para]
    pieces = []
    start = para.start
    for match in _SENTENCE_END.finditer(text, para.start, para.end):
        pieces.append(_Piece(start, match.start()))
        start = match.end()
    pieces.append(_Piece(start, para.end))
    return [cut for piece in pieces if piece.end > piece.start for cut in _cut(text, piece, limit)]


def _cut(text: str, piece: _Piece, limit: int) -> list[_Piece]:
    cuts = []
    start = piece.start
    while piece.end - start > limit:
        space = text.rfind(" ", start + limit // 2, start + limit)
        end = space if space > start else start + limit
        cuts.append(_Piece(start, end))
        start = end
        while start < piece.end and text[start].isspace():
            start += 1
    if start < piece.end:
        cuts.append(_Piece(start, piece.end))
    return cuts


def _pack(pieces: list[_Piece], limit: int, overlap: int) -> list[tuple[int, int]]:
    """Group consecutive pieces into (start, end) spans of at most `limit` characters
    (a single piece is never longer), each after the first starting with the trailing
    pieces of the one before that fit in `overlap` characters."""
    spans: list[tuple[int, int]] = []
    current: list[_Piece] = []
    for piece in pieces:
        if current and piece.end - current[0].start > limit:
            spans.append((current[0].start, current[-1].end))
            current = _overlap(current, overlap)
            if current and piece.end - current[0].start > limit:
                current = []
        current.append(piece)
    if current:
        spans.append((current[0].start, current[-1].end))
    return spans


def _overlap(previous: list[_Piece], overlap: int) -> list[_Piece]:
    """The last pieces of the previous chunk that fit in `overlap` characters; never
    all of them, so every chunk moves forward."""
    kept: list[_Piece] = []
    for piece in reversed(previous[1:]):
        if previous[-1].end - piece.start > overlap:
            break
        kept.insert(0, piece)
    return kept
