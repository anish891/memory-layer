"""The graph bonus maths, without Neo4j."""

import pytest

from memory_layer.memory.graph import INDIRECT_BONUS, rarity, score_neighbours


def test_an_entity_in_every_memory_says_nothing():
    assert rarity(128, 128) == 0.0


def test_an_entity_in_one_memory_says_the_most():
    assert rarity(1, 128) == pytest.approx(1.0)


def test_rarity_falls_as_an_entity_gets_common():
    gina, rome = rarity(60, 128), rarity(2, 128)

    assert gina < 0.2
    assert rome > 0.8


def test_a_scope_with_one_memory_has_no_rarity():
    assert rarity(1, 1) == 0.0


def score(entities_of, rarity_of, links=(), seeds=("seed",)):
    return score_neighbours(
        entities_of,
        candidate_ids=list(entities_of),
        seed_ids=list(seeds),
        rarity_of=rarity_of,
        links={frozenset(link) for link in links},
    )


def test_sharing_a_rare_entity_beats_sharing_a_common_one():
    rarity_of = {"gina": 0.15, "clothing store": 0.9}
    entities_of = {
        "seed": {"gina", "clothing store"},
        "about the store": {"gina", "clothing store"},
        "just about gina": {"gina"},
    }

    bonuses = score(entities_of, rarity_of)

    assert bonuses["about the store"] == pytest.approx(0.9)
    assert bonuses["just about gina"] == pytest.approx(0.15)


def test_a_seed_gets_no_bonus_for_matching_itself():
    bonuses = score({"seed": {"rome"}}, {"rome": 0.9})

    assert "seed" not in bonuses


def test_seeds_do_get_a_bonus_from_each_other():
    entities_of = {"seed": {"rome"}, "other seed": {"rome"}}

    bonuses = score(entities_of, {"rome": 0.9}, seeds=("seed", "other seed"))

    assert bonuses == {"seed": pytest.approx(0.9), "other seed": pytest.approx(0.9)}


def test_co_occurrence_counts_half_and_only_as_much_as_the_commoner_entity():
    rarity_of = {"rome": 0.9, "paris": 0.8}
    entities_of = {"seed": {"rome"}, "candidate": {"paris"}}

    bonuses = score(entities_of, rarity_of, links=[("rome", "paris")])

    assert bonuses["candidate"] == pytest.approx(INDIRECT_BONUS * 0.8)


def test_no_shared_or_linked_entity_means_no_bonus():
    bonuses = score({"seed": {"rome"}, "candidate": {"pune"}}, {"rome": 0.9, "pune": 0.9})

    assert bonuses == {}
