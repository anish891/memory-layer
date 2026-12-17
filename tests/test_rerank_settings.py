"""Rerank settings and the rerank signal, without a database or a model download."""

import pytest
from fakes import HashingEmbedder
from pydantic import ValidationError

from memory_layer.config import ChunkScoreWeights, ScoreWeights, Settings
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.scoring import score
from memory_layer.memory.search import MemorySearcher
from memory_layer.rerank import CrossEncoderReranker, reranker_from_settings

MODEL = "cross-encoder/ms-marco-MiniLM-L-6-v2"
# The defaults with 0.25 of cosine's weight moved to the cross-encoder.
WITH_RERANK = ScoreWeights(cosine=0.2, rerank=0.25)


def test_off_by_default():
    settings = Settings(_env_file=None)
    assert settings.rerank_model is None
    assert settings.score_weights.rerank == 0.0
    assert reranker_from_settings(settings) is None


def test_weights_including_rerank_must_still_sum_to_one():
    with pytest.raises(ValidationError, match="sum to 1"):
        ScoreWeights(rerank=0.25)  # added on top of defaults that already sum to 1


def test_a_model_without_weight_is_refused():
    with pytest.raises(ValidationError, match="nothing uses it"):
        Settings(_env_file=None, rerank_model=MODEL)


@pytest.mark.parametrize(
    "weights",
    [{"score_weights": WITH_RERANK}, {"turn_rerank_weight": 0.3}],
)
def test_a_rerank_weight_without_a_model_is_refused(weights):
    with pytest.raises(ValidationError, match="RERANK_MODEL is not"):
        Settings(_env_file=None, **weights)


def test_chunks_are_not_reranked():
    with pytest.raises(ValidationError, match="chunks are not re-ranked"):
        Settings(
            _env_file=None,
            rerank_model=MODEL,
            score_weights=WITH_RERANK,
            chunk_score_weights=ChunkScoreWeights(cosine=0.4, rerank=0.25),
        )


def test_a_model_with_weight_builds_a_reranker():
    settings = Settings(_env_file=None, rerank_model=MODEL, turn_rerank_weight=0.3)
    reranker = reranker_from_settings(settings)
    assert isinstance(reranker, CrossEncoderReranker)  # the model itself loads on first use


def test_searcher_needs_the_reranker_its_settings_name():
    settings = Settings(_env_file=None, rerank_model=MODEL, score_weights=WITH_RERANK)
    with pytest.raises(ValueError, match="no reranker"):
        MemorySearcher(HashingEmbedder(), NoGraph(), settings)


def test_rerank_is_one_more_weighted_signal():
    b = score(
        cosine=0.5,
        recency=1.0,
        confidence=0.9,
        graph=0.0,
        keyword=0.5,
        entity=0.0,
        rerank=0.8,
        weights=WITH_RERANK,
    )
    assert b.rerank == 0.8
    assert b.score == pytest.approx(0.2 * 0.5 + 0.1 * 1.0 + 0.1 * 0.9 + 0.25 * 0.5 + 0.25 * 0.8)


def test_empty_input_needs_no_model():
    assert CrossEncoderReranker("not-a-real-model").score("query", []) == []
