"""
Split groups: create a named group of accounts, and compute a group's net
balances + a simplified settlement suggestion across every bill split that
belongs to it. See docs/adr/0014-groups-and-smart-settlement.md.

The actual "smart balancing" math is app/domain/settlement.py's
simplify_debts() — a pure function with its own tests. Everything in THIS
file is the impure half: fetching what that function needs from the
database, and turning its answer back into account-shaped data. Same split
app/services/trading.py already draws between itself and
app/domain/matching.py.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    BillShare,
    BillShareStatus,
    BillSplit,
    GroupSettlement,
    SplitGroup,
    SplitGroupMember,
)
from app.domain.settlement import Transfer, simplify_debts
from app.services import payments


class SplitGroupError(Exception):
    pass


class NothingToSettle(SplitGroupError):
    """The debt is smaller than the transfer, or already paid."""


async def create_group(
    session: AsyncSession, *, name: str, member_account_ids: list[uuid.UUID]
) -> SplitGroup:
    """
    Every member must be a real account — same "validate before writing
    anything" reasoning as payments.validate_transfer_accounts(): a bogus
    account id here would otherwise survive to split_group_members'
    accounts.id foreign key and produce the exact raw-500 shape that
    payments/subscriptions/bill_splits all had before that fix.
    """
    if not member_account_ids:
        raise SplitGroupError("a group needs at least one member")

    unique_ids = set(member_account_ids)
    found = await payments.accounts_by_id(session, unique_ids)
    missing = unique_ids - found.keys()
    if missing:
        raise SplitGroupError(
            f"account(s) not found: {', '.join(str(m) for m in sorted(missing, key=str))}"
        )

    group = SplitGroup(name=name)
    session.add(group)
    await session.flush()

    for account_id in unique_ids:
        session.add(SplitGroupMember(group_id=group.id, account_id=account_id))
    await session.flush()
    return group


async def add_member(
    session: AsyncSession, *, group_id: uuid.UUID, account_id: uuid.UUID
) -> None:
    group = await session.get(SplitGroup, group_id)
    if group is None:
        raise SplitGroupError(f"group {group_id} not found")

    found = await payments.accounts_by_id(session, {account_id})
    if account_id not in found:
        raise SplitGroupError(f"account {account_id} not found")

    existing = await session.get(SplitGroupMember, {"group_id": group_id, "account_id": account_id})
    if existing is not None:
        return  # already a member — adding twice is a no-op, not an error

    session.add(SplitGroupMember(group_id=group_id, account_id=account_id))
    await session.flush()


async def list_members(session: AsyncSession, group_id: uuid.UUID) -> list[uuid.UUID]:
    rows = (
        await session.execute(
            select(SplitGroupMember.account_id).where(SplitGroupMember.group_id == group_id)
        )
    ).scalars().all()
    return list(rows)


async def group_net_balances(session: AsyncSession, group_id: uuid.UUID) -> dict[uuid.UUID, int]:
    """
    Net position per member across every UNSETTLED share in every split that
    belongs to this group: positive = this account is owed money overall,
    negative = this account owes money overall. Settled shares are excluded
    on purpose — money that already moved shouldn't count against a NEW
    settlement suggestion, or the suggestion would ask people to pay twice.

    A payer who is ALSO in the shares (the common case: the payer covered
    their own slice too, see bill_splits.create_bill_split's payer-share-
    auto-settled rule) nets out correctly here because their own share never
    appears as unsettled in the first place — nothing special-cased.
    """
    rows = (
        await session.execute(
            select(BillSplit.id, BillSplit.payer_account_id)
            .where(BillSplit.group_id == group_id)
        )
    ).all()
    if not rows:
        return {}

    split_ids = [r[0] for r in rows]
    payer_by_split = {r[0]: r[1] for r in rows}

    shares = (
        await session.execute(
            select(BillShare)
            .where(
                BillShare.bill_split_id.in_(split_ids),
                BillShare.status == BillShareStatus.OWED,
            )
        )
    ).scalars().all()

    balances: dict[uuid.UUID, int] = {}
    for share in shares:
        payer = payer_by_split[share.bill_split_id]
        balances[payer] = balances.get(payer, 0) + share.share_minor
        balances[share.account_id] = balances.get(share.account_id, 0) - share.share_minor

    # Every already-PAID smart-settlement transfer cancels out of the raw
    # share-based balance above — see GroupSettlement's docstring for why
    # this is tracked as its own fact instead of trying to mark individual
    # BillShare rows settled. Applying it here (in the debtor's favor, the
    # creditor's against) is exactly what one more Transfer with the SAME
    # debtor/creditor/amount would do to `balances` — undoing the debt it
    # already paid, not creating a new one.
    settlements = (
        await session.execute(
            select(GroupSettlement).where(GroupSettlement.group_id == group_id)
        )
    ).scalars().all()
    for s in settlements:
        balances[s.debtor_account_id] = balances.get(s.debtor_account_id, 0) + s.amount_minor
        balances[s.creditor_account_id] = balances.get(s.creditor_account_id, 0) - s.amount_minor

    return {account_id: net for account_id, net in balances.items() if net != 0}


async def group_settlement(session: AsyncSession, group_id: uuid.UUID) -> list[Transfer]:
    """The simplified transfer list a group's members should actually make.
    See app/domain/settlement.py's own docstring for the algorithm."""
    balances = await group_net_balances(session, group_id)
    return simplify_debts({str(k): v for k, v in balances.items()})


async def _group_currency(session: AsyncSession, group_id: uuid.UUID) -> str:
    """The currency of the group's splits — one query, `LIMIT 1`. Groups with
    splits in more than one currency aren't correctly netted by
    group_net_balances() today (a known, documented simplification — see
    the README's "Known gaps" table); this just picks SOME real currency
    rather than hardcoding "INR" for a group that happens to use another
    one."""
    currency = (
        await session.execute(
            select(BillSplit.currency).where(BillSplit.group_id == group_id).limit(1)
        )
    ).scalar_one_or_none()
    return currency or "INR"


async def settle_transfer(
    session: AsyncSession,
    *,
    group_id: uuid.UUID,
    debtor_account_id: uuid.UUID,
    creditor_account_id: uuid.UUID,
    amount_minor: int,
    idempotency_key: str,
) -> uuid.UUID:
    """
    Pay one smart-settlement Transfer for real — an ordinary payment,
    authorized and captured in the same call (same reasoning as
    bill_splits.settle_share(): nothing bill-splitting-specific happens to
    the ledger, it's just money moving) — AND record it as a
    GroupSettlement so group_net_balances() stops counting the debt it just
    paid. Both happen in the caller's one transaction: a payment without
    the matching GroupSettlement row would reproduce the exact bug this
    table exists to prevent (see GroupSettlement's docstring).

    Pays at most what is owed right now. The plan on someone's screen can be
    out of date (a second click, another member settling first), so the
    balances are worked out again under a lock on the group, which makes
    settlements in one group happen one at a time.

    Returns the Payment's id.
    """
    group = await session.get(SplitGroup, group_id, with_for_update=True)
    if group is None:
        raise SplitGroupError(f"group {group_id} not found")

    # A retry returns the original result, and has to be recognised before
    # the balance check: by now the debt it paid is gone. The key must belong
    # to this exact transfer. Any other payment under it moved some other
    # amount, and recording this debt as paid by it would invent money.
    existing = await payments.get_by_key(session, idempotency_key)
    if existing is not None:
        recorded = (
            await session.execute(
                select(GroupSettlement).where(
                    GroupSettlement.payment_id == existing.id,
                    GroupSettlement.group_id == group_id,
                    GroupSettlement.debtor_account_id == debtor_account_id,
                    GroupSettlement.creditor_account_id == creditor_account_id,
                    GroupSettlement.amount_minor == amount_minor,
                )
            )
        ).scalar_one_or_none()
        if recorded is None:
            raise payments.IdempotencyKeyReused(
                "this Idempotency-Key was used for another payment"
            )
        return existing.id

    balances = await group_net_balances(session, group_id)
    owes = max(-balances.get(debtor_account_id, 0), 0)
    is_owed = max(balances.get(creditor_account_id, 0), 0)
    if amount_minor > min(owes, is_owed):
        raise NothingToSettle(
            f"cannot settle {amount_minor}: the payer owes {owes} in this group "
            f"and the payee is owed {is_owed}"
        )

    payment = await payments.create_and_authorize(
        session,
        idempotency_key=idempotency_key,
        payer_account_id=debtor_account_id,
        payee_account_id=creditor_account_id,
        amount_minor=amount_minor,
        currency=await _group_currency(session, group_id),
    )
    await payments.capture(session, payment.id)
    session.add(
        GroupSettlement(
            group_id=group_id,
            payment_id=payment.id,
            debtor_account_id=debtor_account_id,
            creditor_account_id=creditor_account_id,
            amount_minor=amount_minor,
        )
    )
    await session.flush()
    return payment.id
