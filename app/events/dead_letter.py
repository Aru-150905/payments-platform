"""
What a consumer does when handling a message fails: classify, retry, dead-letter
or stall. See docs/adr/0015-retries-dead-letters-and-replay.md.

Shared by app/events/consumer.py and app/events/fraud_consumer.py. Those two
files stay separate on purpose (see fraud_consumer.py's docstring); what they
share here is only the *delivery policy*, which must be identical for both, not
what they do with an event.

The one rule everything below protects: a message is never both unprocessed
and not dead-lettered. An offset is committed only once its message was
handled or its dead letter was acknowledged by the broker.
"""

from __future__ import annotations

import asyncio
import enum
import json
import logging
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Protocol

from aiokafka import AIOKafkaProducer, TopicPartition
from sqlalchemy import exc as sa_exc

from app.core import metrics
from app.core.config import settings
from app.events.topics import DEAD_LETTER, EventEnvelope

log = logging.getLogger(__name__)

Handler = Callable[[EventEnvelope], Awaitable[None]]


class FailureCategory(enum.StrEnum):
    PERMANENT = "permanent"  # the message itself is bad; retrying cannot help
    INFRASTRUCTURE = "infrastructure"  # DB or broker unreachable; the message is fine
    UNKNOWN = "unknown"  # anything else: maybe transient, maybe a bug


class ConsumerStalled(Exception):
    """
    Raised out of drain_batch() when the consumer must stop and wait rather
    than skip anything: the database or the DLQ's broker is unreachable. The
    poll loop catches it, backs off, and polls again from the first message
    it had not finished.
    """


# Order matters only in that nothing here overlaps: OSError/TimeoutError are
# not ValueError, and SQLAlchemy's errors subclass neither.
_INFRASTRUCTURE_ERRORS: tuple[type[BaseException], ...] = (
    sa_exc.OperationalError,  # connection lost, server shutting down
    sa_exc.InterfaceError,  # the driver's connection is unusable
    sa_exc.TimeoutError,  # no free connection in the pool
    OSError,  # includes ConnectionRefusedError
    TimeoutError,  # asyncio.timeout() expiring; same class as asyncio.TimeoutError
)

# ValueError covers json.JSONDecodeError, UnicodeDecodeError, pydantic's
# ValidationError and uuid.UUID("not-a-uuid"): all mean "this input can never
# be processed as it is".
_PERMANENT_ERRORS: tuple[type[BaseException], ...] = (ValueError, KeyError, TypeError)


def classify(exc: BaseException) -> FailureCategory:
    if isinstance(exc, _INFRASTRUCTURE_ERRORS):
        return FailureCategory.INFRASTRUCTURE
    if isinstance(exc, _PERMANENT_ERRORS):
        return FailureCategory.PERMANENT
    return FailureCategory.UNKNOWN


def backoff_s(
    attempt: int,
    base_s: float,
    cap_s: float,
    rand: Callable[[float, float], float] = random.uniform,
) -> float:
    """
    Full jitter: a random wait in [0, min(cap, base * 2**(attempt-1))].

    Plain exponential backoff makes two consumers that failed together (say,
    both sides of a deadlock) retry together again. Randomising the whole
    interval, not just adding a little noise, spreads them apart; it is the
    variant AWS's backoff analysis found finishes contended work fastest.
    """
    return rand(0.0, min(cap_s, base_s * 2 ** (attempt - 1)))


def decode(raw: bytes | None) -> EventEnvelope:
    """
    Bytes -> envelope, raising only permanent errors.

    Done here, per message, instead of in aiokafka's value_deserializer: that
    runs inside getmany(), so one non-JSON message used to make every poll
    raise, forever, with no way to skip it.
    """
    if raw is None:
        raise ValueError("message has no value (tombstone)")
    return EventEnvelope(**json.loads(raw.decode("utf-8")))


def build_dead_letter(
    msg: Any, group: str, exc: BaseException, category: FailureCategory, attempts: int
) -> dict[str, Any]:
    """The DLQ record: everything needed to understand and replay one failure."""
    try:
        original: Any = json.loads(msg.value.decode("utf-8"))
        original_is_json = True
    except (ValueError, AttributeError):
        # Keep the raw text (or a repr of it) so a human can still see what
        # arrived; replay will report it as not replayable.
        original = msg.value.decode("utf-8", "replace") if msg.value is not None else None
        original_is_json = False
    return {
        "original": original,
        "original_is_json": original_is_json,
        "source": {
            "topic": msg.topic,
            "partition": msg.partition,
            "offset": msg.offset,
            "key": msg.key.decode("utf-8", "replace") if msg.key else None,
        },
        "consumer_group": group,
        "error": {"type": type(exc).__name__, "message": str(exc)[:2000]},
        "category": str(category),
        "attempts": attempts,
        "failed_at": datetime.now(UTC).isoformat(),
    }


class DeadLetterSink(Protocol):
    async def publish(self, key: bytes | None, record: dict[str, Any]) -> None: ...


class DeadLetterPublisher:
    """
    A small producer of its own for the DLQ topic.

    Not app/events/producer.py's singleton: that one belongs to the relay,
    and its circuit breaker and `relay_producer` metric label describe the
    relay. Same durability settings, though: a dead letter is the only
    record that a message was skipped, so it gets acks="all" like money does.
    """

    def __init__(self) -> None:
        self._producer: AIOKafkaProducer | None = None

    async def start(self) -> None:
        """
        Called on the first dead letter, not at consumer start-up: a healthy
        consumer never opens this connection, and a Kafka outage at start-up
        surfaces where it belongs (the consumer's own poll), not here.
        """
        if self._producer is not None:
            return
        producer = AIOKafkaProducer(
            bootstrap_servers=settings.kafka_bootstrap_servers,
            client_id=f"{settings.kafka_client_id}-dlq",
            acks="all",
            enable_idempotence=True,
            **settings.kafka_security_kwargs(),
        )
        await producer.start()
        self._producer = producer

    async def stop(self) -> None:
        if self._producer is not None:
            await self._producer.stop()
            self._producer = None

    async def publish(self, key: bytes | None, record: dict[str, Any]) -> None:
        # Same reason as producer.publish(): the idempotent producer retries
        # forever on its own, so without a limit a dead broker would hang the
        # consumer here instead of letting it stall and back off.
        async with asyncio.timeout(settings.kafka_publish_timeout_s):
            await self.start()
            assert self._producer is not None
            # Keyed like the original, so all dead letters for one payment
            # stay in order on the DLQ too.
            await self._producer.send_and_wait(
                DEAD_LETTER, key=key, value=json.dumps(record).encode()
            )


async def process_message(
    msg: Any,
    *,
    group: str,
    handle: Handler,
    dlq: DeadLetterSink,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    rand: Callable[[float, float], float] = random.uniform,
) -> str:
    """
    Handle one Kafka message under the ADR 0015 policy. Returns "handled" or
    "dead_lettered"; raises ConsumerStalled if it must stop instead.

    `sleep` and `rand` are parameters only so the unit tests can run the
    retry schedule without waiting for it.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            # Decoding sits inside the loop only so its errors go through the
            # same classification; they are always permanent, so a bad
            # message is never decoded twice.
            await handle(decode(msg.value))
            return "handled"
        except Exception as exc:  # noqa: BLE001 - classify() decides what each error means
            category = classify(exc)
            out_of_attempts = attempt >= settings.consumer_max_attempts
            if category is FailureCategory.INFRASTRUCTURE and out_of_attempts:
                # Never dead-letter an outage: every message would land in the
                # DLQ and be skipped. Stop and let the poll loop wait.
                raise ConsumerStalled(f"{group}: {type(exc).__name__}: {exc}") from exc
            if category is FailureCategory.PERMANENT or out_of_attempts:
                await _dead_letter(msg, group, exc, category, attempt, dlq)
                return "dead_lettered"
            metrics.kafka_handler_retries_total.labels(group=group).inc()
            wait = backoff_s(
                attempt, settings.consumer_retry_base_s, settings.consumer_retry_cap_s, rand
            )
            log.warning(
                "%s: handler failed (%s, attempt %d/%d) at %s[%d]@%d; retrying in %.2fs",
                group, type(exc).__name__, attempt, settings.consumer_max_attempts,
                msg.topic, msg.partition, msg.offset, wait,
            )
            await sleep(wait)


async def _dead_letter(
    msg: Any,
    group: str,
    exc: BaseException,
    category: FailureCategory,
    attempts: int,
    dlq: DeadLetterSink,
) -> None:
    record = build_dead_letter(msg, group, exc, category, attempts)
    try:
        await dlq.publish(msg.key, record)
    except Exception as publish_exc:
        # If the dead letter can't be written, the message must not be
        # skipped: stall, don't commit, and it will be delivered again.
        raise ConsumerStalled(
            f"{group}: dead-letter publish failed: {publish_exc}"
        ) from publish_exc
    metrics.kafka_dead_letters_total.labels(group=group, category=str(category)).inc()
    log.error(
        "%s: dead-lettered %s[%d]@%d after %d attempt(s): %s: %s",
        group, msg.topic, msg.partition, msg.offset, attempts, type(exc).__name__, exc,
    )


async def drain_batch(consumer: Any, *, group: str, handle: Handler, dlq: DeadLetterSink) -> int:
    """
    One getmany + process + commit cycle. Returns how many messages it saw.

    On a stall it commits exactly what it finished, seeks every partition in
    the batch back to its first unfinished message, and re-raises. The seek
    matters: getmany() already moved the consumer's position past the whole
    batch, so without it the next poll would silently skip the rest.
    """
    batch = await consumer.getmany(timeout_ms=1000, max_records=100)
    # Next offset to commit, per partition, for messages fully dealt with.
    done: dict[TopicPartition, int] = {}
    count = 0
    try:
        for tp, messages in batch.items():
            for msg in messages:
                await process_message(msg, group=group, handle=handle, dlq=dlq)
                done[tp] = msg.offset + 1
                count += 1
    except ConsumerStalled:
        if done:
            await consumer.commit(done)
        for tp, messages in batch.items():
            consumer.seek(tp, done.get(tp, messages[0].offset))
        raise
    if batch:
        await consumer.commit()
    return count
