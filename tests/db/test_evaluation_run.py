"""The whole harness on the tiny fixture: three systems, fake models, real Postgres."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fakes import HashingEmbedder, ScriptedLLM

from evaluation import report
from evaluation.locomo import load
from evaluation.prompts import Judgement
from evaluation.run import _refuse_mixed_prompts, evaluate
from evaluation.systems import FullContext, MemoryLayer, NaiveVector
from memory_layer.config import Settings
from memory_layer.llm.structured import ChatReply
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.models import Classification, ExtractedFact, Extraction, Relation
from memory_layer.memory.search import MemorySearcher
from memory_layer.memory.write import MemoryWriter

TINY = Path(__file__).parent.parent / "fixtures" / "locomo_tiny.json"


class EchoAnswerer:
    """Answers with the first context line, and reports a token count per character, so
    the test can see which context each system produced."""

    def __init__(self):
        self.contexts = []

    def chat(self, messages, **_):
        context = messages[1]["content"].split("\n\nQuestion:")[0]
        self.contexts.append(context)
        return ChatReply(
            text=context.splitlines()[1], prompt_tokens=len(context), completion_tokens=5
        )


class KeywordJudge:
    """Correct if the gold answer appears in the generated answer."""

    def generate(self, *, system, user, schema):
        gold = user.split("Gold answer: ")[1].split("\n")[0]
        answer = user.split("Generated answer: ")[1]
        return Judgement(reasoning="keyword match", correct=gold.lower() in answer.lower())


@pytest.fixture
def systems(conn):
    llm = ScriptedLLM(
        Extraction(
            facts=[
                ExtractedFact(
                    text="Priya moved to Pune.", confidence=0.95, source_message_id="D1:1"
                ),
                ExtractedFact(
                    text="Sam has a cat named Miso.", confidence=0.95, source_message_id="D1:2"
                ),
            ]
        ),
        Classification(relation=Relation.NEW, reason="different person"),
        Extraction(
            facts=[
                ExtractedFact(
                    text="Priya started learning the violin on 19 April 2023.",
                    confidence=0.9,
                    source_message_id="D2:1",
                ),
            ]
        ),
        Classification(relation=Relation.NEW, reason="new hobby"),
    )
    embedder = HashingEmbedder()
    settings = Settings(_env_file=None)
    memory_layer = MemoryLayer(
        conn,
        MemoryWriter(llm, embedder, settings),
        MemorySearcher(embedder, NoGraph(), settings),
        k=3,
    )
    return [FullContext(), NaiveVector(conn, embedder, k=3), memory_layer], llm


def run(systems, tmp_path, answerer=None):
    evaluate(
        load(TINY),
        systems,
        answerer=answerer or EchoAnswerer(),
        judge=KeywordJudge(),
        run_dir=tmp_path,
        questions_per_conversation=0,
        seed=7,
        log=lambda _: None,
    )
    return [json.loads(line) for line in (tmp_path / "results.jsonl").read_text().splitlines()]


def test_every_system_answers_every_question(systems, tmp_path):
    system_list, _ = systems

    results = run(system_list, tmp_path)

    assert len(results) == 3 * 3
    assert {r["system"] for r in results} == {"full-context", "naive-vector", "memory_layer"}
    full = [r for r in results if r["system"] == "full-context"]
    assert all(r["search_ms"] is None for r in full)
    assert all(r["search_ms"] > 0 for r in results if r["system"] != "full-context")


def test_memory_layer_context_is_extracted_facts_and_smaller(systems, tmp_path):
    system_list, _ = systems
    answerer = EchoAnswerer()

    results = run(system_list, tmp_path, answerer)

    tokens = {r["system"]: r["prompt_tokens"] for r in results if r["question_id"] == "tiny-1/q0"}
    assert tokens["memory_layer"] < tokens["full-context"]
    assert any("- Priya moved to Pune." in c for c in answerer.contexts)


def test_rerunning_resumes_instead_of_repeating(systems, tmp_path):
    system_list, llm = systems
    run(system_list, tmp_path)

    # Nothing left scripted: a second run must not ingest or answer anything again.
    results = run(system_list, tmp_path)

    assert len(results) == 9
    assert len(llm.calls) == 4  # 2 extractions + 2 classifications, all from the first run
    ingest = (tmp_path / "ingest.jsonl").read_text().splitlines()
    assert len(ingest) == 2  # naive-vector and memory_layer, once each


def test_report_renders_a_table(systems, tmp_path):
    system_list, _ = systems
    run(system_list, tmp_path)

    text = report.render(tmp_path)

    assert "| memory_layer |" in text
    assert (tmp_path / "handcheck.csv").exists()
    assert "not hand-checked yet" in text


def test_excerpt_variant_quotes_the_source_and_shares_the_memory(systems, tmp_path, conn):
    system_list, _ = systems
    memory_layer = system_list[2]
    with_excerpts = MemoryLayer(
        conn,
        memory_layer._writer,
        memory_layer._searcher,
        k=3,
        with_excerpts=True,
    )
    answerer = EchoAnswerer()

    results = run([memory_layer, with_excerpts], tmp_path, answerer)

    assert {r["system"] for r in results} == {"memory_layer", "memory_layer+excerpts"}
    assert any('said: "I just moved to Pune for a new job."' in c for c in answerer.contexts)
    ingest = (tmp_path / "ingest.jsonl").read_text().splitlines()
    assert len(ingest) == 1  # the second variant found the memory already built


def test_a_session_that_fails_midway_leaves_nothing_behind(conn):
    # Two facts: the first is written, then the second's classification has no
    # scripted answer and raises, as a stopped run or a failed LLM call would.
    llm = ScriptedLLM(
        Extraction(
            facts=[
                ExtractedFact(
                    text="Priya moved to Pune.", confidence=0.95, source_message_id="D1:1"
                ),
                ExtractedFact(
                    text="Priya lives in Pune.", confidence=0.95, source_message_id="D1:1"
                ),
            ]
        )
    )
    writer = MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))
    system = MemoryLayer(conn, writer, searcher, k=5)
    conversation = load(TINY)[0]

    with pytest.raises(AssertionError, match="unscripted LLM call"):
        system.ingest(conversation)

    for table in ("memories", "turns", "eval_ingested_sessions"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, table


def test_a_run_wont_resume_with_different_prompts(tmp_path):
    started = {"prompt_versions": "extract-v6/classify-v2/answer-v2/judge-v1"}
    (tmp_path / "config.json").write_text(json.dumps(started))
    args = SimpleNamespace(
        run_name="locomo-all", extract_version="extract-v6", classify_version="classify-v3"
    )

    with pytest.raises(SystemExit, match="started with prompts"):
        _refuse_mixed_prompts(tmp_path, args)
    _refuse_mixed_prompts(
        tmp_path, SimpleNamespace(**{**vars(args), "classify_version": "classify-v2"})
    )
