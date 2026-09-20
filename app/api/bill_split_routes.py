from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import require_api_key
from app.db.base import get_session
from app.db.models import BillShare, BillSplit
from app.services import bill_split_ai, bill_splits, ledger, limits, payments

router = APIRouter(dependencies=[Depends(require_api_key)])


# --------------------------------------------------------------------------
# schemas
# --------------------------------------------------------------------------

class ParticipantIn(BaseModel):
    account_id: uuid.UUID
    name: str = Field(max_length=64)


class SuggestSplitIn(BaseModel):
    description: str = Field(default="", max_length=2000)
    total_minor: int = Field(gt=0)
    participants: list[ParticipantIn] = Field(min_length=1)


class SuggestSplitOut(BaseModel):
    shares: dict[uuid.UUID, int]
    unallocated_minor: int
    method: str
    note: str


class ShareIn(BaseModel):
    account_id: uuid.UUID
    share_minor: int = Field(gt=0)


class BillSplitIn(BaseModel):
    payer_account_id: uuid.UUID
    description: str = Field(max_length=256)
    total_minor: int = Field(gt=0)
    currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")
    shares: list[ShareIn] = Field(min_length=1)


class BillShareOut(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    share_minor: int
    status: str
    settled_payment_id: uuid.UUID | None

    @classmethod
    def of(cls, s: BillShare) -> BillShareOut:
        return cls(
            id=s.id, account_id=s.account_id, share_minor=s.share_minor,
            status=s.status.value, settled_payment_id=s.settled_payment_id,
        )


class BillSplitOut(BaseModel):
    id: uuid.UUID
    payer_account_id: uuid.UUID
    description: str
    total_minor: int
    currency: str
    shares: list[BillShareOut]

    @classmethod
    def of(cls, split: BillSplit, shares: list[BillShare]) -> BillSplitOut:
        return cls(
            id=split.id, payer_account_id=split.payer_account_id,
            description=split.description, total_minor=split.total_minor,
            currency=split.currency, shares=[BillShareOut.of(s) for s in shares],
        )


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------

@router.post("/bill-splits/suggest", response_model=SuggestSplitOut)
async def suggest_split(body: SuggestSplitIn):
    """
    Read-only: turns a free-text description into a proposed per-person
    split. Never writes anything — see app/services/bill_split_ai.py for why
    this is a best-effort heuristic, not a guarantee, and always returns
    something usable (an even split, worst case) rather than an error.
    """
    participants = [
        bill_split_ai.Participant(account_id=str(p.account_id), name=p.name)
        for p in body.participants
    ]
    suggestion = bill_split_ai.suggest_split(body.description, body.total_minor, participants)
    return SuggestSplitOut(
        shares={uuid.UUID(k): v for k, v in suggestion.shares.items()},
        unallocated_minor=suggestion.unallocated_minor,
        method=suggestion.method,
        note=suggestion.note,
    )


@router.post("/bill-splits", response_model=BillSplitOut, status_code=201)
async def create_bill_split(
    body: BillSplitIn,
    session: AsyncSession = Depends(get_session),
    idempotency_key: str = Header(..., alias="Idempotency-Key", max_length=128),
):
    try:
        async with session.begin():
            split = await bill_splits.create_bill_split(
                session,
                idempotency_key=idempotency_key,
                payer_account_id=body.payer_account_id,
                description=body.description,
                total_minor=body.total_minor,
                currency=body.currency,
                shares={s.account_id: s.share_minor for s in body.shares},
            )
    except IntegrityError:
        existing = (
            await session.execute(
                select(BillSplit).where(BillSplit.idempotency_key == idempotency_key)
            )
        ).scalar_one()
        split = existing
    except bill_splits.BillSplitError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    shares = (
        await session.execute(select(BillShare).where(BillShare.bill_split_id == split.id))
    ).scalars().all()
    return BillSplitOut.of(split, list(shares))


@router.get("/bill-splits", response_model=list[BillSplitOut])
async def list_bill_splits(session: AsyncSession = Depends(get_session)):
    rows = (
        await session.execute(
            select(BillSplit).order_by(BillSplit.created_at.desc()).limit(200)
        )
    ).scalars().all()
    out = []
    for split in rows:
        shares = (
            await session.execute(select(BillShare).where(BillShare.bill_split_id == split.id))
        ).scalars().all()
        out.append(BillSplitOut.of(split, list(shares)))
    return out


@router.post("/bill-splits/shares/{share_id}/settle", response_model=BillShareOut)
async def settle_share(
    share_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    idempotency_key: str = Header(..., alias="Idempotency-Key", max_length=128),
):
    try:
        async with session.begin():
            share = await bill_splits.settle_share(
                session, share_id=share_id, idempotency_key=idempotency_key
            )
    except bill_splits.BillSplitError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except (ledger.InsufficientFunds, limits.SpendingLimitExceeded) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except (ledger.LedgerError, payments.PaymentError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return BillShareOut.of(share)
