"""A Gmail API message (format=full) as what was written in it: sender, recipients,
when, and the new text only (quoted replies and signatures cut off)."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser

# Lines that start the quoted earlier message in a reply.
_QUOTE_HEADERS = re.compile(
    r"^(?:On [^\n]{1,200}(?:\n[^\n]{0,200})?wrote:[ \t]*$"  # Gmail, Apple Mail
    r"|-{2,}\s*(?:Original|Forwarded) Message\s*-{2,}"  # Outlook, forwards
    r"|From: [^\n]+\n(?:Sent|Date): )",  # Outlook without the dashes
    re.MULTILINE,
)
_SIGNATURE = re.compile(r"^-- ?$", re.MULTILINE)


@dataclass(frozen=True)
class EmailMessage:
    id: str
    sender: str  # lower-case address
    recipients: frozenset[str]
    sent_at: datetime | None
    text: str
    # The From address was checked by Gmail on arrival (DMARC, or DKIM signed by the
    # sender's own domain). Anyone can write any From address; without this, the
    # message can't be trusted to be from whoever it names.
    authenticated: bool = False
    # Sent from this mailbox (Gmail's SENT label): written by the account itself.
    from_mailbox: bool = False


# The receiving server's verdict. Gmail adds its own Authentication-Results header at
# the top; any lower down came with the message and could say anything.
_GMAIL_AUTHSERV = "mx.google.com"


def parse_message(raw: dict) -> EmailMessage:
    payload = raw.get("payload", {})
    header_list = payload.get("headers", [])
    headers = {h["name"].lower(): h["value"] for h in header_list}
    # Empty fields left out: one empty field makes getaddresses drop all of them.
    fields = [headers[name] for name in ("to", "cc", "bcc") if headers.get(name)]
    recipients = {address.lower() for _, address in getaddresses(fields) if address}
    sender = parseaddr(headers.get("from", ""))[1].lower()
    return EmailMessage(
        id=raw["id"],
        sender=sender,
        recipients=frozenset(recipients),
        sent_at=_sent_at(headers.get("date"), raw.get("internalDate")),
        text=new_text(body_text(payload)),
        authenticated=sender_authenticated(header_list, sender),
        from_mailbox="SENT" in raw.get("labelIds", []),
    )


def sender_authenticated(header_list: list[dict], sender: str) -> bool:
    """Whether Gmail found the From address genuine: DMARC passed, or a DKIM signature
    from the sender's own domain (or its parent) verified. SPF alone isn't enough: it
    checks the envelope sender, which needn't match From. Only the topmost
    Authentication-Results header counts, and only if Gmail wrote it."""
    results = next(
        (h["value"] for h in header_list if h["name"].lower() == "authentication-results"),
        None,
    )
    if results is None or "@" not in sender:
        return False
    authserv, _, verdicts = results.partition(";")
    if authserv.strip().lower() != _GMAIL_AUTHSERV:
        return False
    domain = sender.rsplit("@", 1)[1]
    for verdict in (v.strip().lower() for v in verdicts.split(";")):
        if re.match(r"dmarc=pass\b", verdict):
            return True
        signed = re.match(r"dkim=pass\b.*?header\.(?:i|d)=@?([^\s;]+)", verdict)
        if signed and _aligned(domain, signed.group(1)):
            return True
    return False


def _aligned(domain: str, signer: str) -> bool:
    signer = signer.rsplit("@", 1)[-1].strip(".")
    return domain == signer or domain.endswith("." + signer)


def _sent_at(date_header: str | None, internal_ms: str | None) -> datetime | None:
    """The Date header keeps the sender's UTC offset, which decides what "yesterday"
    meant to them; Gmail's internalDate (UTC) is the fallback."""
    if date_header:
        try:
            sent = parsedate_to_datetime(date_header)
            if sent.tzinfo is not None:
                return sent
        except (TypeError, ValueError):
            pass
    if internal_ms:
        return datetime.fromtimestamp(int(internal_ms) / 1000, tz=timezone.utc)
    return None


def body_text(payload: dict) -> str:
    """The message's text: its first text/plain part that isn't an attachment, else its
    first text/html part made plain."""
    plain = _first_part(payload, "text/plain")
    if plain is not None:
        return _decode(plain)
    html = _first_part(payload, "text/html")
    return html_to_text(_decode(html)) if html is not None else ""


def _first_part(part: dict, mime: str) -> dict | None:
    if (
        part.get("mimeType") == mime
        and not part.get("filename")
        and part.get("body", {}).get("data")
    ):
        return part
    for child in part.get("parts", []) or []:
        found = _first_part(child, mime)
        if found is not None:
            return found
    return None


def _decode(part: dict) -> str:
    data = part["body"]["data"]
    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    charset = "utf-8"
    for header in part.get("headers", []):
        if header["name"].lower() == "content-type":
            found = re.search(r'charset="?([\w.-]+)"?', header["value"], re.IGNORECASE)
            if found:
                charset = found.group(1)
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


class _Text(HTMLParser):
    _BLOCKS = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "blockquote"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("script", "style", "head"):
            self._skip += 1
        elif tag in self._BLOCKS:
            self.out.append("\n")
        # Gmail wraps the quoted earlier message in this; cut it like plain-text quotes.
        if tag == "div" and ("class", "gmail_quote") in attrs:
            self.out.append("\n\x00QUOTE\x00\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1
        elif tag in self._BLOCKS:
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.out.append(data)


def html_to_text(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    text = "".join(parser.out)
    return text.split("\x00QUOTE\x00", 1)[0]


def new_text(text: str) -> str:
    """What this message adds: the text before any quoted earlier message or signature,
    without quoted (">") lines, with runs of blank lines squeezed."""
    text = text.replace("\r\n", "\n")
    for pattern in (_QUOTE_HEADERS, _SIGNATURE):
        found = pattern.search(text)
        if found:
            text = text[: found.start()]
    lines = [line.rstrip() for line in text.split("\n") if not line.lstrip().startswith(">")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
