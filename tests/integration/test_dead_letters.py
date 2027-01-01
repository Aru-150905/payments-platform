"""
ADR 0015 end to end, against the compose stack's real Kafka and Postgres:
a poison message is dead-lettered without stopping the partition, a handler
bug sends an event to the DLQ and replay fixes it once the bug is gone, and a
late (replayed) event never moves a payment backwards.

Needs `make up && make migrate && make seed && make topics`.
"""

from __future__ import annotations

import uuid

import pytest
from aiokafka import AIOKafkaProducer

from app.core.config import settings
from app.db.base import SessionLocal
from app.db.models import ReadModelPayment
from app.events.consumer import handle
from app.events.topics import PAYMENT_EVENTS, EventEnvelope
from app.services import read_model
from scripts import replay_dlq
from tests.integration.conftest import authorize, drain_pipeline, unique

pytestmark = pytest.mark.integration


async def _row(payment_id: str) -> ReadModelPayment | None:
    async with SessionLocal() as session:
        return await session.get(ReadModelPayment, uuid.UUID(payment_id))


async def _dead_letters_where(predicate) -> list[dict]:
    return [r for r in await replay_dlq.read_dead_letters() if predicate(r)]


def _payment_id_of(record: dict) -> str | None:
    original = record.get("original")
    if isinstance(original, dict):
        return original.get("payload", {}).get("payment_id")
    return None


async def test_poison_message_is_dead_lettered_and_the_partition_keeps_moving(
    client, payer_payee
):
    # Written straight to Kafka on purpose: no service code can produce a
    # non-JSON event (they all go through the outbox), which is exactly why
    # the consumer has to survive one anyway.
    key = unique("poison")
    producer = AIOKafkaProducer(
        bootstrap_servers=settings.kafka_bootstrap_servers, **settings.kafka_security_kwargs()
    )
    await producer.start()
    try:
        await producer.send_and_wait(PAYMENT_EVENTS, key=key.encode(), value=b"{not json")
    finally:
        await producer.stop()

    # A real payment published AFTER the poison message.
    payer, payee = payer_payee
    payment = await authorize(client, payer, payee, amount_minor=700)
    await drain_pipeline()

    assert (await _row(payment["id"])).status == "authorized"
    [record] = await _dead_letters_where(lambda r: r.get("source", {}).get("key") == key)
    assert record["category"] == "permanent"
    assert record["consumer_group"] == settings.read_model_consumer_group
    assert record["original_is_json"] is False
    assert record["attempts"] == 1


async def test_handler_bug_dead_letters_then_replay_repairs(client, payer_payee, monkeypatch):
    payer, payee = payer_payee
    payment = await authorize(client, payer, payee, amount_minor=1_300)
    real_apply = read_model.apply_event

    async def buggy_apply(session, event):
        # Fails only for this test's payment, so other events in the shared
        # dev topic are projected normally.
        if event.payload.get("payment_id") == payment["id"]:
            raise RuntimeError("simulated projection bug")
        await real_apply(session, event)

    monkeypatch.setattr(read_model, "apply_event", buggy_apply)
    monkeypatch.setattr(settings, "consumer_retry_base_s", 0.0)
    await drain_pipeline()

    assert await _row(payment["id"]) is None
    [record] = await _dead_letters_where(lambda r: _payment_id_of(r) == payment["id"])
    assert record["category"] == "unknown"
    assert record["attempts"] == settings.consumer_max_attempts
    event_id = record["original"]["event_id"]

    # Still broken: replay reports the failure and exits non-zero.
    assert await replay_dlq.main(["--event-id", event_id]) == 1
    assert await _row(payment["id"]) is None

    # "Deploy the fix", then replay.
    monkeypatch.setattr(read_model, "apply_event", real_apply)
    assert await replay_dlq.main(["--event-id", event_id]) == 0
    assert (await _row(payment["id"])).status == "authorized"

    # Replaying again is harmless: the handler dedups on event_id.
    assert await replay_dlq.main(["--event-id", event_id]) == 0


async def test_a_late_authorized_event_does_not_undo_a_capture(client, payer_payee):
    payer, payee = payer_payee
    payment = await authorize(client, payer, payee, amount_minor=900)

    def event(event_type: str, status: str) -> EventEnvelope:
        return EventEnvelope(
            event_type=event_type,
            aggregate_id=payment["id"],
            payload={
                "payment_id": payment["id"],
                "status": status,
                "amount_minor": payment["amount_minor"],
                "currency": payment["currency"],
                "payer_account_id": payer["id"],
                "payee_account_id": payee["id"],
            },
        )

    await handle(event("payment.captured", "captured"))
    # What a replayed dead letter looks like: older, different event_id, so
    # dedup doesn't catch it. The state-machine guard must.
    await handle(event("payment.authorized", "authorized"))

    row = await _row(payment["id"])
    assert row.status == "captured"
    assert row.last_event_type == "payment.captured"

