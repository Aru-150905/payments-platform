"""
How the relay's producer and the worker behave while Kafka is unreachable.
Fakes stand in for Kafka, so these run in the fast suite.
"""

from __future__ import annotations

import asyncio
import os
import signal

import pytest
from aiokafka.errors import KafkaTimeoutError

from app.core.circuit_breaker import CircuitBreaker, CircuitOpenError, CircuitState
from app.core.config import settings
from app.events import consumer, producer
from app.events.topics import PAYMENT_EVENTS, EventEnvelope


class _HangingProducer:
    """
    What aiokafka does with enable_idempotence=True and no broker: it retries
    forever, so send_and_wait() neither returns nor raises.
    """

    async def send_and_wait(self, *args, **kwargs):
        await asyncio.Event().wait()


async def test_breaker_opens_when_the_broker_never_answers(monkeypatch):
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout_s=30)
    monkeypatch.setattr(producer, "_producer", _HangingProducer())
    monkeypatch.setattr(producer, "_breaker", breaker)
    monkeypatch.setattr(settings, "kafka_publish_timeout_s", 0.01, raising=False)
    event = EventEnvelope(event_type="payment.authorized", aggregate_id="p1")

    for _ in range(2):
        # The outer limit keeps this test from hanging if publish() has none.
        async with asyncio.timeout(1):
            with pytest.raises(TimeoutError):
                await producer.publish(PAYMENT_EVENTS, event)

    assert breaker.state is CircuitState.OPEN
    with pytest.raises(CircuitOpenError):
        await producer.publish(PAYMENT_EVENTS, event)


async def test_worker_keeps_running_after_a_kafka_error(monkeypatch):
    class _FakeConsumer:
        stopped = False

        async def start(self):
            pass

        async def stop(self):
            self.stopped = True

    fake = _FakeConsumer()
    calls = 0

    async def drain_once(_consumer, _dlq=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise KafkaTimeoutError("broker unreachable")
        # Second cycle reached, so the worker survived. Ask it to stop the way
        # an operator would; run() installs its own SIGTERM handler.
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0)
        return 0

    monkeypatch.setattr(consumer, "_new_consumer", lambda: fake)
    monkeypatch.setattr(consumer, "start_http_server", lambda _port: None)
    monkeypatch.setattr(consumer, "drain_once", drain_once)
    monkeypatch.setattr(consumer, "ERROR_BACKOFF_S", 0, raising=False)

    async with asyncio.timeout(5):
        await consumer.run()

    assert calls >= 2
    assert fake.stopped
