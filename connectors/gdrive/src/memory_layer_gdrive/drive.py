"""The few Drive API calls the connector needs, read-only.

Every call supports shared drives. A 401 refreshes the access token once; 429 (and the
403 Google sends for rate limits) and 5xx are retried with growing waits, as long as
Retry-After asks, up to a cap.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx

from memory_layer_gdrive.auth import Credentials

API = "https://www.googleapis.com/drive/v3"
FOLDER = "application/vnd.google-apps.folder"
FILE_FIELDS = "id,name,mimeType,parents,trashed,md5Checksum,version,size,driveId"
MAX_WAIT = 60.0
RETRIES = 5
RATE_LIMITS = {"rateLimitExceeded", "userRateLimitExceeded"}


class DriveError(RuntimeError):
    pass


class TooLarge(DriveError):
    pass


class NotFound(DriveError):
    """404: the file is gone, or this account can no longer see it."""


class Drive:
    def __init__(
        self,
        credentials: Credentials,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._credentials = credentials
        self._http = http or httpx.Client(timeout=httpx.Timeout(30.0), trust_env=False)
        self._sleep = sleep

    def file(self, file_id: str) -> dict:
        return self._get(f"/files/{file_id}", {"fields": FILE_FIELDS, "supportsAllDrives": "true"})

    def children(self, folder_id: str, drive_id: str | None = None) -> Iterator[dict]:
        """Everything directly in a folder (files and folders), not trashed."""
        params: dict[str, Any] = {
            "q": f"'{_quoted(folder_id)}' in parents and trashed = false",
            "fields": f"nextPageToken,files({FILE_FIELDS})",
            "pageSize": 1000,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if drive_id:
            params.update(corpora="drive", driveId=drive_id)
        yield from self._pages("/files", params, "files")

    def start_page_token(self, drive_id: str | None = None) -> str:
        params: dict[str, Any] = {"supportsAllDrives": "true"}
        if drive_id:
            params["driveId"] = drive_id
        return self._get("/changes/startPageToken", params)["startPageToken"]

    def changes(self, page_token: str, drive_id: str | None = None) -> tuple[list[dict], str]:
        """Every change since page_token, and the token to start from next time."""
        params: dict[str, Any] = {
            "fields": (
                f"nextPageToken,newStartPageToken,changes(fileId,removed,file({FILE_FIELDS}))"
            ),
            "pageSize": 1000,
            "includeRemoved": "true",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if drive_id:
            params["driveId"] = drive_id
        changes: list[dict] = []
        token = page_token
        while True:
            page = self._get("/changes", {**params, "pageToken": token})
            changes.extend(page.get("changes", []))
            if "newStartPageToken" in page:
                return changes, page["newStartPageToken"]
            token = page["nextPageToken"]

    def download(self, file_id: str, max_bytes: int) -> bytes:
        return self._bytes(
            f"/files/{file_id}", {"alt": "media", "supportsAllDrives": "true"}, max_bytes
        )

    def export(self, file_id: str, mime_type: str, max_bytes: int) -> bytes:
        return self._bytes(f"/files/{file_id}/export", {"mimeType": mime_type}, max_bytes)

    # --- HTTP ---------------------------------------------------------------------------

    def _pages(self, path: str, params: dict, key: str) -> Iterator[dict]:
        token = None
        while True:
            page = self._get(path, {**params, **({"pageToken": token} if token else {})})
            yield from page.get(key, [])
            token = page.get("nextPageToken")
            if not token:
                return

    def _get(self, path: str, params: dict) -> dict:
        with self._request(path, params) as response:
            response.read()
            return response.json()

    def _bytes(self, path: str, params: dict, max_bytes: int) -> bytes:
        with self._request(path, params) as response:
            declared = response.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > max_bytes:
                raise TooLarge(f"larger than {max_bytes} bytes")
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise TooLarge(f"larger than {max_bytes} bytes")
                chunks.append(chunk)
            return b"".join(chunks)

    def _request(self, path: str, params: dict) -> _Response:
        refreshed = False
        for attempt in range(RETRIES + 1):
            headers = {"Authorization": f"Bearer {self._credentials.access_token()}"}
            request = self._http.build_request(
                "GET", f"{API}{path}", params=params, headers=headers
            )
            response = self._http.send(request, stream=True)
            status = response.status_code
            if status == 200:
                return _Response(response)
            response.read()
            response.close()
            if status == 401 and not refreshed:
                self._credentials.access_token(force=True)
                refreshed = True
                continue
            if _retryable(response) and attempt < RETRIES:
                self._sleep(_wait(response, attempt))
                continue
            # The endpoint's name and Google's reason only: never the file's name or id.
            error = NotFound if status == 404 else DriveError
            raise error(f"Drive API {path.split('/')[1]}: HTTP {status} {_reason(response)}")
        raise DriveError("Drive API: gave up after retries")


class _Response:
    """A streamed 200 response, closed on leaving the with block."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    def __enter__(self) -> httpx.Response:
        return self._response

    def __exit__(self, *exc: object) -> None:
        self._response.close()


def _quoted(value: str) -> str:
    """For a Drive query string: ids are [A-Za-z0-9_-], but never trust one."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _reason(response: httpx.Response) -> str:
    try:
        errors = response.json().get("error", {}).get("errors", [])
        return str(errors[0].get("reason", "")) if errors else ""
    except (ValueError, AttributeError):
        return ""


def _retryable(response: httpx.Response) -> bool:
    status = response.status_code
    return status in (429, 500, 502, 503, 504) or (
        status == 403 and _reason(response) in RATE_LIMITS
    )


def _wait(response: httpx.Response, attempt: int) -> float:
    after = response.headers.get("retry-after", "")
    if after.isdigit():
        return min(float(after), MAX_WAIT)
    return min(2.0**attempt, MAX_WAIT)
