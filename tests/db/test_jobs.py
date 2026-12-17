"""Background jobs (memory/jobs.py): ?wait=false documents and imports, hook saves,
retries, the worker's pick-up, and forget."""

import threading
from contextlib import contextmanager
from types import SimpleNamespace

from fakes import HashingEmbedder, ScriptedLLM
from test_imports import FIRST, THREAD, facts, thread
from test_screening_gaps import bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.config import Settings
from memory_layer.llm.client import LLMError
from memory_layer.memory.documents import DocumentIngester
from memory_layer.memory.forget import forget_user
from memory_layer.memory.jobs import MAX_ATTEMPTS, Workers, enqueue, get_job, run_next, run_now
from memory_layer.memory.models import Extraction
from memory_layer.memory.write import MemoryWriter
from memory_layer.worker import JobWorker

SETTINGS = Settings(_env_file=None)


def stored_input(conn, job_id):
    return conn.execute("SELECT request, data FROM jobs WHERE id = %s", (job_id,)).fetchone()


def test_a_document_sent_without_waiting_is_ingested_in_the_background(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")

    sent = client.post(
        "/documents",
        params={"wait": "false"},
        json={
            "user_id": "asha",
            "title": "Lease",
            "text": "The lease ends in March.",
            "extract_facts": False,
        },
        headers=admin,
    )

    assert sent.status_code == 202 and sent.json()["status"] == "queued"
    job = client.get(f"/jobs/{sent.json()['id']}", headers=admin).json()
    assert job["status"] == "done" and job["kind"] == "document"
    assert job["result"]["status"] == "added" and job["result"]["chunks"] == 1
    # What the user sent isn't kept once the job is done.
    assert stored_input(conn, job["id"]) == ({}, None)


def test_a_file_upload_without_waiting_keeps_its_bytes_only_until_done(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")

    sent = client.post(
        "/documents",
        params={"wait": "false"},
        data={"user_id": "asha", "extract_facts": "false"},
        files={"file": ("notes.txt", b"Refunds take 14 days.", "text/plain")},
        headers=admin,
    )

    assert sent.status_code == 202, sent.text
    job = client.get(f"/jobs/{sent.json()['id']}", headers=admin).json()
    assert job["status"] == "done", job
    assert stored_input(conn, job["id"]) == ({}, None)


def test_an_import_without_waiting_reports_what_it_did(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    llm.queue(facts(("User lives in Bengaluru.", f"{THREAD}#g1")))

    sent = client.post(
        "/imports", params={"wait": "false"}, json=thread(FIRST, user_id="asha"), headers=admin
    )

    assert sent.status_code == 202, sent.text
    job = client.get(f"/jobs/{sent.json()['id']}", headers=admin).json()
    assert job["status"] == "done" and job["result"]["status"] == "imported"


class FailingLLM(ScriptedLLM):
    def generate(self, *, system, user, schema):
        raise LLMError("the model is unavailable")


def add_job(session, text="I moved to Pune."):
    return enqueue(
        session,
        "add",
        user_id="asha",
        actor="t",
        request={
            "scope": {"user_id": "asha"},
            "messages": [{"id": "m1", "role": "user", "content": text}],
        },
    )


def test_a_job_failing_at_the_llm_is_tried_again_then_fails(session):
    writer = MemoryWriter(FailingLLM(), HashingEmbedder(), SETTINGS)
    workers = Workers(lambda: writer)
    job = add_job(session)

    states = [run_now(session, job.id, workers) for _ in range(MAX_ATTEMPTS)]

    assert [s.status for s in states] == ["queued"] * (MAX_ATTEMPTS - 1) + ["failed"]
    assert states[-1].attempts == MAX_ATTEMPTS
    assert "unavailable" in (states[-1].error or "")


def test_the_worker_takes_jobs_left_waiting_and_lost_ones(conn, session):
    writer = MemoryWriter(ScriptedLLM(Extraction(facts=[])), HashingEmbedder(), SETTINGS)
    workers = Workers(lambda: writer)
    waiting = add_job(session)

    assert run_next(session, workers, waited_seconds=3600) is None  # not waited long enough
    assert run_next(session, workers, waited_seconds=0).status == "done"  # type: ignore[union-attr]

    lost = add_job(session, "I like tea.")
    conn.execute(
        "UPDATE jobs SET status = 'running', started_at = now() - interval '1 hour' WHERE id = %s",
        (lost.id,),
    )
    writer2 = MemoryWriter(ScriptedLLM(Extraction(facts=[])), HashingEmbedder(), SETTINGS)
    redone = run_next(session, Workers(lambda: writer2), waited_seconds=3600)

    assert redone is not None and redone.id == lost.id and redone.status == "done"
    assert get_job(session, waiting.id).status == "done"  # type: ignore[union-attr]


def test_forget_cancels_queued_jobs_and_clears_every_jobs_input(conn, session):
    queued = add_job(session, "My code word is zqx.")

    forget_user(session, "asha", reason="ticket 1", actor="ops")

    job = get_job(session, queued.id)
    assert job is not None and job.status == "cancelled"
    assert stored_input(conn, queued.id) == ({}, None)
    assert conn.execute(
        "SELECT count(*) FROM jobs WHERE request::text LIKE '%zqx%'"
    ).fetchone() == (0,)


def test_a_running_job_overtaken_by_a_forget_ends_cancelled(conn, session):
    class ForgetsWhileEmbedding(HashingEmbedder):
        def embed(self, texts):
            forget_user(session, "asha", reason="ticket 1", actor="ops")
            return super().embed(texts)

    ingester = DocumentIngester(ForgetsWhileEmbedding(), SETTINGS)
    job = enqueue(
        session,
        "document",
        user_id="asha",
        actor="t",
        request={
            "scope": {"user_id": "asha"},
            "source_type": "text",
            "text": "The lease ends in March.",
            "extract_facts": False,
        },
    )

    done = run_now(session, job.id, Workers(lambda: None, ingester))  # type: ignore[arg-type]

    assert done is not None and done.status == "cancelled"
    assert conn.execute("SELECT count(*) FROM documents").fetchone() == (0,)


def test_the_worker_thread_runs_what_it_finds(session, monkeypatch):
    writer = MemoryWriter(ScriptedLLM(Extraction(facts=[])), HashingEmbedder(), SETTINGS)
    job = add_job(session)
    lock = threading.Lock()  # the test's connection isn't shared between threads at once

    @contextmanager
    def one_session():
        with lock:
            yield session

    app = SimpleNamespace(state=SimpleNamespace(storage=SimpleNamespace(session=one_session)))
    monkeypatch.setattr("memory_layer.worker.app_workers", lambda _app: Workers(lambda: writer))
    monkeypatch.setattr("memory_layer.worker.WAITED_SECONDS", 0)

    worker = JobWorker(app, poll_seconds=0.05)
    worker.start()
    try:
        for _ in range(100):
            with lock:
                status = get_job(session, job.id).status  # type: ignore[union-attr]
            if status == "done":
                break
            threading.Event().wait(0.05)
    finally:
        worker.stop()
    assert status == "done"
