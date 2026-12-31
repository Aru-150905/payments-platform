"""
One incoming order that trades against several resting orders.

The matcher's unit tests cover this case, but they never touch the database.
place_order() used to save each trade before the incoming order's own row
existed. With one fill, SQLAlchemy happened to write the order first; with two
or more, posting the second fill flushed the first trade early and its foreign
key to `orders` failed. Every multi-fill order was therefore rejected.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from tests.integration.conftest import balance_of, unique

pytestmark = pytest.mark.integration


async def _cash_account(client: AsyncClient, owner_id: str) -> str:
    resp = await client.post(
        "/accounts",
        json={
            "owner_id": owner_id,
            "name": unique("cash"),
            "currency": "INR",
            "allow_negative": True,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _place(client: AsyncClient, instrument_id: str, cash_id: str, **order) -> dict:
    resp = await client.post(
        "/orders",
        headers={"Idempotency-Key": unique("order")},
        json={"instrument_id": instrument_id, "cash_account_id": cash_id, **order},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.parametrize(
    "order_terms",
    [{"order_type": "limit", "limit_price_minor": 700}, {"order_type": "market"}],
    ids=["limit", "market"],
)
async def test_order_fills_across_two_price_levels(client, order_terms):
    symbol = f"T{uuid.uuid4().hex[:12].upper()}"
    resp = await client.post("/instruments", json={"symbol": symbol, "quote_currency": "INR"})
    assert resp.status_code == 201, resp.text
    instrument_id = resp.json()["id"]
    # "platform" is the one owner allowed to sell shares it does not hold yet.
    seller_cash = await _cash_account(client, "platform")
    buyer_cash = await _cash_account(client, unique("buyer"))

    # The dearer sell is placed first, so filling in arrival order would fail.
    dear = await _place(
        client, instrument_id, seller_cash,
        side="sell", order_type="limit", quantity=10, limit_price_minor=600,
    )
    cheap = await _place(
        client, instrument_id, seller_cash,
        side="sell", order_type="limit", quantity=10, limit_price_minor=500,
    )

    buy = await _place(client, instrument_id, buyer_cash, side="buy", quantity=12, **order_terms)

    assert (buy["status"], buy["filled_quantity"]) == ("filled", 12)
    trades = (await client.get("/trades", params={"instrument_id": instrument_id})).json()
    assert {(t["sell_order_id"], t["price_minor"], t["quantity"]) for t in trades} == {
        (cheap["id"], 500, 10),
        (dear["id"], 600, 2),
    }
    assert {t["buy_order_id"] for t in trades} == {buy["id"]}
    # 10 * 500 + 2 * 600
    assert await balance_of(client, buyer_cash) == -6_200
    assert await balance_of(client, seller_cash) == 6_200
