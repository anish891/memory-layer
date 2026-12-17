"""The `where` tree (memory/filters.py) compiled to SQL on the metadata jsonb column.

Every key and value becomes a bound parameter; none ever becomes SQL text.
"""

from typing import Any

from psycopg import sql
from psycopg.types.json import Jsonb

from memory_layer.memory.filters import AllOf, AnyOf, Condition, Node, Not, parse_where

_COMPARISONS = {"gt": sql.SQL(">"), "gte": sql.SQL(">="), "lt": sql.SQL("<"), "lte": sql.SQL("<=")}
_JOINERS = {"AND": sql.SQL(" AND "), "OR": sql.SQL(" OR ")}


class _Compiler:
    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.params: dict[str, Any] = {}

    def param(self, value: Any) -> sql.Composable:
        name = f"{self.prefix}{len(self.params)}"
        self.params[name] = value
        return sql.Placeholder(name)

    def node(self, node: Node) -> sql.Composable:
        match node:
            case Condition():
                return self.condition(node)
            case Not():
                return sql.SQL("NOT ({})").format(self.node(node.node))
            case AllOf():
                return _join([self.node(part) for part in node.parts], "AND")
            case AnyOf():
                return _join([self.node(part) for part in node.parts], "OR")

    def condition(self, c: Condition) -> sql.Composable:
        value = sql.SQL("(metadata #> {})").format(self.param(c.path))
        if c.op == "exists":
            return sql.SQL("{} IS NOT NULL" if c.arg else "{} IS NULL").format(value)
        if c.op in ("in", "nin"):
            items = self.param([Jsonb(item) for item in c.arg])
            if c.op == "in":
                return sql.SQL("{} = ANY({}::jsonb[])").format(value, items)
            return sql.SQL("NOT coalesce({} = ANY({}::jsonb[]), false)").format(value, items)
        if c.op in ("contains", "icontains"):
            text = sql.SQL("({} #>> '{{}}')").format(value)
            needle = self.param(c.arg)
            if c.op == "icontains":
                text = sql.SQL("lower({})").format(text)
                needle = sql.SQL("lower({})").format(needle)
            return sql.SQL(
                "((jsonb_typeof({v}) = 'string' AND strpos({text}, {needle}) > 0) "
                "OR (jsonb_typeof({v}) = 'array' AND {v} @> jsonb_build_array({raw}::text)))"
            ).format(v=value, text=text, needle=needle, raw=self.param(c.arg))
        target = self.param(Jsonb(c.arg))
        if c.op == "eq":
            return sql.SQL("{} = {}").format(value, target)
        if c.op == "ne":
            return sql.SQL("{} IS DISTINCT FROM {}").format(value, target)
        return sql.SQL("(jsonb_typeof({v}) = jsonb_typeof({t}) AND {v} {cmp} {t})").format(
            v=value, t=target, cmp=_COMPARISONS[c.op]
        )


def compile_where(where: dict[str, Any], prefix: str = "where_") -> tuple[sql.Composable, dict]:
    """SQL for the conditions, and its parameters (named prefix0, prefix1, ...).
    Raises ValueError, with a message for the API caller, if `where` isn't valid."""
    compiler = _Compiler(prefix)
    clause = compiler.node(parse_where(where))
    return clause, compiler.params


def _join(parts: list[sql.Composable], op: str) -> sql.Composable:
    if len(parts) == 1:
        return parts[0]
    return sql.SQL("(") + _JOINERS[op].join(parts) + sql.SQL(")")
