"""
Rule-based bill-split suggestions. See docs/adr/0012-bill-splitting.md
Decision 2 for why this is regex/keyword heuristics and not a call to a real
LLM: a hosted model would parse "Alice and Bob shared the pizza" far more
reliably, but it's a paid external dependency this project has no budget
for (and no ANTHROPIC_API_KEY to configure even if it did) — see ADR 0001's
same free-vs-paid reasoning applied to Kafka, now applied here. This is
therefore a best-effort assistant, not a parser: it always returns SOME
usable split (falling back to even when it can't parse anything with
confidence), and it never blocks bill_split_routes.create_bill_split() from
accepting whatever shares the caller actually sends — a suggestion, not a
requirement.

Nothing here touches the database or the ledger; every function is a pure
transformation from text + numbers to a proposed split, for the same
testability reason as app/services/ledger.py's validate_postings() and
app/services/fraud.py's score_*() functions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_NUMBER = re.compile(r"[$₹]?\s?\d[\d,]*(?:\.\d{1,2})?")


def _to_minor(raw: str) -> int:
    """
    Turn one _NUMBER match ("$1,200.50", "₹500", "300") into minor units.
    Stripping the currency symbol and thousands commas here (rather than in
    _NUMBER itself) keeps the regex responsible only for finding numbers,
    not for parsing them — the typed-text fallback (frontend/app.js) is the
    reason this needs to tolerate "$"/"₹"/"," at all, since spoken amounts
    transcribe as plain digits but typed ones don't.
    """
    cleaned = raw.replace(",", "").replace("$", "").replace("₹", "").strip()
    return round(float(cleaned) * 100)


# "total 700" or "total of/was/is/came to 700" (said before or after the
# itemized amounts) — see parse_voice_split's use of these below.
_TOTAL_WITH_NUMBER = re.compile(
    rf"\btotal(?:\s+(?:of|was|is|came\s+to))?\s+({_NUMBER.pattern})", re.IGNORECASE
)
_NUMBER_WITH_TOTAL = re.compile(rf"({_NUMBER.pattern})\s+total\b", re.IGNORECASE)


@dataclass(frozen=True)
class Participant:
    account_id: str
    # What the free-text description calls this person — not necessarily
    # the account's owner_id, since a real conversation says "Alice," not a
    # UUID or a database key.
    name: str


@dataclass(frozen=True)
class ParsedVoiceSplit:
    """
    What one spoken (or typed) sentence like "I paid 500 for dinner with
    Alice and Bob" resolves to, BEFORE suggest_split() decides who owes what
    within it. Two separate parsing jobs on purpose: this one answers "who's
    even in this split, and what's the total," the existing suggest_split()
    answers "given that total and those people, who owes how much" — the
    same "amount ≠ who owes what" division ADR 0012 already draws between a
    BillSplit's total and its shares.
    """
    payer: Participant | None
    total_minor: int | None
    participants: list[Participant]  # excludes the payer; see parse_voice_split's note
    note: str


# "<name> paid" or "I paid" — the ONE piece of structure this parser insists
# on, because everything else (who else is in it, the total) can fall back
# to "ask the user to fix it in the review step" but the payer can't: every
# BillSplit needs exactly one, and guessing wrong here means creating a
# split against the wrong person's money, which is not the kind of mistake
# a "suggestion, not a requirement" review step should be relied on to catch
# after the fact.
#
# Three shapes, tried in this order:
#   1. "I already paid" / "Alice actually paid" — a filler adverb between
#      the subject and "paid". Checked FIRST and separately, because the
#      plain pattern below (#3) would otherwise greedily capture the filler
#      word itself as the payer's name (group(1) = "already") instead of
#      "I" — a real mis-parse, not a hypothetical one, since people say
#      "already"/"just" before "paid" constantly and this is a voice
#      feature.
#   2. "paid by Alice" / "paid by me" — passive voice, common in speech
#      ("it was paid by Alice") even though nothing before "paid" names the
#      subject.
#   3. "Alice paid" / "I paid" — the plain adjacent case, checked last since
#      it's the most permissive and would shadow #1 above if tried first.
_FILLER_WORD = (
    r"(?:already|just|actually|also|personally|initially|finally|really|"
    r"definitely|totally)"
)
_PAID_PATTERNS = [
    re.compile(rf"\b(i|[a-z]+)\s+{_FILLER_WORD}\s+paid\b", re.IGNORECASE),
    re.compile(r"\bpaid\s+by\s+(me|[a-z]+)\b", re.IGNORECASE),
    re.compile(r"\b(i|[a-z]+)\s+paid\b", re.IGNORECASE),
]


def parse_voice_split(
    utterance: str, speaker: Participant, contacts: list[Participant]
) -> ParsedVoiceSplit:
    """
    `speaker` is whoever the UI has selected as "me" — this system has no
    login (ADR 0007 Decision 4), so "I paid" can't resolve itself the way it
    would in an app with a signed-in user; the caller supplies who "I" means.
    `contacts` is the searchable roster (typically: everyone the speaker has
    split with before, plus anyone matched by the name search — see
    app/api/routes.py's account search endpoint) the utterance's OTHER names
    get matched against.

    Never raises: an utterance that doesn't parse cleanly returns whatever
    it could figure out (possibly `payer=None`, `total_minor=None`, an empty
    `participants` list) with a `note` explaining what's missing, so the
    frontend can show a draft for the user to fix rather than a dead end —
    same philosophy as suggest_split()'s equal_fallback.
    """
    notes: list[str] = []

    payer: Participant | None = None
    who: str | None = None
    for pattern in _PAID_PATTERNS:
        match = pattern.search(utterance)
        if match:
            who = match.group(1).lower()
            break
    if who is not None:
        if who in ("i", "me"):
            payer = speaker
        else:
            payer = next((c for c in contacts if c.name.lower() == who), None)
            if payer is None:
                notes.append(
                    f'heard "{who} paid" but no contact named "{who}" is in your search results'
                )
    else:
        notes.append('couldn\'t find who paid (try starting with "I paid..." or "<name> paid...")')

    # A number next to the word "total" beats the first number in the
    # utterance — "I paid 500 for pizza and 200 for drinks with Alice and
    # Bob, total 700" should draft 700, not 500, when the speaker states
    # itemized amounts before the total. Falls back to "first number found"
    # (the common single-amount case) when no such keyword is present.
    total_match = _TOTAL_WITH_NUMBER.search(utterance) or _NUMBER_WITH_TOTAL.search(utterance)
    if total_match:
        total_minor = _to_minor(total_match.group(1))
    else:
        numbers = _NUMBER.findall(utterance)
        total_minor = _to_minor(numbers[0]) if numbers else None
    if total_minor is None:
        notes.append("couldn't find an amount")

    # Everyone from `contacts` whose name is actually said in the utterance,
    # payer excluded — "I paid 500 for dinner with Alice and Bob" should
    # produce participants [Alice, Bob], not [speaker, Alice, Bob], since
    # the payer's own share is a normal part of suggest_split()'s equal
    # split, not something named twice.
    payer_account_id = payer.account_id if payer else None
    participants = [
        c for c in contacts
        if c.account_id != payer_account_id
        and re.search(rf"\b{re.escape(c.name.lower())}\b", utterance.lower())
    ]
    if not participants:
        notes.append("didn't catch who else was in the split — add people below")

    note = "; ".join(notes) if notes else "Parsed from speech — review before creating."
    return ParsedVoiceSplit(
        payer=payer, total_minor=total_minor, participants=participants, note=note
    )


@dataclass(frozen=True)
class SplitSuggestion:
    # account_id -> minor units. Always sums to exactly total_minor —
    # nothing downstream should have to re-normalize a rounding error out of
    # a suggestion before using it.
    shares: dict[str, int]
    # How much of total_minor this suggestion could not attribute to anyone
    # from the text alone, BEFORE it got folded evenly into `shares` below —
    # surfaced so the UI can show "₹40 unaccounted for (tax/tip?), split
    # evenly — edit shares below if you'd rather handle it another way."
    unallocated_minor: int
    method: str  # "parsed" | "equal_fallback"
    note: str


def equal_split(total_minor: int, participant_ids: list[str]) -> dict[str, int]:
    """
    Divide total_minor across N people with no floats and no lost paise: base
    share for everyone, then the remainder (always < N) goes one-each to the
    first `remainder` participants in the given order. Deterministic, and the
    sum is exactly total_minor by construction rather than by coincidence.
    """
    n = len(participant_ids)
    if n == 0:
        return {}
    base, remainder = divmod(total_minor, n)
    return {
        pid: base + (1 if i < remainder else 0)
        for i, pid in enumerate(participant_ids)
    }


def _clauses(description: str) -> list[str]:
    # Split on sentence-ish boundaries. "and" is deliberately NOT a
    # separator — "Alice and Bob shared the pizza" must stay one clause so
    # both names attach to the same item, which is the one case an
    # AND-based split would break.
    parts = re.split(r"[.\n;]+", description)
    return [p.strip() for p in parts if p.strip()]


def _names_in_clause(clause: str, participants: list[Participant]) -> list[Participant]:
    lower = clause.lower()
    found = []
    for p in participants:
        # \b...\b so "Al" in the roster doesn't match inside "Alice" in the
        # text, or vice versa.
        if re.search(rf"\b{re.escape(p.name.lower())}\b", lower):
            found.append(p)
    return found


def _clause_amount_minor(clause: str) -> int | None:
    numbers = _NUMBER.findall(clause)
    if not numbers:
        return None
    # Amounts in the description are major units ("pizza 400" = ₹400), same
    # convention a human would type in conversation — converted to minor
    # units here so everything past this function is BIGINT paise, per
    # CLAUDE.md's money rule.
    return sum(_to_minor(n) for n in numbers)


def suggest_split(
    description: str, total_minor: int, participants: list[Participant]
) -> SplitSuggestion:
    if not participants:
        return SplitSuggestion(shares={}, unallocated_minor=total_minor,
                                method="equal_fallback", note="No participants given.")

    attributed: dict[str, int] = {p.account_id: 0 for p in participants}
    matched_anything = False

    for clause in _clauses(description):
        names = _names_in_clause(clause, participants)
        amount = _clause_amount_minor(clause)
        if not names or amount is None:
            continue
        matched_anything = True
        share = equal_split(amount, [p.account_id for p in names])
        for account_id, minor in share.items():
            attributed[account_id] += minor

    if not matched_anything:
        shares = equal_split(total_minor, [p.account_id for p in participants])
        return SplitSuggestion(
            shares=shares, unallocated_minor=total_minor, method="equal_fallback",
            note=(
                "Couldn't confidently tell who had what from that description, "
                "so this is an even split across everyone — edit the amounts "
                "below if that's not right."
            ),
        )

    attributed_total = sum(attributed.values())
    unallocated = total_minor - attributed_total

    if unallocated > 0:
        # Leftover — tax, tip, a delivery fee, or just something the
        # description didn't mention. Default: spread it evenly across
        # EVERYONE (not just the people who were named), the same way a
        # restaurant bill's tax applies to the whole table regardless of who
        # ordered what. Alternatives worth doing by hand instead: folding it
        # entirely onto the payer's own share ("my treat, covers the tip"),
        # or leaving it unassigned and splitting the rest manually — both
        # are one edit away in the UI, which is why this stays a default,
        # not a rule.
        extra = equal_split(unallocated, [p.account_id for p in participants])
        for account_id, minor in extra.items():
            attributed[account_id] += minor
        note = (
            f"₹{unallocated / 100:.2f} in the total wasn't attributed to anyone "
            "specific (tax, tip, or just not mentioned) — split evenly across "
            "everyone. Give it all to one person's share instead, or split the "
            "rest by hand, by editing the amounts below."
        )
    elif unallocated < 0:
        # The named items summed to MORE than the stated total — likely a
        # typo somewhere. Scale every attributed share down proportionally
        # so the suggestion still sums to exactly total_minor (equal_split's
        # remainder trick handles the last-paise rounding), rather than
        # silently returning a total that doesn't match what was billed.
        scale = total_minor / attributed_total if attributed_total else 0
        scaled = {aid: round(minor * scale) for aid, minor in attributed.items()}
        drift = total_minor - sum(scaled.values())
        # Whatever the rounding above is still off by (at most a few paise)
        # goes to whoever already has the largest share, not spread around —
        # nobody notices one paise, and it keeps the fix to one line instead
        # of another remainder-distribution pass.
        if drift and scaled:
            biggest = max(scaled, key=lambda k: scaled[k])
            scaled[biggest] += drift
        attributed = scaled
        note = (
            f"The items you described add up to ₹{attributed_total / 100:.2f}, "
            f"which is more than the ₹{total_minor / 100:.2f} total — scaled "
            "everyone's share down proportionally so it still adds up. Double "
            "check the description or the total."
        )
    else:
        note = "Split based on who was mentioned with which item."

    return SplitSuggestion(
        shares=attributed, unallocated_minor=max(unallocated, 0),
        method="parsed", note=note,
    )
