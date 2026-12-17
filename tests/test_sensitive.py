"""Sensitive-data detectors: checksums, formats, the health word list, placeholders."""

import pytest

from memory_layer.memory.sensitive import (
    WITHHELD,
    Screened,
    SensitiveDataPolicy,
    luhn_valid,
    screen_text,
    screen_value,
    verhoeff_check_digit,
    verhoeff_valid,
)

DEFAULT = SensitiveDataPolicy()
CARD = "4111 1111 1111 1111"  # Visa's published test number (Luhn-valid)


def aadhaar(first11="23412341234"):
    return first11 + verhoeff_check_digit(first11)


def test_checksums():
    assert luhn_valid("4111111111111111")
    assert not luhn_valid("4111111111111112")
    number = aadhaar()
    assert verhoeff_valid(number)
    assert not verhoeff_valid(number[:-1] + str((int(number[-1]) + 1) % 10))


@pytest.mark.parametrize(
    ("text", "category", "kept"),
    [
        (f"My card is {CARD}.", "payment_card", "[payment card ending 1111]"),
        ("card 5500-0000-0000-0004 please", "payment_card", "[payment card ending 0004]"),
        (f"Aadhaar {aadhaar()[:4]} {aadhaar()[4:8]} {aadhaar()[8:]}", "aadhaar", "ending"),
        (f"aadhaar no {aadhaar()}", "aadhaar", "[Aadhaar ending"),
        ("PAN is ABCPE1234F", "pan", "[PAN removed]"),
    ],
)
def test_numbers_are_redacted_keeping_at_most_four_digits(text, category, kept):
    found = screen_text(text, DEFAULT)

    assert found.labels == {category}
    assert kept in found.text
    assert found.removed[category] == 1
    digits = "".join(ch for ch in found.text if ch.isdigit())
    assert len(digits) <= 4


@pytest.mark.parametrize(
    "text",
    [
        "order id 4111111111111112",  # fails Luhn
        f"aadhaar {aadhaar()[:-1]}{(int(aadhaar()[-1]) + 1) % 10}",  # bad checksum
        "code ABCDE1234F",  # D is not a PAN holder type
        "Call me on 9876543210",  # a phone number is none of these
        "Ticket 1111 1111 1111 1111",  # a valid Luhn sum, but one digit repeated
        "Asha works as a nurse at Ruby Hall Clinic.",  # a job, not a condition
        "She studies medicine and loves retail therapy.",  # ambiguous words left out
    ],
)
def test_lookalikes_are_left_alone(text):
    found = screen_text(text, DEFAULT)
    assert found.text == text
    assert not found.labels


def test_a_card_split_in_fours_is_not_also_read_as_aadhaar():
    assert screen_text(f"card {CARD}", DEFAULT).labels == {"payment_card"}


@pytest.mark.parametrize(
    "text",
    [
        "She has diabetes and takes insulin.",
        "Meera is allergic to peanuts.",
        "He was diagnosed with depression last year.",
    ],
)
def test_health_details_are_tagged_and_kept(text):
    found = screen_text(text, DEFAULT)
    assert found.labels == {"health"}
    assert found.text == text


def test_block_removes_without_a_trace_and_marks_the_fact():
    policy = SensitiveDataPolicy(payment_card="block")
    found = screen_text(f"pay with {CARD}", policy)

    assert found.text == "pay with [payment card removed]"
    assert found.blocked == {"payment_card"}


def test_blocked_health_withholds_a_whole_message_but_only_marks_a_fact():
    policy = SensitiveDataPolicy(health="block")

    message = screen_text(
        "I was diagnosed with asthma, and I live in Pune.", policy, whole_message=True
    )
    fact = screen_text("Asha has asthma.", policy)

    assert message.text == WITHHELD
    assert fact.text == "Asha has asthma."
    assert fact.blocked == {"health"}


def test_off_means_not_even_a_label():
    policy = SensitiveDataPolicy(payment_card="off", health="off")
    found = screen_text(f"card {CARD}, diabetic", policy)
    assert found.text == f"card {CARD}, diabetic"
    assert not found.labels


def test_tag_keeps_the_number_but_labels_it():
    found = screen_text(f"card {CARD}", SensitiveDataPolicy(payment_card="tag"))
    assert CARD in found.text
    assert found.labels == {"payment_card"} and not found.removed


def test_a_fact_written_from_redacted_text_keeps_its_label():
    # The LLM only ever sees the placeholder; the fact it writes still gets labelled.
    redacted = screen_text("Asha's card is [payment card ending 1111].", DEFAULT)
    removed = screen_text(
        "Asha's card is [payment card removed].", SensitiveDataPolicy(payment_card="block")
    )

    assert redacted.labels == {"payment_card"} and not redacted.blocked
    assert removed.blocked == {"payment_card"}


def test_values_inside_metadata_are_screened():
    found = Screened("")
    cleaned = screen_value({"card": CARD, "notes": ["fine", "diabetic"], "n": 3}, DEFAULT, found)

    assert cleaned == {"card": "[payment card ending 1111]", "notes": ["fine", "diabetic"], "n": 3}
    assert found.labels == {"payment_card", "health"}
