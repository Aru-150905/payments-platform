"""
Bill splitting orchestration. See docs/adr/0012-bill-splitting.md.

A BillSplit + its BillShares are pure bookkeeping — "who owes what" — with
no ledger transaction behind them (nothing moved money when the split was
recorded; the payer already paid the restaurant out of pocket). A share only
becomes real money movement when it's settled, and settlement is just an
ordinary Payment. See settle_share() below.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import BillShare, BillShareStatus, BillSplit, GroupSettlement, SplitGroup
from app.services import payments


class BillSplitError(Exception):
    pass


class SettledViaGroup(BillSplitError):
    """This share's group has started settling up, so it is paid there."""


async def create_bill_split(
    session: AsyncSession,
    *,
    idempotency_key: str,
    payer_account_id: uuid.UUID,
    description: str,
    total_minor: int,
    currency: str,
    shares: dict[uuid.UUID, int],
    group_id: uuid.UUID | None = None,
) -> BillSplit:
    """
    `shares` must sum to exactly total_minor — the same "postings sum to
    zero" discipline app/services/ledger.py enforces for money, applied here
    to who-owes-what instead. Caught here, at the boundary, rather than left
    to silently produce a split where the pieces don't add up to the whole.
    """
    existing = (
        await session.execute(
            select(BillSplit).where(BillSplit.idempotency_key == idempotency_key)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    if not shares:
        raise BillSplitError("a bill split needs at least one share")
    if any(minor <= 0 for minor in shares.values()):
        raise BillSplitError("every share must be a positive amount")
    total_shares = sum(shares.values())
    if total_shares != total_minor:
        raise BillSplitError(
            f"shares sum to {total_shares}, but the bill total is {total_minor}"
        )

    # All referenced accounts must exist before anything is written — same
    # reasoning as payments.validate_transfer_accounts(): a bogus account id
    # in any share would otherwise survive to the accounts.id foreign key,
    # which the idempotency-race except clause in
    # app/api/bill_split_routes.py mishandles as a raw 500 (it expects an
    # IntegrityError to mean "someone else already inserted this," not "this
    # insert can never succeed"). Not a currency check — a split's currency
    # is bookkeeping only until a share is settled, at which point
    # settle_share() below goes through the ordinary Payment path and gets
    # that validation for free.
    all_account_ids = {payer_account_id, *shares.keys()}
    found = await payments.accounts_by_id(session, all_account_ids)
    missing = all_account_ids - found.keys()
    if missing:
        raise BillSplitError(
            f"account(s) not found: {', '.join(str(m) for m in sorted(missing, key=str))}"
        )

    # Same existence check, same reasoning, for the group link — split_id's
    # not required to be a MEMBER of the group (this system has no concept
    # of "expenses only members can add"), only the group itself has to be
    # real, so a bogus group_id can't reach split_groups.id's foreign key.
    if group_id is not None:
        group = await session.get(SplitGroup, group_id)
        if group is None:
            raise BillSplitError(f"group {group_id} not found")

    split = BillSplit(
        idempotency_key=idempotency_key,
        payer_account_id=payer_account_id,
        description=description,
        total_minor=total_minor,
        currency=currency,
        group_id=group_id,
    )
    session.add(split)
    await session.flush()

    for account_id, minor in shares.items():
        status = BillShareStatus.OWED
        settled_payment_id = None
        # The payer's own slice of their own bill is trivially settled —
        # there is no one for them to pay, and no Payment should ever exist
        # from an account to itself (ck_payment_distinct_accounts).
        if account_id == payer_account_id:
            status = BillShareStatus.SETTLED
        session.add(
            BillShare(
                bill_split_id=split.id, account_id=account_id, share_minor=minor,
                status=status, settled_payment_id=settled_payment_id,
            )
        )

    await session.flush()
    return split


async def groups_settling_up(
    session: AsyncSession, group_ids: set[uuid.UUID]
) -> set[uuid.UUID]:
    """Which of these groups have paid at least one settle-up transfer."""
    if not group_ids:
        return set()
    return set(
        (
            await session.execute(
                select(GroupSettlement.group_id)
                .where(GroupSettlement.group_id.in_(group_ids))
                .distinct()
            )
        ).scalars()
    )


async def settle_share(
    session: AsyncSession, *, share_id: uuid.UUID, idempotency_key: str
) -> BillShare:
    """
    Settling a share is an ordinary payment from the ower to the split's
    payer — same idempotency machinery, same ledger invariants, same
    authorize+capture flow as any other payment in this system. Nothing
    bill-split-specific happens to the ledger at all.

    Refused once the share's group has paid any settle-up transfer. Those
    transfers net many shares together, so from then on nobody can say whether
    THIS share is still unpaid, and paying it could charge someone twice. The
    group's own plan stays correct either way. See ADR 0014 Decision 5.
    """
    share = (
        await session.execute(select(BillShare).where(BillShare.id == share_id).with_for_update())
    ).scalar_one_or_none()
    if share is None:
        raise BillSplitError(f"share {share_id} not found")
    if share.status == BillShareStatus.SETTLED:
        return share

    split = await session.get(BillSplit, share.bill_split_id)
    if split is None:
        raise BillSplitError(f"bill split {share.bill_split_id} not found")

    if split.group_id is not None:
        # The lock split_groups.settle_transfer() also takes, so the same debt
        # cannot be paid here and there at the same moment.
        await session.get(SplitGroup, split.group_id, with_for_update=True)
        if await groups_settling_up(session, {split.group_id}):
            raise SettledViaGroup(
                "this group has started settling up; pay from the group's settle-up plan"
            )

    # An unsettled share has never had a payment, so a key that already has
    # one belongs to something else. create_and_authorize() would hand that
    # other payment back, and this share would be marked paid by it.
    if await payments.get_by_key(session, idempotency_key) is not None:
        raise payments.IdempotencyKeyReused("this Idempotency-Key was used for another payment")

    payment = await payments.create_and_authorize(
        session,
        idempotency_key=idempotency_key,
        payer_account_id=share.account_id,
        payee_account_id=split.payer_account_id,
        amount_minor=share.share_minor,
        currency=split.currency,
    )
    await payments.capture(session, payment.id)

    share.status = BillShareStatus.SETTLED
    share.settled_payment_id = payment.id
    return share
