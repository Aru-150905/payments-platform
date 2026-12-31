from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import require_api_key
from app.db.base import get_session
from app.db.models import Account, AccountType, Balance, Payment
from app.domain.state_machine import IllegalTransition
from app.services import ledger, limits, payments

# Applied to every route below, not per-endpoint — see ADR 0007 Decision 4.
# /health/* and /metrics are defined directly on `app` in main.py, outside
# this router, and deliberately stay unauthenticated (a load balancer and
# Prometheus can't be handed an API key to poll them with).
router = APIRouter(dependencies=[Depends(require_api_key)])


# --------------------------------------------------------------------------
# schemas
# --------------------------------------------------------------------------

class AccountIn(BaseModel):
    # max_length matches accounts.owner_id/name's actual VARCHAR sizes
    # (app/db/models.py) — without this, a too-long value reaches the
    # database as a raw length-violation error the global handler in
    # main.py can only report as "internal server error", instead of a
    # 422 naming the actual field and limit.
    owner_id: str = Field(max_length=64)
    name: str = Field(max_length=128)
    account_type: AccountType = AccountType.LIABILITY
    # Same pattern as accounts.currency's own CHECK constraint
    # (ck_accounts_currency_iso) — an ISO code or an instrument symbol,
    # see ADR 0008 Decision 4. Validating it here means a malformed value
    # 422s with a specific message instead of reaching that constraint at
    # all.
    currency: str = Field(default="INR", pattern=r"^[A-Z0-9]{1,16}$")
    allow_negative: bool = False


class AccountOut(BaseModel):
    id: uuid.UUID
    owner_id: str
    name: str
    currency: str
    balance_minor: int


class PaymentIn(BaseModel):
    payer_account_id: uuid.UUID
    payee_account_id: uuid.UUID
    # Minor units, so the API can never be handed 19.99 and round it.
    amount_minor: int = Field(gt=0)
    # payments.currency has no DB-level CHECK (just a VARCHAR(3) length),
    # unlike accounts/instruments — the pattern here is this project's own
    # ISO-code convention made explicit, not a constraint being mirrored.
    currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")

    @model_validator(mode="after")
    def _payer_and_payee_differ(self) -> PaymentIn:
        # Mirrors ck_payment_distinct_accounts (migration 0001) at the API
        # boundary — without this, submitting the same account twice
        # reaches that CHECK constraint as a raw IntegrityError instead of
        # a 422 that says what's actually wrong.
        if self.payer_account_id == self.payee_account_id:
            raise ValueError("payer_account_id and payee_account_id must differ")
        return self


class PaymentOut(BaseModel):
    id: uuid.UUID
    status: str
    amount_minor: int
    currency: str

    @classmethod
    def of(cls, p: Payment) -> PaymentOut:
        return cls(
            id=p.id, status=p.status.value,
            amount_minor=p.amount_minor, currency=p.currency,
        )


# --------------------------------------------------------------------------
# accounts
# --------------------------------------------------------------------------

@router.post("/accounts", response_model=AccountOut, status_code=201)
async def create_account(body: AccountIn, session: AsyncSession = Depends(get_session)):
    try:
        async with session.begin():
            account = Account(**body.model_dump())
            session.add(account)
            await session.flush()
            # Every account gets its balance row up front, so ledger.post() can
            # assume it exists and lock it. Creating it lazily would mean two
            # concurrent first-postings racing to insert the same row.
            session.add(
                Balance(
                    account_id=account.id,
                    currency=account.currency,
                    balance_minor=0,
                )
            )
    except IntegrityError as exc:
        # uq_accounts_owner_name_currency (migration 0003, added for
        # app/services/trading.py's position-account race) fires here too —
        # this endpoint has no other uniqueness check, so a plain duplicate
        # (owner_id, name, currency) previously reached the database as the
        # first thing to catch it. Before that constraint existed nothing
        # ever collided here, so this path was never exercised. A 409 with
        # the actual conflicting fields, not a raw 500 — the caller sent a
        # well-formed request; the world already has this account.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"an account already exists for owner '{body.owner_id}' named "
            f"'{body.name}' in {body.currency}",
        ) from exc

    return AccountOut(
        id=account.id, owner_id=account.owner_id, name=account.name,
        currency=account.currency, balance_minor=0,
    )


@router.get("/accounts", response_model=list[AccountOut])
async def list_accounts(
    owner_id: str | None = None,
    q: str | None = Query(default=None, max_length=64),
    session: AsyncSession = Depends(get_session),
):
    """
    Read-only, for the frontend's account picker/table — nothing else in
    this codebase needed "every account," only "one account by id," which
    is why this didn't exist before. A single join against Balance instead
    of N+1 calls to ledger.get_balance() per row.

    `q` is also this system's whole "contact search" — see ADR 0014
    Decision 1 for why owner_id doubles as the only concept of "person"/
    "contact" this platform has, so searching for a contact by name IS
    searching accounts.owner_id, no separate directory to keep in sync.
    Case-insensitive substring match, capped at 20 results — a typeahead
    doesn't need 500 rows the way the unfiltered list view might.
    """
    query = select(Account, Balance).join(Balance, Balance.account_id == Account.id)
    if owner_id is not None:
        query = query.where(Account.owner_id == owner_id)
    if q is not None:
        query = query.where(Account.owner_id.ilike(f"%{q}%"))
    result_limit = 20 if q is not None else 500
    rows = (
        await session.execute(query.order_by(Account.created_at.desc()).limit(result_limit))
    ).all()
    return [
        AccountOut(
            id=a.id, owner_id=a.owner_id, name=a.name,
            currency=a.currency, balance_minor=b.balance_minor,
        )
        for a, b in rows
    ]


@router.get("/accounts/{account_id}/balance")
async def get_balance(account_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    try:
        balance = await ledger.get_balance(session, account_id)
        return {"account_id": account_id, "balance_minor": balance}
    except ledger.LedgerError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


# --------------------------------------------------------------------------
# spending limits — see docs/adr/0013-spending-limits.md
# --------------------------------------------------------------------------

class AccountLimitIn(BaseModel):
    # Both optional and both nullable: send neither to clear the limit
    # entirely (see app/services/limits.py's set_limit()), send one to cap
    # only that window.
    daily_limit_minor: int | None = Field(default=None, gt=0)
    monthly_limit_minor: int | None = Field(default=None, gt=0)


class AccountLimitOut(BaseModel):
    account_id: uuid.UUID
    daily_limit_minor: int | None
    monthly_limit_minor: int | None
    spent_today_minor: int
    spent_this_month_minor: int


@router.put("/accounts/{account_id}/limit", response_model=AccountLimitOut)
async def set_account_limit(
    account_id: uuid.UUID, body: AccountLimitIn, session: AsyncSession = Depends(get_session)
):
    try:
        async with session.begin():
            await limits.set_limit(
                session, account_id=account_id,
                daily_limit_minor=body.daily_limit_minor,
                monthly_limit_minor=body.monthly_limit_minor,
            )
    except limits.AccountNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return await get_account_limit(account_id, session)


@router.get("/accounts/{account_id}/limit", response_model=AccountLimitOut)
async def get_account_limit(account_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    account_limit, spent_today, spent_month = await limits.get_limit_status(session, account_id)
    return AccountLimitOut(
        account_id=account_id,
        daily_limit_minor=account_limit.daily_limit_minor if account_limit else None,
        monthly_limit_minor=account_limit.monthly_limit_minor if account_limit else None,
        spent_today_minor=spent_today,
        spent_this_month_minor=spent_month,
    )


# --------------------------------------------------------------------------
# payments
# --------------------------------------------------------------------------

@router.post("/payments", response_model=PaymentOut, status_code=201)
async def create_payment(
    body: PaymentIn,
    session: AsyncSession = Depends(get_session),
    # Required, not optional. Making idempotency opt-in means every client that
    # forgets the header can double-charge someone on a flaky connection.
    # max_length matches ledger_transactions/payments.idempotency_key's
    # actual VARCHAR(128) — same reasoning as AccountIn's field limits above.
    idempotency_key: str = Header(..., alias="Idempotency-Key", max_length=128),
):
    try:
        async with session.begin():
            payment = await payments.create_and_authorize(
                session,
                idempotency_key=idempotency_key,
                payer_account_id=body.payer_account_id,
                payee_account_id=body.payee_account_id,
                amount_minor=body.amount_minor,
                currency=body.currency,
            )
    except IntegrityError:
        # Lost a race against a concurrent request carrying the same
        # Idempotency-Key — both passed create_and_authorize()'s initial
        # "does this key exist yet?" check before either had committed, so
        # both tried to insert. `async with session.begin()` above has
        # already rolled the failed attempt back cleanly; read back the
        # request that won and return ITS payment, so the loser's client
        # sees the same idempotent result the winner's does.
        existing = (
            await session.execute(
                select(Payment).where(Payment.idempotency_key == idempotency_key)
            )
        ).scalar_one()
        return PaymentOut.of(existing)
    except (ledger.InsufficientFunds, limits.SpendingLimitExceeded) as exc:
        # 422, not 500. The request was well-formed; the world said no —
        # same status code for "not enough money" and "over your own spend
        # cap," since a caller should treat both identically: retry isn't
        # the fix, a different amount or account is.
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except (ledger.LedgerError, payments.PaymentError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    return PaymentOut.of(payment)


@router.post("/payments/{payment_id}/capture", response_model=PaymentOut)
async def capture_payment(payment_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    return await _mutate(session, payments.capture, payment_id)


@router.post("/payments/{payment_id}/void", response_model=PaymentOut)
async def void_payment(payment_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    return await _mutate(session, payments.void, payment_id)


@router.get("/payments", response_model=list[PaymentOut])
async def list_payments(session: AsyncSession = Depends(get_session)):
    rows = (
        await session.execute(select(Payment).order_by(Payment.created_at.desc()).limit(500))
    ).scalars().all()
    return [PaymentOut.of(p) for p in rows]


@router.get("/payments/{payment_id}", response_model=PaymentOut)
async def get_payment(payment_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    payment = await session.get(Payment, payment_id)
    if payment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "payment not found")
    return PaymentOut.of(payment)


async def _mutate(session: AsyncSession, fn, payment_id: uuid.UUID) -> PaymentOut:
    try:
        async with session.begin():
            payment = await fn(session, payment_id)
    except IllegalTransition as exc:
        # 409 Conflict is the right code: the request is valid, but the
        # resource is not in a state where it can be honoured.
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except IntegrityError as exc:
        # Backstop, not the primary defence: assert_can_transition in
        # payments.py should catch a repeated capture/void before this ever
        # fires. Kept in case a future caller reaches ledger.post() without
        # going through that check first — same failure (a stale unique
        # constraint on the ledger transaction), same 409, no 500.
        raise HTTPException(status.HTTP_409_CONFLICT, "operation already applied") from exc
    except ledger.InsufficientFunds as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except (ledger.LedgerError, payments.PaymentError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return PaymentOut.of(payment)
