"""Retrieval recall on LoCoMo, with no LLM calls: how often the turns a question's
answer comes from (LoCoMo's "evidence") are among what search returns.

Reuses an earlier evaluation run's database, where the conversations are already
ingested, so it costs nothing but local embedding time. Use it to compare ranking
settings before paying for an answer-and-judge run:

    uv run python -m evaluation.retrieval_recall --data evaluation/data/locomo10.json \\
        --run-name conv41-turns --weights cosine=0.6,recency=0.2,confidence=0.1,graph=0.1

With --rerank-model, also with a cross-encoder re-scoring the best candidates: pass
weights that include rerank=... and --turn-rerank-weight to give its score weight.

A memory counts as covering the evidence turns its provenance points to. Every search
runs in a transaction that is rolled back, so the run's database is left as it was.
"""

import argparse
import json
from collections import defaultdict
from pathlib import Path

from evaluation.run import _eval_connection
from memory_layer.config import ScoreWeights, get_settings
from memory_layer.embeddings import SentenceTransformerEmbedder
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.models import Scope
from memory_layer.memory.search import MemorySearcher
from memory_layer.rerank import CrossEncoderReranker
from memory_layer.storage.postgres import PostgresSession


def evidence_by_question(data: Path, conversation_ids: set[str]) -> dict[str, list[dict]]:
    """conversation id -> its questions (categories 1-4) with their evidence turn ids."""
    out: dict[str, list[dict]] = defaultdict(list)
    for sample in json.loads(data.read_text()):
        if sample["sample_id"] not in conversation_ids:
            continue
        for qa in sample["qa"]:
            if qa.get("category") == 5 or not qa.get("evidence"):
                continue
            out[sample["sample_id"]].append(
                {
                    "question": qa["question"],
                    "category": qa["category"],
                    "evidence": {e.strip() for e in qa["evidence"] if e.strip()},
                }
            )
    return out


def measure(conn, searcher: MemorySearcher, questions: dict[str, list[dict]], k: int) -> dict:
    totals = defaultdict(lambda: [0.0, 0])
    for conversation_id, items in questions.items():
        scope = Scope(user_id=f"locomo:{conversation_id}")
        for item in items:
            with conn.transaction(force_rollback=True):
                result = searcher.search(
                    PostgresSession(conn), item["question"], scope, k=k, turns_k=k, actor="recall"
                )
                memory_ids = [hit.memory.id for hit in result.hits]
                sources = {
                    row[0]
                    for row in conn.execute(
                        "SELECT source_message_id FROM provenance WHERE memory_id = ANY(%s)",
                        (memory_ids,),
                    )
                }
            turns = {hit.turn.message_id for hit in result.turns}
            evidence = item["evidence"]
            for name, found in (
                ("memories", sources),
                ("turns", turns),
                ("both", sources | turns),
            ):
                share = len(evidence & found) / len(evidence)
                for key in (name, f"{name}/cat{item['category']}"):
                    totals[key][0] += share
                    totals[key][1] += 1
    return {key: round(100 * hit / n, 1) for key, (hit, n) in sorted(totals.items())}


def _weights(text: str | None) -> ScoreWeights | None:
    if not text:
        return None
    return ScoreWeights(**{k: float(v) for k, v in (pair.split("=") for pair in text.split(","))})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--run-name", action="append", required=True, help="repeatable")
    parser.add_argument("--weights", action="append", default=[], help="repeatable")
    parser.add_argument("--turn-keyword-weight", type=float, action="append", default=[])
    parser.add_argument("--rerank-model", help="a cross-encoder for every config below")
    parser.add_argument("--turn-rerank-weight", type=float, action="append", default=[])
    parser.add_argument("--rerank-candidates", type=int, default=None)
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument(
        "--conversation", action="append", default=[], help="only these ids, e.g. conv-30"
    )
    args = parser.parse_args()

    settings = get_settings()
    embedder = SentenceTransformerEmbedder(settings.embedding_model)
    reranker = CrossEncoderReranker(args.rerank_model) if args.rerank_model else None
    configs = [
        (w, t, r)
        for w in ([_weights(x) for x in args.weights] or [None])
        for t in (args.turn_keyword_weight or [settings.turn_keyword_weight])
        for r in (args.turn_rerank_weight or [0.0])
    ]
    for run_name in args.run_name:
        with _eval_connection(settings.database_url, run_name) as conn:
            ids = {
                row[0].removeprefix("locomo:")
                for row in conn.execute(
                    "SELECT DISTINCT user_id FROM memories WHERE user_id LIKE 'locomo:%'"
                )
            }
            if args.conversation:
                ids &= set(args.conversation)
            questions = evidence_by_question(args.data, ids)
            for weights, turn_kw, turn_rr in configs:
                update: dict = {
                    "turn_keyword_weight": turn_kw,
                    "turn_rerank_weight": turn_rr,
                    "rerank_model": args.rerank_model,
                }
                if weights:
                    update["score_weights"] = weights
                if args.rerank_candidates:
                    update["rerank_candidates"] = args.rerank_candidates
                searcher = MemorySearcher(
                    embedder,
                    NoGraph(),
                    settings.model_copy(update=update),
                    reranker,
                    count_reads=False,
                )
                scores = measure(conn, searcher, questions, args.k)
                label = (
                    f"{run_name} weights={weights or 'default'} turn_kw={turn_kw}"
                    f" turn_rerank={turn_rr} rerank_model={args.rerank_model}"
                    f" candidates={args.rerank_candidates or settings.rerank_candidates}"
                )
                print(label)
                print("  " + "  ".join(f"{k}={v}" for k, v in scores.items() if "/" not in k))
                print("  " + "  ".join(f"{k}={v}" for k, v in scores.items() if "/" in k))


if __name__ == "__main__":
    main()
