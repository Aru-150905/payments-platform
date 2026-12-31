from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import require_api_key
from app.db.base import get_session
from app.db.models import Subscription
from app.services import subscriptions

router = APIRouter(dependencies=[Depends(require_api_key)])


class SubscriptionIn(BaseModel):
    payer_account_id: uuid.UUID
    payee_account_id: uuid.UUID
    amount_minor: int = Field(gt=0)
    currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")
    interval_seconds: int = Field(gt=0)

    @model_validator(mode="after")
    def _payer_and_payee_differ(self) -> SubscriptionIn:
        if self.payer_account_id == self.payee_account_id:
            raise ValueError("payer_account_id and payee_account_id must differ")
        return self


class SubscriptionOut(BaseModel):
    id: uuid.UUID
    payer_account_id: uuid.UUID
    payee_account_id: uuid.UUID
    amount_minor: int
    currency: str
    interval_seconds: int
    next_run_at: str
    cycle_number: int
    failure_count: int
    status: str

    @classmethod
    def of(cls, s: Subscription) -> SubscriptionOut:
        return cls(
            id=s.id, payer_account_id=s.payer_account_id, payee_account_id=s.payee_account_id,
            amount_minor=s.amount_minor, currency=s.currency,
            interval_seconds=s.interval_seconds, next_run_at=s.next_run_at.isoformat(),
            cycle_number=s.cycle_number, failure_count=s.failure_count,
            status=s.status.value,
        )


@router.post("/subscriptions", response_model=SubscriptionOut, status_code=201)
async def create_subscription(
    body: SubscriptionIn,
    session: AsyncSession = Depends(get_session),
    idempotency_key: str = Header(..., alias="Idempotency-Key", max_length=128),
):
    try:
        async with session.begin():
            subscription = await subscriptions.create_subscription(
                session,
                idempotency_key=idempotency_key,
                payer_account_id=body.payer_account_id,
                payee_account_id=body.payee_account_id,
                amount_minor=body.amount_minor,
                currency=body.currency,
                interval_seconds=body.interval_seconds,
            )
    except IntegrityError:
        # Same race as create_payment()/create_order(): two concurrent
        # requests on the same Idempotency-Key both passed the initial
        # existence check before either committed.
        existing = (
            await session.execute(
                select(Subscription).where(Subscription.idempotency_key == idempotency_key)
            )
        ).scalar_one()
        return SubscriptionOut.of(existing)
    except subscriptions.SubscriptionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return SubscriptionOut.of(subscription)


@router.get("/subscriptions", response_model=list[SubscriptionOut])
async def list_subscriptions(session: AsyncSession = Depends(get_session)):
    rows = (
        await session.execute(
            select(Subscription).order_by(Subscription.created_at.desc()).limit(500)
        )
    ).scalars().all()
    return [SubscriptionOut.of(s) for s in rows]


@router.post("/subscriptions/{subscription_id}/cancel", response_model=SubscriptionOut)
async def cancel_subscription(
    subscription_id: uuid.UUID, session: AsyncSession = Depends(get_session)
):
    try:
        async with session.begin():
            subscription = await subscriptions.cancel_subscription(session, subscription_id)
    except subscriptions.SubscriptionError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return SubscriptionOut.of(subscription)
