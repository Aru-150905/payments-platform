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

_NUMBER = re.compile(r"\d+(?:\.\d{1,2})?")


@dataclass(frozen=True)
class Participant:
    account_id: str
    # What the free-text description calls this person — not necessarily
    # the account's owner_id, since a real conversation says "Alice," not a
    # UUID or a database key.
    name: str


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
    return round(sum(float(n) for n in numbers) * 100)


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
