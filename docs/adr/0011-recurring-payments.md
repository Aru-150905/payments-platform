# ADR 0011 — Recurring payments as a clock, not a queue; a fixed retry schedule, not backoff

**Status:** accepted · **Date:** 2026-09

## Context

Subscription billing (Netflix, Spotify, gym apps) is exactly-once billing
under retries and failures, which is the same discipline this project
already built for one-shot payments — the interesting question is what's
*different* about a charge that fires on a schedule instead of a request.

## Decision 1: a scheduler process on a plain clock, not a Kafka-driven flow

`app/events/subscription_scheduler.py` is a standalone asyncio loop that
wakes up every `subscription_scheduler_interval_s` seconds, finds
subscriptions whose `next_run_at` has passed, and charges them. It is not a
Kafka consumer and publishes nothing itself.

**Rejected alternative:** publish a `subscription.due` event (from
somewhere) and consume it to trigger the charge. This adds an event for a
fact that has no upstream write to attach it to — nothing in this system
*writes* "it is now time to charge subscription X"; time itself does. Kafka
is the right tool for "notify every interested party that something
happened," and nothing happened here except a clock advancing. The
Payment that a charge produces still goes through the ordinary outbox path
(`app/services/payments.py`), so every consumer downstream (read model,
fraud, reconciliation) sees a subscription's charges exactly like any other
payment — the scheduler's job ends at "decide it's time and call
`create_and_authorize()`," which is the same boundary invariant 6 in
CLAUDE.md already draws for every other write path.

## Decision 2: one cycle per poll, keyed by `(subscription_id, cycle_number)`

Each charge's idempotency key is `f"sub:{id}:cycle:{n}"`. `cycle_number` and
`next_run_at` advance together with the charge attempt, inside the same
database transaction — a scheduler crash between "charge posted" and
"cycle_number advanced" can only retry the *same* cycle on the next pass,
never skip one or double-charge a different one, for the identical reason a
client's own retried request can't double-charge a one-shot payment
(CLAUDE.md invariant 5).

**Rejected alternative:** catch up every missed cycle in one pass if the
scheduler was down for a while (e.g., charge 10 times immediately for 10
missed days). Real billing systems deliberately do NOT do this — a customer
whose gym app was down for maintenance should not wake up to ten charges at
once. `charge_due()` advances exactly one cycle per subscription per poll;
a still-overdue subscription is picked up again on the next tick. Slower to
catch up, but the safer default, and it costs nothing in this project's demo
intervals (seconds, not days).

## Decision 3: pause after N consecutive failures, no exponential backoff

`next_state_after_charge()` (`app/services/subscriptions.py`) always
advances `next_run_at` by exactly one interval, success or failure, and
increments `failure_count` on failure — pausing the subscription
(`SubscriptionStatus.PAUSED`) once it hits `subscription_max_failures`
consecutive misses, resetting to 0 on any success.

**Rejected alternative:** exponential backoff on failure, the way
`app/core/circuit_breaker.py` already does for the relay's Kafka producer.
Backoff exists to protect a struggling dependency from retry pressure — the
relay backs off because hammering a recovering Kafka broker makes the
outage worse. A subscription retrying against a payer's own balance has no
equivalent dependency to protect: the "dependency" is a customer's account,
which a delayed retry doesn't help and doesn't harm differently than a
prompt one. A fixed schedule is simpler to explain, simpler to test (see
`tests/test_subscriptions.py`), and — this project's demo intervals can be
as short as 30 seconds — backoff math would barely have room to matter
before the schedule chosen for a demo already moved on.

**Why pause rather than cancel or retry forever:** retrying forever means an
account that will never fund the subscription again generates load and
review noise indefinitely. Cancelling outright destroys information — the
payer might fix their balance tomorrow and want billing to resume. Pausing
requires a person (or a future feature) to make the resume decision
deliberately, which is the honest reflection of "this needs a human to
look at it," the same posture ADR 0010 takes for a fraud flag.

## Consequences

- `interval_seconds` is a plain integer, not a DAILY/WEEKLY/MONTHLY enum
  (see `app/db/models.py`'s `Subscription` docstring) — a 30-second demo
  subscription and a 30-day real one are the same column, which is why the
  frontend's interval picker is just a handful of second-counts, not a unit
  selector.
- Authorize and capture happen back-to-back in the same cycle
  (`charge_due()`), not held open — a subscription charge has no shipment or
  fulfillment step to wait for the way a card payment does, so there is
  nothing for the authorize/capture gap (ADR-worthy in ADR-less form inside
  `payments.py`'s own docstring) to buy here.
- `InsufficientFunds` and `SpendingLimitExceeded` (ADR 0013) are both treated
  as an ordinary failed cycle, not a special case — a subscription paused by
  its own spend cap gets identical dunning-style treatment to one paused by
  a low balance, which is the correct customer experience for either cause.
