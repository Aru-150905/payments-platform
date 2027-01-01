"""
List or replay dead letters from payments.dlq.v1. See ADR 0015 Decision 4.

    python -m scripts.replay_dlq --dry-run                 # list everything
    python -m scripts.replay_dlq --group payments-read-model-v1
    python -m scripts.replay_dlq --event-id <uuid>

Replay calls the handle() of the consumer group that failed the message,
directly, instead of republishing it to payments.payment.v1: republishing
would reach every group, and would land behind newer events for the same
payment. Each handler dedups on event_id (invariant 8), so running this twice,
or replaying a message that has since succeeded, is harmless.

It reads the DLQ with no consumer group and commits nothing, so it keeps no
state of its own: "replay again after fixing the bug" is just running it
again. Fix the cause before replaying, or the same messages fail again (they
are reported, not re-dead-lettered).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from aiokafka import AIOKafkaConsumer, TopicPartition

from app.core.config import settings
from app.events import consumer as read_model_consumer
from app.events import fraud_consumer
from app.events.dead_letter import Handler
from app.events.topics import DEAD_LETTER, EventEnvelope

# Which handler owns which consumer group. A group missing here (a future
# consumer) is reported as "no handler" rather than guessed at.
HANDLERS: dict[str, Handler] = {
    settings.read_model_consumer_group: read_model_consumer.handle,
    settings.fraud_consumer_group: fraud_consumer.handle,
}


async def read_dead_letters() -> list[dict[str, Any]]:
    """Every record on the DLQ, oldest first, read once from the start."""
    consumer = AIOKafkaConsumer(
        bootstrap_servers=settings.kafka_bootstrap_servers,
        # No group: nothing to commit, nothing to reset between runs, and it
        # can never steal partitions from another reader.
        group_id=None,
        enable_auto_commit=False,
        **settings.kafka_security_kwargs(),
    )
    await consumer.start()
    try:
        # partitions_for_topic() only reads cached metadata, which a consumer
        # with no subscription hasn't fetched yet; topics() fetches it.
        await consumer.topics()
        partitions = [
            TopicPartition(DEAD_LETTER, p)
            for p in sorted(consumer.partitions_for_topic(DEAD_LETTER) or set())
        ]
        if not partitions:
            return []
        consumer.assign(partitions)
        await consumer.seek_to_beginning(*partitions)
        # Read up to the end offsets as they are NOW, so a dead letter that
        # arrives mid-replay waits for the next run instead of looping.
        end = await consumer.end_offsets(partitions)
        records: list[dict[str, Any]] = []
        remaining = {tp for tp in partitions if end[tp] > 0}
        while remaining:
            batch = await consumer.getmany(*remaining, timeout_ms=1000)
            for tp, messages in batch.items():
                for msg in messages:
                    if msg.offset < end[tp]:
                        records.append(_parse(msg))
                if await consumer.position(tp) >= end[tp]:
                    remaining.discard(tp)
            if not batch:
                # Nothing arrived within the timeout: treat as caught up
                # rather than spin (e.g. offsets removed by retention).
                break
        return records
    finally:
        await consumer.stop()


def _parse(msg: Any) -> dict[str, Any]:
    try:
        record = json.loads(msg.value.decode("utf-8"))
    except (ValueError, AttributeError):
        record = {"unreadable": True, "original_is_json": False}
    record["dlq_offset"] = msg.offset
    return record


def _event_id(record: dict[str, Any]) -> str | None:
    original = record.get("original")
    return original.get("event_id") if isinstance(original, dict) else None


def select(
    records: list[dict[str, Any]], group: str | None, event_id: str | None
) -> list[dict[str, Any]]:
    """Filter, then drop exact repeats (the same group failing the same event twice)."""
    seen: set[tuple[str | None, str | None]] = set()
    out = []
    for record in records:
        if group and record.get("consumer_group") != group:
            continue
        if event_id and _event_id(record) != event_id:
            continue
        key = (record.get("consumer_group"), _event_id(record))
        if key[1] is not None and key in seen:
            continue
        seen.add(key)
        out.append(record)
    return out


async def replay_one(record: dict[str, Any]) -> str:
    """Returns one status line for this record. Never raises."""
    group = record.get("consumer_group")
    handler = HANDLERS.get(group or "")
    if handler is None:
        return f"skipped: no handler for group {group!r}"
    if not record.get("original_is_json"):
        return "skipped: original message was not JSON, so it cannot be replayed"
    try:
        event = EventEnvelope(**record["original"])
    except Exception as exc:  # noqa: BLE001 - reported to the operator, not hidden
        return f"skipped: not a valid envelope ({type(exc).__name__}: {exc})"
    try:
        await handler(event)
    except Exception as exc:  # noqa: BLE001 - the operator decides what to do next
        return f"failed again: {type(exc).__name__}: {exc}"
    return "replayed (or already processed; handlers dedup on event_id)"


def describe(record: dict[str, Any]) -> str:
    source = record.get("source", {})
    error = record.get("error", {})
    return (
        f"dlq@{record.get('dlq_offset')} group={record.get('consumer_group')} "
        f"from={source.get('topic')}[{source.get('partition')}]@{source.get('offset')} "
        f"event={_event_id(record)} {record.get('category')}: "
        f"{error.get('type')}: {error.get('message')}"
    )


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--group", help="only dead letters from this consumer group")
    parser.add_argument("--event-id", help="only this event")
    parser.add_argument("--dry-run", action="store_true", help="list, don't replay")
    args = parser.parse_args(argv)

    records = select(await read_dead_letters(), args.group, args.event_id)
    if not records:
        print("no matching dead letters")
        return 0
    failed = 0
    for record in records:
        line = describe(record)
        if args.dry_run:
            print(line)
            continue
        status = await replay_one(record)
        failed += status.startswith("failed")
        print(f"{line}\n    -> {status}")
    print(f"{len(records)} dead letter(s){'' if args.dry_run else f', {failed} failed again'}")
    # Non-zero exit when anything still fails, so this can gate a runbook step.
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
