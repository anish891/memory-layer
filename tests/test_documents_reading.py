"""Reading documents without a database: extracting text from each supported type,
normalising it, and cutting it into chunks."""

import io
from itertools import pairwise
from pathlib import Path

import pytest

from memory_layer.documents.chunking import CHARS_PER_TOKEN, chunk
from memory_layer.documents.extract import (
    DOCX,
    HTML,
    MARKDOWN,
    PDF,
    TEXT,
    Limits,
    TooLarge,
    Unreadable,
    UnsupportedType,
    extract,
    mime_type_of,
)
from memory_layer.documents.normalise import content_hash, normalise

FIXTURES = Path(__file__).parent / "fixtures" / "documents"


def read(data: bytes, mime_type: str, **limits):
    return extract(data, mime_type, Limits(**{"max_chars": 100_000, "max_pdf_pages": 10, **limits}))


def docx_bytes(*paragraphs: str, padding: int = 0) -> bytes:
    """A DOCX with these paragraphs, plus a highly compressible part of padding bytes."""
    import zipfile

    import docx

    document = docx.Document()
    for paragraph in paragraphs:
        document.add_paragraph(paragraph)
    buffer = io.BytesIO()
    document.save(buffer)
    if padding:
        with zipfile.ZipFile(buffer, "a", zipfile.ZIP_DEFLATED) as package:
            package.writestr("word/padding.xml", b"<w:p/>" * (padding // 6))
    return buffer.getvalue()


# --- Which type a file is read as ---------------------------------------------------------


@pytest.mark.parametrize(
    ("content_type", "filename", "expected"),
    [
        ("text/plain; charset=utf-8", None, TEXT),
        ("application/octet-stream", "notes.md", MARKDOWN),
        (None, "Handbook.HTML", HTML),
        ("application/pdf", "x.bin", PDF),
        (None, "policy.docx", DOCX),
    ],
)
def test_the_type_comes_from_the_content_type_or_the_extension(content_type, filename, expected):
    assert mime_type_of(content_type, filename) == expected


@pytest.mark.parametrize("filename", ["photo.png", "sheet.xlsx", "noextension", None])
def test_other_types_are_refused(filename):
    with pytest.raises(UnsupportedType):
        mime_type_of("application/octet-stream", filename)


# --- Extracting text ---------------------------------------------------------------------


def test_plain_text_and_markdown_are_read_as_utf8():
    assert read("Café ☕\n".encode(), TEXT).text == "Café ☕\n"
    md = read((FIXTURES / "handbook.md").read_bytes(), MARKDOWN)
    assert md.text.startswith("# Support handbook") and md.extractor == "markdown"
    with pytest.raises(Unreadable):
        read(b"\xff\xfe not utf-8 \xff", TEXT)


def test_html_keeps_text_and_headings_and_drops_scripts_styles_and_navigation():
    text = normalise(read((FIXTURES / "handbook.html").read_bytes(), HTML).text)

    assert "# Support handbook" in text
    assert "## Refunds" in text
    assert "Refunds take 14 days from the return date." in text
    assert "Keep the receipt." in text
    for gone in ("cookie", "color: red", "Home", "Help"):
        assert gone not in text


def test_pdf_text_is_read_and_page_limits_hold():
    data = (FIXTURES / "refunds.pdf").read_bytes()
    pdf = read(data, PDF)
    assert "Refunds take 14 days from the return date." in pdf.text
    assert pdf.extractor == "pypdf"
    with pytest.raises(TooLarge):
        read(data, PDF, max_pdf_pages=0)
    with pytest.raises(Unreadable):
        read(b"%PDF-1.4 this is not really a pdf", PDF)


def test_docx_headings_become_markdown_headings():
    import docx

    document = docx.Document()
    document.add_heading("Refund policy", level=1)
    document.add_paragraph("Refunds take 14 days.")
    document.add_heading("Exceptions", level=2)
    document.add_paragraph("Gift cards are final.")
    buffer = io.BytesIO()
    document.save(buffer)

    text = read(buffer.getvalue(), DOCX).text

    assert text.split("\n\n") == [
        "# Refund policy",
        "Refunds take 14 days.",
        "## Exceptions",
        "Gift cards are final.",
    ]
    with pytest.raises(Unreadable):
        read(b"PK not a zip", DOCX)


def test_a_docx_that_unpacks_too_large_is_refused_before_it_is_parsed(monkeypatch):
    import docx

    # python-docx's own blank document unpacks to about 0.8 MB (styles, theme).
    bomb = docx_bytes("Refunds take 14 days.", padding=3_000_000)
    assert len(bomb) < 100_000  # small on the wire: about 4 MB once unpacked

    def never(*args, **kwargs):
        raise AssertionError("python-docx parsed a DOCX over the limit")

    monkeypatch.setattr(docx, "Document", never)
    with pytest.raises(TooLarge, match="unpacks to over"):
        read(bomb, DOCX, max_unpacked_bytes=2_000_000)


def test_a_docx_that_understates_its_size_is_not_inflated_past_it():
    # The limit trusts the sizes the zip declares; zipfile stops at the declared size
    # and the checksum then fails, so a lie makes the file unreadable, not larger.
    import struct

    raw = bytearray(docx_bytes("x" * 500_000))
    name = b"word/document.xml"
    for signature, size_at, name_at in ((b"PK\x03\x04", 22, 30), (b"PK\x01\x02", 24, 46)):
        start = 0
        while (start := raw.find(signature, start)) != -1:
            if raw[start + name_at : start + name_at + len(name)] == name:
                raw[start + size_at : start + size_at + 4] = struct.pack("<I", 1000)
            start += 4

    with pytest.raises(Unreadable):
        read(bytes(raw), DOCX, max_unpacked_bytes=2_000_000)


def test_a_docx_within_the_unpacked_limit_is_read():
    data = docx_bytes("Refunds take 14 days.", padding=200_000)

    assert read(data, DOCX, max_unpacked_bytes=2_000_000).text == "Refunds take 14 days."


def test_a_pdf_stops_at_the_text_limit_page_by_page(monkeypatch):
    from pypdf import PageObject

    data = (FIXTURES / "refunds.pdf").read_bytes()
    pages_read = []
    real = PageObject.extract_text

    def counted(self, *args, **kwargs):
        pages_read.append(1)
        return real(self, *args, **kwargs) * 1000  # each page's text is huge

    monkeypatch.setattr(PageObject, "extract_text", counted)
    with pytest.raises(TooLarge, match="characters"):
        read(data, PDF, max_chars=1000)
    assert len(pages_read) == 1


def test_a_pdf_that_takes_too_long_to_read_is_refused():
    data = (FIXTURES / "refunds.pdf").read_bytes()
    ticks = iter(range(0, 10_000, 100))  # each clock reading is 100 seconds later

    with pytest.raises(TooLarge, match="took over 60 seconds"):
        read(data, PDF, clock=lambda: next(ticks))
    assert "Refunds" in read(data, PDF).text  # the real clock is well within it


def test_text_over_the_limit_is_refused():
    with pytest.raises(TooLarge):
        read(b"x" * 2000, TEXT, max_chars=1000)


# --- Normalising -------------------------------------------------------------------------


def test_whitespace_differences_are_the_same_content():
    a = normalise("Refunds take 14 days.\r\n\r\n\r\n\r\nGift cards are final.   \n")
    b = normalise("  Refunds take 14 days.\n\nGift cards are final.")

    assert a == "Refunds take 14 days.\n\nGift cards are final."
    assert content_hash(a) == content_hash(
        normalise("Refunds take 14 days.\n\nGift cards are final.")
    )
    assert b.startswith("Refunds") and content_hash(a) == content_hash(b)
    assert content_hash(a) != content_hash(normalise("Refunds take 30 days."))


def test_normalising_is_unicode_canonical():
    composed, decomposed = "Café", "Café"
    assert normalise(composed) == normalise(decomposed)


# --- Chunking ----------------------------------------------------------------------------

HANDBOOK = normalise(
    "Read this first.\n\n# Refunds\nRefunds take 14 days.\n\nKeep the receipt.\n\n"
    "## Exceptions\n"
    + " ".join(f"Rule {i} applies to gift cards." for i in range(120))
    + "\n\n# Shipping\nShips in 2 days."
)


def test_each_chunk_is_an_exact_slice_under_its_heading():
    chunks = chunk(HANDBOOK, target_tokens=60, overlap_tokens=10)

    assert [c.ordinal for c in chunks] == list(range(len(chunks)))
    for c in chunks:
        assert HANDBOOK[c.char_start : c.char_end] == c.text
        assert not c.text.startswith("#")  # headings sit beside chunks, not in them
    assert chunks[0].heading is None and chunks[0].text == "Read this first."
    assert chunks[1].heading == "Refunds"
    assert chunks[1].text == "Refunds take 14 days.\n\nKeep the receipt."
    assert {c.heading for c in chunks[2:-1]} == {"Exceptions"}
    assert chunks[-1].heading == "Shipping" and chunks[-1].text == "Ships in 2 days."


def test_chunks_stay_within_the_target_and_overlap_their_neighbour():
    chunks = [
        c for c in chunk(HANDBOOK, target_tokens=60, overlap_tokens=10) if c.heading == "Exceptions"
    ]

    assert len(chunks) > 3
    for c in chunks:
        assert len(c.text) <= 60 * CHARS_PER_TOKEN
    for before, after in pairwise(chunks):
        assert after.char_start < before.char_end  # a little of each repeats in the next
        assert after.char_start > before.char_start  # but every chunk moves forward
    assert chunks[-1].text.endswith("Rule 119 applies to gift cards.")


def test_a_long_sentence_is_cut_at_a_space():
    text = "word " * 400
    chunks = chunk(normalise(text), target_tokens=50, overlap_tokens=0)

    assert all(len(c.text) <= 200 for c in chunks)
    assert all(not c.text.startswith(" ") and c.text.split()[0] == "word" for c in chunks)
    assert sum(c.text.count("word") for c in chunks) == 400


def test_nothing_to_chunk_gives_no_chunks():
    assert chunk("", target_tokens=100, overlap_tokens=10) == []
    assert chunk("# Only a heading", target_tokens=100, overlap_tokens=10) == []


def test_overlap_must_be_smaller_than_the_target():
    with pytest.raises(ValueError):
        chunk("text", target_tokens=50, overlap_tokens=50)
