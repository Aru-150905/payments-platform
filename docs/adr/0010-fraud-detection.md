# ADR 0010 — Fraud scoring as a decoupled consumer, not an inline check

**Status:** accepted · **Date:** 2026-09

## Context

Every real payment app (PayPal, Venmo, Stripe) spends real engineering effort
on one problem this project had never touched: catching suspicious payments.
This milestone adds that, at a scope that fits a portfolio project — three
rule-based checks, not a fraud ML pipeline — but the *architecture* decision
underneath it is the part worth writing down, because there was a real
alternative and picking wrong would have quietly reintroduced the exact
coupling the outbox (ADR 0002) exists to avoid.

## Decision 1: scoring happens off the event stream, after authorization, never inline

The obvious-looking approach is to call `fraud.evaluate_payment()` directly
inside `payments.create_and_authorize()`, before the ledger is touched —
symmetric with how `limits.check_limit()` works (ADR 0013). This was
rejected. The two checks are not the same shape of problem:

- A spending limit is a **fact you already have** (a configured cap, a sum
  over existing rows) that either permits or forbids the request right now.
  It belongs on the request path because the request path is the only place
  that can prevent the payment.
- Fraud scoring is a **pattern over payments that may not exist yet at the
  moment this one is authorized** — velocity counts payments that arrive in
  the same window, some of which could be concurrent requests still in
  flight. Scoring it synchronously would mean either accepting a stale,
  possibly-wrong count, or adding locking/coordination across payer accounts
  purely to make a heuristic slightly more accurate — real latency and real
  lock contention, spent on a rule that is a best-effort signal, not a
  correctness requirement.

So `app/events/fraud_consumer.py` is a fourth long-lived process, its own
consumer group (`payments-fraud-v1`) on the existing `payments.payment.v1`
topic, reacting to `payment.authorized` exactly the way
`app/events/consumer.py`'s read-model projection reacts to every payment
event. The payment has already been authorized and returned to the caller
by the time scoring happens — this can never add latency to a payment
request, and a fraud consumer outage degrades to "review queue stops
filling," never "payments stop working." That degradation story is the same
one ADR 0002's outbox gives Kafka outages generally, extended to a new
consumer instead of re-litigated for it.

**Cost of this choice:** a payment can be captured before it's ever scored
— the consumer might be seconds behind. This is accepted because the
consequence of a flag is `block()` (a void, see Decision 2), and voiding a
captured payment is a real refund, not a no-op — the system already has to
tolerate "flag arrives after the money moved" for a captured payment,
whether scoring is inline or not, because a human reviewer approving/
blocking a flag is *itself* asynchronous with respect to authorization. Inline
scoring would only have closed the gap between "authorized" and "flagged,"
not the much larger gap between "flagged" and "a human looks at it."

## Decision 2: a flag is a hold for review, never an automatic block

`FlaggedPayment.status` starts `PENDING` and a human resolves it to
`APPROVED` (no ledger effect) or `BLOCKED` (calls `payments.void()` — the
exact same reversal any other authorized payment gets). There is no code
path where a rule firing changes a payment's status by itself.

**Rejected alternative:** auto-void on any rule firing. This is the wrong
default for a rule-based (not ML-scored) system: `score_velocity()` and
`score_rapid_void()` are threshold checks with no false-positive rate
attached to them, so "5 payments in 60 seconds" auto-blocking would as
happily punish a legitimate burst of small purchases as it would catch
actual abuse. A human-in-the-loop review queue is both the honest
representation of what a rule-based system can actually promise, and the
pattern real fraud systems use for exactly this reason — most fraud tooling
scores and holds, it does not unilaterally decide.

## Decision 3: three independent rules, not one combined score

`score_velocity`, `score_amount_anomaly`, and `score_rapid_void`
(`app/services/fraud.py`) are separate pure functions, each producing its
own `FlaggedPayment` row when it fires, rather than one function returning
a blended risk score. Kept apart because they test independently (no
database, same reasoning as `ledger.validate_postings()` and
`matching.match()` before this), and because a reviewer benefits from
knowing *which* rule fired — "amount 10x this account's history" and "6
payments in a minute" call for different judgment, and collapsing them into
one number throws that away for no benefit at this project's scale.

## Consequences

- A brand-new account's first payment can never trigger `amount_anomaly`
  (`fraud_amount_min_history` guards it) — there is nothing to be anomalous
  against yet. This is a known blind spot, not an oversight: a real fraud
  system leans on other signals (device fingerprint, IP reputation) for
  exactly this case, which is out of scope here.
- Velocity counts every payment in the window as of when the consumer scores
  it, not as of each payment's own timestamp — so if 6 payments land inside
  one window before the consumer catches up, all 6 can be flagged, not just
  the 5th and 6th. Accepted: this is a review queue, not a blocking gate, so
  over-flagging costs a reviewer a few seconds, not a rejected legitimate
  payment.
- No new invariant from CLAUDE.md's list is touched. Blocking a flag reuses
  `payments.void()` verbatim, so every ledger and idempotency guarantee that
  already covers a void covers this too.
