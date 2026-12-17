"""Sync runs against a fake Drive and a fake memory_layer: the first listing, changes,
deletions only when a file leaves, the change position, the state file and the CLI."""

import json
import stat

import httpx
import pytest
from fakes import PDF, FakeDrive, FakeMemory
from memory_layer_client import APIStatusError, ConflictError

from memory_layer_gdrive import cli
from memory_layer_gdrive.sync import (
    GOOGLE_DOC,
    GOOGLE_SLIDES,
    ConnectorNotActive,
    FolderGone,
    State,
    sync,
)

SHEET = "application/vnd.google-apps.spreadsheet"


def run(drive, memory, path, **options):
    options.setdefault("folder_id", "root")
    return sync(drive, memory, State.load(path), connector_id="c1", user_id="acme:asha", **options)


@pytest.fixture
def drive():
    d = FakeDrive()
    d.folder("root")
    d.folder("sub", "root")
    d.folder("elsewhere")
    d.add("policy", "root", b"%PDF policy")
    d.add("notes", "sub", b"refunds in 14 days", mime=GOOGLE_DOC, name="Refund notes")
    d.add("deck", "root", b"slides text", mime=GOOGLE_SLIDES, name="Deck")
    d.add("budget", "root", b"a,b", mime=SHEET, name="Budget")
    d.add("private", "elsewhere", b"not in the folder")
    return d


def test_the_first_run_uploads_the_folder_and_subfolders(drive, tmp_path):
    memory = FakeMemory()

    summary = run(drive, memory, tmp_path / "s.json")

    sent = {a["external_id"]: a for a in memory.added}
    assert set(sent) == {"policy", "notes", "deck"}  # not the sheet, not elsewhere
    assert (summary.added, summary.skipped, summary.failed) == (3, 1, 0)
    notes = sent["notes"]
    assert notes["content_type"] == "text/plain" and notes["filename"] == "Refund notes.txt"
    assert notes["title"] == "Refund notes" and notes["connector_id"] == "c1"
    assert notes["user_id"] == "acme:asha" and notes["extract_facts"] is True
    assert sent["policy"]["content_type"] == PDF and sent["policy"]["filename"] == "policy.pdf"
    assert memory.runs[0]["added"] == 3


def test_no_subfolders_reads_the_folder_itself_only(drive, tmp_path):
    memory = FakeMemory()

    run(drive, memory, tmp_path / "s.json", subfolders=False)

    assert {a["external_id"] for a in memory.added} == {"policy", "deck"}


def test_a_second_run_with_no_changes_downloads_nothing(drive, tmp_path):
    memory = FakeMemory()
    run(drive, memory, tmp_path / "s.json")
    drive.downloads.clear()

    summary = run(drive, memory, tmp_path / "s.json")

    assert drive.downloads == [] and summary.line().startswith("0 added, 0 updated, 0 deleted")


def test_a_change_made_during_the_first_listing_is_read_next_run(tmp_path):
    drive = FakeDrive()
    drive.folder("root")
    drive.add("a", "root", b"v1")
    original = drive.children

    def children_while_editing(folder_id, drive_id=None):
        yield from original(folder_id, drive_id)
        drive.edit("a", b"v2")  # after it was read

    drive.children = children_while_editing
    memory = FakeMemory()
    run(drive, memory, tmp_path / "s.json")
    drive.children = original

    summary = run(drive, memory, tmp_path / "s.json")

    assert summary.updated == 1 and memory.known["a"] == b"v2"


def test_changed_files_become_new_versions_and_renames_cost_nothing(drive, tmp_path):
    memory = FakeMemory()
    run(drive, memory, tmp_path / "s.json")
    drive.edit("notes", b"refunds in 30 days")
    drive.rename("policy", "Policy 2026.pdf")
    drive.downloads.clear()

    summary = run(drive, memory, tmp_path / "s.json")

    assert summary.updated == 1 and drive.downloads == ["notes"]  # same md5: not downloaded


def test_trashed_deleted_and_moved_out_files_are_deleted(drive, tmp_path):
    memory = FakeMemory()
    run(drive, memory, tmp_path / "s.json")
    drive.trash("policy")
    drive.remove("deck")
    drive.move("notes", "elsewhere")

    summary = run(drive, memory, tmp_path / "s.json")

    assert summary.deleted == 3
    assert sorted(memory.deleted) == [
        ("d-deck", "the file was deleted in Drive"),
        ("d-notes", "the file left the synced folder in Drive"),
        ("d-policy", "the file was trashed in Drive"),
    ]


def test_files_outside_the_folder_are_ignored(drive, tmp_path):
    memory = FakeMemory()
    run(drive, memory, tmp_path / "s.json")
    drive.edit("private", b"still not in the folder")
    drive.add("other", "elsewhere", b"x")

    summary = run(drive, memory, tmp_path / "s.json")

    assert "private" not in {a["external_id"] for a in memory.added}
    assert (summary.added, summary.deleted) == (0, 0)


def test_a_folder_moved_in_is_read_and_one_moved_out_takes_its_files(drive, tmp_path):
    memory = FakeMemory()
    run(drive, memory, tmp_path / "s.json")
    drive.folder("deep", "sub")
    drive.add("deepfile", "deep", b"deep")
    drive.move("elsewhere", "root")  # brings "private" in
    second = run(drive, memory, tmp_path / "s.json")

    drive.move("sub", "elsewhere-gone")  # sub (and deep inside it) leave
    third = run(drive, memory, tmp_path / "s.json")

    assert second.added == 2  # deepfile and private
    assert {d for d, _ in memory.deleted} == {"d-notes", "d-deepfile"}
    assert third.deleted == 2
    assert all(why == "its folder left the synced folder in Drive" for _, why in memory.deleted)


def test_a_trashed_subfolder_deletes_what_it_held(drive, tmp_path):
    memory = FakeMemory()
    run(drive, memory, tmp_path / "s.json")
    drive.trash("sub")

    run(drive, memory, tmp_path / "s.json")

    assert memory.deleted == [("d-notes", "its folder was trashed in Drive")]


def test_the_synced_folder_going_stops_the_run_and_deletes_nothing(drive, tmp_path):
    memory = FakeMemory()
    run(drive, memory, tmp_path / "s.json")
    drive.trash("root")

    with pytest.raises(FolderGone, match="Nothing was deleted"):
        run(drive, memory, tmp_path / "s.json")
    assert memory.deleted == []


def test_a_failed_download_is_counted_and_tried_again(drive, tmp_path):
    memory = FakeMemory()
    drive.broken.add("policy")

    first = run(drive, memory, tmp_path / "s.json")
    drive.broken.clear()
    second = run(drive, memory, tmp_path / "s.json")  # no change to it, but retried

    assert first.failed == 1 and "backendError" in first.errors[0]
    assert second.added == 1 and memory.added[-1]["external_id"] == "policy"


def test_oversized_files_are_skipped_without_downloading(drive, tmp_path):
    memory = FakeMemory()
    drive.add("big", "root", b"x" * 100)

    summary = run(drive, memory, tmp_path / "s.json", max_bytes=50)

    assert "big" not in drive.downloads and "big" not in memory.known
    assert any("larger than 50" in e for e in summary.errors)


def test_a_file_the_server_refuses_is_counted_and_the_run_goes_on(drive, tmp_path):
    memory = FakeMemory()
    original = memory.add_document

    def refuse_pdfs(text=None, **kwargs):
        if kwargs["content_type"] == PDF:
            raise APIStatusError(422, "not a readable PDF", httpx.Response(422))
        return original(text, **kwargs)

    memory.add_document = refuse_pdfs

    summary = run(drive, memory, tmp_path / "s.json")

    assert (summary.added, summary.failed) == (2, 1)


def test_a_failed_run_does_not_advance_the_change_position(drive, tmp_path):
    memory = FakeMemory()
    run(drive, memory, tmp_path / "s.json")
    position = json.loads((tmp_path / "s.json").read_text())["page_token"]
    drive.edit("notes", b"new")
    drive.edit("policy", b"%PDF new")
    original = memory.add_document

    def paused(text=None, **kwargs):
        raise ConflictError(409, "the connector is paused", httpx.Response(409))

    memory.add_document = paused
    with pytest.raises(ConflictError):
        run(drive, memory, tmp_path / "s.json")
    assert json.loads((tmp_path / "s.json").read_text())["page_token"] == position

    memory.add_document = original
    assert run(drive, memory, tmp_path / "s.json").updated == 2


def test_a_paused_connector_reads_nothing(drive, tmp_path):
    memory = FakeMemory(status="paused")
    drive.downloads.clear()

    with pytest.raises(ConnectorNotActive):
        run(drive, memory, tmp_path / "s.json")
    assert drive.downloads == [] and memory.runs == []


def test_shared_drives_pass_their_drive_id(tmp_path):
    drive = FakeDrive(drive_id="0AShared")  # the fake asserts the driveId on every call
    drive.folder("root")
    drive.add("a", "root", b"a")
    memory = FakeMemory()
    run(drive, memory, tmp_path / "s.json")
    drive.edit("a", b"b")

    assert run(drive, memory, tmp_path / "s.json").updated == 1


def test_the_state_file_is_private_and_holds_ids_only(drive, tmp_path):
    path = tmp_path / "s.json"
    run(drive, FakeMemory(), path)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text()
    assert "Refund notes" not in text and "refunds in" not in text and "Deck" not in text
    assert json.loads(text)["files"]["notes"]["document_id"] == "d-notes"


def test_a_state_file_is_for_one_folder(drive, tmp_path):
    run(drive, FakeMemory(), tmp_path / "s.json")

    with pytest.raises(ValueError, match="another folder"):
        run(drive, FakeMemory(), tmp_path / "s.json", folder_id="sub")


# --- The command line ------------------------------------------------------------------------


def test_connect_sync_and_disconnect_with_forget_and_revoke(drive, tmp_path, monkeypatch, capsys):
    memory = FakeMemory()
    state, token = tmp_path / "state.json", tmp_path / "token.json"
    token.write_text(json.dumps({"refresh_token": "r", "client_id": "c", "client_secret": "s"}))
    revoked = []
    monkeypatch.setattr(cli, "revoke", lambda t: revoked.append(t.refresh_token))

    assert cli.main(["connect", "--user-id", "acme:asha", "--name", "Drive"], memory) == 0
    assert "Created connector c1" in capsys.readouterr().out
    sync_args = [
        "sync",
        "--connector-id",
        "c1",
        "--user-id",
        "acme:asha",
        "--folder-id",
        "root",
        "--state",
        str(state),
    ]
    assert cli.main(sync_args, memory, drive) == 0
    assert "3 added" in capsys.readouterr().out

    code = cli.main(
        [
            "disconnect",
            "--connector-id",
            "c1",
            "--reason",
            "ticket 9",
            "--forget",
            "--revoke",
            "--state",
            str(state),
            "--token",
            str(token),
        ],
        memory,
    )

    assert code == 0 and not state.exists() and not token.exists() and revoked == ["r"]
    assert "Forgot: 3 documents" in capsys.readouterr().out


def test_a_gone_folder_is_reported_not_raised(drive, tmp_path, capsys):
    drive.trash("root")

    code = cli.main(
        [
            "sync",
            "--connector-id",
            "c1",
            "--user-id",
            "u",
            "--folder-id",
            "root",
            "--state",
            str(tmp_path / "s.json"),
        ],
        FakeMemory(),
        drive,
    )

    assert code == 1 and "disconnect with --forget" in capsys.readouterr().err
