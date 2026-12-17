"""A sync run end to end against a fake site and a fake memory_layer: uploads, 304s,
deletions only for gone pages, run reports, the state file and the command line."""

import json
import stat
from types import SimpleNamespace

import httpx
import pytest
from fakes import Clock, FakeMemory, Site
from memory_layer_client import APIStatusError, ConflictError

from memory_layer_web import USER_AGENT, cli
from memory_layer_web.crawl import Crawler
from memory_layer_web.robots import Robots
from memory_layer_web.sync import ConnectorNotActive, State, sync

HOME = "https://help.acme.com/"


def run(site, memory, state, **options):
    fetcher = site.fetcher()
    clock = Clock()
    crawler = Crawler(
        fetcher, Robots(fetcher, USER_AGENT), delay=0.0, clock=clock, sleep=clock.sleep
    )
    return sync(
        crawler,
        fetcher,
        memory,
        state,
        connector_id="c1",
        user_id="acme:asha",
        seeds=[HOME],
        **options,
    )


def handbook(etag='"v1"'):
    site = Site()
    site.page(
        HOME, '<title>Help</title><a href="/refunds">r</a><a href="/policy.pdf">p</a>', etag=etag
    )
    site.page(HOME + "refunds", "<title>Refunds</title><p>Refunds take 14 days.</p>")
    site.page(HOME + "policy.pdf", b"%PDF-1.4 ...", content_type="application/pdf")
    return site


def test_a_first_run_uploads_every_page_as_fetched(tmp_path):
    memory = FakeMemory()
    state = State(tmp_path / "state.json")

    summary = run(handbook(), memory, state)

    assert (summary.added, summary.failed) == (3, 0)
    sent = {a["external_id"]: a for a in memory.added}
    assert set(sent) == {HOME, HOME + "refunds", HOME + "policy.pdf"}
    refunds = sent[HOME + "refunds"]
    assert refunds["title"] == "Refunds" and refunds["filename"] == "refunds.html"
    assert refunds["connector_id"] == "c1" and refunds["user_id"] == "acme:asha"
    assert refunds["content_type"] == "text/html" and refunds["extract_facts"] is True
    assert sent[HOME + "policy.pdf"]["filename"] == "policy.pdf"
    assert memory.runs[0]["added"] == 3 and memory.runs[0]["failed"] == 0


def test_a_second_run_sends_validators_and_uploads_nothing_unchanged(tmp_path):
    memory = FakeMemory()
    state = State(tmp_path / "state.json")
    run(handbook(), memory, state)

    site = handbook()

    def not_modified(request):
        assert request.headers["if-none-match"] == '"v1"'
        return httpx.Response(304)

    site.page(HOME, not_modified)
    second = run(site, memory, State.load(tmp_path / "state.json"))

    # Home answers 304; its links are known from last time, so the pages past it are
    # still visited. They come back the same and the server says unchanged.
    assert (second.added, second.updated, second.skipped) == (0, 0, 3)
    assert set(site.fetched()[-3:]) == {HOME, HOME + "refunds", HOME + "policy.pdf"}


def test_a_changed_page_is_uploaded_as_a_new_version(tmp_path):
    memory = FakeMemory()
    run(handbook(), memory, State(tmp_path / "s.json"))
    site = handbook()
    site.page(HOME + "refunds", "<title>Refunds</title><p>Refunds take 30 days.</p>")

    summary = run(site, memory, State.load(tmp_path / "s.json"))

    assert summary.updated == 1


def test_only_a_page_the_site_says_is_gone_is_deleted(tmp_path):
    memory = FakeMemory()
    run(handbook(), memory, State(tmp_path / "s.json"))
    site = handbook()
    # The home page no longer links to the PDF (so it isn't reached) and the refunds
    # page is gone.
    site.page(HOME, '<a href="/refunds">r</a>')
    site.page(HOME + "refunds", "", status=410)

    summary = run(site, memory, State.load(tmp_path / "s.json"))

    assert summary.deleted == 1
    assert memory.deleted == [("d2", "the page is gone (HTTP 410)")]
    remembered = json.loads((tmp_path / "s.json").read_text())["pages"]
    assert HOME + "policy.pdf" in remembered  # not reached, but still there: kept
    assert HOME + "refunds" not in remembered


def test_a_remembered_page_no_longer_linked_is_deleted_if_it_404s(tmp_path):
    memory = FakeMemory()
    run(handbook(), memory, State(tmp_path / "s.json"))
    site = handbook()
    site.page(HOME, "<p>no links</p>")
    del site.pages[HOME + "policy.pdf"]  # now 404

    summary = run(site, memory, State.load(tmp_path / "s.json"))

    assert summary.deleted == 1 and memory.deleted[0][1] == "the page is gone (HTTP 404)"


def test_the_state_file_is_private_and_holds_no_page_content(tmp_path):
    path = tmp_path / "state.json"
    run(handbook(), FakeMemory(), State(path))

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text()
    assert "Refunds take" not in text and "PDF" not in text
    home = json.loads(text)["pages"][HOME]
    assert home["document_id"] == "d1" and home["etag"] == '"v1"' and home["seen"]
    assert home["links"] == [HOME + "refunds", HOME + "policy.pdf"]  # URLs, not content


def test_a_paused_connector_sends_nothing(tmp_path):
    memory = FakeMemory(status="paused")

    with pytest.raises(ConnectorNotActive):
        run(handbook(), memory, State(tmp_path / "s.json"))
    assert memory.added == [] and memory.runs == []


def test_a_page_the_server_refuses_is_counted_and_the_run_goes_on(tmp_path):
    memory = FakeMemory()
    original = memory.add_document

    def refuse_pdfs(text=None, **kwargs):
        if kwargs["content_type"] == "application/pdf":
            raise APIStatusError(422, "not a readable PDF", httpx.Response(422))
        return original(text, **kwargs)

    memory.add_document = refuse_pdfs

    summary = run(handbook(), memory, State(tmp_path / "s.json"))

    assert (summary.added, summary.failed) == (2, 1)
    assert "not a readable PDF" in summary.errors[0]
    assert memory.runs[0]["failed"] == 1


def test_a_connector_paused_mid_run_stops_it_but_keeps_the_state(tmp_path):
    memory = FakeMemory()
    original = memory.add_document
    calls = []

    def pause_after_one(text=None, **kwargs):
        calls.append(1)
        if len(calls) > 1:
            raise ConflictError(409, "the connector is paused", httpx.Response(409))
        return original(text, **kwargs)

    memory.add_document = pause_after_one

    with pytest.raises(ConflictError):
        run(handbook(), memory, State(tmp_path / "s.json"))
    assert list(json.loads((tmp_path / "s.json").read_text())["pages"]) == [HOME]


# --- The command line ----------------------------------------------------------------------


def test_connect_and_disconnect_with_forget_removes_the_state_file(tmp_path, capsys):
    memory = FakeMemory()
    state = tmp_path / "state-c1.json"
    state.write_text("{}")

    assert cli.main(["connect", "--user-id", "acme:asha", "--name", "Help"], memory) == 0
    assert "Created connector c1" in capsys.readouterr().out

    code = cli.main(
        [
            "disconnect",
            "--connector-id",
            "c1",
            "--reason",
            "ticket 9",
            "--forget",
            "--state",
            str(state),
        ],
        memory,
    )

    assert code == 0 and not state.exists()
    assert "Forgot: 2 documents" in capsys.readouterr().out


def test_sync_from_the_command_line(tmp_path, monkeypatch, capsys):
    site = handbook()
    monkeypatch.setattr(
        cli, "guarded_client", lambda proxy=None: httpx.Client(transport=httpx.MockTransport(site))
    )
    monkeypatch.setattr("memory_layer_web.crawl.time.sleep", lambda s: None)

    code = cli.main(
        [
            "sync",
            "--connector-id",
            "c1",
            "--user-id",
            "acme:asha",
            "--seed",
            HOME,
            "--state",
            str(tmp_path / "s.json"),
            "--no-facts",
        ],
        FakeMemory(),
    )

    assert code == 0
    assert "3 added" in capsys.readouterr().out


def test_errors_are_reported_not_raised(capsys):
    memory = SimpleNamespace(
        create_connector=lambda *a, **k: (_ for _ in ()).throw(ValueError("bad name"))
    )

    assert cli.main(["connect", "--user-id", "u", "--name", "x"], memory) == 1
    assert "bad name" in capsys.readouterr().err
