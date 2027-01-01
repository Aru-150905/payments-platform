"""
The fraud-scoring consumer. Run with: python -m app.events.fraud_consumer

Reacts to `payment.authorized` on payments.payment.v1 under its own consumer
group — see docs/adr/0010-fraud-detection.md for why scoring lives here
(off the event stream, decoupled from the request path) instead of inline in
app/services/payments.py. Structurally almost identical to
app/events/consumer.py's read-model projection; the two are kept as separate
files rather than one parameterized consumer because they will keep
diverging (this one filters by event_type and does nothing with most of
them; the read model doesn't) and a shared abstraction over "a Kafka
consumer that does something with payment events" would end up describing
nothing both of them actually need.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import uuid

from aiokafka import AIOKafkaConsumer
from prometheus_client import start_http_server
from sqlalchemy.exc import IntegrityError

from app.core import metrics
from app.core.config import settings
from app.db.base import SessionLocal
from app.db.models import ProcessedEvent
from app.events.dead_letter import ConsumerStalled, DeadLetterPublisher, DeadLetterSink, drain_batch
from app.events.topics import PAYMENT_EVENTS, EventEnvelope
from app.services import fraud

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("fraud_consumer")

# Pause after a poll cycle fails for a reason other than a stall (Kafka
# itself unreachable). Same value and reason as app/events/consumer.py.
ERROR_BACKOFF_S = 2


async def handle(event: EventEnvelope) -> None:
    """
    Same dedup-then-side-effect shape as app/events/consumer.py's handle(),
    and the same reason it owns its transaction start to finish: nothing in
    here calls session.rollback()/commit() directly.
    """
    if event.event_type != "payment.authorized":
        # This consumer group still commits its offset past captured/voided/
        # refunded events (see drain_once()) so it doesn't fall behind — it
        # just has nothing to score them for. Scoring happens once, at
        # authorization, which is the only point a payment can still be
        # voided in response.
        return

    async with SessionLocal() as session:
        try:
            async with session.begin():
                session.add(
                    ProcessedEvent(
                        event_id=uuid.UUID(event.event_id),
                        consumer_group=settings.fraud_consumer_group,
                    )
                )
                await session.flush()

                payment_id = uuid.UUID(event.payload["payment_id"])
                flags = await fraud.evaluate_payment(session, payment_id)
                if flags:
                    log.info(
                        "payment %s flagged: %s",
                        payment_id, [f.reason for f in flags],
                    )
        except IntegrityError:
            log.debug("duplicate event %s skipped", event.event_id)


async def drain_once(consumer: AIOKafkaConsumer, dlq: DeadLetterSink | None = None) -> int:
    """Identical shape to app/events/consumer.py's drain_once() — see there."""
    sink = dlq if dlq is not None else DeadLetterPublisher()
    try:
        count = await drain_batch(
            consumer, group=settings.fraud_consumer_group, handle=handle, dlq=sink
        )
    finally:
        if dlq is None:
            await sink.stop()
    await _record_lag(consumer)
    return count


async def _record_lag(consumer: AIOKafkaConsumer) -> None:
    partitions = consumer.assignment()
    if not partitions:
        return
    end_offsets = await consumer.end_offsets(list(partitions))
    for tp in partitions:
        position = await consumer.position(tp)
        lag = max(0, end_offsets[tp] - position)
        metrics.kafka_consumer_lag.labels(
            topic=tp.topic,
            partition=str(tp.partition),
            group=settings.fraud_consumer_group,
        ).set(lag)


def _new_consumer() -> AIOKafkaConsumer:
    return AIOKafkaConsumer(
        PAYMENT_EVENTS,
        bootstrap_servers=settings.kafka_bootstrap_servers,
        group_id=settings.fraud_consumer_group,
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        # Decoded per message instead; see app/events/consumer.py.
        max_poll_interval_ms=300_000,
        **settings.kafka_security_kwargs(),
    )


async def run() -> None:
    start_http_server(settings.fraud_consumer_metrics_port)
    consumer = _new_consumer()
    await consumer.start()
    log.info("fraud consumer started, group=%s", settings.fraud_consumer_group)

    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stopping.set)

    dlq = DeadLetterPublisher()
    try:
        while not stopping.is_set():
            # Same loop as app/events/consumer.py's run(). Before ADR 0015
            # this had no try/except at all, so one Kafka hiccup killed the
            # fraud worker outright.
            try:
                await drain_once(consumer, dlq)
            except ConsumerStalled as exc:
                log.warning("consumer stalled, backing off: %s", exc)
                await asyncio.sleep(settings.consumer_stall_backoff_s)
            except Exception:
                log.exception("poll cycle failed; backing off")
                await asyncio.sleep(ERROR_BACKOFF_S)
    finally:
        await dlq.stop()
        await consumer.stop()
        log.info("fraud consumer stopped")


if __name__ == "__main__":
    asyncio.run(run())
