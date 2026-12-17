"""A fake Drive (files, folders and a change log, in memory) and a fake memory_layer."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from typing import Any

from memory_layer_gdrive.drive import FOLDER, DriveError, NotFound, TooLarge
from memory_layer_gdrive.sync import GOOGLE_DOC

PDF = "application/pdf"


class FakeDrive:
    """Drive as the connector sees it. Every change is logged like the changes API."""

    def __init__(self, drive_id: str | None = None) -> None:
        self.drive_id = drive_id
        self.items: dict[str, dict[str, Any]] = {}
        self.content: dict[str, bytes] = {}
        self.log: list[dict[str, Any]] = []
        self.downloads: list[str] = []
        self.broken: set[str] = set()  # downloads that fail

    # --- Changing it -----------------------------------------------------------------------

    def folder(self, folder_id, parent=None, name="Folder"):
        return self._put(folder_id, name, FOLDER, parent, None)

    def add(self, file_id, parent, content=b"text", *, mime=PDF, name=None):
        return self._put(file_id, name or f"{file_id}.pdf", mime, parent, content)

    def edit(self, file_id, content):
        item = self.items[file_id]
        self.content[file_id] = content
        item["version"] = str(int(item["version"]) + 1)
        if item["mimeType"] != GOOGLE_DOC:
            item["md5Checksum"] = hashlib.md5(content).hexdigest()
            item["size"] = str(len(content))
        self._logged(file_id)

    def rename(self, file_id, name):
        self.items[file_id]["name"] = name
        self.items[file_id]["version"] = str(int(self.items[file_id]["version"]) + 1)
        self._logged(file_id)

    def move(self, file_id, parent):
        self.items[file_id]["parents"] = [parent]
        self._logged(file_id)

    def trash(self, file_id):
        self.items[file_id]["trashed"] = True
        self._logged(file_id)

    def remove(self, file_id):
        self.items.pop(file_id)
        self.log.append({"fileId": file_id, "removed": True})

    def _put(self, item_id, name, mime, parent, content):
        item = {
            "id": item_id,
            "name": name,
            "mimeType": mime,
            "parents": [parent] if parent else [],
            "trashed": False,
            "version": "1",
        }
        if self.drive_id:
            item["driveId"] = self.drive_id
        if content is not None:
            self.content[item_id] = content
            if mime != GOOGLE_DOC:
                item["md5Checksum"] = hashlib.md5(content).hexdigest()
                item["size"] = str(len(content))
        self.items[item_id] = item
        self._logged(item_id)
        return item

    def _logged(self, item_id):
        self.log.append({"fileId": item_id, "removed": False, "file": dict(self.items[item_id])})

    # --- The Drive interface ------------------------------------------------------------

    def file(self, file_id):
        if file_id not in self.items:
            raise NotFound("Drive API files: HTTP 404 notFound")
        return dict(self.items[file_id])

    def children(self, folder_id, drive_id=None):
        assert drive_id == self.drive_id
        for item in list(self.items.values()):
            if folder_id in item["parents"] and not item["trashed"]:
                yield dict(item)

    def start_page_token(self, drive_id=None):
        assert drive_id == self.drive_id
        return str(len(self.log))

    def changes(self, page_token, drive_id=None):
        assert drive_id == self.drive_id
        return [dict(c) for c in self.log[int(page_token) :]], str(len(self.log))

    def download(self, file_id, max_bytes):
        return self._bytes(file_id, max_bytes)

    def export(self, file_id, mime_type, max_bytes):
        assert mime_type == "text/plain"
        return self._bytes(file_id, max_bytes)

    def _bytes(self, file_id, max_bytes):
        self.downloads.append(file_id)
        if file_id in self.broken:
            raise DriveError("Drive API files: HTTP 500 backendError")
        data = self.content[file_id]
        if len(data) > max_bytes:
            raise TooLarge(f"larger than {max_bytes} bytes")
        return data


class FakeMemory:
    """The parts of memory_layer_client.MemoryLayer the connector uses."""

    def __init__(self, status="active") -> None:
        self.status = status
        self.added: list[dict[str, Any]] = []
        self.deleted: list[tuple[str, str]] = []
        self.runs: list[dict[str, Any]] = []
        self.known: dict[str, bytes] = {}
        self.ids: dict[str, str] = {}

    def connector(self, connector_id):
        return SimpleNamespace(id=connector_id, status=self.status)

    def create_connector(self, type, name, *, user_id=None):
        return SimpleNamespace(id="c1", type=type, name=name, user_id=user_id)

    def add_document(self, text=None, **kwargs):
        self.added.append(kwargs)
        key = kwargs["external_id"]
        before = self.known.get(key)
        self.known[key] = kwargs["data"]
        document_id = self.ids.setdefault(key, f"d-{key}")
        if before is None:
            status = "added"
        else:
            status = "unchanged" if before == kwargs["data"] else "new_version"
        return SimpleNamespace(document_id=document_id, status=status)

    def delete_document(self, document_id, *, reason, dry_run=False):
        self.deleted.append((document_id, reason))

    def report_sync_run(self, connector_id, **counts):
        self.runs.append(counts)

    def disconnect_connector(self, connector_id, *, reason, forget=False, dry_run=False):
        return SimpleNamespace(
            receipt_id="r1",
            documents_forgotten=3 if forget else 0,
            memories_forgotten=["m1"] if forget else [],
            memories_restored=[],
            audit_seq=9,
            chain_head="cd" * 32,
        )
