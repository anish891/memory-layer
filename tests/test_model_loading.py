"""Loading the local models: pinned revisions (AI-012), and a reranker that can't load
(BE-009). No network: the model classes are replaced."""

import pytest
import sentence_transformers

from memory_layer import rerank
from memory_layer.config import Settings
from memory_layer.embeddings import SentenceTransformerEmbedder
from memory_layer.model_cpu import PINNED_REVISIONS, revision_for
from memory_layer.rerank import CrossEncoderReranker


def test_the_models_we_name_are_pinned_and_a_setting_overrides():
    assert (
        revision_for("BAAI/bge-small-en-v1.5", None) == PINNED_REVISIONS["BAAI/bge-small-en-v1.5"]
    )
    assert revision_for("BAAI/bge-small-en-v1.5", "abc1234") == "abc1234"
    assert revision_for("someone/other-model", None) is None
    assert all(len(sha) == 40 for sha in PINNED_REVISIONS.values())


def test_the_embedder_loads_its_pinned_revision(monkeypatch):
    asked = {}

    class Model:
        def __init__(self, name, device, revision, local_files_only):
            asked.update(name=name, revision=revision, local=local_files_only)

        def get_embedding_dimension(self):
            return 384

    monkeypatch.setattr(sentence_transformers, "SentenceTransformer", Model)
    monkeypatch.setattr("memory_layer.embeddings.pin_threads", lambda: None)

    SentenceTransformerEmbedder("BAAI/bge-small-en-v1.5")._load()

    assert asked["revision"] == PINNED_REVISIONS["BAAI/bge-small-en-v1.5"]
    assert asked["local"] is True  # cached: no download attempt


def test_a_reranker_that_cant_load_ranks_without_it_and_waits_to_retry(monkeypatch, caplog):
    attempts = []

    def unreachable(*args, **kwargs):
        if not kwargs.get("local_files_only"):  # the cache is tried first, then this
            attempts.append(kwargs.get("revision"))
        raise OSError("couldn't reach huggingface.co")

    monkeypatch.setattr(sentence_transformers, "CrossEncoder", unreachable)
    monkeypatch.setattr("memory_layer.rerank.pin_threads", lambda: None)
    reranker = CrossEncoderReranker("cross-encoder/ms-marco-MiniLM-L-6-v2")

    with caplog.at_level("ERROR"):
        first = reranker.score("tea", ["User likes tea."])
        second = reranker.score("tea", ["User likes tea."])

    assert first is None and second is None  # the caller ranks by the formula
    assert len(attempts) == 1  # not a download attempt on every search
    assert attempts[0] == PINNED_REVISIONS["cross-encoder/ms-marco-MiniLM-L-6-v2"]
    assert caplog.text.count("can't be loaded") == 1

    monkeypatch.setattr(rerank, "RETRY_LOAD_SECONDS", 0.0)
    reranker._failed_until = 0.0
    assert reranker.score("tea", ["x"]) is None and len(attempts) == 2  # tried again later


def test_the_openrouter_key_stays_out_of_reprs():
    settings = Settings(_env_file=None, openrouter_api_key="sk-or-v1-very-secret")

    assert "very-secret" not in repr(settings)
    assert settings.openrouter_api_key is not None
    assert settings.openrouter_api_key.get_secret_value() == "sk-or-v1-very-secret"


@pytest.mark.parametrize("tokens", [100, 0])
def test_the_output_cap_has_a_floor(tokens):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_max_output_tokens=tokens)
