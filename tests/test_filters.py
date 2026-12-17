"""The `where` grammar: what it accepts and refuses. tests/db/test_metadata_filters.py
runs the compiled SQL against Postgres."""

import pytest

from memory_layer.memory.filters import MAX_CONDITIONS, MAX_DEPTH
from memory_layer.storage.postgres.where import compile_where


@pytest.mark.parametrize(
    "where",
    [
        {"status": "open"},
        {"priority": {"gte": 2, "lt": 5}},
        {"region": {"in": ["north", "west"]}, "tier": {"nin": [1, 2]}},
        {"or": [{"status": "open"}, {"due_at": {"lt": "2026-12-31"}}]},
        {"not": {"tags": {"contains": "test"}}},
        {"customer.tier": "gold", "note": {"icontains": "VIP"}},
        {"archived": {"exists": False}},
        {"and": [{"a": None}, {"b": {"ne": True}}]},
    ],
)
def test_accepts(where):
    clause, params = compile_where(where)
    assert clause and params


@pytest.mark.parametrize(
    ("where", "message"),
    [
        ({}, "non-empty JSON object"),
        ([{"a": 1}], "non-empty JSON object"),
        ({"a": {"like": "x%"}}, "unknown operator 'like'"),
        ({"a": {}}, "no operator"),
        ({"a": {"gt": True}}, "number or a string"),
        ({"a": {"gt": None}}, "number or a string"),
        ({"a": {"eq": {"nested": 1}}}, "string, number"),
        ({"a": {"in": []}}, "list of 1 to"),
        ({"a": {"in": "x"}}, "list of 1 to"),
        ({"a": {"in": [[1]]}}, "string, number"),
        ({"a": {"contains": ""}}, "non-empty string"),
        ({"a": {"exists": "yes"}}, "true or false"),
        ({"or": []}, "non-empty list"),
        ({"or": {"a": 1}}, "non-empty list"),
        ({"a..b": 1}, "empty part"),
        ({"": 1}, "1 to"),
    ],
)
def test_refuses_with_a_message(where, message):
    with pytest.raises(ValueError, match=message):
        compile_where(where)


def test_limits_depth_and_size():
    deep: dict = {"a": 1}
    for _ in range(MAX_DEPTH):
        deep = {"not": deep}
    with pytest.raises(ValueError, match="nested deeper"):
        compile_where(deep)
    with pytest.raises(ValueError, match="more than"):
        compile_where({f"k{i}": i for i in range(MAX_CONDITIONS + 1)})


def test_keys_and_values_are_only_ever_parameters():
    hostile = "x'); DROP TABLE memories; --"
    clause, params = compile_where({hostile: {"contains": hostile}})
    assert "DROP" not in clause.as_string(None)
    assert any(hostile in str(value) for value in params.values())
