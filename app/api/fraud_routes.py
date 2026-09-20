"""
Fraud review endpoints. Separate file, same reasoning as trading_routes.py:
a different bounded context, registered as its own router in app/main.py.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import require_api_key
from app.db.base import get_session
from app.db.models import FlaggedPayment, FlaggedPaymentStatus, Payment
from app.domain.state_machine import IllegalTransition
from app.services import ledger, payments

router = APIRouter(dependencies=[Depends(require_api_key)])


class FlaggedPaymentOut(BaseModel):
    id: uuid.UUID
    payment_id: uuid.UUID
    reason: str
    detail: str
    status: str
    payment_status: str
    amount_minor: int
    currency: str

    @classmethod
    def of(cls, flag: FlaggedPayment, payment: Payment) -> FlaggedPaymentOut:
        return cls(
            id=flag.id, payment_id=flag.payment_id, reason=flag.reason,
            detail=flag.detail, status=flag.status.value,
            payment_status=payment.status.value,
            amount_minor=payment.amount_minor, currency=payment.currency,
        )


@router.get("/fraud/flags", response_model=list[FlaggedPaymentOut])
async def list_flags(
    flag_status: FlaggedPaymentStatus | None = None,
    session: AsyncSession = Depends(get_session),
):
    query = (
        select(FlaggedPayment, Payment)
        .join(Payment, Payment.id == FlaggedPayment.payment_id)
        .order_by(FlaggedPayment.created_at.desc())
        .limit(500)
    )
    if flag_status is not None:
        query = query.where(FlaggedPayment.status == flag_status)
    rows = (await session.execute(query)).all()
    return [FlaggedPaymentOut.of(flag, payment) for flag, payment in rows]


@router.post("/fraud/flags/{flag_id}/approve", response_model=FlaggedPaymentOut)
async def approve_flag(flag_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    """Reviewer looked at it, decided it's fine. No ledger effect — the
    payment already went through; this just closes the review."""
    async with session.begin():
        flag = await _locked_flag(session, flag_id)
        flag.status = FlaggedPaymentStatus.APPROVED
        flag.resolved_at = datetime.now(UTC)
        payment = await session.get(Payment, flag.payment_id)
    return FlaggedPaymentOut.of(flag, payment)


@router.post("/fraud/flags/{flag_id}/block", response_model=FlaggedPaymentOut)
async def block_flag(flag_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    """
    Reviewer decided this really was bad: void the underlying payment (the
    same reversal any other authorized payment gets — see
    app/services/payments.py's void()) and mark the flag blocked. If the
    payment already moved past AUTHORIZED (captured, or already voided) the
    state machine rejects the void with IllegalTransition, surfaced as a 409
    rather than silently marking the flag blocked while the money already
    moved.
    """
    try:
        async with session.begin():
            flag = await _locked_flag(session, flag_id)
            payment = await payments.void(session, flag.payment_id)
            flag.status = FlaggedPaymentStatus.BLOCKED
            flag.resolved_at = datetime.now(UTC)
    except IllegalTransition as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except (ledger.LedgerError, payments.PaymentError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return FlaggedPaymentOut.of(flag, payment)


async def _locked_flag(session: AsyncSession, flag_id: uuid.UUID) -> FlaggedPayment:
    flag = (
        await session.execute(
            select(FlaggedPayment).where(FlaggedPayment.id == flag_id).with_for_update()
        )
    ).scalar_one_or_none()
    if flag is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "flag not found")
    if flag.status != FlaggedPaymentStatus.PENDING:
        raise HTTPException(status.HTTP_409_CONFLICT, "flag already resolved")
    return flag
