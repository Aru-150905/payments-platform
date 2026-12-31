"""
Split groups: create a named group of accounts, list its members, and get a
smart-settlement suggestion (the minimum-transfer version of who-pays-who).
See docs/adr/0014-groups-and-smart-settlement.md.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import require_api_key
from app.db.base import get_session
from app.db.models import SplitGroup
from app.services import ledger, limits, payments, split_groups

router = APIRouter(dependencies=[Depends(require_api_key)])


# --------------------------------------------------------------------------
# schemas
# --------------------------------------------------------------------------

class GroupIn(BaseModel):
    name: str = Field(max_length=128)
    member_account_ids: list[uuid.UUID] = Field(min_length=1)


class GroupOut(BaseModel):
    id: uuid.UUID
    name: str
    member_account_ids: list[uuid.UUID]


class AddMemberIn(BaseModel):
    account_id: uuid.UUID


class SettleTransferIn(BaseModel):
    debtor_account_id: uuid.UUID
    creditor_account_id: uuid.UUID
    amount_minor: int = Field(gt=0)


class TransferOut(BaseModel):
    debtor_account_id: uuid.UUID
    creditor_account_id: uuid.UUID
    amount_minor: int


class SettlementOut(BaseModel):
    group_id: uuid.UUID
    # Positive = this account is owed money overall; negative = it owes.
    net_balances: dict[uuid.UUID, int]
    transfers: list[TransferOut]


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------

@router.post("/groups", response_model=GroupOut, status_code=201)
async def create_group(body: GroupIn, session: AsyncSession = Depends(get_session)):
    try:
        async with session.begin():
            group = await split_groups.create_group(
                session, name=body.name, member_account_ids=body.member_account_ids
            )
            member_ids = await split_groups.list_members(session, group.id)
    except split_groups.SplitGroupError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return GroupOut(id=group.id, name=group.name, member_account_ids=member_ids)


@router.get("/groups/{group_id}", response_model=GroupOut)
async def get_group(group_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    group = await session.get(SplitGroup, group_id)
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"group {group_id} not found")
    member_ids = await split_groups.list_members(session, group_id)
    return GroupOut(id=group.id, name=group.name, member_account_ids=member_ids)


@router.get("/groups", response_model=list[GroupOut])
async def list_groups(session: AsyncSession = Depends(get_session)):
    rows = (
        await session.execute(select(SplitGroup).order_by(SplitGroup.created_at.desc()).limit(200))
    ).scalars().all()
    out = []
    for group in rows:
        member_ids = await split_groups.list_members(session, group.id)
        out.append(GroupOut(id=group.id, name=group.name, member_account_ids=member_ids))
    return out


@router.post("/groups/{group_id}/members", response_model=GroupOut)
async def add_member(
    group_id: uuid.UUID, body: AddMemberIn, session: AsyncSession = Depends(get_session)
):
    try:
        async with session.begin():
            await split_groups.add_member(session, group_id=group_id, account_id=body.account_id)
    except split_groups.SplitGroupError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return await get_group(group_id, session)


@router.get("/groups/{group_id}/settlement", response_model=SettlementOut)
async def get_settlement(group_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    """
    The "smart balancing" endpoint: net balances across every unsettled
    share in the group's splits (minus every already-recorded
    GroupSettlement — see that model's docstring), then the minimum-
    transfer suggestion app/domain/settlement.py computes from them.
    Read-only — this only SUGGESTS transfers; actually paying one is
    POST /groups/{group_id}/settle below, same "a suggestion, not a
    requirement" rule as bill_split_ai.py's suggest_split().
    """
    balances = await split_groups.group_net_balances(session, group_id)
    transfers = await split_groups.group_settlement(session, group_id)
    return SettlementOut(
        group_id=group_id,
        net_balances={uuid.UUID(str(k)): v for k, v in balances.items()},
        transfers=[
            TransferOut(
                debtor_account_id=uuid.UUID(t.debtor),
                creditor_account_id=uuid.UUID(t.creditor),
                amount_minor=t.amount_minor,
            )
            for t in transfers
        ],
    )


@router.post("/groups/{group_id}/settle", response_model=SettlementOut)
async def settle_transfer(
    group_id: uuid.UUID,
    body: SettleTransferIn,
    session: AsyncSession = Depends(get_session),
    idempotency_key: str = Header(..., alias="Idempotency-Key", max_length=128),
):
    """
    Pay one smart-settlement transfer for real (authorize + capture, same
    as any other payment) and record it so /groups/{group_id}/settlement
    stops suggesting a debt that's already been paid. Returns the refreshed
    settlement, not just the payment — the frontend's whole reason for
    calling this is to see the updated numbers.
    """
    try:
        async with session.begin():
            await split_groups.settle_transfer(
                session,
                group_id=group_id,
                debtor_account_id=body.debtor_account_id,
                creditor_account_id=body.creditor_account_id,
                amount_minor=body.amount_minor,
                idempotency_key=idempotency_key,
            )
    except (split_groups.NothingToSettle, payments.IdempotencyKeyReused) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except IntegrityError as exc:
        # Retries in one group queue on its lock, so losing the race for a key
        # means it went to a payment outside this group.
        raise HTTPException(
            status.HTTP_409_CONFLICT, "this Idempotency-Key was used for another payment"
        ) from exc
    except split_groups.SplitGroupError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except (ledger.InsufficientFunds, limits.SpendingLimitExceeded) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except (ledger.LedgerError, payments.PaymentError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return await get_settlement(group_id, session)
