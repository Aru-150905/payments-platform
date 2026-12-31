from app.services.bill_split_ai import Participant, equal_split, parse_voice_split, suggest_split

ALICE = Participant(account_id="a1", name="Alice")
BOB = Participant(account_id="b2", name="Bob")
CAROL = Participant(account_id="c3", name="Carol")
ME = Participant(account_id="me0", name="You")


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


# --------------------------------------------------------------------------
# parse_voice_split
# --------------------------------------------------------------------------

def test_i_paid_resolves_payer_to_the_speaker():
    result = parse_voice_split("I paid 500 for dinner with Alice and Bob", ME, [ALICE, BOB])
    assert result.payer == ME
    assert result.total_minor == 50_000
    assert {p.account_id for p in result.participants} == {"a1", "b2"}


def test_named_payer_resolves_against_contacts():
    result = parse_voice_split("Alice paid 300 for the cab with Bob", ME, [ALICE, BOB])
    assert result.payer == ALICE
    # Bob is a participant; Alice (the payer) is not duplicated into participants.
    assert {p.account_id for p in result.participants} == {"b2"}


def test_payer_not_duplicated_into_participants_when_speaker_pays():
    result = parse_voice_split("I paid 500 with Alice", ME, [ALICE])
    assert result.payer == ME
    assert [p.account_id for p in result.participants] == ["a1"]


def test_unrecognized_payer_name_is_reported_not_guessed():
    result = parse_voice_split("Zara paid 500 with Alice", ME, [ALICE])
    assert result.payer is None
    assert "zara" in result.note.lower()


def test_missing_amount_is_reported_not_guessed():
    result = parse_voice_split("I paid for dinner with Alice", ME, [ALICE])
    assert result.total_minor is None
    assert "amount" in result.note.lower()


def test_no_names_mentioned_still_returns_payer_and_total():
    result = parse_voice_split("I paid 500 for coffee", ME, [ALICE, BOB])
    assert result.payer == ME
    assert result.total_minor == 50_000
    assert result.participants == []


def test_never_raises_on_a_nonsense_utterance():
    result = parse_voice_split("umm hello", ME, [ALICE])
    assert result.payer is None
    assert result.total_minor is None
    assert result.participants == []


def test_filler_word_between_subject_and_paid_still_resolves_speaker():
    # Without special-casing this, "already" (not "I") gets captured as the
    # payer's name and fails contact lookup — see _PAID_PATTERNS' comment.
    result = parse_voice_split("I already paid 500 for dinner with Alice", ME, [ALICE])
    assert result.payer == ME
    assert result.total_minor == 50_000


def test_filler_word_between_named_payer_and_paid_still_resolves():
    result = parse_voice_split("Alice actually paid 300 for the cab with Bob", ME, [ALICE, BOB])
    assert result.payer == ALICE
    assert {p.account_id for p in result.participants} == {"b2"}


def test_passive_voice_paid_by_resolves_named_payer():
    result = parse_voice_split("It was paid by Alice for the cab with Bob", ME, [ALICE, BOB])
    assert result.payer == ALICE


def test_passive_voice_paid_by_me_resolves_speaker():
    result = parse_voice_split("It was paid by me for dinner with Alice", ME, [ALICE])
    assert result.payer == ME


def test_explicit_total_keyword_overrides_first_number():
    # 500 and 200 are itemized amounts said before the real total (700) —
    # the first-number-found heuristic alone would wrongly draft 500.
    result = parse_voice_split(
        "I paid 500 for pizza and 200 for drinks with Alice and Bob, total 700",
        ME, [ALICE, BOB],
    )
    assert result.total_minor == 70_000


def test_no_total_keyword_falls_back_to_first_number():
    result = parse_voice_split("I paid 500 for dinner with Alice", ME, [ALICE])
    assert result.total_minor == 50_000


def test_currency_symbol_and_thousands_comma_are_parsed():
    result = parse_voice_split("I paid $1,200.50 for dinner with Alice", ME, [ALICE])
    assert result.total_minor == 120_050
