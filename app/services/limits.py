"""
Spending limits. See docs/adr/0013-spending-limits.md.

Checked in app/services/payments.py's create_and_authorize(), BEFORE
ledger.post() is ever called — a rejected payment here never locks an
account, never writes a ledger row, and never has anything to roll back.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Account, AccountLimit, Payment, PaymentStatus


class AccountNotFound(Exception):
    pass


class SpendingLimitExceeded(Exception):
    def __init__(self, *, window: str, spent: int, amount: int, limit: int):
        self.window = window
        self.spent = spent
        self.amount = amount
        self.limit = limit
        super().__init__(
            f"{window} limit exceeded: already spent {spent}, this payment adds "
            f"{amount}, limit is {limit}"
        )


def would_exceed(*, spent_so_far: int, new_amount: int, limit: int | None) -> bool:
    """Pure: no limit configured (None) never exceeds — see AccountLimit's
    docstring for why "no row"/"no limit" is None, not a sentinel number."""
    if limit is None:
        return False
    return spent_so_far + new_amount > limit


def _window_start(now: datetime, *, monthly: bool) -> datetime:
    if monthly:
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


async def _spent_since(session: AsyncSession, account_id: uuid.UUID, since: datetime) -> int:
    # AUTHORIZED counts, not just CAPTURED — an authorization already
    # reserves the funds (see app/services/payments.py's module docstring),
    # so it already counts against how much this account has committed to
    # spend in the window, whether or not it's been captured yet.
    total = (
        await session.execute(
            select(func.coalesce(func.sum(Payment.amount_minor), 0)).where(
                Payment.payer_account_id == account_id,
                Payment.status.in_([PaymentStatus.AUTHORIZED, PaymentStatus.CAPTURED]),
                Payment.created_at >= since,
            )
        )
    ).scalar_one()
    return int(total)


async def check_limit(
    session: AsyncSession, *, account_id: uuid.UUID, amount_minor: int
) -> None:
    """Raises SpendingLimitExceeded if this payment would push the account
    over either configured window. No row for this account -> no limits,
    returns immediately without a query for the spent total at all."""
    account_limit = await session.get(AccountLimit, account_id)
    if account_limit is None:
        return

    now = datetime.now(UTC)

    if account_limit.daily_limit_minor is not None:
        spent = await _spent_since(session, account_id, _window_start(now, monthly=False))
        if would_exceed(
            spent_so_far=spent, new_amount=amount_minor, limit=account_limit.daily_limit_minor
        ):
            raise SpendingLimitExceeded(
                window="daily", spent=spent, amount=amount_minor,
                limit=account_limit.daily_limit_minor,
            )

    if account_limit.monthly_limit_minor is not None:
        spent = await _spent_since(session, account_id, _window_start(now, monthly=True))
        if would_exceed(
            spent_so_far=spent, new_amount=amount_minor, limit=account_limit.monthly_limit_minor
        ):
            raise SpendingLimitExceeded(
                window="monthly", spent=spent, amount=amount_minor,
                limit=account_limit.monthly_limit_minor,
            )


async def get_limit_status(
    session: AsyncSession, account_id: uuid.UUID
) -> tuple[AccountLimit | None, int, int]:
    """
    (the configured limit row, if any; how much has been spent today; how
    much has been spent this month) — spent totals are always computed,
    even with no limit row, so the frontend can show "spent so far" on any
    account, not only ones with a cap configured.
    """
    now = datetime.now(UTC)
    account_limit = await session.get(AccountLimit, account_id)
    spent_today = await _spent_since(session, account_id, _window_start(now, monthly=False))
    spent_month = await _spent_since(session, account_id, _window_start(now, monthly=True))
    return account_limit, spent_today, spent_month


async def set_limit(
    session: AsyncSession,
    *,
    account_id: uuid.UUID,
    daily_limit_minor: int | None,
    monthly_limit_minor: int | None,
) -> AccountLimit | None:
    """
    Passing both as None means "remove the limit," not "set it to zero
    limits" — ck_account_limits_at_least_one forbids a row with neither
    column set, so that case deletes the row instead of writing one the
    database would reject anyway.
    """
    # Same shape of bug as payments/subscriptions/bill_splits: without this,
    # a nonexistent account_id survives to account_limits.account_id's
    # foreign key and comes back as a raw, unhandled IntegrityError — this
    # endpoint has no idempotency-key race to conflate it with, so it was
    # an even more direct 500 than those.
    if await session.get(Account, account_id) is None:
        raise AccountNotFound(f"account {account_id} not found")

    account_limit = await session.get(AccountLimit, account_id)
    if daily_limit_minor is None and monthly_limit_minor is None:
        if account_limit is not None:
            await session.delete(account_limit)
            await session.flush()
        return None

    if account_limit is None:
        account_limit = AccountLimit(account_id=account_id)
        session.add(account_limit)
    account_limit.daily_limit_minor = daily_limit_minor
    account_limit.monthly_limit_minor = monthly_limit_minor
    await session.flush()
    return account_limit
