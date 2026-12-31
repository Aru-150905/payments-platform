# ADR 0012 — Bill splitting: no ledger entry for the debt, and a free heuristic instead of a paid LLM

**Status:** accepted · **Date:** 2026-09

## Context

Bill splitting (the Splitwise/Venmo problem) is: one person already paid for
something outside this system, and N other people owe them a share of it.
Two design questions decide the whole feature: what a "debt" actually *is*
in a double-entry ledger, and how a free-text description ("Alice had pizza,
Bob had salad") gets turned into a split.

## Decision 1: a BillShare is data until it's settled — never a ledger entry for the unsettled debt

**Rejected alternative:** post a ledger transaction at split-creation time —
e.g. debit a `receivable` account for the payer and credit a `payable`
account for each ower, so "who owes what" is visible in the ledger
immediately. This was considered and rejected: nothing in this system moved
money when the split was recorded. The payer's cash left their pocket at a
restaurant this system has no visibility into; no account here changed
what it can actually spend. Posting a ledger transaction for a movement
that didn't happen *in this system* would describe something false — the
same objection CLAUDE.md's ledger invariants exist to prevent for real
money movements, applied here to a movement that was never real in the
first place.

Instead: `BillSplit` and `BillShare` (`app/db/models.py`) are ordinary rows
— bookkeeping, not ledger state. A share only becomes a real, ledger-visible
movement when `bill_splits.settle_share()` runs, and settling is *exactly*
an ordinary `Payment`: same idempotency machinery, same authorize+capture
path, same ledger invariants as any other payment in this system. A
BillShare never posts to the ledger on its own; it only ever points at the
Payment that did (`settled_payment_id`). This means bill splitting adds
**zero** new ledger semantics — it is entirely a thin bookkeeping layer on
top of payments that already existed.

**Consequence:** `bill_splits.create_bill_split()` enforces its own
"postings sum to zero"-shaped rule — shares must sum to exactly
`total_minor`, checked in the service layer rather than left to produce a
split where the pieces silently don't add up to the whole. This is the same
discipline `ledger.validate_postings()` applies to money, applied here to
who-owes-what instead, on purpose: consistency-checking a total is a habit
worth repeating everywhere a "the parts must equal the whole" invariant
shows up, not just where the ledger itself enforces it.

## Decision 2: a free rule-based parser, not a call to a real LLM

The feature this was built to support — "listen to what people say about
who ate what and suggest a split" — is a natural fit for an LLM: a hosted
model would parse "Alice and Bob shared the pizza, Carol just had a drink"
far more reliably than regex ever will. This was rejected anyway, for the
same reason ADR 0001 chose free, self-hosted Kafka over anything requiring
a subscription: this project has no budget for a paid API, and adding one
here would mean asking for real per-call cost and an API key for a feature
whose entire point is a nice-to-have suggestion, not a system the rest of
the app depends on.

`app/services/bill_split_ai.py` is instead regex/keyword heuristics:
sentence-ish clauses, name matching against the participant roster, numbers
in a clause attributed to whichever named people appear in it, split evenly
when more than one name shares a clause. It always returns something usable
— falling back to an even split across everyone when it can't parse
anything with confidence — because the honest framing is "best-effort
assistant," not "parser you must trust." Nothing about `bill_split_routes.
create_bill_split()` requires going through the suggestion endpoint at all;
a caller can send whatever shares it wants, edited by hand or generated any
other way. The AI is advisory, never authoritative — the one design property
that makes shipping a heuristic instead of a real model defensible: users
see the shares before anything is created and can always override them (the
frontend renders the suggestion into editable fields, not read-only labels).

**What "what to do with the remaining budget" turned into:** when the
described items don't add up to the stated total, the difference (tax, tip,
or something the description just didn't mention) is folded evenly across
*every* participant by default, with a note explaining that and naming the
alternatives (give it all to the payer, split the rest by hand) a person can
apply themselves by editing the pre-filled amounts. Automating a firm
opinion about tax/tip allocation was rejected — there is no universally
correct answer, so the system picks the least-surprising default and gets
out of the way.

## Consequences

- The parser is a known-limited heuristic: "Alice and Bob shared the pizza"
  parses correctly (both names in one clause); "split it however you want"
  does not (falls back to even, correctly, per its own test). This ceiling
  is accepted, not hidden — `suggest_split()`'s `note` field always says
  which happened.
- No new dependency was added (CLAUDE.md: "do not add a dependency without
  saying why the standard library... is insufficient") — `re` from the
  standard library is enough for this scope.
- Settling a share can fail exactly like any other payment can —
  `InsufficientFunds` (ADR-less, `ledger.py`) or `SpendingLimitExceeded`
  (ADR 0013) — and `bill_split_routes.py` maps both to the same 422 a direct
  payment attempt would get, because settling a share *is* a direct payment
  attempt in every way that matters.
