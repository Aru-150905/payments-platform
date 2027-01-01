"""
The ADR 0015 delivery policy: classify, retry, dead-letter or stall.
Fakes stand in for Kafka and the database, so these run in the fast suite.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass

import pytest
from aiokafka import TopicPartition
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.events.dead_letter import (
    ConsumerStalled,
    FailureCategory,
    backoff_s,
    classify,
    drain_batch,
    process_message,
)
from app.events.topics import PAYMENT_EVENTS, EventEnvelope
from scripts import replay_dlq

GROUP = "test-group"


@dataclass
class Msg:
    value: bytes | None
    offset: int = 0
    partition: int = 0
    topic: str = PAYMENT_EVENTS
    key: bytes | None = b"payment-1"


def event_msg(offset: int = 0, **payload) -> Msg:
    env = EventEnvelope(event_type="payment.authorized", aggregate_id="p1", payload=payload)
    return Msg(value=env.model_dump_json().encode(), offset=offset)


class FakeDLQ:
    def __init__(self, fail: bool = False) -> None:
        self.records: list[dict] = []
        self.fail = fail

    async def publish(self, key, record) -> None:
        if self.fail:
            raise OSError("dlq broker unreachable")
        self.records.append(record)


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def failing(*errors: BaseException):
    """A handler that raises each error in turn, then succeeds."""
    seen: list[EventEnvelope] = []
    queue = list(errors)

    async def handle(event: EventEnvelope) -> None:
        seen.append(event)
        if queue:
            raise queue.pop(0)

    handle.seen = seen  # type: ignore[attr-defined]
    return handle


def always(error: BaseException):
    calls = []

    async def handle(event: EventEnvelope) -> None:
        calls.append(event)
        raise error

    handle.calls = calls  # type: ignore[attr-defined]
    return handle


async def run(msg, handle, dlq, sleeps=None):
    return await process_message(
        msg, group=GROUP, handle=handle, dlq=dlq,
        sleep=sleeps or Sleeps(), rand=lambda lo, hi: hi,
    )


# --- classification and backoff ---------------------------------------------

@pytest.mark.parametrize(
    ("exc", "category"),
    [
        (json.JSONDecodeError("bad", "x", 0), FailureCategory.PERMANENT),
        (KeyError("payment_id"), FailureCategory.PERMANENT),
        (ValueError("badly formed hexadecimal UUID string"), FailureCategory.PERMANENT),
        (OperationalError("SELECT 1", {}, Exception("connection refused")),
         FailureCategory.INFRASTRUCTURE),
        (ConnectionRefusedError(), FailureCategory.INFRASTRUCTURE),
        (TimeoutError(), FailureCategory.INFRASTRUCTURE),
        (RuntimeError("deadlock detected"), FailureCategory.UNKNOWN),
    ],
)
def test_classify(exc, category):
    assert classify(exc) is category


def test_backoff_doubles_up_to_the_cap():
    upper = [backoff_s(n, 0.2, 5.0, rand=lambda lo, hi: hi) for n in range(1, 8)]
    assert upper == pytest.approx([0.2, 0.4, 0.8, 1.6, 3.2, 5.0, 5.0])
    # Full jitter: the lower end of every interval is zero, not base.
    assert backoff_s(3, 0.2, 5.0, rand=lambda lo, hi: lo) == 0.0


# --- process_message ---------------------------------------------------------

async def test_success_needs_no_retry():
    handle, dlq, sleeps = failing(), FakeDLQ(), Sleeps()
    assert await run(event_msg(), handle, dlq, sleeps) == "handled"
    assert sleeps.calls == [] and dlq.records == []


async def test_transient_error_is_retried_then_succeeds():
    handle, dlq, sleeps = failing(RuntimeError("deadlock detected")), FakeDLQ(), Sleeps()
    assert await run(event_msg(), handle, dlq, sleeps) == "handled"
    assert len(handle.seen) == 2
    assert sleeps.calls == [pytest.approx(settings.consumer_retry_base_s)]
    assert dlq.records == []


async def test_poison_bytes_are_dead_lettered_without_retrying():
    handle, dlq, sleeps = failing(), FakeDLQ(), Sleeps()
    msg = Msg(value=b"\x00not json", offset=41)
    assert await run(msg, handle, dlq, sleeps) == "dead_lettered"
    assert handle.seen == [] and sleeps.calls == []
    [record] = dlq.records
    assert record["category"] == "permanent"
    assert record["attempts"] == 1
    assert record["original_is_json"] is False
    assert record["source"] == {
        "topic": PAYMENT_EVENTS, "partition": 0, "offset": 41, "key": "payment-1",
    }
    assert record["consumer_group"] == GROUP


async def test_missing_payload_field_is_permanent():
    handle, dlq = always(KeyError("payment_id")), FakeDLQ()
    assert await run(event_msg(), handle, dlq) == "dead_lettered"
    assert len(handle.calls) == 1
    assert dlq.records[0]["original_is_json"] is True
    assert dlq.records[0]["error"]["type"] == "KeyError"


async def test_unknown_error_is_dead_lettered_after_max_attempts():
    handle, dlq, sleeps = always(RuntimeError("bug")), FakeDLQ(), Sleeps()
    assert await run(event_msg(), handle, dlq, sleeps) == "dead_lettered"
    assert len(handle.calls) == settings.consumer_max_attempts
    assert len(sleeps.calls) == settings.consumer_max_attempts - 1
    assert dlq.records[0]["category"] == "unknown"
    assert dlq.records[0]["attempts"] == settings.consumer_max_attempts


async def test_database_outage_stalls_instead_of_dead_lettering():
    # The whole point of classifying: an outage must not fill the DLQ with
    # good messages and skip them all.
    outage = OperationalError("INSERT", {}, Exception("connection refused"))
    handle, dlq = always(outage), FakeDLQ()
    with pytest.raises(ConsumerStalled):
        await run(event_msg(), handle, dlq)
    assert len(handle.calls) == settings.consumer_max_attempts
    assert dlq.records == []


async def test_a_dead_letter_that_cannot_be_written_stalls():
    handle, dlq = always(KeyError("payment_id")), FakeDLQ(fail=True)
    with pytest.raises(ConsumerStalled):
        await run(event_msg(), handle, dlq)


# --- drain_batch -------------------------------------------------------------

class FakeConsumer:
    def __init__(self, batch: dict[TopicPartition, list[Msg]]) -> None:
        self.batch = batch
        self.commits: list[dict | None] = []
        self.seeks: list[tuple[TopicPartition, int]] = []

    async def getmany(self, **_kw):
        return self.batch

    async def commit(self, offsets=None):
        self.commits.append(offsets)

    def seek(self, tp, offset):
        self.seeks.append((tp, offset))


async def test_batch_commits_after_dead_lettering_a_poison_message(monkeypatch):
    # drain_batch() uses the real asyncio.sleep; a zero base makes it instant.
    monkeypatch.setattr(settings, "consumer_retry_base_s", 0.0)
    tp = TopicPartition(PAYMENT_EVENTS, 0)
    fake = FakeConsumer({tp: [event_msg(0), Msg(value=b"{", offset=1), event_msg(2)]})
    dlq = FakeDLQ()
    assert await drain_batch(fake, group=GROUP, handle=failing(), dlq=dlq) == 3
    assert fake.commits == [None]  # normal commit of everything fetched
    assert [r["source"]["offset"] for r in dlq.records] == [1]


async def test_stall_commits_only_finished_work_and_rewinds(monkeypatch):
    # drain_batch() uses the real asyncio.sleep; a zero base makes it instant.
    monkeypatch.setattr(settings, "consumer_retry_base_s", 0.0)
    tp0, tp1 = TopicPartition(PAYMENT_EVENTS, 0), TopicPartition(PAYMENT_EVENTS, 1)
    outage = OperationalError("INSERT", {}, Exception("connection refused"))
    calls = 0

    async def handle(event):
        nonlocal calls
        calls += 1
        if calls > 2:  # the first two messages succeed, then the DB goes away
            raise outage

    fake = FakeConsumer({
        tp0: [event_msg(10), event_msg(11)],
        tp1: [event_msg(20)],
    })
    with pytest.raises(ConsumerStalled):
        await drain_batch(fake, group=GROUP, handle=handle, dlq=FakeDLQ())
    assert fake.commits == [{tp0: 12}]
    # tp0 is done, so it rewinds to its committed point; tp1 rewinds to the
    # message that failed, which will be delivered again after the backoff.
    assert set(fake.seeks) == {(tp0, 12), (tp1, 20)}


# --- replay --------------------------------------------------------------------

def dead_letter_record(group: str, event_id: str | None = None, **extra) -> dict:
    env = EventEnvelope(
        event_id=event_id or str(uuid.uuid4()),
        event_type="payment.authorized", aggregate_id="p1",
    )
    return {
        "original": json.loads(env.model_dump_json()),
        "original_is_json": True, "consumer_group": group, **extra,
    }


def test_select_filters_and_drops_repeats():
    eid = str(uuid.uuid4())
    records = [
        dead_letter_record("a", eid),
        dead_letter_record("a", eid),  # the same failure dead-lettered twice
        dead_letter_record("b", eid),  # same event, different group: kept
        dead_letter_record("a"),
    ]
    assert len(replay_dlq.select(records, None, None)) == 3
    assert len(replay_dlq.select(records, "a", None)) == 2
    assert len(replay_dlq.select(records, None, eid)) == 2


async def test_replay_calls_the_failed_groups_handler(monkeypatch):
    called: list[str] = []

    async def handle(event):
        called.append(event.event_id)

    monkeypatch.setitem(replay_dlq.HANDLERS, "a", handle)
    record = dead_letter_record("a")
    assert (await replay_dlq.replay_one(record)).startswith("replayed")
    assert called == [record["original"]["event_id"]]


async def test_replay_reports_instead_of_raising(monkeypatch):
    monkeypatch.setitem(replay_dlq.HANDLERS, "a", always(RuntimeError("still broken")))
    assert (await replay_dlq.replay_one(dead_letter_record("a"))).startswith("failed again")
    assert (await replay_dlq.replay_one(dead_letter_record("nobody"))).startswith("skipped")
    poison = {"original": "{", "original_is_json": False, "consumer_group": "a"}
    assert (await replay_dlq.replay_one(poison)).startswith("skipped")
