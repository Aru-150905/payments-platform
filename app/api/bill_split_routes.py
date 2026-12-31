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
    # Optional — see docs/adr/0014-groups-and-smart-settlement.md. A split
    # has never required a group and still doesn't; this only opts it into
    # that group's net-balance/settlement calculation.
    group_id: uuid.UUID | None = None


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
    group_id: uuid.UUID | None
    # True once the group has started settling up: open shares are then paid
    # from the group's plan, and settling one directly is refused.
    settles_via_group: bool
    shares: list[BillShareOut]

    @classmethod
    def of(
        cls, split: BillSplit, shares: list[BillShare], *, settles_via_group: bool
    ) -> BillSplitOut:
        return cls(
            id=split.id, payer_account_id=split.payer_account_id,
            description=split.description, total_minor=split.total_minor,
            currency=split.currency, group_id=split.group_id,
            settles_via_group=settles_via_group,
            shares=[BillShareOut.of(s) for s in shares],
        )


class VoiceSplitIn(BaseModel):
    # What the browser's speech-to-text produced (or what was typed instead
    # — the endpoint doesn't care which, it only ever sees text).
    utterance: str = Field(max_length=2000)
    speaker_account_id: uuid.UUID
    speaker_name: str = Field(max_length=64)
    contacts: list[ParticipantIn] = Field(default_factory=list)


class VoiceSplitOut(BaseModel):
    payer_account_id: uuid.UUID | None
    total_minor: int | None
    participant_account_ids: list[uuid.UUID]
    note: str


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


@router.post("/bill-splits/parse-voice", response_model=VoiceSplitOut)
async def parse_voice(body: VoiceSplitIn):
    """
    Read-only, same "suggestion, not a requirement" contract as
    /bill-splits/suggest — turns whatever the browser's Web Speech API
    transcribed (or plain typed text; this endpoint can't tell the
    difference and doesn't need to) into a draft payer/total/participant
    set for the frontend to show and let the user fix before anything is
    created. See app/services/bill_split_ai.py::parse_voice_split() for why
    the payer resolution is the one thing this doesn't silently guess at.
    """
    speaker = bill_split_ai.Participant(
        account_id=str(body.speaker_account_id), name=body.speaker_name
    )
    contacts = [
        bill_split_ai.Participant(account_id=str(c.account_id), name=c.name)
        for c in body.contacts
    ]
    result = bill_split_ai.parse_voice_split(body.utterance, speaker, contacts)
    return VoiceSplitOut(
        payer_account_id=uuid.UUID(result.payer.account_id) if result.payer else None,
        total_minor=result.total_minor,
        participant_account_ids=[uuid.UUID(p.account_id) for p in result.participants],
        note=result.note,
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
                group_id=body.group_id,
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
    settling = await bill_splits.groups_settling_up(
        session, {split.group_id} if split.group_id else set()
    )
    return BillSplitOut.of(split, list(shares), settles_via_group=split.group_id in settling)


@router.get("/bill-splits", response_model=list[BillSplitOut])
async def list_bill_splits(session: AsyncSession = Depends(get_session)):
    rows = (
        await session.execute(
            select(BillSplit).order_by(BillSplit.created_at.desc()).limit(200)
        )
    ).scalars().all()

    # One query for all shares, not one per split (that was N+1 — up to 201
    # round trips for a 200-row page). bill_split_id is already indexed
    # (see app/db/models.py), so this is a single indexed IN-list scan.
    split_ids = [split.id for split in rows]
    shares_by_split: dict[uuid.UUID, list[BillShare]] = {sid: [] for sid in split_ids}
    if split_ids:
        all_shares = (
            await session.execute(select(BillShare).where(BillShare.bill_split_id.in_(split_ids)))
        ).scalars().all()
        for share in all_shares:
            shares_by_split[share.bill_split_id].append(share)

    settling = await bill_splits.groups_settling_up(
        session, {split.group_id for split in rows if split.group_id}
    )
    return [
        BillSplitOut.of(
            split, shares_by_split[split.id], settles_via_group=split.group_id in settling
        )
        for split in rows
    ]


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
    except (bill_splits.SettledViaGroup, payments.IdempotencyKeyReused) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "this Idempotency-Key was used for another payment"
        ) from exc
    except bill_splits.BillSplitError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except (ledger.InsufficientFunds, limits.SpendingLimitExceeded) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except (ledger.LedgerError, payments.PaymentError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return BillShareOut.of(share)
