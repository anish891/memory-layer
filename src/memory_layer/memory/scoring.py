"""Ranking formula. Pure functions so the numbers search returns can be recomputed
by hand from the breakdown it reports."""

import math
import re
from datetime import datetime

from pydantic import BaseModel

from memory_layer.config import ScoreWeights


class ScoreBreakdown(BaseModel):
    """Each signal in 0..1 before weighting, and the weighted total."""

    cosine: float
    recency: float
    confidence: float
    graph: float
    # Share of the query's words found in the memory, rarer words counting more.
    keyword: float = 0.0
    # Share of the people, places and things the query names that the memory names.
    entity: float = 0.0
    # The cross-encoder's judgement of query and memory read together; 0 when no
    # rerank model is set, or for a candidate it didn't re-score.
    rerank: float = 0.0
    score: float


def recency_decay(last_touched: datetime, now: datetime, half_life_days: float) -> float:
    """1.0 for something touched just now, 0.5 after one half-life, and so on."""
    age_days = max((now - last_touched).total_seconds(), 0.0) / 86_400
    return math.exp(-math.log(2) * age_days / half_life_days)


def score(
    *,
    cosine: float,
    recency: float,
    confidence: float,
    graph: float,
    weights: ScoreWeights,
    keyword: float = 0.0,
    entity: float = 0.0,
    rerank: float = 0.0,
) -> ScoreBreakdown:
    # Cosine similarity can be negative for unrelated text; clamp so every signal
    # shares the same 0..1 range and the total stays in 0..1.
    cosine = min(max(cosine, 0.0), 1.0)
    total = (
        weights.cosine * cosine
        + weights.recency * recency
        + weights.confidence * confidence
        + weights.graph * graph
        + weights.keyword * keyword
        + weights.entity * entity
        + weights.rerank * rerank
    )
    return ScoreBreakdown(
        cosine=round(cosine, 6),
        recency=round(recency, 6),
        confidence=round(confidence, 6),
        graph=round(graph, 6),
        keyword=round(keyword, 6),
        entity=round(entity, 6),
        rerank=round(rerank, 6),
        score=round(total, 6),
    )


def idf(n: int, df: int) -> float:
    """BM25's inverse document frequency: n documents in the scope, df contain the term."""
    return math.log((n - df + 0.5) / (df + 0.5) + 1)


def query_phrases(query: str, longest: int = 4) -> list[str]:
    """Every run of 1..longest words in the query, lower-cased: the names it might
    contain ("new york", "dr. mehta")."""
    tokens = re.findall(r"[\w][\w.'&-]*", query.lower())
    tokens = [t.rstrip(".'") for t in tokens]
    return sorted(
        {
            " ".join(tokens[i : i + n])
            for n in range(1, longest + 1)
            for i in range(len(tokens) - n + 1)
            if len(" ".join(tokens[i : i + n])) > 1
        }
    )
