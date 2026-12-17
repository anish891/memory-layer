"""Answer and judge prompts. Every system gets exactly the same answer prompt and
model; only the context differs. That is the whole point of the comparison."""

from pydantic import BaseModel, Field

# v2: v1 said "if the context doesn't contain the answer, say I don't know", and models
# took that to mean "unless it is spelled out word for word" ("only one cat is
# mentioned" -> "I don't know" for "how many pets?").
ANSWER_VERSION = "answer-v2"

ANSWER_SYSTEM = """\
You answer questions about a long conversation between two people, using only the
context provided. Give your best answer from what the context says, briefly: a few
words or one short sentence. When the question asks when something happened, give the
date. Say "I don't know" only if nothing in the context is relevant to the question."""

JUDGE_SYSTEM = """\
You grade answers to questions about a conversation. You get the question, the gold
answer and a generated answer. Decide whether the generated answer is correct.

Be generous about wording: it is correct if it means the same thing as the gold answer,
even if it is longer, phrased differently, or gives a date in another format. It is
wrong if it contradicts the gold answer, leaves out an essential part of it, or says it
doesn't know."""


JUDGE_VERSION = "judge-v1"


class Judgement(BaseModel):
    reasoning: str = Field(description="One sentence.")
    correct: bool


def answer_prompt(context: str, question: str) -> str:
    return f"Context:\n{context}\n\nQuestion: {question}"


def judge_prompt(question: str, gold: str, answer: str) -> str:
    return f"Question: {question}\nGold answer: {gold}\nGenerated answer: {answer}"
