"""Turn an uploaded file into text. Headings come out as Markdown "#" lines, so the
chunker can keep each chunk under the section it belongs to.

Only the types in EXTRACTORS are read; anything else is refused (415). Files are
untrusted, and a small upload can unpack into far more work, so Limits bound it before
and during reading, not only after: a DOCX's unpacked size is checked before it is
parsed, and a PDF is read page by page against the text and time limits. Nothing here
follows links, runs scripts or fetches anything.
"""

import io
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import PurePath


class UnsupportedType(ValueError):
    """Not a type memory_layer reads (415)."""


class Unreadable(ValueError):
    """The file claims a type it can't be read as (422)."""


class TooLarge(ValueError):
    """More pages or text than the limits allow (413)."""


@dataclass(frozen=True)
class Limits:
    max_chars: int
    max_pdf_pages: int
    # Uncompressed size of all a DOCX's parts together, as its zip declares them.
    # zipfile never inflates a part past its declared size, so this bounds the XML
    # python-docx parses (deflate packs repetitive XML about 1000:1).
    max_unpacked_bytes: int = 50 * 1024 * 1024
    # Wall-clock time for reading a PDF's pages: one content stream can be shared by
    # every page and is parsed again for each, so pages alone don't bound the work.
    max_seconds: float = 60.0
    clock: Callable[[], float] = time.monotonic


@dataclass(frozen=True)
class Extracted:
    text: str
    mime_type: str
    extractor: str
    extractor_version: str


TEXT = "text/plain"
MARKDOWN = "text/markdown"
HTML = "text/html"
PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

_BY_EXTENSION = {
    ".txt": TEXT,
    ".text": TEXT,
    ".md": MARKDOWN,
    ".markdown": MARKDOWN,
    ".html": HTML,
    ".htm": HTML,
    ".pdf": PDF,
    ".docx": DOCX,
}


def mime_type_of(content_type: str | None, filename: str | None) -> str:
    """The type to read the file as: the declared content type if it is one we read,
    else the file name's extension. UnsupportedType if neither names one."""
    declared = (content_type or "").split(";")[0].strip().lower()
    if declared in EXTRACTORS:
        return declared
    extension = PurePath(filename or "").suffix.lower()
    if extension in _BY_EXTENSION:
        return _BY_EXTENSION[extension]
    raise UnsupportedType(
        f"can't read {declared or extension or 'this file'}; send text, Markdown, HTML, PDF or DOCX"
    )


def extract(data: bytes, mime_type: str, limits: Limits) -> Extracted:
    if mime_type not in EXTRACTORS:
        raise UnsupportedType(f"can't read {mime_type}")
    reader, name, version = EXTRACTORS[mime_type]
    text = reader(data, limits)
    if len(text) > limits.max_chars:
        raise TooLarge(f"the file's text is over {limits.max_chars} characters")
    return Extracted(text=text, mime_type=mime_type, extractor=name, extractor_version=version)


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise Unreadable("text files must be UTF-8") from exc


def _plain(data: bytes, _limits: Limits) -> str:
    return _decode(data)


# --- HTML --------------------------------------------------------------------------------

_SKIPPED = {"script", "style", "noscript", "template", "nav", "head", "svg", "iframe"}
_BLOCKS = {
    "p",
    "div",
    "section",
    "article",
    "li",
    "tr",
    "br",
    "blockquote",
    "pre",
    "table",
    "ul",
    "ol",
    "header",
    "footer",
    "main",
    "aside",
    "dd",
    "dt",
    "figcaption",
}


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skipping = 0
        self.heading: int | None = None

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in _SKIPPED:
            self.skipping += 1
        elif re.fullmatch(r"h[1-6]", tag):
            self.heading = int(tag[1])
            self.parts.append("\n\n" + "#" * self.heading + " ")
        elif tag in _BLOCKS:
            self.parts.append("\n\n" if tag != "br" else "\n")

    def handle_startendtag(self, tag: str, attrs) -> None:
        if tag == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED:
            self.skipping = max(0, self.skipping - 1)
        elif re.fullmatch(r"h[1-6]", tag):
            self.heading = None
            self.parts.append("\n\n")
        elif tag in _BLOCKS:
            self.parts.append("\n\n")

    def handle_data(self, data: str) -> None:
        if self.skipping:
            return
        if self.heading is not None:
            data = " ".join(data.split())  # a heading stays on one line
        self.parts.append(data)


def _html(data: bytes, _limits: Limits) -> str:
    parser = _HTMLText()
    parser.feed(_decode(data))
    parser.close()
    # Runs of spaces inside a paragraph come from the page's own indentation.
    return "\n".join(
        re.sub(r"[ \t]+", " ", line).strip() for line in "".join(parser.parts).split("\n")
    )


# --- PDF ---------------------------------------------------------------------------------


def _pdf(data: bytes, limits: Limits) -> str:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    started = limits.clock()
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise Unreadable("encrypted PDFs can't be read")
        if len(reader.pages) > limits.max_pdf_pages:
            raise TooLarge(f"the PDF has more than {limits.max_pdf_pages} pages")
        pages: list[str] = []
        chars = 0
        for page in reader.pages:
            text = page.extract_text() or ""
            pages.append(text)
            chars += len(text)
            if chars > limits.max_chars:
                raise TooLarge(f"the file's text is over {limits.max_chars} characters")
            if limits.clock() - started > limits.max_seconds:
                raise TooLarge(f"reading the PDF took over {limits.max_seconds:g} seconds")
    except (PdfReadError, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, (Unreadable, TooLarge)):
            raise
        raise Unreadable(f"not a readable PDF ({exc.__class__.__name__})") from exc
    return "\n\n".join(pages)


# --- DOCX --------------------------------------------------------------------------------


def _docx(data: bytes, limits: Limits) -> str:
    from zipfile import BadZipFile, ZipFile

    import docx  # python-docx
    from docx.opc.exceptions import PackageNotFoundError

    try:
        with ZipFile(io.BytesIO(data)) as package:
            unpacked = sum(member.file_size for member in package.infolist())
        if unpacked > limits.max_unpacked_bytes:
            raise TooLarge(
                f"the DOCX unpacks to over {limits.max_unpacked_bytes} bytes ({unpacked} declared)"
            )
        document = docx.Document(io.BytesIO(data))
    except TooLarge:
        raise
    except (BadZipFile, PackageNotFoundError, KeyError, ValueError) as exc:
        raise Unreadable(f"not a readable DOCX ({exc.__class__.__name__})") from exc
    lines = []
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        if not text:
            continue
        style = (paragraph.style.name if paragraph.style is not None else "") or ""
        level = re.fullmatch(r"Heading (\d)", style)
        if level:
            lines.append("#" * int(level.group(1)) + " " + " ".join(text.split()))
        elif style == "Title":
            lines.append("# " + " ".join(text.split()))
        else:
            lines.append(text)
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                lines.append(" | ".join(cells))
    return "\n\n".join(lines)


# mime type -> (reader, extractor name, extractor version). Bump the version when a
# reader changes what text it produces: versions record which one made them.
EXTRACTORS = {
    TEXT: (_plain, "text", "1"),
    MARKDOWN: (_plain, "markdown", "1"),
    HTML: (_html, "html", "1"),
    PDF: (_pdf, "pypdf", "1"),
    DOCX: (_docx, "python-docx", "1"),
}
