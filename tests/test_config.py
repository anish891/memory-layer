import pytest
from pydantic import ValidationError

from memory_layer.config import ScoreWeights, Settings


def test_defaults_match_spec():
    settings = Settings(_env_file=None)

    assert settings.min_fact_confidence == 0.5
    assert settings.graph_enabled is False
    expected = ScoreWeights(
        cosine=0.45, recency=0.1, confidence=0.1, graph=0.05, keyword=0.25, entity=0.05
    )
    assert settings.score_weights == expected
    assert settings.turn_keyword_weight == 0.25


def test_weights_that_do_not_sum_to_one_are_rejected():
    with pytest.raises(ValidationError, match=r"sum to 1\.0"):
        ScoreWeights(cosine=0.9, recency=0.2, confidence=0.1, graph=0.1)


def test_nested_weights_can_be_set_from_env(monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_SCORE_WEIGHTS__COSINE", "0.7")
    monkeypatch.setenv("MEMORY_LAYER_SCORE_WEIGHTS__GRAPH", "0.0")
    monkeypatch.setenv("MEMORY_LAYER_SCORE_WEIGHTS__KEYWORD", "0.1")
    monkeypatch.setenv("MEMORY_LAYER_SCORE_WEIGHTS__ENTITY", "0.0")

    settings = Settings(_env_file=None)

    assert settings.score_weights.cosine == 0.7
    assert settings.score_weights.graph == 0.0
    assert settings.score_weights.keyword == 0.1


def write_env(tmp_path, text):
    (tmp_path / ".env").write_text(text)


def test_plain_aws_names_in_env_file_are_read(tmp_path):
    # Same layout as a typical AWS block; the values are fake.
    write_env(
        tmp_path,
        "MEMORY_LAYER_LLM_PROVIDER=bedrock\n"
        "AWS_ACCESS_KEY_ID=AKIAEXAMPLE\n"
        "AWS_SECRET_ACCESS_KEY=example-secret\n"
        "# Only for temporary (STS) credentials.\n"
        "AWS_SESSION_TOKEN=\n"
        "AWS_REGION=ap-south-1\n"
        "BEDROCK_MODEL=global.anthropic.claude-haiku-4-5-20251001-v1:0\n",
    )

    settings = Settings()  # conftest has already moved into tmp_path

    assert settings.llm_provider == "bedrock"
    assert settings.bedrock_region == "ap-south-1"
    assert settings.bedrock_model == "global.anthropic.claude-haiku-4-5-20251001-v1:0"
    assert settings.aws_access_key_id.get_secret_value() == "AKIAEXAMPLE"
    assert settings.aws_session_token is None  # blank means "not set"


def test_aws_secrets_never_appear_in_repr_or_dumps(tmp_path):
    write_env(tmp_path, "AWS_ACCESS_KEY_ID=AKIAEXAMPLE\nAWS_SECRET_ACCESS_KEY=example-secret\n")

    settings = Settings()

    assert "example-secret" not in repr(settings)
    assert "example-secret" not in settings.model_dump_json()


def test_prefixed_names_still_work(monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_BEDROCK_MODEL", "us.amazon.nova-lite-v1:0")

    assert Settings(_env_file=None).bedrock_model == "us.amazon.nova-lite-v1:0"


def test_production_refuses_the_development_defaults():
    with pytest.raises(ValidationError) as refused:
        Settings(_env_file=None, environment="production", auth_required=False, graph_enabled=True)

    message = str(refused.value)
    assert "AUTH_REQUIRED" in message
    assert "DATABASE_URL" in message
    assert "NEO4J_PASSWORD" in message
    assert "free model" in message  # the default OpenRouter model is a ":free" one


def test_production_starts_with_real_credentials():
    settings = Settings(
        _env_file=None,
        environment="production",
        auth_required=True,  # tests/conftest.py turns it off for every other test
        database_url="postgresql://memory_layer:s3cret-from-a-vault@db:5432/memory_layer",
        graph_enabled=True,
        neo4j_password="another-secret",
        openrouter_model="anthropic/claude-haiku-4.5",
    )

    assert settings.environment == "production"
    assert settings.openrouter_data_policy == "deny"


def test_production_takes_a_free_model_only_when_allowed():
    real = dict(
        _env_file=None,
        environment="production",
        auth_required=True,
        database_url="postgresql://memory_layer:s3cret-from-a-vault@db:5432/memory_layer",
        openrouter_model="some/model:free",
    )
    with pytest.raises(ValidationError, match="ALLOW_FREE_MODELS"):
        Settings(**real)

    assert Settings(**real, allow_free_models=True).allow_free_models
    # Bedrock never uses the OpenRouter model, so its default doesn't matter there.
    assert Settings(**real, llm_provider="bedrock").llm_provider == "bedrock"


def test_openrouter_data_policy_defaults_by_environment():
    assert Settings(_env_file=None).openrouter_data_policy == "allow"
    explicit = Settings(_env_file=None, openrouter_data_collection="deny")
    assert explicit.openrouter_data_policy == "deny"


def test_the_data_policy_goes_only_to_openrouter():
    from memory_layer.llm.factory import build_llm
    from memory_layer.llm.openrouter import OpenRouterClient

    def provider_field(base_url):
        settings = Settings(
            _env_file=None,
            openrouter_api_key="k",
            openrouter_base_url=base_url,
            openrouter_data_collection="deny",
        )
        client = build_llm(settings)
        assert isinstance(client, OpenRouterClient)
        return client._provider

    assert provider_field("https://openrouter.ai/api/v1") == {"data_collection": "deny"}
    assert provider_field("http://localhost:11434/v1") is None
    assert provider_field("https://openrouter.ai.evil.example/v1") is None
