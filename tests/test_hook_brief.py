"""The session brief's lines: memories not in the user's own words say where they came from."""

from datetime import UTC, datetime
from uuid import uuid4

from memory_layer.memory.prefetch import PrefetchItem
from memory_layer.routes.hooks import _item


def item(**changes):
    fields = dict(
        id=uuid4(),
        kind="fact",
        text="User uses pnpm.",
        status="active",
        item_state=None,
        due_date=None,
        owed_by=None,
        created_at=datetime.now(UTC),
    )
    return PrefetchItem(**{**fields, **changes})


def test_the_users_own_words_carry_no_label():
    assert _item(item()) == "- User uses pnpm."


def test_other_sources_are_labelled():
    assert _item(item(trust="agent")) == "- User uses pnpm. [from agent]"
    assert _item(item(trust="external", status="unconfirmed")) == (
        "- User uses pnpm. [unconfirmed, from external]"
    )
