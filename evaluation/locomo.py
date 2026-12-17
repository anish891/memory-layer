"""Loader for LoCoMo (github.com/snap-research/locomo, data/locomo10.json).

Each sample is a long chat between two people over many dated sessions, plus questions
about it. Category 5 questions are adversarial (the answer isn't in the conversation)
and carry no gold answer, so they're skipped, as most published evaluations do.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path

ADVERSARIAL_CATEGORY = 5


@dataclass(frozen=True)
class Turn:
    dia_id: str
    speaker: str
    text: str


@dataclass(frozen=True)
class Session:
    index: int
    date: str
    turns: list[Turn]


@dataclass(frozen=True)
class Question:
    id: str
    question: str
    answer: str
    category: int


@dataclass(frozen=True)
class Conversation:
    id: str
    speakers: tuple[str, str]
    sessions: list[Session]
    questions: list[Question]


def load(path: Path) -> list[Conversation]:
    samples = json.loads(Path(path).read_text())
    return [_conversation(sample) for sample in samples]


def _conversation(sample: dict) -> Conversation:
    raw = sample["conversation"]
    return Conversation(
        id=sample["sample_id"],
        speakers=(raw["speaker_a"], raw["speaker_b"]),
        sessions=_sessions(raw),
        questions=_questions(sample["sample_id"], sample["qa"]),
    )


def _sessions(raw: dict) -> list[Session]:
    numbers = sorted(
        int(match.group(1)) for key in raw if (match := re.fullmatch(r"session_(\d+)", key))
    )
    return [
        Session(
            index=n,
            date=raw.get(f"session_{n}_date_time", ""),
            turns=[_turn(t) for t in raw[f"session_{n}"]],
        )
        for n in numbers
        if raw[f"session_{n}"]
    ]


def _turn(raw: dict) -> Turn:
    text = raw["text"]
    # Some turns share a photo; the dataset gives a caption instead of the image.
    if caption := raw.get("blip_caption"):
        text = f"{text} [shares a photo: {caption}]"
    return Turn(dia_id=raw["dia_id"], speaker=raw["speaker"], text=text)


def _questions(sample_id: str, raw_qa: list[dict]) -> list[Question]:
    return [
        Question(
            id=f"{sample_id}/q{i}",
            question=qa["question"],
            answer=str(qa["answer"]),
            category=int(qa["category"]),
        )
        for i, qa in enumerate(raw_qa)
        if int(qa["category"]) != ADVERSARIAL_CATEGORY and "answer" in qa
    ]


def transcript(conversation: Conversation) -> str:
    """The whole conversation as plain text, oldest first."""
    blocks = []
    for session in conversation.sessions:
        lines = [f"Session {session.index} ({session.date}):"]
        lines += [f"{turn.speaker}: {turn.text}" for turn in session.turns]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
