"""Run the LoCoMo comparison.

    uv run python -m evaluation.run --data evaluation/data/locomo10.json \\
        --conversations 1 --questions 50 --run-name pilot

Every answer is appended to evaluation/runs/<run-name>/results.jsonl as soon as it is
judged, and each system's ingest progress is stored in the run's own database, so an
interrupted run (rate limits, laptop lid) continues where it stopped when re-run with
the same arguments. Then: uv run python -m evaluation.report evaluation/runs/<run-name>
"""

import argparse
import json
import random
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from evaluation import report
from evaluation.locomo import Conversation, Question, load
from evaluation.prompts import (
    ANSWER_SYSTEM,
    ANSWER_VERSION,
    JUDGE_SYSTEM,
    JUDGE_VERSION,
    Judgement,
    answer_prompt,
    judge_prompt,
)
from evaluation.systems import FullContext, MemoryLayer, NaiveVector, System
from memory_layer.config import Settings, get_settings
from memory_layer.embeddings import SentenceTransformerEmbedder
from memory_layer.graph_rebuild import graph_from_settings
from memory_layer.llm.bedrock import BedrockClient
from memory_layer.llm.factory import build_llm
from memory_layer.llm.structured import ChatModel
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.prompts import (
    CLASSIFY_PROMPTS,
    CLASSIFY_VERSION,
    EXTRACT_PROMPTS,
    EXTRACT_VERSION,
)
from memory_layer.memory.search import MemorySearcher
from memory_layer.memory.write import MemoryWriter
from memory_layer.rerank import reranker_from_settings
from memory_layer.storage.postgres import configure_connection
from memory_layer.storage.postgres.migrate import migrate

RUNS_DIR = Path("evaluation/runs")


class Pacer:
    """Keeps LLM calls at least min_interval seconds apart. One pacer is shared by every
    model client in a run, because the provider's per-minute limit covers all of them."""

    def __init__(self, min_interval: float) -> None:
        self._min_interval = min_interval
        self._last_call = float("-inf")

    def wait(self) -> None:
        delay = self._last_call + self._min_interval - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._last_call = time.monotonic()


class MeteredLLM:
    """Counts calls (ingest cost is one of the reported numbers) and paces them."""

    def __init__(self, inner: ChatModel, pacer: Pacer) -> None:
        self._inner = inner
        self._pacer = pacer
        self.calls = 0

    @property
    def model_name(self) -> str:
        return self._inner.model_name

    def generate(self, **kwargs):
        self._before_call()
        return self._inner.generate(**kwargs)

    def chat(self, messages, **kwargs):
        self._before_call()
        return self._inner.chat(messages, **kwargs)

    def _before_call(self) -> None:
        self._pacer.wait()
        self.calls += 1


@dataclass(frozen=True)
class ResultRow:
    system: str
    conversation: str
    question_id: str
    category: int
    question: str
    gold: str
    answer: str
    correct: bool
    judge_reasoning: str
    prompt_tokens: int | None
    completion_tokens: int | None
    context_chars: int
    search_ms: float | None


def evaluate(
    conversations: list[Conversation],
    systems: list[System],
    *,
    answerer,
    judge,
    run_dir: Path,
    questions_per_conversation: int,
    seed: int,
    ingest_calls: Callable[[], int] = lambda: 0,
    log: Callable[[str], None] = print,
) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    done = _already_answered(run_dir / "results.jsonl")

    for conversation in conversations:
        for system in systems:
            _ingest(system, conversation, run_dir, ingest_calls, log)

        for question in _sample(conversation.questions, questions_per_conversation, seed):
            for system in systems:
                if (system.name, question.id) in done:
                    continue
                row = _answer(system, conversation, question, answerer, judge)
                _append(run_dir / "results.jsonl", asdict(row))
                log(f"{system.name:14} {question.id:14} {'ok   ' if row.correct else 'wrong'}")


def _ingest(system, conversation, run_dir, ingest_calls, log) -> None:
    calls_before, started = ingest_calls(), time.perf_counter()
    sessions = system.ingest(conversation)
    if sessions:
        row = {
            "system": system.name,
            "conversation": conversation.id,
            "sessions": sessions,
            "seconds": round(time.perf_counter() - started, 2),
            "llm_calls": ingest_calls() - calls_before,
        }
        _append(run_dir / "ingest.jsonl", row)
        log(f"ingested {conversation.id} into {system.name}: {row}")


def _answer(system, conversation, question: Question, answerer, judge) -> ResultRow:
    retrieval = system.retrieve(conversation, question.question)
    reply = answerer.chat(
        [
            {"role": "system", "content": ANSWER_SYSTEM},
            {"role": "user", "content": answer_prompt(retrieval.context, question.question)},
        ]
    )
    verdict = judge.generate(
        system=JUDGE_SYSTEM,
        user=judge_prompt(question.question, question.answer, reply.text),
        schema=Judgement,
    )
    return ResultRow(
        system=system.name,
        conversation=conversation.id,
        question_id=question.id,
        category=question.category,
        question=question.question,
        gold=question.answer,
        answer=reply.text.strip(),
        correct=verdict.correct,
        judge_reasoning=verdict.reasoning,
        prompt_tokens=reply.prompt_tokens,
        completion_tokens=reply.completion_tokens,
        context_chars=len(retrieval.context),
        search_ms=round(retrieval.search_ms, 2) if retrieval.search_ms is not None else None,
    )


def _sample(questions: list[Question], n: int, seed: int) -> list[Question]:
    if n <= 0 or n >= len(questions):
        return questions
    chosen = random.Random(seed).sample(questions, n)
    return sorted(chosen, key=lambda q: int(q.id.rsplit("q", 1)[1]))


def _already_answered(path: Path) -> set[tuple[str, str]]:
    if not path.exists():
        return set()
    rows = (json.loads(line) for line in path.read_text().splitlines() if line.strip())
    return {(row["system"], row["question_id"]) for row in rows}


def _append(path: Path, row: dict) -> None:
    with path.open("a") as file:
        file.write(json.dumps(row) + "\n")


# --- Command line ---------------------------------------------------------------------


def main() -> None:
    args = _parse_args()
    settings = get_settings()
    run_dir = RUNS_DIR / args.run_name
    conversations = load(args.data)
    if args.conversation_ids:
        wanted = args.conversation_ids.split(",")
        conversations = [c for c in conversations if c.id in wanted]
        if len(conversations) != len(wanted):
            raise SystemExit(f"unknown conversation id in {args.conversation_ids}")
    else:
        conversations = conversations[: args.conversations]

    # Free OpenRouter models allow 20 requests a minute; Bedrock throttles itself.
    min_interval = args.min_interval
    if min_interval is None:
        min_interval = 3.2 if settings.llm_provider == "openrouter" else 0.0
    pacer = Pacer(min_interval)
    llm = _llm(settings, args.model)
    answerer = MeteredLLM(llm, pacer)
    judge = MeteredLLM(_llm(settings, args.judge_model or args.model), pacer)
    ingest_llm = MeteredLLM(llm, pacer)

    _refuse_mixed_prompts(run_dir, args)
    with _eval_connection(settings.database_url, args.run_name) as conn:
        systems = _build_systems(args, conn, settings, ingest_llm)
        _write_config(run_dir, args, answerer, judge)
        evaluate(
            conversations,
            systems,
            answerer=answerer,
            judge=judge,
            run_dir=run_dir,
            questions_per_conversation=args.questions,
            seed=args.seed,
            ingest_calls=lambda: ingest_llm.calls,
        )
    print(report.render(run_dir))


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--data", type=Path, required=True, help="path to locomo10.json")
    parser.add_argument("--run-name", default="default")
    parser.add_argument("--systems", default="full-context,naive-vector,memory_layer")
    parser.add_argument("--conversations", type=int, default=1, help="first N conversations")
    parser.add_argument("--questions", type=int, default=0, help="per conversation; 0 = all")
    parser.add_argument(
        "--conversation-ids",
        default=None,
        help="comma-separated, e.g. conv-30; overrides --conversations",
    )
    parser.add_argument(
        "--extract-version",
        default=EXTRACT_VERSION,
        choices=sorted(EXTRACT_PROMPTS),
        help="extraction prompt for memory_layer",
    )
    parser.add_argument(
        "--classify-version",
        default=CLASSIFY_VERSION,
        choices=sorted(CLASSIFY_PROMPTS),
        help="comparison prompt for memory_layer",
    )
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--k", type=int, default=10, help="memories/turns retrieved")
    parser.add_argument("--model", default=None, help="answer + extraction model")
    parser.add_argument("--judge-model", default=None)
    parser.add_argument(
        "--min-interval",
        type=float,
        default=None,
        help="seconds between LLM calls (default: 3.2 for OpenRouter's 20/min free cap, "
        "0 for Bedrock, which throttles itself)",
    )
    parser.add_argument(
        "--count-reads",
        action="store_true",
        help="let each question's search mark what it returned as used, as runs before "
        "13 December 2026 did. Off by default: with event-time dating that made later "
        "questions' ranking depend on earlier ones (see docs/evaluation.md)",
    )
    return parser.parse_args()


# Full-context prompts (~20k tokens each) can use up a new account's per-minute token
# quota for several minutes. A live request shouldn't wait that long; a batch run should.
EVAL_THROTTLE_WAITS = (5, 10, 20, 40, 60, 60, 120, 120, 180, 180, 300)  # about 17 minutes


def _llm(settings: Settings, model: str | None) -> ChatModel:
    llm = build_llm(settings, model)
    if isinstance(llm, BedrockClient):
        llm.throttle_waits = EVAL_THROTTLE_WAITS
    return llm


def _eval_connection(admin_url: str, run_name: str) -> psycopg.Connection:
    """Each run gets its own database: memories depend on the extraction model, so runs
    must not share them, and the dev database's audit log stays clean."""
    name = "memory_layer_eval_" + re.sub(r"[^a-z0-9_]", "_", run_name.lower())
    with psycopg.connect(admin_url, autocommit=True) as admin:
        exists = admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone()
        if not exists:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    conn = psycopg.connect(make_conninfo(admin_url, dbname=name), autocommit=True)
    migrate(conn)
    configure_connection(conn)
    return conn


def _build_systems(args, conn, settings: Settings, ingest_llm: MeteredLLM) -> list[System]:
    embedder = SentenceTransformerEmbedder(settings.embedding_model)
    # All memory_layer variants share one memory store, so it is only built once. If any
    # variant uses the graph, it is filled while the memory is built, in a namespace
    # of this run's own.
    wanted = [name.strip() for name in args.systems.split(",")]
    graph = None
    if any(name.endswith("+graph") for name in wanted):
        graph = graph_from_settings(
            settings.model_copy(update={"graph_namespace": f"eval-{args.run_name}"})
        )
    writer = MemoryWriter(
        ingest_llm,
        embedder,
        settings,
        extract_version=args.extract_version,
        graph=graph,
        classify_version=args.classify_version,
    )
    reranker = reranker_from_settings(settings)
    reads = args.count_reads
    searcher = MemorySearcher(embedder, NoGraph(), settings, reranker, count_reads=reads)
    graph_searcher = MemorySearcher(
        embedder, graph or NoGraph(), settings, reranker, count_reads=reads
    )
    available = {
        "full-context": lambda: FullContext(),
        "naive-vector": lambda: NaiveVector(conn, embedder, args.k),
        "memory_layer": lambda: MemoryLayer(conn, writer, searcher, args.k),
        "memory_layer+excerpts": lambda: MemoryLayer(
            conn, writer, searcher, args.k, with_excerpts=True
        ),
        "memory_layer+turns": lambda: MemoryLayer(
            conn,
            writer,
            searcher,
            args.k,
            with_excerpts=True,
            turns_k=args.k,
            name="memory_layer+turns",
        ),
        "memory_layer+graph": lambda: MemoryLayer(
            conn, writer, graph_searcher, args.k, name="memory_layer+graph"
        ),
        "memory_layer+excerpts+graph": lambda: MemoryLayer(
            conn,
            writer,
            graph_searcher,
            args.k,
            with_excerpts=True,
            name="memory_layer+excerpts+graph",
        ),
    }
    return [available[name]() for name in wanted]


def _prompt_versions(args) -> str:
    return f"{args.extract_version}/{args.classify_version}/{ANSWER_VERSION}/{JUDGE_VERSION}"


def _refuse_mixed_prompts(run_dir: Path, args) -> None:
    """A resumed run must use the prompts it started with, or its numbers mix two
    versions. Old runs that predate a prompt keep working by naming it."""
    path = run_dir / "config.json"
    if not path.exists():
        return
    started_with = json.loads(path.read_text()).get("prompt_versions")
    if started_with and started_with != _prompt_versions(args):
        raise SystemExit(
            f"{args.run_name} started with prompts {started_with}, not "
            f"{_prompt_versions(args)}. Pass the matching --extract-version and "
            "--classify-version, or use a new --run-name."
        )


def _write_config(run_dir: Path, args, answerer: MeteredLLM, judge: MeteredLLM) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "data": str(args.data),
        "systems": args.systems,
        "conversations": args.conversation_ids or args.conversations,
        "questions_per_conversation": args.questions,
        "seed": args.seed,
        "k": args.k,
        "answer_model": answerer.model_name,
        "judge_model": judge.model_name,
        "provider": get_settings().llm_provider,
        "prompt_versions": _prompt_versions(args),
        "count_reads": args.count_reads,
    }
    (run_dir / "config.json").write_text(json.dumps(config, indent=2))


if __name__ == "__main__":
    main()
