"""
Fraud scoring rules.

Three pure functions do the actual thinking, kept free of the database for
the same reason app/services/ledger.py's validate_postings() is: a rule
about "is this suspicious" is exactly the kind of logic that looks right and
is subtly wrong in a case you didn't think to hand-trace, and a function you
can call directly from pytest with no setup is one you'll actually run
against enough cases to trust. evaluate_payment() below is the only impure
part — it fetches the numbers these functions need and turns their verdicts
into FlaggedPayment rows.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import FlaggedPayment, Payment, PaymentStatus

# --------------------------------------------------------------------------
# pure rules
# --------------------------------------------------------------------------


def score_velocity(recent_count: int, *, window_s: int, threshold: int) -> str | None:
    """Too many payments too fast from one account."""
    if recent_count >= threshold:
        return (
            f"{recent_count} payments from this account in the last "
            f"{window_s}s (threshold {threshold})"
        )
    return None


def score_amount_anomaly(
    amount_minor: int,
    historical_amounts: list[int],
    *,
    multiplier: float,
    min_history: int,
) -> str | None:
    """
    This payment vs. the account's own history. `historical_amounts` must
    NOT include the payment being scored — comparing an amount to a history
    that already contains it dilutes the very average it's being judged
    against, and a first-of-its-kind large payment would partly justify
    itself.
    """
    if len(historical_amounts) < min_history:
        return None
    average = sum(historical_amounts) / len(historical_amounts)
    if average > 0 and amount_minor > average * multiplier:
        return (
            f"amount {amount_minor} is {amount_minor / average:.1f}x this "
            f"account's average of {average:.0f} over its last "
            f"{len(historical_amounts)} payments"
        )
    return None


def score_rapid_void(void_count: int, *, window_s: int, threshold: int) -> str | None:
    """
    Repeated authorize-then-void looks like someone testing whether an
    account/funding source works, not someone actually trying to pay.
    """
    if void_count >= threshold:
        return (
            f"{void_count} voided payments from this account in the last "
            f"{window_s}s (threshold {threshold})"
        )
    return None


# --------------------------------------------------------------------------
# impure: gather the numbers, write the flags
# --------------------------------------------------------------------------


async def evaluate_payment(session: AsyncSession, payment_id: uuid.UUID) -> list[FlaggedPayment]:
    """
    Score one just-authorized payment against all three rules and persist a
    FlaggedPayment row per rule that fired. Called by
    app/events/fraud_consumer.py inside the same transaction as its dedup
    insert — same pattern as app/events/consumer.py's read-model projection.

    Never raises for "this payment doesn't exist any more" — a payment that
    was voided between being authorized and being scored (this consumer runs
    asynchronously, off the event stream) simply scores against whatever is
    true now; there is nothing unsafe about scoring a payment in a later
    state than the event that triggered the score.
    """
    payment = await session.get(Payment, payment_id)
    if payment is None:
        return []

    now = datetime.now(UTC)
    flags: list[FlaggedPayment] = []

    def flag(reason: str, detail: str) -> None:
        row = FlaggedPayment(payment_id=payment.id, reason=reason, detail=detail)
        session.add(row)
        flags.append(row)

    # --- velocity -----------------------------------------------------
    velocity_window_start = now - timedelta(seconds=settings.fraud_velocity_window_s)
    recent_count = (
        await session.execute(
            select(func.count()).select_from(Payment).where(
                Payment.payer_account_id == payment.payer_account_id,
                Payment.created_at >= velocity_window_start,
            )
        )
    ).scalar_one()
    detail = score_velocity(
        recent_count,
        window_s=settings.fraud_velocity_window_s,
        threshold=settings.fraud_velocity_threshold,
    )
    if detail:
        flag("velocity", detail)

    # --- amount anomaly -------------------------------------------------
    historical = (
        await session.execute(
            select(Payment.amount_minor)
            .where(
                Payment.payer_account_id == payment.payer_account_id,
                Payment.id != payment.id,
            )
            .order_by(Payment.created_at.desc())
            .limit(50)
        )
    ).scalars().all()
    detail = score_amount_anomaly(
        payment.amount_minor,
        list(historical),
        multiplier=settings.fraud_amount_multiplier,
        min_history=settings.fraud_amount_min_history,
    )
    if detail:
        flag("amount_anomaly", detail)

    # --- rapid authorize->void -------------------------------------------
    void_window_start = now - timedelta(seconds=settings.fraud_void_window_s)
    void_count = (
        await session.execute(
            select(func.count()).select_from(Payment).where(
                Payment.payer_account_id == payment.payer_account_id,
                Payment.status == PaymentStatus.VOIDED,
                Payment.updated_at >= void_window_start,
            )
        )
    ).scalar_one()
    detail = score_rapid_void(
        void_count,
        window_s=settings.fraud_void_window_s,
        threshold=settings.fraud_void_threshold,
    )
    if detail:
        flag("rapid_void", detail)

    if flags:
        await session.flush()
    return flags
