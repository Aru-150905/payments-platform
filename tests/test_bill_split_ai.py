from app.services.bill_split_ai import Participant, equal_split, suggest_split

ALICE = Participant(account_id="a1", name="Alice")
BOB = Participant(account_id="b2", name="Bob")
CAROL = Participant(account_id="c3", name="Carol")


def test_equal_split_distributes_remainder_deterministically():
    shares = equal_split(1000, ["a1", "b2", "c3"])
    assert sum(shares.values()) == 1000
    # 1000 / 3 = 333 remainder 1 -> first participant gets the extra paisa.
    assert shares == {"a1": 334, "b2": 333, "c3": 333}


def test_equal_split_empty_participants():
    assert equal_split(1000, []) == {}


def test_parses_simple_per_person_items():
    description = "Alice had pizza 400. Bob had salad 300."
    result = suggest_split(description, total_minor=70_000, participants=[ALICE, BOB])
    assert result.method == "parsed"
    assert result.shares["a1"] == 40_000
    assert result.shares["b2"] == 30_000
    assert sum(result.shares.values()) == 70_000


def test_shared_item_splits_evenly_between_named_people():
    description = "Carol and Alice shared dessert 200."
    result = suggest_split(description, total_minor=20_000, participants=[ALICE, CAROL])
    assert result.shares["a1"] == result.shares["c3"] == 10_000


def test_unallocated_remainder_distributed_evenly_across_everyone():
    # Items sum to 700, but the stated total is 1000 (₹3 unaccounted for —
    # tax/tip), split across all three participants.
    description = "Alice had pizza 400. Bob had salad 300."
    result = suggest_split(
        description, total_minor=100_000,
        participants=[ALICE, BOB, CAROL],
    )
    assert result.unallocated_minor == 30_000
    assert sum(result.shares.values()) == 100_000
    # Carol wasn't named at all, but still gets a third of the leftover.
    assert result.shares["c3"] == 10_000


def test_overshoot_scales_shares_down_to_match_total():
    # Items sum to 1000 but the stated total is only 800 — a typo somewhere.
    description = "Alice had pizza 1000."
    result = suggest_split(description, total_minor=80_000, participants=[ALICE])
    assert sum(result.shares.values()) == 80_000
    assert result.shares["a1"] == 80_000


def test_unparseable_description_falls_back_to_equal_split():
    result = suggest_split("just split it however", total_minor=90_000,
                            participants=[ALICE, BOB, CAROL])
    assert result.method == "equal_fallback"
    assert sum(result.shares.values()) == 90_000
    assert result.shares["a1"] == result.shares["b2"] == result.shares["c3"] == 30_000


def test_empty_description_falls_back_to_equal_split():
    result = suggest_split("", total_minor=1000, participants=[ALICE, BOB])
    assert result.method == "equal_fallback"
    assert sum(result.shares.values()) == 1000
