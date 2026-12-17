"""Every message the extraction prompt sees has a date, so relative times ("yesterday",
"tomorrow", "till Sunday") resolve against when it was said, not the model's guess."""

from datetime import UTC, datetime, timedelta, timezone

from memory_layer.memory.models import Message
from memory_layer.memory.write import dated_for_extraction

IMPORTED = datetime(2023, 5, 8, 13, 56, tzinfo=timezone(timedelta(hours=5, minutes=30)))


def stamps(messages, observed_at=IMPORTED):
    return [m.timestamp for m in dated_for_extraction(messages, observed_at)]


def msg(i, timestamp=None):
    return Message(id=f"m{i}", role="user", content=f"Message {i}.", timestamp=timestamp)


def test_a_conversation_without_timestamps_takes_observed_at_with_its_offset():
    assert stamps([msg(1), msg(2)]) == ["Monday 2023-05-08 13:56 UTC+05:30"] * 2


def test_utc_and_naive_times_are_labelled_utc():
    sunday = ["Sunday 2022-01-02 03:04 UTC"]
    assert stamps([msg(1)], datetime(2022, 1, 2, 3, 4, tzinfo=UTC)) == sunday
    assert stamps([msg(1)], datetime(2022, 1, 2, 3, 4)) == sunday


def test_missing_timestamps_borrow_the_nearest_given_one():
    given = [msg(1), msg(2, "1:56 pm on 8 May, 2023"), msg(3), msg(4, "9 May 2023"), msg(5)]

    assert stamps(given) == [
        "1:56 pm on 8 May, 2023",  # nothing earlier: the next one's
        "1:56 pm on 8 May, 2023",
        "1:56 pm on 8 May, 2023",  # the earlier one's, not observed_at
        "9 May 2023",
        "9 May 2023",
    ]


def test_the_messages_themselves_are_not_changed():
    original = [msg(1)]

    dated_for_extraction(original, IMPORTED)

    assert original[0].timestamp is None


def test_common_timestamp_forms_are_read():
    from memory_layer.memory.dates import parse_when

    may8 = datetime(2023, 5, 8, tzinfo=UTC)
    assert parse_when("1:56 pm on 8 May, 2023") == may8.replace(hour=13, minute=56)
    assert parse_when("2023-05-08T13:56:00+05:30") == datetime(
        2023, 5, 8, 13, 56, tzinfo=timezone(timedelta(hours=5, minutes=30))
    )
    assert parse_when("Mon, 08 May 2023 13:56:00 +0000") == may8.replace(hour=13, minute=56)
    assert parse_when("8 May 2023") == may8
    assert parse_when("May 8, 2023") == may8
    assert parse_when("2023-05-08Z") == may8
    assert parse_when("last Tuesday") is None
    assert parse_when("") is None


def test_event_times_fill_from_neighbours_then_observed_at_never_ahead():
    from memory_layer.memory.dates import event_times

    given = [msg(1), msg(2, "8 May 2023"), msg(3, "gibberish"), msg(4)]
    later = datetime.now(UTC) + timedelta(days=30)

    times = event_times(given, None)
    assert set(times.values()) == {datetime(2023, 5, 8, tzinfo=UTC)}
    assert event_times([msg(1)], None) == {"m1": None}  # live chat: now
    assert event_times([msg(1)], IMPORTED)["m1"] == IMPORTED
    assert event_times([msg(1)], later)["m1"] <= datetime.now(UTC)  # type: ignore[operator]
