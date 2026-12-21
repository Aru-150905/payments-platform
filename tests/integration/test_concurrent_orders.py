"""
Concurrent orders on one instrument must be matched one at a time.

Locking the resting orders is not enough: an order that has not been inserted
yet has no row to lock. Two crossing orders could therefore each read a book
without the other, and both rest unmatched.

These tests hold the first order's transaction open on purpose, so the overlap
happens every time instead of only when the timing is unlucky.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select

from app.db.base import SessionLocal
from app.db.models import (
    Account,
    AccountType,
    Balance,
    Instrument,
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    Trade,
)
from app.services.trading import place_order

pytestmark = pytest.mark.integration


async def _setup() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """One instrument, plus a buyer and a seller with enough cash and shares."""
    token = uuid.uuid4().hex[:12].upper()
    async with SessionLocal() as session, session.begin():
        instrument = Instrument(symbol=f"T{token}", quote_currency="INR")
        session.add(instrument)
        cash: dict[str, Account] = {}
        for who in ("buyer", "seller"):
            for name, currency in (
                ("wallet", "INR"),
                (f"position:{instrument.symbol}", instrument.symbol),
            ):
                account = Account(
                    owner_id=f"{who}-{token}",
                    name=name,
                    account_type=AccountType.ASSET,
                    currency=currency,
                    allow_negative=True,
                )
                session.add(account)
                await session.flush()
                session.add(Balance(account_id=account.id, currency=currency, balance_minor=0))
                if name == "wallet":
                    cash[who] = account
        await session.flush()
        return instrument.id, cash["buyer"].id, cash["seller"].id


async def _place(session, instrument_id, cash_id, side, price=100):
    return await place_order(
        session,
        idempotency_key=f"race-{uuid.uuid4().hex}",
        instrument_id=instrument_id,
        cash_account_id=cash_id,
        side=side,
        order_type=OrderType.LIMIT,
        quantity=10,
        limit_price_minor=price,
    )


@pytest.mark.parametrize("book_has_other_orders", [False, True])
async def test_overlapping_crossing_orders_trade(book_has_other_orders):
    instrument_id, buyer_cash, seller_cash = await _setup()

    if book_has_other_orders:
        # A resting sell too expensive to match. Both orders below lock this
        # row, which still does not make the second one see the first.
        async with SessionLocal() as session, session.begin():
            await _place(session, instrument_id, seller_cash, OrderSide.SELL, price=500)

    async def sell() -> None:
        async with SessionLocal() as session, session.begin():
            await _place(session, instrument_id, seller_cash, OrderSide.SELL)

    async with SessionLocal() as session, session.begin():
        await _place(session, instrument_id, buyer_cash, OrderSide.BUY)
        # The buy is placed but not committed. Start the sell now and give it
        # time to reach the database before the buy commits.
        seller_task = asyncio.create_task(sell())
        await asyncio.sleep(0.5)
    await asyncio.wait_for(seller_task, timeout=10)

    async with SessionLocal() as session:
        trades = (
            await session.execute(select(Trade).where(Trade.instrument_id == instrument_id))
        ).scalars().all()
        orders = (
            await session.execute(
                select(Order).where(
                    Order.instrument_id == instrument_id, Order.limit_price_minor == 100
                )
            )
        ).scalars().all()

    assert [t.quantity for t in trades] == [10]
    assert {o.status for o in orders} == {OrderStatus.FILLED}
