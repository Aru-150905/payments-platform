# ADR 0013 — Spending limits: checked before the ledger, opt-in, no new invariant

**Status:** accepted · **Date:** 2026-09

## Context

Overspending protection (bank apps, corporate cards, parental-control apps
like Greenlight) is: an account declares a cap, and a payment that would
exceed it is rejected — the smallest of the four features added this
session, but it touches the payment authorization path directly, which is
exactly the kind of change CLAUDE.md says to be deliberate about.

## Decision 1: checked in `create_and_authorize()`, before anything is added to the session

`limits.check_limit()` runs in `app/services/payments.py` *before* the
`Payment` row is even constructed — not after, not inside `ledger.post()`.
A rejected payment here costs nothing: no row written, no account locked,
nothing to roll back. This mirrors the existing pattern one line above it
in the same function (the idempotency check) and the one already used at
the API boundary in `app/api/routes.py`'s `PaymentIn` validator (rejecting
`payer == payee` before the request reaches the database at all) — reject
as early as the information to reject is available, every time, rather than
only sometimes.

**Rejected alternative:** check the limit inside `ledger.post()`, alongside
`InsufficientFunds`. This was rejected because a spending limit is not a
ledger concept — it has nothing to do with an account's actual balance or
double-entry correctness, and folding it into the one function CLAUDE.md's
invariants most tightly constrain would blur "the ledger enforces money is
never created or destroyed" with "a business rule says don't spend past
this number," two different kinds of rule that happen to both currently
reject a payment.

## Decision 2: no row means no limit — not a limit of zero, not a sentinel

`AccountLimit` only exists for an account that has at least one cap
configured (`ck_account_limits_at_least_one`); `daily_limit_minor` and
`monthly_limit_minor` are nullable rather than defaulting to `0` or `-1`.
`would_exceed()` treats `limit=None` as "never exceeds" — a pure, one-line
function precisely because this is the rule most worth getting right and
easiest to get quietly wrong (an `if limit:` instead of `if limit is
not None:` would treat a real, deliberately-configured `0` limit as "no
limit," which is backwards). `set_limit()` treats "both fields None" as
"remove the row," not "write a row the CHECK constraint would reject
anyway" — the API for clearing a limit is the same shape as the API for
setting one, not a separate DELETE endpoint.

## Decision 3: AUTHORIZED counts toward the limit, not just CAPTURED

`_spent_since()` sums payments in either `AUTHORIZED` or `CAPTURED` status.
**Rejected alternative:** count only `CAPTURED` payments, on the reasoning
that an authorization might still be voided. Rejected because an
authorization already reserves the funds — the payer's clearing-account
posting happens at authorize time (`payments.py`'s own docstring: "funds
reserved, payee cannot spend") — so from a spend-limit's perspective the
commitment already happened. Counting only captures would let someone
authorize five payments against a daily cap, all sitting uncaptured, and
still authorize a sixth the cap was supposed to prevent.

## Consequences

- No invariant in CLAUDE.md's list changes. This is an additional rejection
  path in front of the ledger, not a change to what the ledger accepts,
  how idempotency works, or how events are published — the same category of
  addition ADR 0010's fraud consumer is (a new check with its own clear
  on/off boundary), which is why this ships without a "changed invariant"
  writeup the way ADR 0008's Decision 4 needed one.
- A subscription charge (ADR 0011) that fails a spend cap is treated
  identically to one that fails on `InsufficientFunds` — both count as "this
  cycle failed," both count toward `subscription_max_failures`, because a
  payer over their own configured limit and a payer without enough balance
  are the same customer experience from the subscription's point of view.
- `GET /accounts/{id}/limit` always computes spent-today/spent-this-month,
  even for an account with no limit row — the frontend can show "how much
  has this account spent" as a fact on its own, not only as a fraction of a
  cap that may not exist.
