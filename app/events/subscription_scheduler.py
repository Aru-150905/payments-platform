"""
The subscription scheduler. Run with: python -m app.events.subscription_scheduler

Wakes up every `subscription_scheduler_interval_s` seconds, finds active
subscriptions whose next_run_at has arrived, and charges exactly one cycle
for each. Not a Kafka consumer — a subscription firing is driven by the
clock, not by an event, so there is nothing here for a topic to carry. The
Payment that charge_due() creates goes through the ordinary outbox path like
any other payment; this process never touches Kafka directly, same as every
other write path in this codebase (invariant 6 in CLAUDE.md).
"""

from __future__ import annotations

import asyncio
import logging
import signal
from datetime import UTC, datetime

from prometheus_client import start_http_server
from sqlalchemy import select

from app.core.config import settings
from app.db.base import SessionLocal
from app.db.models import Subscription, SubscriptionStatus
from app.services import subscriptions

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("subscription_scheduler")

# Reuses the relay's metrics port range convention (see app/core/config.py's
# comment on relay_metrics_port/consumer_metrics_port): a standalone process
# outside the FastAPI app needs its own scrape endpoint.
SCHEDULER_METRICS_PORT = 9104


async def tick() -> int:
    """
    One pass: charge every subscription that is due right now. Returns how
    many were processed. FOR UPDATE SKIP LOCKED, same tool
    app/services/trading.py's book lock and Postgres itself use for "more
    than one worker might grab this row" — a second scheduler instance
    (there should only ever be one, but SKIP LOCKED costs nothing when
    there isn't) would skip rows this one already has locked instead of
    blocking on them.
    """
    now = datetime.now(UTC)
    charged = 0
    async with SessionLocal() as session:
        async with session.begin():
            due = (
                await session.execute(
                    select(Subscription)
                    .where(
                        Subscription.status == SubscriptionStatus.ACTIVE,
                        Subscription.next_run_at <= now,
                    )
                    .with_for_update(skip_locked=True)
                )
            ).scalars().all()

            for subscription in due:
                success = await subscriptions.charge_due(session, subscription)
                charged += 1
                log.info(
                    "subscription %s cycle %s: %s",
                    subscription.id, subscription.cycle_number,
                    "charged" if success else "failed",
                )
    return charged


async def run() -> None:
    start_http_server(SCHEDULER_METRICS_PORT)
    log.info(
        "subscription scheduler started, interval=%ss",
        settings.subscription_scheduler_interval_s,
    )

    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stopping.set)

    while not stopping.is_set():
        try:
            await tick()
        except Exception:
            log.exception("scheduler tick failed")
        try:
            await asyncio.wait_for(
                stopping.wait(), timeout=settings.subscription_scheduler_interval_s
            )
        except TimeoutError:
            pass
    log.info("subscription scheduler stopped")


if __name__ == "__main__":
    asyncio.run(run())
