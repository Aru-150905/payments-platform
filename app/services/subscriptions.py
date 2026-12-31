"""
Recurring payments orchestration. See docs/adr/0011-recurring-payments.md.

A subscription charge is not a new kind of money movement — it's an ordinary
Payment (app/services/payments.py), created and immediately captured, keyed
by (subscription_id, cycle_number) so a crash-and-retry can only ever repeat
the SAME cycle, never skip one or double-charge a different one.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import Subscription, SubscriptionStatus
from app.services import ledger, limits, payments


class SubscriptionError(Exception):
    pass


def charge_idempotency_key(subscription_id: uuid.UUID, cycle_number: int) -> str:
    return f"sub:{subscription_id}:cycle:{cycle_number}"


async def create_subscription(
    session: AsyncSession,
    *,
    idempotency_key: str,
    payer_account_id: uuid.UUID,
    payee_account_id: uuid.UUID,
    amount_minor: int,
    currency: str,
    interval_seconds: int,
) -> Subscription:
    existing = (
        await session.execute(
            select(Subscription).where(Subscription.idempotency_key == idempotency_key)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    # Same reasoning as payments.validate_transfer_accounts(): without this,
    # a subscription with a bogus or mismatched-currency account survives
    # creation (the accounts.id foreign key catches it, but as a raw
    # IntegrityError the idempotency-race except clause below mishandles),
    # then poisons every scheduler tick it's due in — charge_due() only
    # catches InsufficientFunds/SpendingLimitExceeded, so anything else
    # raised mid-batch rolls back every OTHER due subscription's charge in
    # the same tick, forever, every interval, until someone notices.
    accounts = await payments.accounts_by_id(
        session, {payer_account_id, payee_account_id}
    )
    for label, account_id in (("payer", payer_account_id), ("payee", payee_account_id)):
        account = accounts.get(account_id)
        if account is None:
            raise SubscriptionError(f"{label} account {account_id} not found")
        if account.currency != currency:
            raise SubscriptionError(
                f"{label} account is denominated in {account.currency}, "
                f"subscription currency is {currency}"
            )

    now = datetime.now(UTC)
    subscription = Subscription(
        idempotency_key=idempotency_key,
        payer_account_id=payer_account_id,
        payee_account_id=payee_account_id,
        amount_minor=amount_minor,
        currency=currency,
        interval_seconds=interval_seconds,
        # First charge happens on the scheduler's next pass that finds it
        # due, not at creation time — a subscription you just set up billing
        # you before its first interval has even started would be a
        # surprise, not a feature.
        next_run_at=now + timedelta(seconds=interval_seconds),
    )
    session.add(subscription)
    await session.flush()
    return subscription


async def cancel_subscription(session: AsyncSession, subscription_id: uuid.UUID) -> Subscription:
    subscription = (
        await session.execute(
            select(Subscription).where(Subscription.id == subscription_id).with_for_update()
        )
    ).scalar_one_or_none()
    if subscription is None:
        raise SubscriptionError(f"subscription {subscription_id} not found")
    subscription.status = SubscriptionStatus.CANCELLED
    return subscription


def next_state_after_charge(
    *,
    current_failure_count: int,
    current_next_run_at: datetime,
    interval_seconds: int,
    success: bool,
    max_failures: int,
) -> tuple[SubscriptionStatus, int, datetime]:
    """
    Pure: given the outcome of one charge attempt, what should the
    subscription's status/failure_count/next_run_at become? Pulled out of
    charge_due() so the pause-after-N-failures rule has a test that needs no
    database — see app/services/fraud.py's module docstring for the same
    reasoning applied here.

    Always advances next_run_at by exactly one interval regardless of
    success — a failed charge is retried on the SAME schedule, not sooner
    (no exponential backoff): this project's demo intervals can be as short
    as a few seconds, where backoff would mean almost nothing, and a fixed
    schedule is the simpler rule to explain and to test.
    """
    next_run_at = current_next_run_at + timedelta(seconds=interval_seconds)
    if success:
        return SubscriptionStatus.ACTIVE, 0, next_run_at
    failure_count = current_failure_count + 1
    status = (
        SubscriptionStatus.PAUSED if failure_count >= max_failures else SubscriptionStatus.ACTIVE
    )
    return status, failure_count, next_run_at


async def charge_due(session: AsyncSession, subscription: Subscription) -> bool:
    """
    Attempt exactly one cycle for a subscription already known to be due.
    Always advances cycle_number/next_run_at/failure_count/status; returns
    whether the charge succeeded. Caller (app/events/subscription_scheduler.py)
    owns the transaction, same convention as every other service function
    in this codebase.
    """
    next_cycle = subscription.cycle_number + 1
    idempotency_key = charge_idempotency_key(subscription.id, next_cycle)

    success = True
    try:
        payment = await payments.create_and_authorize(
            session,
            idempotency_key=idempotency_key,
            payer_account_id=subscription.payer_account_id,
            payee_account_id=subscription.payee_account_id,
            amount_minor=subscription.amount_minor,
            currency=subscription.currency,
        )
        # Authorize and capture in the same cycle — a subscription charge
        # has no separate fulfillment step to wait for the way a card
        # payment's shipment does, so there is nothing for a hold period to
        # buy here.
        await payments.capture(session, payment.id)
    except (ledger.LedgerError, payments.PaymentError, limits.SpendingLimitExceeded):
        # Every payment-level failure is "couldn't collect this cycle," not
        # "something is broken" — InsufficientFunds and SpendingLimitExceeded
        # are the common cases. SpendingLimitExceeded is listed explicitly
        # because it is its own Exception subclass, not a LedgerError or a
        # PaymentError (see app/services/limits.py) — the other two are
        # caught via their base classes on purpose, so this except clause
        # also covers whatever new PaymentError/LedgerError subclass gets
        # added later without needing to come back and edit this line.
        # app/events/subscription_scheduler.py's tick() charges every due
        # subscription in ONE transaction; a narrower except here that only
        # covers the two expected failures means anything else (a stale
        # account reference, a future currency-mismatch bug, whatever) is an
        # unhandled exception that propagates out of this loop, rolls back
        # the WHOLE tick — including every other subscription already
        # successfully charged in it — and repeats next interval, forever,
        # since the poisoned subscription never advances past this cycle.
        # One subscription's problem must never be able to block every other
        # subscription's billing.
        success = False

    new_status, new_failure_count, new_next_run_at = next_state_after_charge(
        current_failure_count=subscription.failure_count,
        current_next_run_at=subscription.next_run_at,
        interval_seconds=subscription.interval_seconds,
        success=success,
        max_failures=settings.subscription_max_failures,
    )
    subscription.cycle_number = next_cycle
    subscription.status = new_status
    subscription.failure_count = new_failure_count
    subscription.next_run_at = new_next_run_at
    return success
