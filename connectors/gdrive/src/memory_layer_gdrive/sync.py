"""One run: read what changed in the folder, upload it, delete what left, report.

- The first run lists the folder (and its subfolders, unless turned off) and uploads
  every file memory_layer reads. It asks Drive where its change log stands *before*
  listing, so a change made during the listing is read on the next run.
- Later runs read the Drive changes since the saved position. A file whose content is
  unchanged (same md5, or same version for Google Docs) isn't downloaded. The position
  advances only when a run finishes, so a run that fails is simply read again.
- Google Docs and Slides are exported as text; PDF, DOCX, HTML, Markdown and text files
  are downloaded as they are; anything else is skipped. The Drive file id is the
  document's external_id, so a changed file becomes a new version.
- A document is deleted when its file is trashed or deleted in Drive, or moved out of
  the folder; nothing else deletes. If the folder itself goes, the run stops instead of
  deleting everything: disconnect with --forget if that is what you want.
- The state file keeps ids only (folders, files, document ids, md5 and version) and the
  change position: no file names, no content. It is readable by you only.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from memory_layer_client import APIStatusError, NotFoundError

from memory_layer_gdrive.drive import FOLDER, Drive, DriveError, NotFound, TooLarge

DEFAULT_MAX_BYTES = 10 * 1024 * 1024
GOOGLE_DOC = "application/vnd.google-apps.document"
GOOGLE_SLIDES = "application/vnd.google-apps.presentation"
EXPORTED = {GOOGLE_DOC, GOOGLE_SLIDES}  # exported as text/plain
DOWNLOADED = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "text/html": ".html",
    "text/markdown": ".md",
    "text/plain": ".txt",
}


class Memory(Protocol):
    """What this connector uses of memory_layer_client.MemoryLayer."""

    def connector(self, connector_id: str) -> Any: ...
    def add_document(self, text: str | None = None, **kwargs: Any) -> Any: ...
    def delete_document(self, document_id: str, *, reason: str, dry_run: bool = False) -> Any: ...
    def report_sync_run(self, connector_id: str, **kwargs: Any) -> Any: ...


class ConnectorNotActive(Exception):
    """The connector is paused or disconnected: nothing is sent."""


class FolderGone(Exception):
    """The synced folder was trashed or deleted, or this account lost access to it."""


@dataclass
class State:
    path: Path
    folder_id: str | None = None
    drive_id: str | None = None
    page_token: str | None = None
    subfolders: bool = True
    folders: dict[str, str] = field(default_factory=dict)  # folder id -> parent id
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    retry: list[str] = field(default_factory=list)  # files that failed: tried again

    @classmethod
    def load(cls, path: Path) -> State:
        if not path.exists():
            return cls(path)
        return cls(path, **json.loads(path.read_text()))

    def save(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = {k: v for k, v in self.__dict__.items() if k != "path"}
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
        os.replace(tmp, self.path)


@dataclass
class Summary:
    added: int = 0
    updated: int = 0
    deleted: int = 0
    skipped: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)  # shown to you, never sent

    def line(self) -> str:
        return (
            f"{self.added} added, {self.updated} updated, {self.deleted} deleted, "
            f"{self.skipped} unchanged or skipped, {self.failed} failed"
        )


def sync(
    drive: Drive,
    memory: Memory,
    state: State,
    *,
    connector_id: str,
    user_id: str,
    folder_id: str,
    subfolders: bool = True,
    extract_facts: bool = True,
    max_bytes: int = DEFAULT_MAX_BYTES,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> Summary:
    connector = memory.connector(connector_id)
    if getattr(connector, "status", "active") != "active":
        raise ConnectorNotActive(f"the connector is {connector.status}: nothing was sent")
    if state.folder_id and state.folder_id != folder_id:
        raise ValueError("this state file is for another folder: pass a different --state")
    if state.page_token and state.subfolders != subfolders:
        raise ValueError("--no-subfolders can't change after the first run")
    started = now()
    run = _Run(drive, memory, state, connector_id, user_id, extract_facts, max_bytes)
    try:
        first = state.page_token is None
        next_token = run.first(folder_id, subfolders) if first else run.changes()
        run.retry_failed()
        state.page_token = next_token  # only now: a failed run is read again
    finally:
        state.save()
    memory.report_sync_run(
        connector_id,
        started_at=started,
        finished_at=now(),
        added=run.summary.added,
        updated=run.summary.updated,
        deleted=run.summary.deleted,
        skipped=run.summary.skipped,
        failed=run.summary.failed,
    )
    return run.summary


class _Run:
    def __init__(
        self,
        drive: Drive,
        memory: Memory,
        state: State,
        connector_id: str,
        user_id: str,
        extract_facts: bool,
        max_bytes: int,
    ) -> None:
        self.drive = drive
        self.memory = memory
        self.state = state
        self.connector_id = connector_id
        self.user_id = user_id
        self.extract_facts = extract_facts
        self.max_bytes = max_bytes
        self.summary = Summary()
        self.handled: set[str] = set()

    # --- First run and changes ------------------------------------------------------------

    def first(self, folder_id: str, subfolders: bool) -> str:
        root = self._root(folder_id)
        drive_id = root.get("driveId")
        token = self.drive.start_page_token(drive_id)  # before listing: nothing is missed
        self.state.folder_id = folder_id
        self.state.drive_id = drive_id
        self.state.subfolders = subfolders
        self.state.folders = {folder_id: ""}
        self._walk(folder_id)
        return token

    def changes(self) -> str:
        assert self.state.page_token is not None
        changes, token = self.drive.changes(self.state.page_token, self.state.drive_id)
        latest: dict[str, dict] = {}
        for change in changes:  # only the last change to each file matters
            latest.pop(change["fileId"], None)
            latest[change["fileId"]] = change
        # Folders first, so files in a folder that just moved in are in scope.
        folders = [c for c in latest.values() if _is_folder(c)]
        files = [c for c in latest.values() if not _is_folder(c)]
        for change in folders + files:
            self._change(change)
        return token

    def retry_failed(self) -> None:
        for file_id in list(self.state.retry):
            if file_id in self.handled:
                continue
            self.state.retry.remove(file_id)
            try:
                item = self.drive.file(file_id)
            except NotFound:
                self._delete(file_id, "the file was deleted in Drive")
                continue
            self._change({"fileId": file_id, "removed": False, "file": item})

    def _root(self, folder_id: str) -> dict:
        try:
            root = self.drive.file(folder_id)
        except NotFound:
            raise FolderGone(_GONE) from None
        if root.get("mimeType") != FOLDER:
            raise ValueError("--folder-id isn't a folder")
        if root.get("trashed"):
            raise FolderGone(_GONE)
        return root

    def _walk(self, folder_id: str) -> None:
        for item in self.drive.children(folder_id, self.state.drive_id):
            if item["mimeType"] == FOLDER:
                if self.state.subfolders and item["id"] not in self.state.folders:
                    self.state.folders[item["id"]] = folder_id
                    self._walk(item["id"])
            else:
                self._file(item)

    def _change(self, change: dict) -> None:
        file_id = change["fileId"]
        item = change.get("file") or {}
        gone = change.get("removed") or item.get("trashed")
        if file_id == self.state.folder_id:
            if gone:
                raise FolderGone(_GONE)
            return  # renamed or moved: its contents are what matter
        if gone:
            why = "trashed" if item.get("trashed") else "deleted"
            if file_id in self.state.folders:
                self._drop_folder(file_id, f"its folder was {why} in Drive")
            else:
                self._delete(file_id, f"the file was {why} in Drive")
            return
        in_scope = any(parent in self.state.folders for parent in item.get("parents", []))
        if item.get("mimeType") == FOLDER:
            if in_scope and self.state.subfolders:
                parent = next(p for p in item["parents"] if p in self.state.folders)
                new = file_id not in self.state.folders
                self.state.folders[file_id] = parent
                if new:
                    self._walk(file_id)
            elif file_id in self.state.folders:
                self._drop_folder(file_id, "its folder left the synced folder in Drive")
        elif in_scope:
            self._file(item)
        else:
            self._delete(file_id, "the file left the synced folder in Drive")

    def _drop_folder(self, folder_id: str, why: str) -> None:
        dropped = {folder_id}
        changed = True
        while changed:
            more = {f for f, parent in self.state.folders.items() if parent in dropped}
            changed = not more <= dropped
            dropped |= more
        for folder in dropped:
            self.state.folders.pop(folder, None)
        for file_id, known in list(self.state.files.items()):
            if not any(p in self.state.folders for p in known.get("parents", [])):
                self._delete(file_id, why)

    # --- One file -------------------------------------------------------------------------

    def _file(self, item: dict) -> None:
        file_id = item["id"]
        self.handled.add(file_id)
        mime = item.get("mimeType", "")
        if mime not in EXPORTED and mime not in DOWNLOADED:
            self.summary.skipped += 1  # Sheets, images, shortcuts, ...
            return
        known = self.state.files.get(file_id)
        parents = [p for p in item.get("parents", []) if p in self.state.folders]
        if known and _same(known, item):
            known["parents"] = parents
            self.summary.skipped += 1
            return
        size = item.get("size", "")
        if str(size).isdigit() and int(size) > self.max_bytes:
            self.summary.skipped += 1
            self.summary.errors.append(f"{file_id}: larger than {self.max_bytes} bytes, skipped")
            return
        try:
            if mime in EXPORTED:
                data = self.drive.export(file_id, "text/plain", self.max_bytes)
                content_type, extension = "text/plain", ".txt"
            else:
                data = self.drive.download(file_id, self.max_bytes)
                content_type, extension = mime, DOWNLOADED[mime]
        except TooLarge as exc:
            self.summary.skipped += 1
            self.summary.errors.append(f"{file_id}: {exc}, skipped")
            return
        except DriveError as exc:
            self._failed(file_id, str(exc), retry=True)
            return
        name = item.get("name") or file_id
        try:
            result = self.memory.add_document(
                data=data,
                filename=name if name.endswith(extension) else f"{name}{extension}",
                content_type=content_type,
                user_id=self.user_id,
                connector_id=self.connector_id,
                external_id=file_id,
                title=name[:500],
                extract_facts=self.extract_facts,
            )
        except APIStatusError as exc:
            # The server refused this file (unreadable, too large): count it and go on.
            # Anything else (a paused connector, a bad key) stops the run.
            if exc.status_code not in (413, 415, 422):
                raise
            self._failed(file_id, str(exc), retry=False)
            return
        status = getattr(result, "status", "added")
        if status == "added":
            self.summary.added += 1
        elif status == "new_version":
            self.summary.updated += 1
        else:
            self.summary.skipped += 1
        self.state.files[file_id] = {
            "document_id": str(result.document_id),
            "md5": item.get("md5Checksum", ""),
            "version": str(item.get("version", "")),
            "parents": parents,
        }

    def _failed(self, file_id: str, error: str, *, retry: bool) -> None:
        self.summary.failed += 1
        self.summary.errors.append(f"{file_id}: {error}")
        if retry and file_id not in self.state.retry:
            self.state.retry.append(file_id)

    def _delete(self, file_id: str, why: str) -> None:
        self.handled.add(file_id)
        known = self.state.files.pop(file_id, None)
        if file_id in self.state.retry:
            self.state.retry.remove(file_id)
        if not known:
            return
        with contextlib.suppress(NotFoundError):  # already deleted in memory_layer
            self.memory.delete_document(known["document_id"], reason=why)
        self.summary.deleted += 1


_GONE = (
    "the synced folder was trashed or deleted, or this account can no longer see it. "
    "Nothing was deleted; to remove what it taught, disconnect with --forget"
)


def _is_folder(change: dict) -> bool:
    return (change.get("file") or {}).get("mimeType") == FOLDER


def _same(known: dict, item: dict) -> bool:
    """Unchanged content: the md5 for stored files, the version for Google Docs (whose
    version also moves on renames: an unneeded export, never a missed change)."""
    if item.get("md5Checksum"):
        return known.get("md5") == item["md5Checksum"]
    return bool(item.get("version")) and known.get("version") == str(item["version"])
