from datetime import UTC, datetime, timedelta

import pytest

from memory_layer.config import ScoreWeights
from memory_layer.memory.scoring import recency_decay, score

NOW = datetime(2026, 11, 26, tzinfo=UTC)
DEFAULT = ScoreWeights()


@pytest.mark.parametrize(("age_days", "expected"), [(0, 1.0), (30, 0.5), (60, 0.25)])
def test_recency_halves_every_half_life(age_days, expected):
    touched = NOW - timedelta(days=age_days)

    assert recency_decay(touched, NOW, half_life_days=30) == pytest.approx(expected)


def test_recency_never_exceeds_one_for_future_timestamps():
    assert recency_decay(NOW + timedelta(hours=1), NOW, half_life_days=30) == 1.0


def test_score_is_the_weighted_sum_of_the_signals():
    result = score(
        cosine=0.8,
        recency=0.5,
        confidence=0.9,
        graph=0.0,
        keyword=0.4,
        entity=1.0,
        weights=DEFAULT,
    )

    assert result.score == pytest.approx(
        0.45 * 0.8 + 0.1 * 0.5 + 0.1 * 0.9 + 0.25 * 0.4 + 0.05 * 1.0
    )


def test_negative_cosine_is_clamped_to_zero():
    result = score(cosine=-0.3, recency=1.0, confidence=1.0, graph=0.0, weights=DEFAULT)

    assert result.cosine == 0.0
    assert result.score == pytest.approx(0.1 + 0.1)


def test_custom_weights_change_the_ranking():
    similar_but_stale = {"cosine": 0.95, "recency": 0.1, "confidence": 0.5, "graph": 0.0}
    vaguer_but_fresh = {"cosine": 0.6, "recency": 1.0, "confidence": 0.5, "graph": 0.0}
    recency_heavy = ScoreWeights(
        cosine=0.3, recency=0.6, confidence=0.1, graph=0.0, keyword=0.0, entity=0.0
    )

    assert (
        score(**similar_but_stale, weights=DEFAULT).score
        > score(**vaguer_but_fresh, weights=DEFAULT).score
    )
    assert (
        score(**similar_but_stale, weights=recency_heavy).score
        < score(**vaguer_but_fresh, weights=recency_heavy).score
    )
