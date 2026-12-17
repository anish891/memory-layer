"""Summarise a run: accuracy, tokens, latency, ingest cost, and judge-vs-human agreement.

    uv run python -m evaluation.report evaluation/runs/<run-name>

The first time, this also writes handcheck.csv: a fixed random sample of judged
answers with an empty human_correct column. Fill it in with yes/no and re-run to see
how often the LLM judge agrees with a person.
"""

import csv
import json
import random
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

HANDCHECK_SIZE = 30


def summarise(results: list[dict], ingest: list[dict]) -> dict[str, dict]:
    by_system: dict[str, list[dict]] = defaultdict(list)
    for row in results:
        by_system[row["system"]].append(row)

    summary = {}
    for system, rows in by_system.items():
        latencies = [r["search_ms"] for r in rows if r["search_ms"] is not None]
        tokens = [r["prompt_tokens"] for r in rows if r["prompt_tokens"] is not None]
        ingested = [r for r in ingest if r["system"] == system]
        summary[system] = {
            "n": len(rows),
            "accuracy": _accuracy(rows),
            "by_category": {
                cat: _accuracy([r for r in rows if r["category"] == cat])
                for cat in sorted({r["category"] for r in rows})
            },
            "mean_prompt_tokens": float(np.mean(tokens)) if tokens else None,
            "p50_search_ms": float(np.percentile(latencies, 50)) if latencies else None,
            "p95_search_ms": float(np.percentile(latencies, 95)) if latencies else None,
            "ingest_llm_calls": sum(r["llm_calls"] for r in ingested),
            "ingest_seconds": sum(r["seconds"] for r in ingested),
        }
    return summary


def handcheck_agreement(rows: list[dict]) -> tuple[int, int] | None:
    """(agreements, checked) over rows a person has marked yes/no; None if none are."""
    checked = [r for r in rows if r["human_correct"].strip().lower() in {"yes", "no"}]
    if not checked:
        return None
    agree = sum(
        (r["human_correct"].strip().lower() == "yes") == (r["judge_correct"] == "True")
        for r in checked
    )
    return agree, len(checked)


def render(run_dir: Path) -> str:
    results = _read_jsonl(run_dir / "results.jsonl")
    ingest = _read_jsonl(run_dir / "ingest.jsonl")
    summary = summarise(results, ingest)
    handcheck = _handcheck_rows(run_dir, results)

    categories = sorted({cat for s in summary.values() for cat in s["by_category"]})
    header = (
        ["System", "n", "Accuracy"]
        + [f"Cat {c}" for c in categories]
        + ["Answer prompt tokens (mean)", "Search p50 ms", "Search p95 ms", "Ingest LLM calls"]
    )
    lines = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
    for system, s in summary.items():
        cells = (
            [system, str(s["n"]), _pct(s["accuracy"])]
            + [_pct(s["by_category"].get(c)) for c in categories]
            + [
                _num(s["mean_prompt_tokens"]),
                _num(s["p50_search_ms"], 1),
                _num(s["p95_search_ms"], 1),
                str(s["ingest_llm_calls"]),
            ]
        )
        lines.append("| " + " | ".join(cells) + " |")

    agreement = handcheck_agreement(handcheck)
    if agreement:
        agree, checked = agreement
        lines.append(f"\nJudge agreed with a human on {agree}/{checked} hand-checked answers.")
    else:
        lines.append(f"\nJudge not hand-checked yet: fill in {run_dir / 'handcheck.csv'}.")

    text = "\n".join(lines)
    (run_dir / "report.md").write_text(text + "\n")
    return text


def _handcheck_rows(run_dir: Path, results: list[dict]) -> list[dict]:
    path = run_dir / "handcheck.csv"
    if not path.exists() and results:
        sample = random.Random(0).sample(results, min(HANDCHECK_SIZE, len(results)))
        with path.open("w", newline="") as file:
            writer = csv.DictWriter(
                file,
                fieldnames=[
                    "system",
                    "question_id",
                    "question",
                    "gold",
                    "answer",
                    "judge_correct",
                    "human_correct",
                    "note",
                ],
            )
            writer.writeheader()
            for row in sample:
                writer.writerow(
                    {
                        "system": row["system"],
                        "question_id": row["question_id"],
                        "question": row["question"],
                        "gold": row["gold"],
                        "answer": row["answer"],
                        "judge_correct": str(row["correct"]),
                        "human_correct": "",
                        "note": "",
                    }
                )
    if not path.exists():
        return []
    with path.open(newline="") as file:
        return list(csv.DictReader(file))


def _accuracy(rows: list[dict]) -> float | None:
    return sum(r["correct"] for r in rows) / len(rows) if rows else None


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def _num(value: float | None, digits: int = 0) -> str:
    return "n/a" if value is None else f"{value:,.{digits}f}"


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


if __name__ == "__main__":
    print(render(Path(sys.argv[1])))
