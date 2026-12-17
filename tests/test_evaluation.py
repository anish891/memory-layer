"""The evaluation harness's pure parts: dataset loading and the report maths."""

from pathlib import Path

import pytest

from evaluation import report
from evaluation.locomo import load, transcript

TINY = Path(__file__).parent / "fixtures" / "locomo_tiny.json"


@pytest.fixture
def conversation():
    return load(TINY)[0]


def test_sessions_are_parsed_in_order_and_empty_ones_dropped(conversation):
    assert conversation.speakers == ("Priya", "Sam")
    assert [s.index for s in conversation.sessions] == [1, 2]
    assert conversation.sessions[1].date == "6:30 pm on 20 April, 2023"


def test_photo_captions_become_text(conversation):
    shared = conversation.sessions[0].turns[1]

    assert shared.text.endswith("[shares a photo: a grey cat on a sofa]")


def test_adversarial_questions_are_skipped_and_answers_are_strings(conversation):
    assert [q.category for q in conversation.questions] == [4, 2, 1]
    assert conversation.questions[2].answer == "1"
    assert conversation.questions[0].id == "tiny-1/q0"


def test_transcript_keeps_dates_and_speakers(conversation):
    text = transcript(conversation)

    assert "Session 2 (6:30 pm on 20 April, 2023):" in text
    assert "Priya: I just moved to Pune for a new job." in text


def row(system, correct, category=4, tokens=100, ms=None):
    return {
        "system": system,
        "correct": correct,
        "category": category,
        "prompt_tokens": tokens,
        "search_ms": ms,
    }


def test_summary_computes_accuracy_tokens_and_percentiles():
    results = [row("mem", True, ms=float(ms)) for ms in range(1, 101)]
    results += [row("mem", False, category=2, ms=1.0)]
    ingest = [{"system": "mem", "llm_calls": 40, "seconds": 12.5}]

    summary = report.summarise(results, ingest)["mem"]

    assert summary["n"] == 101
    assert summary["accuracy"] == pytest.approx(100 / 101)
    assert summary["by_category"] == {2: 0.0, 4: 1.0}
    assert summary["p50_search_ms"] == pytest.approx(50.0)
    assert summary["p95_search_ms"] == pytest.approx(95.0)
    assert summary["ingest_llm_calls"] == 40


def test_systems_without_search_report_no_latency():
    summary = report.summarise([row("full", True, ms=None)], [])["full"]

    assert summary["p50_search_ms"] is None


def test_handcheck_agreement_ignores_unchecked_rows():
    rows = [
        {"judge_correct": "True", "human_correct": "yes"},
        {"judge_correct": "True", "human_correct": "no"},
        {"judge_correct": "False", "human_correct": " No "},
        {"judge_correct": "False", "human_correct": ""},
    ]

    assert report.handcheck_agreement(rows) == (2, 3)
    assert report.handcheck_agreement(rows[3:]) is None
