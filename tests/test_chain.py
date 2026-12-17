"""Hash-chain logic on in-memory entries. No database needed."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

from memory_layer.audit.chain import (
    GENESIS_HASH,
    Anchor,
    AuditAction,
    AuditEntry,
    canonical_json,
    compute_hash,
    hash_entry,
    verify_chain,
)

T0 = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


def build_chain(length: int) -> list[AuditEntry]:
    entries = []
    prev = GENESIS_HASH
    for seq in range(1, length + 1):
        unsigned = AuditEntry(
            seq=seq,
            action=AuditAction.ADD,
            actor="test",
            created_at=T0 + timedelta(seconds=seq),
            prev_hash=prev,
            hash="",
            memory_id=uuid4(),
            payload={"confidence": 0.8, "n": seq},
        )
        entry = replace(unsigned, hash=hash_entry(unsigned))
        entries.append(entry)
        prev = entry.hash
    return entries


def test_empty_chain_is_valid_with_genesis_head():
    report = verify_chain([])

    assert report.ok
    assert report.entries_checked == 0
    assert report.head_hash == GENESIS_HASH


def test_untouched_chain_verifies():
    chain = build_chain(5)

    report = verify_chain(chain)

    assert report.ok
    assert report.entries_checked == 5
    assert report.head_hash == chain[-1].hash


def test_altered_payload_is_caught_at_that_entry():
    chain = build_chain(5)
    chain[2] = replace(chain[2], payload={"confidence": 0.99, "n": 3})

    report = verify_chain(chain)

    assert not report.ok
    assert report.first_break.seq == 3
    assert "altered" in report.first_break.reason
    assert report.entries_checked == 2


def test_rehashing_an_altered_entry_still_breaks_the_next_link():
    chain = build_chain(5)
    forged = replace(chain[2], actor="attacker")
    chain[2] = replace(forged, hash=hash_entry(forged))

    report = verify_chain(chain)

    assert report.first_break.seq == 4
    assert "prev_hash" in report.first_break.reason


def test_removed_middle_entry_is_caught():
    chain = build_chain(5)
    del chain[1]

    report = verify_chain(chain)

    assert report.first_break.seq == 3
    assert "missing or reordered" in report.first_break.reason


def test_removed_tail_is_not_detectable_from_the_chain_alone():
    # Documented limitation: needs an externally held head hash (forget receipts).
    chain = build_chain(5)

    report = verify_chain(chain[:3])

    assert report.ok
    assert report.head_hash == chain[2].hash


def test_canonical_form_ignores_key_order_and_time_zone():
    ist = timezone(timedelta(hours=5, minutes=30))
    common = {"seq": 1, "action": AuditAction.ADD, "actor": "a", "memory_id": None, "reason": None}

    first = canonical_json(**common, created_at=T0, payload={"a": 1, "b": "ü"})
    second = canonical_json(**common, created_at=T0.astimezone(ist), payload={"b": "ü", "a": 1})

    assert first == second


def test_hash_depends_on_previous_hash():
    canonical = canonical_json(
        seq=1, action="ADD", actor="a", created_at=T0, memory_id=None, reason=None, payload={}
    )

    assert compute_hash(GENESIS_HASH, canonical) != compute_hash("f" * 64, canonical)


# --- Anchors (from forget receipts) ---------------------------------------------------


def test_anchor_that_matches_passes():
    chain = build_chain(5)

    report = verify_chain(chain, Anchor(seq=3, hash=chain[2].hash))

    assert report.ok
    assert report.anchor.found and report.anchor.matches


def test_anchor_catches_a_removed_tail():
    chain = build_chain(5)
    receipt = Anchor(seq=5, hash=chain[4].hash)

    report = verify_chain(chain[:3], receipt)

    assert not report.ok
    assert report.first_break is None  # what's left is internally consistent...
    assert not report.anchor.found  # ...but the receipt's entry is gone


def test_anchor_with_wrong_hash_fails():
    chain = build_chain(3)

    report = verify_chain(chain, Anchor(seq=2, hash="f" * 64))

    assert not report.ok
    assert report.anchor.found and not report.anchor.matches


# --- user_id (added later) ------------------------------------------------------------


def test_entries_without_user_id_hash_exactly_as_before():
    fields = {
        "seq": 1,
        "action": "ADD",
        "actor": "a",
        "created_at": T0,
        "memory_id": None,
        "reason": None,
        "payload": {},
    }

    assert '"user_id"' not in canonical_json(**fields)
    assert canonical_json(**fields) == canonical_json(**fields, user_id=None)


def test_user_id_is_covered_by_the_hash():
    [entry] = build_chain(1)
    owned = replace(entry, user_id="caller-1")
    owned = replace(owned, hash=hash_entry(owned))

    assert verify_chain([owned]).ok
    assert not verify_chain([replace(owned, user_id="someone-else")]).ok


# --- Checking only what was added since an earlier check ---------------------------


def test_a_check_since_an_earlier_head_reads_only_the_new_entries():
    chain = build_chain(8)
    earlier = verify_chain(chain[:5])
    assert earlier.head_seq == 5

    report = verify_chain(chain[4:], since=Anchor(seq=earlier.head_seq, hash=earlier.head_hash))

    assert report.ok
    assert report.entries_checked == 3
    assert report.head_seq == 8 and report.head_hash == chain[-1].hash
    assert report.since_seq == 5


def test_a_check_since_catches_a_changed_starting_entry_and_later_breaks():
    chain = build_chain(6)
    since = Anchor(seq=3, hash=chain[2].hash)

    altered = [replace(chain[2], payload={"n": 99}), *chain[3:]]
    assert verify_chain(altered, since=since).first_break.seq == 3

    later = [*chain[2:4], replace(chain[4], payload={"n": 99}), chain[5]]
    report = verify_chain(later, since=since)
    assert not report.ok and report.first_break.seq == 5

    assert not verify_chain(chain[3:], since=since).ok  # the starting entry is gone
    assert not verify_chain([], since=since).ok


def test_sealed_entries_continue_a_chain_and_verify():
    from memory_layer.audit.chain import NewEntry, seal_entries

    first = seal_entries([NewEntry(AuditAction.ADD, "t")], last_seq=0, prev_hash=GENESIS_HASH)
    rest = seal_entries(
        [NewEntry(AuditAction.ADD, "t", payload={"n": n}) for n in range(3)],
        last_seq=first[-1].seq,
        prev_hash=first[-1].hash,
    )

    assert [e.seq for e in first + rest] == [1, 2, 3, 4]
    assert all(hash_entry(e) == e.hash for e in first + rest)
    assert verify_chain(first + rest).ok
