# ADR 0015 — Consumer retries, a dead-letter topic, and targeted replay (M3)

**Status:** accepted · **Date:** 2027-01

## Context

Both Kafka consumers (`app/events/consumer.py`, the read model, and
`app/events/fraud_consumer.py`) handled a failing message the same way:
`log.exception(...)`, then commit the batch's offsets anyway. The message was
still in Kafka, but nothing pointed at it, nothing counted it, and the only
recovery was a full read-model rebuild from offset 0 (runbook, "The DLQ").
The `payments.dlq.v1` topic existed and nothing wrote to it.

Three different things can make `handle()` raise, and they need different
treatment. Getting this split right is most of the milestone:

1. **The message itself is bad** (a *poison message*): bytes that aren't
   JSON, an envelope that fails validation, a payload missing a field.
   Retrying cannot help; the same input fails the same way forever.
2. **The database (or the DLQ's broker) is unreachable.** Nothing is wrong
   with the message. Every message would fail right now, and every one would
   succeed in a minute.
3. **Anything else**: a deadlock, a serialization failure, a bug that only
   some payloads hit. Might be transient, might not.

## Decision 1: classify the failure, and treat each class differently

`app/events/dead_letter.py`'s `classify()` sorts an exception into one of the
three classes above, and `process_message()` acts on it:

| Class | Examples | What happens |
|---|---|---|
| `permanent` | `json.JSONDecodeError`, `UnicodeDecodeError`, pydantic `ValidationError`, `KeyError`, `ValueError`, `TypeError` | Dead-lettered on the **first** failure. No retries. |
| `infrastructure` | SQLAlchemy `OperationalError` / `InterfaceError`, `OSError`, `TimeoutError` | Retried with backoff. If still failing: the consumer **stalls**: stops, commits only what it finished, seeks back, and the poll loop backs off. **Never** dead-lettered. |
| `unknown` | everything else | Retried with backoff. If still failing: dead-lettered. |

**Rejected alternative: retry everything N times, then dead-letter.** The
simplest policy, and the one most tutorials show. It fails badly on class 2:
during a five-minute Postgres outage every single event would burn its
retries in a few seconds and land in the DLQ. The DLQ would fill with
thousands of perfectly good messages, the read model would silently skip
all of them, and an operator would have to replay the entire outage by hand.
A dead-letter queue is for messages that are *individually* broken; an outage
is a property of the system, and the right response is to stop and wait, not
to skip. (The stall path is the same "a Kafka/DB outage must not kill or
corrupt the worker" behaviour PR #3 gave the poll loop, extended to handler
failures.)

**Rejected alternative: dead-letter immediately on any error.** Throws away
every transient failure (a deadlock resolves on retry; Postgres itself tells
you to retry a serialization failure) and makes the DLQ noisy.

## Decision 2: bounded in-process retries, not retry topics

On a retryable failure the consumer sleeps and calls `handle()` again, in the
same process, holding its place in the partition: at most
`consumer_max_attempts` (4) attempts, with exponential backoff and full
jitter: `sleep = uniform(0, min(cap, base * 2^(attempt-1)))`, base 0.2 s,
cap 5 s. The worst case before giving up is under about 10 s.

**Rejected alternative: retry topics** (`payments.retry.5s`,
`payments.retry.1m`, ..., the pattern Uber published). A failed message is
re-published to a delay topic and the main consumer moves on immediately, so
one slow message never blocks its partition. It is the right design at high
throughput, and wrong here for two reasons:

- **It breaks per-payment ordering**, which ADR 0006's projection relies on.
  If `payment.authorized` goes to a retry topic and `payment.captured` is
  processed meanwhile, the authorized event arrives *after* the capture.
  Blocking the partition for a few seconds keeps order for free.
- **It adds topics and a consumer per delay tier** on a dev machine capped at
  8 GB (CLAUDE.md). The throughput it buys is not a problem this system has.

**Why full jitter:** if a deadlock makes two consumers fail at the same
moment, plain exponential backoff makes them retry at the same moment again.
Randomising the whole interval spreads the retries out.

**Why so few attempts:** Kafka reassigns a consumer's partitions if one poll
takes longer than `max_poll_interval_ms` (300 s). 100 messages × ~10 s of
retries each could approach that, so retries stay short and long outages go
down the stall path, which returns to the poll loop instead.

## Decision 3: dead letters go to a Kafka topic, not a Postgres table

A dead letter is a JSON record on `payments.dlq.v1`, keyed by the original
message's key, carrying the original value (parsed if it was JSON, raw text
otherwise), where it came from (topic, partition, offset), which consumer
group failed, the error type and message, the failure class, the attempt
count and a timestamp.

**Rejected alternative: a `dead_letters` table.** Easier to query and
browse, but a large share of handler failures *are* Postgres failures (that's
what these handlers do). A DLQ that lives in the thing that is failing is not
a DLQ. Kafka is independent of Postgres, the topic already existed and is
already provisioned in Terraform, and it keeps the raw bytes exactly.

**Why this doesn't break invariant 6** ("events are published only via the
outbox"): the outbox exists to make a *business state change* and its event
atomic. A dead letter has no business state change to be atomic with: the
handler's transaction already rolled back. The property that matters is
different: a message must never be both un-processed and un-dead-lettered.
That holds because the offset is committed only after the DLQ publish is
acknowledged (`acks="all"`). If the publish fails, it is an `infrastructure`
failure: the consumer stalls without committing, and the message is
delivered again. A duplicate DLQ record is possible in that window and
harmless: replay deduplicates by `event_id`.

**Poison bytes no longer break the poll loop.** The consumers used to decode
JSON inside aiokafka's `value_deserializer`, which runs inside `getmany()`:
a single non-JSON message made every poll raise, forever. Decoding now
happens per message inside `process_message()`, so a bad message is one
permanent failure and one dead letter.

## Decision 4: replay calls the failed group's handler directly

`python -m scripts.replay_dlq` reads the whole DLQ topic (no consumer group,
nothing committed), filters by `--group` and/or `--event-id`, and for each
record calls **the `handle()` of the consumer group that failed it**. It
prints one line per record: `replayed`, `already processed`, or
`failed again: <error>`. `--dry-run` only lists.

**Rejected alternative: republish the original message to its original
topic** (what the old runbook sketched). Two problems. It redelivers the
event to *every* consumer group, not just the one that failed: harmless
because of dedup, but noisy and confusing in metrics. Worse, the republished
event lands at the *end* of the partition, behind newer events for the same
payment, so a replayed `payment.authorized` would be projected after the
`payment.captured` that followed it. Calling the one handler directly touches
only the group that needs it, and shows the result immediately.

**Rejected alternative: a replay consumer group that commits offsets.**
Remembers progress, but then "replay again after fixing the bug" means
resetting offsets by hand. Without a group, the tool is stateless and safe to
run any number of times, because every handler already deduplicates on
`event_id` (invariant 8). The DLQ is small and short-lived (7-day retention),
so re-reading it is cheap.

## Decision 5: the read-model projection no longer trusts arrival order

ADR 0006 said ordering is Kafka's job: each event's payload becomes the new
row. Replay breaks that assumption deliberately: a dead-lettered
`payment.authorized` is replayed *after* the `payment.captured` that was
processed in the meantime. Applying it would move the row back to
`authorized`.

`read_model.apply_event()` now only overwrites an existing row when the new
event's status is at least as far along the payment state machine
(`authorized` → `captured` | `voided`; both terminal). An older event arriving
late is ignored. This uses the state machine's own ordering, so no new
column or migration is needed.

**Rejected alternative: compare `occurred_at` timestamps.** Would need a new
column and trusts wall clocks across processes. The state machine already
defines what "newer" means for a payment.

**Rejected alternative: park every later event for the same payment until
the dead letter is fixed** ("stop the line per key"). Fully correct, but
needs per-key state and a parking store, a lot of machinery for a
projection that can simply be made order-insensitive.

## Consequences

- Two new metrics: `kafka_handler_retries_total{group}` and
  `kafka_dead_letters_total{group,category}`, plus a `DeadLetterReceived`
  alert that fires on any new dead letter. "The DLQ has something in it" is
  now observable, which it wasn't before.
- The fraud consumer's poll loop now also survives a Kafka/DB outage (it
  didn't have the backoff loop the read-model worker got in PR #3).
- No invariant in CLAUDE.md changes; Decision 3 explains why invariant 6
  doesn't apply to dead letters.
- ADR 0006's "ordering is Kafka's job" is amended by Decision 5.
- **Not done:** an API or console page for browsing dead letters (the CLI is
  enough for an operator), and parking later events per key (Decision 5).
