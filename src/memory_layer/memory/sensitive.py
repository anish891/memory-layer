"""Sensitive-data screening: what must not be remembered as it was said.

People read out card numbers, Aadhaar numbers and PANs to support agents, and mention
health conditions in passing. A memory layer that keeps those verbatim turns every
memory, turn, excerpt and LLM request into a copy of regulated data (PCI DSS for cards,
the Aadhaar Act and DPDP for identity numbers, health data as a special category).

Each category has an action (MEMORY_LAYER_SENSITIVE_DATA__<CATEGORY>):

- tag: store as said, and label the memory so searches can include or exclude it.
- redact: replace the value with a placeholder that keeps only the last four digits
  ("[payment card ending 1111]"), and label the memory.
- block: remove the value with no trace ("[payment card removed]"), and refuse any fact
  that still mentions it. For health, which has no value to cut out, the whole message
  is withheld before extraction.
- off: don't look.

Messages are screened before the extraction LLM sees them, so redacted and blocked
values never reach the LLM provider, the stored turns or the provenance excerpts. Each
fact is screened again before it is written (client facts, observations, entities,
metadata). Detection is deterministic: numbers need a valid checksum or format, health
needs a word from a fixed list. It is a first line of defence, not a guarantee; see
docs/threat-model.md.
"""

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel

Category = Literal["payment_card", "aadhaar", "pan", "health"]
CATEGORIES: tuple[Category, ...] = ("payment_card", "aadhaar", "pan", "health")
Action = Literal["off", "tag", "redact", "block"]


class SensitiveDataPolicy(BaseModel):
    """What to do with each category. Health can't be redacted: there is no value to
    cut out of "she has diabetes", so it is tagged or blocked."""

    payment_card: Action = "redact"
    aadhaar: Action = "redact"
    pan: Action = "redact"
    health: Literal["off", "tag", "block"] = "tag"

    def action(self, category: Category) -> Action:
        return getattr(self, category)


# --- checksums --------------------------------------------------------------------------


def luhn_valid(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


# Verhoeff (dihedral group D5), which Aadhaar numbers use for their last digit.
_D = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 2, 3, 4, 0, 6, 7, 8, 9, 5),
    (2, 3, 4, 0, 1, 7, 8, 9, 5, 6),
    (3, 4, 0, 1, 2, 8, 9, 5, 6, 7),
    (4, 0, 1, 2, 3, 9, 5, 6, 7, 8),
    (5, 9, 8, 7, 6, 0, 4, 3, 2, 1),
    (6, 5, 9, 8, 7, 1, 0, 4, 3, 2),
    (7, 6, 5, 9, 8, 2, 1, 0, 4, 3),
    (8, 7, 6, 5, 9, 3, 2, 1, 0, 4),
    (9, 8, 7, 6, 5, 4, 3, 2, 1, 0),
)
_P = (
    (0, 1, 2, 3, 4, 5, 6, 7, 8, 9),
    (1, 5, 7, 6, 2, 8, 3, 0, 9, 4),
    (5, 8, 0, 3, 7, 9, 6, 1, 4, 2),
    (8, 9, 1, 6, 0, 4, 3, 5, 2, 7),
    (9, 4, 5, 3, 1, 2, 7, 6, 8, 0),
    (4, 2, 8, 9, 5, 7, 0, 3, 6, 1),
    (2, 7, 9, 3, 8, 0, 6, 4, 1, 5),
    (7, 0, 4, 6, 9, 1, 3, 2, 5, 8),
)
_INV = (0, 4, 3, 2, 1, 5, 6, 7, 8, 9)


def verhoeff_valid(digits: str) -> bool:
    check = 0
    for i, ch in enumerate(reversed(digits)):
        check = _D[check][_P[i % 8][int(ch)]]
    return check == 0


def verhoeff_check_digit(digits: str) -> str:
    """The digit that makes digits + it Verhoeff-valid (for building test numbers)."""
    check = 0
    for i, ch in enumerate(reversed(digits)):
        check = _D[check][_P[(i + 1) % 8][int(ch)]]
    return str(_INV[check])


# --- detectors --------------------------------------------------------------------------

# Digits as people type them: grouped by spaces, dashes, dots, slashes or underscores,
# and in any script (\d also matches fullwidth and Devanagari digits; int() reads them).
_SEP = r"[ .\-/_]"
_EDGE_BEFORE = r"(?<![\d.\-/_])"
_EDGE_AFTER = r"(?![\d\-/_]|\.\d)"  # a sentence's full stop after it is fine
# 13 to 19 digits, starting like a card network (checked in _card_ok: 2 Mastercard,
# 3 Amex/Diners/JCB, 4 Visa, 5 Mastercard, 6 Discover/RuPay/Maestro).
_CARD = re.compile(_EDGE_BEFORE + r"\d(?:" + _SEP + r"?\d){12,18}" + _EDGE_AFTER)
# 12 digits, first 2-9 (checked in _aadhaar_ok), optionally as 4-4-4 with one
# consistent separator.
_AADHAAR = re.compile(_EDGE_BEFORE + r"\d{4}(" + _SEP + r"?)\d{4}\1\d{4}" + _EDGE_AFTER)
# Five letters, four digits, a letter; the fourth letter is the holder type
# (P person, C company, H HUF, F firm, A AOP, T trust, B BOI, L local body, J juridical,
# G government).
_PAN = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]{3}[PCHFATBLJGpchfatbljg][A-Za-z]\d{4}[A-Za-z](?![A-Za-z0-9])"
)

# Words that put a sentence about a person's health. Ambiguous ones are left out on
# purpose (doctor, hospital, medicine, therapy, stroke, BP): they mark jobs and places
# more often than conditions, and a false label hides a memory from filtered searches.
_HEALTH = re.compile(
    r"\b(?:"
    r"diagnos(?:is|ed|es)|illness|chronic\s+(?:pain|condition|illness)|"
    r"diabet(?:es|ic)|insulin|blood\s+(?:sugar|pressure)|hypertension|cholesterol|"
    r"asthma|tuberculosis|hepatitis|dialysis|kidney\s+failure|"
    r"cancer|tumou?r|chemo(?:therapy)?|radiotherapy|HIV|"
    r"had\s+a\s+(?:stroke|heart\s+attack)|heart\s+(?:disease|condition)|"
    r"epilep(?:sy|tic)|seizures?|dementia|alzheimer'?s|parkinson'?s|"
    r"depression|anxiety\s+disorder|panic\s+attacks?|bipolar|schizophreni[ac]|PTSD|"
    r"ADHD|autis(?:m|tic)|eating\s+disorder|self[-\s]harm|suicid(?:e|al)|"
    r"addiction|rehab|overdose|"
    r"pregnan(?:t|cy)|miscarriage|abortion|IVF|infertil(?:e|ity)|"
    r"allerg(?:y|ies|ic)|disabilit(?:y|ies)|surgery|operated\s+on|"
    r"medication|prescri(?:bed|ption)|"
    r"tested\s+positive"
    r")\b",
    re.IGNORECASE,
)

_NAMES: dict[Category, str] = {
    "payment_card": "payment card",
    "aadhaar": "Aadhaar",
    "pan": "PAN",
    "health": "health details",
}
WITHHELD = "[message withheld: health details]"

# Placeholders written by redact and block, so a fact the LLM extracted from redacted
# text ("Asha's card is [payment card ending 1111]") keeps its label, and one that
# mentions a blocked value is still refused.
_PLACEHOLDER = re.compile(
    r"\[(payment card|Aadhaar|PAN)(?: ending \d{4}| removed)\]|" + re.escape(WITHHELD)
)
_BY_NAME: dict[str, Category] = {name: category for category, name in _NAMES.items()}


def _placeholder(category: Category, value: str, action: Action) -> str:
    if action == "block":
        return f"[{_NAMES[category]} removed]"
    if category == "pan":
        return "[PAN removed]"  # four characters of a PAN would identify too much
    digits = re.sub(r"\D", "", value)
    return f"[{_NAMES[category]} ending {digits[-4:]}]"


def _card_ok(match: str) -> bool:
    digits = re.sub(r"\D", "", match)
    return (
        13 <= len(digits) <= 19
        and 2 <= int(digits[0]) <= 6
        and luhn_valid(digits)
        and len({int(d) for d in digits}) > 1
    )


def _aadhaar_ok(match: str) -> bool:
    digits = re.sub(r"\D", "", match)
    return int(digits[0]) >= 2 and verhoeff_valid(digits) and len({int(d) for d in digits}) > 1


# Cards first: a 16-digit card split into groups of four contains 12-digit runs that
# could look like an Aadhaar number.
_VALUE_DETECTORS: tuple[tuple[Category, re.Pattern[str], Callable[[str], bool]], ...] = (
    ("payment_card", _CARD, _card_ok),
    ("aadhaar", _AADHAAR, _aadhaar_ok),
    ("pan", _PAN, lambda _: True),
)


# --- screening --------------------------------------------------------------------------


@dataclass
class Screened:
    """The text to keep, and what was found in it."""

    text: str
    labels: set[str] = field(default_factory=set)  # categories present (tag/redact/block)
    blocked: set[str] = field(default_factory=set)  # categories whose action is block
    removed: Counter[str] = field(default_factory=Counter)  # values cut out, by category

    def merge(self, other: "Screened") -> None:
        self.labels |= other.labels
        self.blocked |= other.blocked
        self.removed.update(other.removed)


def screen_text(text: str, policy: SensitiveDataPolicy, *, whole_message: bool = False) -> Screened:
    """Cut out redacted and blocked values and report every category present.

    whole_message: the text is a message about to be sent for extraction, so a blocked
    health mention withholds all of it (there is no value to cut out).
    """
    result = Screened(text)
    if not text:
        return result

    for category, pattern, valid in _VALUE_DETECTORS:
        action = policy.action(category)
        if action == "off":
            continue

        def replace(
            match: re.Match[str],
            category: Category = category,
            action: Action = action,
            valid: Callable[[str], bool] = valid,
        ) -> str:
            value = match.group(0)
            if not valid(value):
                return value
            result.labels.add(category)
            if action == "block":
                result.blocked.add(category)
            if action in ("redact", "block"):
                result.removed[category] += 1
                return _placeholder(category, value, action)
            return value

        result.text = pattern.sub(replace, result.text)

    health = policy.action("health")
    if health != "off" and _HEALTH.search(result.text):
        result.labels.add("health")
        if health == "block":
            result.blocked.add("health")
            if whole_message:
                result.removed["health"] += 1
                result.text = WITHHELD

    # Placeholders from an earlier pass (a fact extracted from a redacted message).
    for found in _PLACEHOLDER.finditer(result.text):
        if found.group(0) == WITHHELD:
            result.labels.add("health")
            result.blocked.add("health")
            continue
        category = _BY_NAME[found.group(1)]
        result.labels.add(category)
        if found.group(0).endswith(" removed]") and policy.action(category) == "block":
            result.blocked.add(category)
    return result


# How a fact refers to a value that was cut out of the message it cites. The extraction
# LLM often paraphrases the placeholder ("a payment card ending in 1111").
_MENTIONS: dict[Category, re.Pattern[str]] = {
    "payment_card": re.compile(
        r"\b(?:card|credit|debit|visa|mastercard|rupay|amex|maestro)\b", re.IGNORECASE
    ),
    "aadhaar": re.compile(r"\b(?:aadh?aa?r|uidai)\b", re.IGNORECASE),
    "pan": re.compile(r"\bPAN\b|\bpermanent\s+account\s+number\b", re.IGNORECASE),
}


def label_from_source(
    found: Screened, fact_text: str, removed_from_source: set[str], policy: SensitiveDataPolicy
) -> None:
    """A fact citing a message that had a value cut out, and talking about that kind of
    thing, gets the category's label (and is refused if the category is blocked)."""
    for category, pattern in _MENTIONS.items():
        if category in removed_from_source and pattern.search(fact_text):
            found.labels.add(category)
            if policy.action(category) == "block":
                found.blocked.add(category)


def screen_value(value: Any, policy: SensitiveDataPolicy, into: Screened) -> Any:
    """Screen every string inside a JSON-like value (metadata, extras), merging what was
    found into `into`. Keys are kept as they are."""
    if isinstance(value, str):
        screened = screen_text(value, policy)
        into.merge(screened)
        return screened.text
    if isinstance(value, dict):
        return {k: screen_value(v, policy, into) for k, v in value.items()}
    if isinstance(value, list):
        return [screen_value(v, policy, into) for v in value]
    return value
