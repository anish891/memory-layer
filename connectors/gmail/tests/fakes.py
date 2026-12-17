"""Gmail API messages as format=full returns them, built small."""

import base64


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def gmail_verdict(sender):
    """Authentication-Results as Gmail writes it for mail that passed DMARC."""
    domain = sender.rsplit("@", 1)[1]
    return (
        f"mx.google.com; dkim=pass header.i=@{domain} header.s=s1; spf=pass "
        f"smtp.mailfrom={sender}; dmarc=pass (p=NONE) header.from={domain}"
    )


def message(
    mid,
    sender,
    text,
    *,
    to="support@acme.com",
    date="Tue, 14 Mar 2023 10:30:00 +0530",
    html=False,
    auth="pass",  # "pass": Gmail authenticated the sender; None: no verdict; or a header
    labels=("INBOX",),
):
    mime = "text/html" if html else "text/plain"
    verdict = gmail_verdict(sender) if auth == "pass" else auth
    auth_headers = [{"name": "Authentication-Results", "value": verdict}] if verdict else []
    return {
        "id": mid,
        "internalDate": "1678770000000",
        "labelIds": list(labels),
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [
                *auth_headers,
                {"name": "From", "value": f"Someone <{sender}>"},
                {"name": "To", "value": to},
                {"name": "Date", "value": date},
                {"name": "Subject", "value": "Re: my order"},
            ],
            "parts": [
                {
                    "mimeType": mime,
                    "filename": "",
                    "headers": [{"name": "Content-Type", "value": f"{mime}; charset=UTF-8"}],
                    "body": {"data": b64(text)},
                },
                {
                    "mimeType": "application/pdf",
                    "filename": "invoice.pdf",
                    "body": {"attachmentId": "a1"},
                },
            ],
        },
    }


def thread(tid, history, *messages):
    return {"id": tid, "historyId": history, "messages": list(messages)}


class FakeGmail:
    def __init__(self, *threads, account="support@acme.com"):
        self._threads = {t["id"]: t for t in threads}
        self._account = account
        self.fetched: list[str] = []

    def account(self):
        return self._account

    def threads(self, query, limit):
        for t in list(self._threads.values())[:limit]:
            yield {"id": t["id"], "historyId": t["historyId"]}

    def thread(self, thread_id):
        self.fetched.append(thread_id)
        return self._threads[thread_id]


class Result:
    def __init__(self, status, facts=0):
        self.status = status
        self.result = type("R", (), {"facts_extracted": facts})() if status == "imported" else None


class FakeMemory:
    def __init__(self, *, fail_for=()):
        self.sent: list[tuple[str, dict]] = []
        self._fail_for = set(fail_for)

    def import_source(self, user_id, **kwargs):
        if user_id in self._fail_for:
            raise RuntimeError("403: not allowed")
        self.sent.append((user_id, kwargs))
        return Result("imported", facts=1)
