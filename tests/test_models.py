import pytest
from pydantic import ValidationError

from memory_layer.memory.models import ExtractedFact, Scope


def test_scope_needs_at_least_one_id():
    with pytest.raises(ValidationError, match="at least one"):
        Scope()


def test_scope_filters_only_include_given_ids():
    assert Scope(user_id="u1", session_id="s1").as_filters() == {
        "user_id": "u1",
        "session_id": "s1",
    }


def test_fact_confidence_must_be_a_probability():
    with pytest.raises(ValidationError):
        ExtractedFact(text="x", confidence=1.5, source_message_id="m1")
