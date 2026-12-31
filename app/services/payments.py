"""
Payment orchestration.

The flow, and why a payment is not just one transfer:

    authorize:  payer      -> clearing     (funds reserved, payee cannot spend)
    capture:    clearing   -> payee        (funds released)
    void:       clearing   -> payer        (reservation returned)
    refund:     payee      -> payer

A single payer->payee transfer would be simpler and wrong. Authorization and
capture are separated in time by everything from a card network's response to a
shipment leaving a warehouse, and during that window the money must be in
neither party's spendable balance. The clearing account is where it sits.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Account, OutboxEvent, Payment, PaymentStatus
from app.domain.state_machine import assert_can_transition
from app.events.topics import PAYMENT_EVENTS
from app.services import ledger, limits
from app.services.ledger import Posting

CLEARING_OWNER = "platform"


class PaymentError(Exception):
    pass


class IdempotencyKeyReused(PaymentError):
    """The key already belongs to a payment made for something else."""


class ConcurrentModification(PaymentError):
    pass


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

async def accounts_by_id(
    session: AsyncSession, account_ids: set[uuid.UUID]
) -> dict[uuid.UUID, Account]:
    """Pure lookup, no raising — callers decide what a miss means for them.
    Shared by payments/subscriptions/bill_splits so "does this account
    exist" is answered the same way (and BEFORE any row referencing it is
    inserted) everywhere a client-supplied account id is accepted. Without
    this, a bogus id survives past validation, hits the accounts.id foreign
    key at flush time, and the generic `except IntegrityError` every one of
    these routes already has for the idempotency-key race (two concurrent
    requests, same key) catches that too — then tries to read back "the
    request that won," finds no row (the insert never happened), and raises
    an unhandled NoResultFound. A malformed request should be a clean 400,
    not that."""
    rows = (
        await session.execute(select(Account).where(Account.id.in_(account_ids)))
    ).scalars().all()
    return {a.id: a for a in rows}


async def validate_transfer_accounts(
    session: AsyncSession,
    *,
    payer_account_id: uuid.UUID,
    payee_account_id: uuid.UUID,
    currency: str,
) -> None:
    """Both accounts exist and are denominated in `currency`. Raises
    PaymentError (not a currency-balance UnbalancedTransaction from deep
    inside ledger.post()) so the caller gets a message about ITS mistake —
    "payer account is in USD, payment currency is INR" — not the ledger's
    internal "postings do not net to zero within each currency/instrument"
    that a client has no way to act on."""
    accounts = await accounts_by_id(session, {payer_account_id, payee_account_id})
    for label, account_id in (("payer", payer_account_id), ("payee", payee_account_id)):
        account = accounts.get(account_id)
        if account is None:
            raise PaymentError(f"{label} account {account_id} not found")
        if account.currency != currency:
            raise PaymentError(
                f"{label} account is denominated in {account.currency}, "
                f"payment currency is {currency}"
            )


async def get_by_key(session: AsyncSession, idempotency_key: str) -> Payment | None:
    return (
        await session.execute(
            select(Payment).where(Payment.idempotency_key == idempotency_key)
        )
    ).scalar_one_or_none()


async def _lock_accounts(session: AsyncSession, account_ids: set[uuid.UUID]) -> None:
    """Lock every account a payment touches, once, in ledger.post()'s order.

    ledger.post() locks in a fixed order, but only for its own postings.
    Authorizing locks payer + clearing and capturing locks clearing + payee,
    so doing both in one transaction (every settle and subscription charge)
    takes the payee's lock late and out of order: x paying y while y pays x
    deadlocks. Inserting the payment first is no better, because its foreign
    keys take shared locks on both accounts that ledger.post() then has to
    upgrade. Taking all the locks up front rules out both.
    """
    await session.execute(
        select(Account.id)
        .where(Account.id.in_(account_ids))
        .order_by(Account.id)
        .with_for_update()
    )


async def _clearing_account(session: AsyncSession, currency: str) -> Account:
    account = (
        await session.execute(
            select(Account).where(
                Account.owner_id == CLEARING_OWNER,
                Account.currency == currency,
                Account.name == "clearing",
            )
        )
    ).scalar_one_or_none()
    if account is None:
        raise PaymentError(f"no clearing account for {currency} — run seed first")
    return account


def _emit(session: AsyncSession, payment: Payment, event_type: str) -> None:
    """
    Queue a domain event. Note this only session.add()s a row — it does not
    talk to Kafka. Publication is the relay's job precisely so that this can
    participate in the caller's database transaction.
    """
    session.add(
        OutboxEvent(
            topic=PAYMENT_EVENTS,
            event_type=event_type,
            aggregate_id=str(payment.id),
            payload={
                "payment_id": str(payment.id),
                "status": payment.status.value,
                "amount_minor": payment.amount_minor,
                "currency": payment.currency,
                "payer_account_id": str(payment.payer_account_id),
                "payee_account_id": str(payment.payee_account_id),
            },
        )
    )


async def _transition(
    session: AsyncSession, payment: Payment, target: PaymentStatus
) -> None:
    assert_can_transition(payment.status, target)
    payment.status = target
    payment.version += 1


# --------------------------------------------------------------------------
# operations
# --------------------------------------------------------------------------

async def create_and_authorize(
    session: AsyncSession,
    *,
    idempotency_key: str,
    payer_account_id: uuid.UUID,
    payee_account_id: uuid.UUID,
    amount_minor: int,
    currency: str,
) -> Payment:
    """
    Create a payment and immediately reserve the funds.

    Idempotency is the client's key, enforced by a unique index. A retry after
    a network timeout must NOT create a second payment — the client genuinely
    cannot tell a lost response from a lost request, so the server has to be
    the one that makes retrying safe.
    """
    existing = await get_by_key(session, idempotency_key)
    if existing is not None:
        return existing

    # Same "cost nothing on rejection" reasoning as the limit check below,
    # applied to the accounts themselves: both must exist and match this
    # payment's currency before anything is written. See
    # validate_transfer_accounts()'s docstring for the 500 this replaces.
    await validate_transfer_accounts(
        session,
        payer_account_id=payer_account_id,
        payee_account_id=payee_account_id,
        currency=currency,
    )

    clearing = await _clearing_account(session, currency)
    await _lock_accounts(session, {payer_account_id, payee_account_id, clearing.id})

    # Checked under the payer's lock, so two payments at once cannot both fit
    # under a limit that only has room for one.
    #
    # Checked before anything is added to the session: a limit rejection
    # should cost nothing — no row written, nothing to roll back — the same
    # reasoning app/api/routes.py's PaymentIn validator uses for rejecting a
    # same-account payment before it ever reaches the database. See
    # docs/adr/0013-spending-limits.md.
    await limits.check_limit(session, account_id=payer_account_id, amount_minor=amount_minor)

    payment = Payment(
        idempotency_key=idempotency_key,
        payer_account_id=payer_account_id,
        payee_account_id=payee_account_id,
        amount_minor=amount_minor,
        currency=currency,
        status=PaymentStatus.INITIATED,
    )
    session.add(payment)

    # No try/except here. This runs inside the caller's `async with
    # session.begin():` (see routes.py) — an ORM flush failure deactivates
    # the Session's transaction tracking outright, savepoint or not, so
    # catching IntegrityError and continuing on the SAME session (whether via
    # a bare rollback() or a begin_nested() SAVEPOINT) leaves it in a state
    # where the next query raises "Can't operate on closed transaction",
    # trading one bug for another. Only two concurrent requests on the same
    # idempotency key can ever reach this flush(); letting it propagate lets
    # the enclosing `session.begin()` do a full, clean rollback, the same way
    # every other error from this function already does (InsufficientFunds,
    # LedgerError). The caller reads back the winning payment afterward.
    await session.flush()

    await ledger.post(
        session,
        kind="payment.authorize",
        idempotency_key=f"auth:{payment.id}",
        postings=[
            Posting(payer_account_id, -amount_minor),   # credit the payer
            Posting(clearing.id, +amount_minor),        # debit clearing
        ],
    )

    await _transition(session, payment, PaymentStatus.AUTHORIZED)
    _emit(session, payment, "payment.authorized")
    return payment


async def capture(session: AsyncSession, payment_id: uuid.UUID) -> Payment:
    payment = await _locked(session, payment_id)

    # Check the state machine before touching the ledger. This is a cheap
    # in-memory check and must run before any database write: a repeated
    # capture would otherwise reach ledger.post() first and fail on
    # uq_ledger_tx_idempotency with a raw IntegrityError, which surfaces to
    # the client as a 500 instead of the 409 an illegal transition should be.
    assert_can_transition(payment.status, PaymentStatus.CAPTURED)

    clearing = await _clearing_account(session, payment.currency)

    await ledger.post(
        session,
        kind="payment.capture",
        idempotency_key=f"capture:{payment.id}",
        postings=[
            Posting(clearing.id, -payment.amount_minor),
            Posting(payment.payee_account_id, +payment.amount_minor),
        ],
    )

    await _transition(session, payment, PaymentStatus.CAPTURED)
    _emit(session, payment, "payment.captured")
    return payment


async def void(session: AsyncSession, payment_id: uuid.UUID) -> Payment:
    payment = await _locked(session, payment_id)

    # Same reasoning as capture(): the state machine must be checked before
    # any ledger write, or a repeated void hits uq_ledger_tx_idempotency and
    # surfaces as a 500 instead of a 409.
    assert_can_transition(payment.status, PaymentStatus.VOIDED)

    clearing = await _clearing_account(session, payment.currency)

    await ledger.post(
        session,
        kind="payment.void",
        idempotency_key=f"void:{payment.id}",
        postings=[
            Posting(clearing.id, -payment.amount_minor),
            Posting(payment.payer_account_id, +payment.amount_minor),
        ],
    )

    await _transition(session, payment, PaymentStatus.VOIDED)
    _emit(session, payment, "payment.voided")
    return payment


async def _locked(session: AsyncSession, payment_id: uuid.UUID) -> Payment:
    """
    Read the payment row with FOR UPDATE so two concurrent captures serialize.

    Belt and braces alongside the ledger's own unique idempotency key: even if
    both requests got past this, the second ledger.post() would violate
    uq_ledger_tx_idempotency and abort. Two independent defences, because
    double-spending is the failure you cannot apologise your way out of.
    """
    payment = (
        await session.execute(
            select(Payment).where(Payment.id == payment_id).with_for_update()
        )
    ).scalar_one_or_none()
    if payment is None:
        raise PaymentError(f"payment {payment_id} not found")
    return payment
