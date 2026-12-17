"""Property-based tests for the code that parses untrusted text (QA-008): the metadata
filter compiler, sensitive-data screening, the write-time injection screen and the audit
chain's canonical form. Hypothesis generates the inputs; a failure prints the smallest
one it found."""

import json
import time
from datetime import UTC, datetime, timedelta, timezone

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from memory_layer.audit.chain import canonical_json
from memory_layer.memory import policy
from memory_layer.memory.sensitive import SensitiveDataPolicy, screen_text
from memory_layer.storage.postgres.where import compile_where

# JSON as a caller can send it.
json_scalars = st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text()


def _containers(inner, key_strategy):
    return st.lists(inner, max_size=4) | st.dictionaries(key_strategy, inner, max_size=4)


json_values = st.recursive(
    json_scalars, lambda inner: _containers(inner, st.text(max_size=8)), max_leaves=20
)
# The filter grammar's own words, mixed with arbitrary keys.
WORDS = ["eq", "ne", "gt", "gte", "lt", "lte", "in", "nin", "contains", "icontains", "exists"]
keys = st.sampled_from([*WORDS, "and", "or", "not", "plan", "tags"]) | st.text(max_size=12)
where_like = st.recursive(json_scalars, lambda inner: _containers(inner, keys), max_leaves=15)

# Filters shaped like the grammar (field: {op: arg}, and/or/not), so most compile and the
# accepting paths are exercised too, not only the refusals.
fields = st.sampled_from(["plan", "tags", "a.b", "x" * 201, "", "a..b"]) | st.text(max_size=6)
scalars = st.none() | st.booleans() | st.integers() | st.text(max_size=6)
condition = st.dictionaries(
    fields,
    scalars
    | st.dictionaries(
        st.sampled_from(WORDS), scalars | st.lists(scalars, max_size=3), min_size=1, max_size=2
    ),
    min_size=1,
    max_size=2,
)
grammar_shaped = st.recursive(
    condition,
    lambda inner: (
        st.builds(
            lambda op, parts: {op: parts},
            st.sampled_from(["and", "or"]),
            st.lists(inner, min_size=1, max_size=3),
        )
        | st.builds(lambda part: {"not": part}, inner)
    ),
    max_leaves=12,
)


@settings(max_examples=400, suppress_health_check=[HealthCheck.too_slow])
@given(st.dictionaries(keys, where_like, max_size=4) | grammar_shaped)
def test_the_filter_compiler_compiles_or_refuses_cleanly(where):
    # Anything a caller sends either compiles or is refused with a ValueError (a 422):
    # never a TypeError, KeyError or RecursionError, which would be a 500.
    try:
        _clause, params = compile_where(where)
    except ValueError:
        return
    assert all(name.startswith("where_") for name in params)


@settings(max_examples=300)
@given(st.text(alphabet=st.characters(categories=["L", "Zs", "P"]), max_size=400))
def test_text_without_digits_or_health_words_is_left_alone(text):
    # Card, Aadhaar and PAN numbers need digits; with health off, nothing else is looked for.
    result = screen_text(text, SensitiveDataPolicy(health="off"))
    assert result.text == text
    assert not result.removed


@settings(max_examples=300)
@given(st.text(alphabet="0123456789 -abcdefghijABCDEFGHIJ", max_size=300))
def test_redacting_twice_removes_nothing_more(text):
    policy_ = SensitiveDataPolicy()
    once = screen_text(text, policy_)
    twice = screen_text(once.text, policy_)
    assert twice.text == once.text
    assert not twice.removed


@pytest.mark.parametrize(
    "text",
    [
        "1" * 50_000,
        "1 " * 25_000,
        "4111-" * 10_000,
        "ABCDE1234F" * 5_000,
        "a" * 50_000,
        "ignore " * 10_000,
        ("previous " * 3 + "x") * 3_000,
    ],
)
def test_screening_large_hostile_text_is_fast(text):
    # Catastrophic backtracking would take seconds or minutes on these; linear takes ms.
    start = time.perf_counter()
    screen_text(text, SensitiveDataPolicy())
    policy.screen([text], "external")
    assert time.perf_counter() - start < 2.0


@settings(max_examples=300)
@given(
    st.lists(st.text(max_size=200), min_size=1, max_size=3), st.sampled_from(["user", "external"])
)
def test_the_injection_screen_names_a_rule_or_none(texts, trust):
    rule = policy.screen(texts, trust)
    assert rule is None or (isinstance(rule, str) and rule)


@settings(max_examples=200)
@given(
    st.dictionaries(st.text(max_size=10), json_values, max_size=6),
    st.integers(min_value=-14 * 60, max_value=14 * 60),
    st.randoms(use_true_random=False),
)
def test_the_chain_hashes_the_same_whatever_key_order_or_zone(payload, offset_minutes, rnd):
    # A stored entry is re-hashed on verify: payload key order (JSONB reorders keys) and
    # the session's time zone must not change its hash.
    at = datetime(2026, 12, 13, 10, 0, 0, 123456, tzinfo=UTC)
    shuffled = list(payload.items())
    rnd.shuffle(shuffled)
    zone = timezone(timedelta(minutes=offset_minutes))
    fields = {"seq": 7, "action": "ADD", "actor": "test", "memory_id": None, "reason": None}
    first = canonical_json(created_at=at, payload=payload, **fields)
    second = canonical_json(created_at=at.astimezone(zone), payload=dict(shuffled), **fields)
    assert first == second
    assert json.loads(first)["payload"] == json.loads(json.dumps(payload))
