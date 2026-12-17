"""Metadata conditions for search and listing (the `where` field): the grammar,
checked and parsed into a small tree. Each storage backend compiles the tree to its
own query language (storage/postgres/where.py for Postgres).

    {"status": "open"}                                  equals (shorthand for eq)
    {"priority": {"gte": 2}, "region": {"in": ["north", "west"]}}   all must hold
    {"or": [{"status": "open"}, {"due_at": {"lt": "2026-12-31"}}]}
    {"not": {"tags": {"contains": "test"}}}
    {"customer.tier": "gold"}                           a dotted key reaches into objects

Operators: eq, ne, gt, gte, lt, lte, in, nin, contains, icontains, exists.

Values are compared as JSON: a number only matches numbers and a string only strings,
so `{"priority": {"gt": 2}}` skips memories whose priority is "high", instead of failing
the query. Order comparisons work on numbers and on strings, and ISO 8601 dates written
the same way (e.g. all UTC) sort correctly as strings. `ne` and `nin` also match
memories that don't have the key. `contains` is a substring for strings and an element
for arrays. `exists: false` matches memories without the key.

Backends must bind every key and value a client sends as a parameter, never as query
text.
"""

from dataclasses import dataclass
from typing import Any

MAX_DEPTH = 5
MAX_CONDITIONS = 50
MAX_LIST = 100
MAX_KEY_LENGTH = 200

COMPARISONS = frozenset({"gt", "gte", "lt", "lte"})
OPERATORS = frozenset({"eq", "ne", "in", "nin", "contains", "icontains", "exists", *COMPARISONS})
_LOGICAL = frozenset({"and", "or", "not"})

Scalar = str | int | float | bool | None


@dataclass(frozen=True)
class Condition:
    """One test on the metadata value at path. arg is already checked for op: a bool
    for exists, a list of scalars for in/nin, a non-empty string for (i)contains, a
    number or string for comparisons, any scalar for eq/ne."""

    path: list[str]
    op: str
    arg: Any


@dataclass(frozen=True)
class AllOf:
    parts: list["Node"]


@dataclass(frozen=True)
class AnyOf:
    parts: list["Node"]


@dataclass(frozen=True)
class Not:
    node: "Node"


type Node = Condition | AllOf | AnyOf | Not


class _Parser:
    def __init__(self) -> None:
        self.conditions = 0

    def node(self, node: Any, depth: int) -> Node:
        if depth > MAX_DEPTH:
            raise ValueError(f"where: nested deeper than {MAX_DEPTH} levels")
        if not isinstance(node, dict) or not node:
            raise ValueError("where: each condition must be a non-empty JSON object")
        parts: list[Node] = []
        for key, value in node.items():
            if key in _LOGICAL:
                parts.append(self.logical(key, value, depth))
            else:
                parts.append(self.field(key, value))
        return _all(parts)

    def logical(self, op: str, value: Any, depth: int) -> Node:
        if op == "not":
            return Not(self.node(value, depth + 1))
        if not isinstance(value, list) or not value:
            raise ValueError(f"where: {op!r} takes a non-empty list of conditions")
        parts = [self.node(item, depth + 1) for item in value]
        return _all(parts) if op == "and" else (parts[0] if len(parts) == 1 else AnyOf(parts))

    def field(self, key: str, spec: Any) -> Node:
        path = _path(key)
        if isinstance(spec, dict):
            if not spec:
                raise ValueError(f"where: {key!r} has no operator")
            unknown = set(spec) - OPERATORS
            if unknown:
                raise ValueError(
                    f"where: unknown operator {sorted(unknown)[0]!r} for {key!r}; "
                    f"use one of {', '.join(sorted(OPERATORS))}"
                )
            return _all([self.operator(path, key, op, arg) for op, arg in spec.items()])
        return self.operator(path, key, "eq", spec)

    def operator(self, path: list[str], key: str, op: str, arg: Any) -> Condition:
        self.conditions += 1
        if self.conditions > MAX_CONDITIONS:
            raise ValueError(f"where: more than {MAX_CONDITIONS} conditions")
        if op == "exists":
            if not isinstance(arg, bool):
                raise ValueError(f"where: exists for {key!r} takes true or false")
            return Condition(path, op, arg)
        if op in ("in", "nin"):
            if not isinstance(arg, list) or not arg or len(arg) > MAX_LIST:
                raise ValueError(f"where: {op} for {key!r} takes a list of 1 to {MAX_LIST} values")
            return Condition(path, op, [_scalar(key, op, item) for item in arg])
        if op in ("contains", "icontains"):
            if not isinstance(arg, str) or not arg:
                raise ValueError(f"where: {op} for {key!r} takes a non-empty string")
            return Condition(path, op, arg)
        value = _scalar(key, op, arg)
        if op in COMPARISONS and (value is None or isinstance(value, bool)):
            raise ValueError(f"where: {op} for {key!r} takes a number or a string")
        return Condition(path, op, value)


def parse_where(where: dict[str, Any]) -> Node:
    """The conditions as a tree. Raises ValueError, with a message for the API caller,
    if `where` isn't valid."""
    return _Parser().node(where, 1)


def validate_where(where: dict[str, Any] | None) -> dict[str, Any] | None:
    """For request models: the same checks parse_where makes."""
    if where is not None:
        parse_where(where)
    return where


def _path(key: Any) -> list[str]:
    if not isinstance(key, str) or not key or len(key) > MAX_KEY_LENGTH:
        raise ValueError(f"where: keys must be 1 to {MAX_KEY_LENGTH} characters")
    path = key.split(".")
    if any(not part for part in path):
        raise ValueError(f"where: {key!r} has an empty part between dots")
    return path


def _scalar(key: str, op: str, value: Any) -> Scalar:
    if value is not None and not isinstance(value, str | int | float | bool):
        raise ValueError(f"where: {op} for {key!r} takes a string, number, true, false or null")
    return value


def _all(parts: list[Node]) -> Node:
    return parts[0] if len(parts) == 1 else AllOf(parts)
