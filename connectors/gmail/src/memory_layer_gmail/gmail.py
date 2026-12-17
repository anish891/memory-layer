"""The few Gmail API calls the connector needs, read-only."""

from __future__ import annotations

import time
from collections.abc import Iterator

import httpx

from memory_layer_gmail.auth import Credentials

API = "https://gmail.googleapis.com/gmail/v1/users/me"


class GmailError(RuntimeError):
    pass


class Gmail:
    def __init__(self, credentials: Credentials, http: httpx.Client | None = None) -> None:
        self._credentials = credentials
        self._http = http or httpx.Client(timeout=30)

    def account(self) -> str:
        """The mailbox's address."""
        return self._get("/profile")["emailAddress"]

    def threads(self, query: str, limit: int) -> Iterator[dict]:
        """Threads matching a Gmail search ("label:customers newer_than:90d"), newest
        first: each {"id", "historyId"}. historyId changes when the thread does."""
        token = None
        seen = 0
        while seen < limit:
            params = {"q": query, "maxResults": min(100, limit - seen)}
            if token:
                params["pageToken"] = token
            page = self._get("/threads", params)
            for thread in page.get("threads", []):
                yield {"id": thread["id"], "historyId": thread["historyId"]}
                seen += 1
                if seen >= limit:
                    return
            token = page.get("nextPageToken")
            if not token:
                return

    def thread(self, thread_id: str) -> dict:
        return self._get(f"/threads/{thread_id}", {"format": "full"})

    def _get(self, path: str, params: dict | None = None) -> dict:
        refreshed = False
        for attempt in range(4):
            headers = {"Authorization": f"Bearer {self._credentials.access_token()}"}
            response = self._http.get(f"{API}{path}", params=params, headers=headers)
            if response.status_code == 401 and not refreshed:
                self._credentials.access_token(force=True)
                refreshed = True
                continue
            if response.status_code in (429, 500, 502, 503) and attempt < 3:
                time.sleep(2**attempt)
                continue
            if response.status_code != 200:
                raise GmailError(f"Gmail API {path.split('/')[1]}: HTTP {response.status_code}")
            return response.json()
        raise GmailError("Gmail API: gave up after retries")
