# ADR 0014 — Groups, contacts, voice input, and smart settlement (Splitwise parity)

**Status:** accepted · **Date:** 2026-09

## Context

Three asks, all aimed at making bill splitting behave like Splitwise: named
groups of people who repeatedly split expenses together, finding those
people by name instead of by pasting an account id, a voice-driven way to
create a split instead of typing one, and "smart balancing" — collapsing a
chain of debts (x owes y, y owes z) into the minimum number of real
transfers. Four separate decisions, each with a real alternative that was
considered and rejected.

## Decision 1: an account IS this system's only concept of "contact" — no new user/auth model

**Rejected alternative:** a proper `User`/`Contact` model with names,
profiles, maybe login, that a `SplitGroup` references instead of an
`Account`. This is what Splitwise itself actually has.

Rejected because this platform made a deliberate, documented choice already
(ADR 0007 Decision 4) to have exactly one identity concept — the API key —
and no per-caller identity at all. Every existing write path (payments,
subscriptions, trading, the original bill-splitting feature) identifies a
"person" as whichever `Account` they're transacting through; there is no
second, richer notion of a person anywhere in this codebase to attach a
group membership or a contact search to. Introducing one here — even a
lightweight one — would mean answering questions this system has no
mechanism for: how does a `Contact` relate to the `Account`(s) it can pay
from, what happens when they drift out of sync, which one does a group
membership actually mean. None of those questions have good answers today,
because nothing else in the platform needs them answered.

Instead: `SplitGroupMember.account_id` is a foreign key straight to
`accounts.id`, and "search contacts by name" (`GET /accounts?q=`) is a
case-insensitive substring search on `accounts.owner_id` — the same field
every other part of this console already displays as the human-readable
name for an account. No new table for identity, no new column for "display
name," no login flow. A group is a named list of accounts, full stop.

**Consequence:** two accounts belonging to the same real person (say,
`alice-wallet` and `alice-savings`, if that pattern ever existed here) would
show up as two different "contacts" with no way to merge them. Accepted —
this system doesn't model "a person" anywhere else either, so groups
staying consistent with that is more honest than pretending otherwise for
one feature.

## Decision 2: voice input transcribes in the browser and pre-fills the EXISTING split form — it never creates anything itself

**Rejected alternative:** a separate voice-to-split creation endpoint and
UI flow, independent of the existing "New split" form.

Rejected for the same reason ADR 0012 keeps the AI-suggestion endpoint
(`POST /bill-splits/suggest`) fully separate from, and non-authoritative
over, `POST /bill-splits` itself: a second creation path is a second thing
to keep correct, tested, and in sync with the first, for a feature whose
entire value is convenience, not a new capability. `app/services/
bill_split_ai.py::parse_voice_split()` extracts a payer/total/participant
DRAFT from a transcript and nothing more — the frontend drops that draft
into the same payer/total/participants/description fields the typed flow
already uses, so `POST /bill-splits`, the review-before-submit share
editor, and every existing test around them apply unchanged. Voice is an
alternate way to FILL a form, not an alternate way to create a split.

**Rejected alternative (parsing engine):** a real LLM. Same call as ADR
0012 Decision 2, same reasoning restated for a new surface: no budget for a
paid API, and this is a best-effort convenience layer, not something the
rest of the app depends on being right. The one place this parser refuses
to guess rather than degrade gracefully is the payer — see
`parse_voice_split()`'s docstring for why that's the one field worth being
strict about (every other field just shows the user a note and an empty box
to fill in by hand; a WRONG payer would create a split against the wrong
person's money before anyone reviews it).

**Consequence:** speech-to-text itself (the Web Speech API,
`webkitSpeechRecognition`) is Chrome-only and requires no API key — the
frontend feature-detects it and disables the mic button with an explanation
everywhere else, rather than pretending to support browsers it doesn't.

## Decision 3: debt simplification is greedy (largest debtor ↔ largest creditor), not an exhaustive search for the true minimum

**Rejected alternative:** compute the actual minimum-possible number of
transfers. Finding it in general is equivalent to a minimum-cardinality
exact-cover-style problem — NP-hard — because the "obviously" minimum
transfer set isn't always the greedy one once more than a handful of people
are involved.

Rejected because greedy is polynomial (`O(n log n)` with two heaps —
`app/domain/settlement.py::simplify_debts()`), trivially explainable, and
provably bounds the result to at most `n - 1` transfers for `n` people with
a nonzero balance — the one property that actually matters for "did this
reduce the transaction count," which it always does relative to the raw
per-split debts. Splitwise itself is understood to use the same
largest-vs-largest greedy approach for the same tradeoff.

**Consequence:** a pathological input exists where greedy uses one more
transfer than a theoretical optimum would. Accepted, undemonstrated to
matter in practice, and cheap to revisit later behind the same pure-function
boundary if it ever does.

## Decision 4: a paid settlement transfer is recorded as its own fact (`GroupSettlement`), not reconciled back onto individual `BillShare` rows

**Rejected alternative (found necessary the hard way, not designed in
up front):** when a smart-settlement transfer is paid, mark the underlying
`BillShare` row(s) it settles as `SETTLED`, the same way `bill_splits.
settle_share()` already does for a single, un-netted share.

This was the first implementation, and it shipped a real bug, caught by
manually clicking "Settle" in the browser during this feature's own review:
a simplified transfer routinely nets obligations across MULTIPLE splits and
MULTIPLE other people (that's the entire point of simplifying), so one
transfer can't be pointed at one `BillShare.settled_payment_id` — the
relationship is N:M, not 1:1. Paying the transfer without updating anything
else meant the very next balance calculation re-derived the identical
"still owed" number from the same still-`OWED` shares, as if the payment
had never happened.

Instead: `GroupSettlement` (`app/db/models.py`) records
`(group_id, payment_id, debtor_account_id, creditor_account_id,
amount_minor)` as its own row, and `split_groups.group_net_balances()`
computes the raw balance from `BillShare` rows exactly as before, then
nets every recorded `GroupSettlement` against it — mathematically the same
operation `simplify_debts()` already does to produce a `Transfer` in the
first place, just applied in reverse to cancel one out. The underlying
`BillShare` rows are never touched or marked settled by this path at all;
they stay exactly as informative history of the original splits.

**Consequence:** `POST /groups/{id}/settle` is the one place a transfer
actually gets paid — it authorizes and captures an ordinary `Payment` AND
writes the `GroupSettlement` row in the same transaction, so the two can
never exist independently. A retry with the same key returns the original
settlement; a key that belongs to any other payment is refused with a 409.

## Decision 5: a debt is paid at most once, and a group that starts settling up finishes there

A group debt can be paid from two places: its individual share, or the
group's settle-up plan. The first version checked neither against the other,
nor against what was owed, so paying in both places, or clicking twice,
charged the debtor twice.

- **A transfer can't exceed what is owed.** `settle_transfer()` recomputes the
  balances under a row lock on the group and refuses anything larger than the
  payer owes or the payee is owed.
- **Shares close once the group starts settling.** After the first transfer,
  `settle_share()` returns 409 for that group's shares, and the console points
  to the Groups tab instead.
- **All accounts are locked up front.** `create_and_authorize()` locks payer,
  payee and clearing in one fixed order. Before, two members paying each other
  at the same moment could deadlock.

**Rejected alternative:** working out which shares a transfer covered and
closing only those. Decision 4 is the reason: the mapping is N:M, so any
answer would be a guess about whose debt was paid.

**Consequence:** once a group has made a transfer, someone who wants to pay
one particular bill has to follow the group's plan instead.

`tests/integration/test_settlement_safety.py` has one test per bug.
`test_settlement_stress.py` runs seeded random groups with share payments,
transfers, double clicks and retries all at once, and checks the result
against an independent model of who owes what.

## Consequences (overall)

- Multi-currency groups are NOT correctly netted — `group_net_balances()`
  sums minor units across whatever currencies happen to be present without
  grouping by currency, the same simplification `ledger.py` had before ADR
  0008 Decision 4 generalized it for trading. Every split created through
  this console defaults to INR and nothing exercises a mixed-currency
  group today; listed in the README's "Known gaps" table rather than fixed
  speculatively.
- No dependency was added for voice or parsing — the Web Speech API is a
  browser platform feature, not a library, and the parser is `re` from the
  standard library, same as ADR 0012 Decision 2.
