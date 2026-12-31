"""
Settling a debt must move the money once, for the amount owed, or not at all.

A group debt can be paid from two places (the group's settle-up plan and the
individual share), so these tests cover the ways those two, or a retry, could
charge someone twice or mark a debt paid when no money moved. See ADR 0014
Decision 5.
"""

from __future__ import annotations

import asyncio

import pytest
from httpx import AsyncClient

from tests.integration.conftest import create_account, unique
from tests.integration.test_groups import create_split

pytestmark = pytest.mark.integration


async def group_with_debt(client: AsyncClient, amount: int = 1000) -> tuple[dict, dict, str, dict]:
    """x owes y `amount` inside a new group. Returns (x, y, group_id, split)."""
    x = await create_account(client, allow_negative=True)
    y = await create_account(client, allow_negative=True)
    resp = await client.post(
        "/groups", json={"name": "Trip", "member_account_ids": [x["id"], y["id"]]}
    )
    group_id = resp.json()["id"]
    split = await create_split(
        client, payer=y, shares=[(x, amount)], total_minor=amount, group_id=group_id
    )
    return x, y, group_id, split


async def settle_group(client, group_id, x, y, amount, key=None):
    return await client.post(
        f"/groups/{group_id}/settle",
        headers={"Idempotency-Key": key or unique("idem")},
        json={
            "debtor_account_id": x["id"],
            "creditor_account_id": y["id"],
            "amount_minor": amount,
        },
    )


async def settle_share(client, split, key=None):
    return await client.post(
        f"/bill-splits/shares/{split['shares'][0]['id']}/settle",
        headers={"Idempotency-Key": key or unique("idem")},
    )


async def authorize(client, x, y, amount, key):
    resp = await client.post(
        "/payments",
        headers={"Idempotency-Key": key},
        json={"payer_account_id": x["id"], "payee_account_id": y["id"], "amount_minor": amount},
    )
    assert resp.status_code == 201, resp.text


async def balance(client, account) -> int:
    return (await client.get(f"/accounts/{account['id']}/balance")).json()["balance_minor"]


async def net_balances(client, group_id) -> dict:
    return (await client.get(f"/groups/{group_id}/settlement")).json()["net_balances"]


async def test_share_cannot_be_paid_again_after_the_group_settled(client: AsyncClient):
    x, y, group_id, split = await group_with_debt(client)
    assert (await settle_group(client, group_id, x, y, 1000)).status_code == 200

    resp = await settle_share(client, split)

    assert resp.status_code == 409, resp.text
    assert await balance(client, x) == -1000
    assert await net_balances(client, group_id) == {}


async def test_list_says_which_splits_are_settled_through_their_group(client: AsyncClient):
    x, y, group_id, split = await group_with_debt(client)

    async def flag() -> bool:
        splits = (await client.get("/bill-splits")).json()
        return next(s for s in splits if s["id"] == split["id"])["settles_via_group"]

    assert await flag() is False
    await settle_group(client, group_id, x, y, 1000)
    assert await flag() is True


async def test_group_cannot_be_settled_after_the_share_was_paid(client: AsyncClient):
    x, y, group_id, split = await group_with_debt(client)
    assert (await settle_share(client, split)).status_code == 200

    assert (await settle_group(client, group_id, x, y, 1000)).status_code == 409
    assert await balance(client, x) == -1000


async def test_paying_the_share_and_the_group_at_once_charges_once(client: AsyncClient):
    x, y, group_id, split = await group_with_debt(client)

    responses = await asyncio.gather(
        settle_share(client, split), settle_group(client, group_id, x, y, 1000)
    )

    assert sorted(r.status_code for r in responses) == [200, 409]
    assert await balance(client, x) == -1000
    assert await net_balances(client, group_id) == {}


@pytest.mark.parametrize("amount", [1001, 5000])
async def test_cannot_settle_more_than_is_owed(client: AsyncClient, amount: int):
    x, y, group_id, _ = await group_with_debt(client)
    assert (await settle_group(client, group_id, x, y, amount)).status_code == 409
    assert await balance(client, x) == 0


async def test_cannot_settle_in_the_wrong_direction(client: AsyncClient):
    x, y, group_id, _ = await group_with_debt(client)
    assert (await settle_group(client, group_id, y, x, 1000)).status_code == 409
    assert await balance(client, y) == 0


async def test_part_payment_leaves_the_rest_owed(client: AsyncClient):
    x, y, group_id, _ = await group_with_debt(client)
    assert (await settle_group(client, group_id, x, y, 400)).status_code == 200
    assert await net_balances(client, group_id) == {x["id"]: -600, y["id"]: 600}


async def test_two_clicks_with_different_keys_charge_once(client: AsyncClient):
    x, y, group_id, _ = await group_with_debt(client)
    responses = await asyncio.gather(
        *(settle_group(client, group_id, x, y, 1000) for _ in range(5))
    )
    assert sorted(r.status_code for r in responses) == [200, 409, 409, 409, 409]
    assert await balance(client, x) == -1000


async def test_simultaneous_retries_with_one_key_all_succeed(client: AsyncClient):
    x, y, group_id, _ = await group_with_debt(client)
    key = unique("idem")
    responses = await asyncio.gather(
        *(settle_group(client, group_id, x, y, 1000, key) for _ in range(6))
    )
    assert [r.status_code for r in responses] == [200] * 6
    assert await balance(client, x) == -1000


async def test_group_settle_rejects_a_key_another_payment_used(client: AsyncClient):
    x, y, group_id, _ = await group_with_debt(client)
    key = unique("idem")
    await authorize(client, x, y, 50, key)

    assert (await settle_group(client, group_id, x, y, 1000, key)).status_code == 409
    assert await net_balances(client, group_id) == {x["id"]: -1000, y["id"]: 1000}


async def test_group_settle_rejects_its_own_key_with_a_different_amount(client: AsyncClient):
    x, y, group_id, _ = await group_with_debt(client)
    key = unique("idem")
    assert (await settle_group(client, group_id, x, y, 400, key)).status_code == 200
    assert (await settle_group(client, group_id, x, y, 600, key)).status_code == 409
    assert await balance(client, x) == -400


async def test_share_settle_rejects_a_key_another_payment_used(client: AsyncClient):
    x, y, group_id, split = await group_with_debt(client)
    key = unique("idem")
    await authorize(client, x, y, 50, key)

    assert (await settle_share(client, split, key)).status_code == 409
    assert await net_balances(client, group_id) == {x["id"]: -1000, y["id"]: 1000}


async def test_one_key_used_for_two_groups_at_once_settles_only_one(client: AsyncClient):
    """Different groups hold different locks, so only the unique index on the
    payment key can stop this one. It must come back as a 409, not a 500."""
    key = unique("idem")
    x1, y1, g1, _ = await group_with_debt(client)
    x2, y2, g2, _ = await group_with_debt(client)
    responses = await asyncio.gather(
        settle_group(client, g1, x1, y1, 1000, key),
        settle_group(client, g2, x2, y2, 1000, key),
    )
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert await balance(client, x1) + await balance(client, x2) == -1000


async def test_group_settle_over_a_spending_limit_is_a_clean_422(client: AsyncClient):
    x, y, group_id, _ = await group_with_debt(client)
    await client.put(f"/accounts/{x['id']}/limit", json={"daily_limit_minor": 100})
    assert (await settle_group(client, group_id, x, y, 1000)).status_code == 422
    assert await balance(client, x) == 0
