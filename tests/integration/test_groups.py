"""
Integration tests against the real API + Postgres for split groups and the
smart-settlement suggestion. app/domain/settlement.py's own unit tests
(tests/test_settlement.py) already prove the algorithm is correct in
isolation; these tests prove the WIRING — that a group created over the API,
fed real bill splits over the API, produces the same simplified settlement
end to end.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from tests.integration.conftest import create_account, unique

pytestmark = pytest.mark.integration


async def create_split(
    client: AsyncClient,
    *,
    payer: dict,
    shares: list[tuple[dict, int]],
    total_minor: int,
    group_id: str | None = None,
) -> dict:
    body = {
        "payer_account_id": payer["id"],
        "description": "test split",
        "total_minor": total_minor,
        "currency": "INR",
        "shares": [{"account_id": acc["id"], "share_minor": minor} for acc, minor in shares],
    }
    if group_id is not None:
        body["group_id"] = group_id
    resp = await client.post(
        "/bill-splits", headers={"Idempotency-Key": unique("idem")}, json=body
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def test_create_group_requires_all_members_to_exist(client: AsyncClient, payer_payee):
    payer, _payee = payer_payee
    resp = await client.post(
        "/groups", json={"name": "Trip", "member_account_ids": [payer["id"], str(uuid.uuid4())]}
    )
    assert resp.status_code == 400, resp.text
    assert "not found" in resp.json()["detail"]


async def test_create_group_round_trips_members(client: AsyncClient):
    x = await create_account(client, allow_negative=True)
    y = await create_account(client, allow_negative=True)

    resp = await client.post(
        "/groups", json={"name": "Roommates", "member_account_ids": [x["id"], y["id"]]}
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["name"] == "Roommates"
    assert set(body["member_account_ids"]) == {x["id"], y["id"]}

    fetched = await client.get(f"/groups/{body['id']}")
    assert fetched.status_code == 200
    assert set(fetched.json()["member_account_ids"]) == {x["id"], y["id"]}


async def test_bill_split_with_bogus_group_id_is_a_clean_400(client: AsyncClient, payer_payee):
    payer, payee = payer_payee
    resp = await client.post(
        "/bill-splits",
        headers={"Idempotency-Key": unique("idem")},
        json={
            "payer_account_id": payer["id"],
            "description": "test",
            "total_minor": 100,
            "currency": "INR",
            "shares": [{"account_id": payee["id"], "share_minor": 100}],
            "group_id": str(uuid.uuid4()),
        },
    )
    assert resp.status_code == 400, resp.text
    assert "not found" in resp.json()["detail"]


async def test_chain_of_debt_collapses_to_one_transfer(client: AsyncClient):
    """
    The exact scenario the feature was asked for: x owes y 500 (one split:
    x paid, y's the only share), y owes z 500 (another split: y paid, z's
    the only share). y nets to zero and drops out; the settlement should
    suggest exactly one transfer, x pays z 500 — not the two underlying
    debts.
    """
    x = await create_account(client, allow_negative=True)
    y = await create_account(client, allow_negative=True)
    z = await create_account(client, allow_negative=True)

    group_resp = await client.post(
        "/groups",
        json={"name": "Chain", "member_account_ids": [x["id"], y["id"], z["id"]]},
    )
    assert group_resp.status_code == 201, group_resp.text
    group_id = group_resp.json()["id"]

    # "x owes y 500": y paid, x holds the 500 share -- y is owed, x owes.
    await create_split(client, payer=y, shares=[(x, 500)], total_minor=500, group_id=group_id)
    # "y owes z 500": z paid, y holds the 500 share -- z is owed, y owes.
    # y's two positions (owed 500 above, owes 500 here) net to zero.
    await create_split(client, payer=z, shares=[(y, 500)], total_minor=500, group_id=group_id)

    settlement = await client.get(f"/groups/{group_id}/settlement")
    assert settlement.status_code == 200, settlement.text
    body = settlement.json()

    assert body["net_balances"].get(y["id"], 0) == 0 or y["id"] not in body["net_balances"]
    assert len(body["transfers"]) == 1
    transfer = body["transfers"][0]
    assert transfer["debtor_account_id"] == x["id"]
    assert transfer["creditor_account_id"] == z["id"]
    assert transfer["amount_minor"] == 500


async def test_settled_shares_are_excluded_from_the_settlement(client: AsyncClient):
    """A share that's already been settled (via the ordinary settle-share
    payment path) must not still count toward a NEW settlement suggestion —
    otherwise the suggestion would ask someone to pay twice."""
    payer = await create_account(client, allow_negative=False)
    # allow_negative=True so settling the share doesn't need a funding step
    # first -- same convention tests/integration/conftest.py's payer_payee
    # fixture already uses for ITS payer.
    ower = await create_account(client, allow_negative=True)
    group_resp = await client.post(
        "/groups", json={"name": "Settled", "member_account_ids": [payer["id"], ower["id"]]}
    )
    group_id = group_resp.json()["id"]

    split = await create_split(
        client, payer=payer, shares=[(ower, 300)], total_minor=300, group_id=group_id
    )
    share_id = split["shares"][0]["id"]

    settle_resp = await client.post(
        f"/bill-splits/shares/{share_id}/settle",
        headers={"Idempotency-Key": unique("idem")},
    )
    assert settle_resp.status_code == 200, settle_resp.text

    settlement = await client.get(f"/groups/{group_id}/settlement")
    assert settlement.json()["transfers"] == []


async def test_settling_a_transfer_actually_clears_it_from_the_next_settlement(client: AsyncClient):
    """
    Regression test for a bug caught by manually clicking "Settle" in the
    browser: the first version paid the transfer as a plain payment but
    never recorded that it happened, so the exact same debt reappeared the
    next time /groups/{id}/settlement was queried, computed fresh from the
    still-OWED BillShares underneath it. See GroupSettlement's docstring.
    """
    x = await create_account(client, allow_negative=True)
    y = await create_account(client, allow_negative=True)

    group_resp = await client.post(
        "/groups", json={"name": "Settle", "member_account_ids": [x["id"], y["id"]]}
    )
    group_id = group_resp.json()["id"]

    # "x owes y 500": y paid, x holds the share.
    await create_split(client, payer=y, shares=[(x, 500)], total_minor=500, group_id=group_id)

    before = await client.get(f"/groups/{group_id}/settlement")
    assert len(before.json()["transfers"]) == 1

    settle_resp = await client.post(
        f"/groups/{group_id}/settle",
        headers={"Idempotency-Key": unique("idem")},
        json={"debtor_account_id": x["id"], "creditor_account_id": y["id"], "amount_minor": 500},
    )
    assert settle_resp.status_code == 200, settle_resp.text
    # The response itself already reflects the paid-off state.
    assert settle_resp.json()["transfers"] == []

    after = await client.get(f"/groups/{group_id}/settlement")
    assert after.json()["transfers"] == []
    assert after.json()["net_balances"] == {}


async def test_settling_a_transfer_twice_with_the_same_key_does_not_double_pay(
    client: AsyncClient,
):
    """The idempotency-key retry every other write endpoint in this codebase
    supports — a network retry on /groups/{id}/settle must return the SAME
    result, not pay (or record) the debt a second time."""
    x = await create_account(client, allow_negative=True)
    y = await create_account(client, allow_negative=True)
    group_resp = await client.post(
        "/groups", json={"name": "Retry", "member_account_ids": [x["id"], y["id"]]}
    )
    group_id = group_resp.json()["id"]
    await create_split(client, payer=y, shares=[(x, 500)], total_minor=500, group_id=group_id)

    key = unique("idem")
    body = {"debtor_account_id": x["id"], "creditor_account_id": y["id"], "amount_minor": 500}
    first = await client.post(
        f"/groups/{group_id}/settle", headers={"Idempotency-Key": key}, json=body
    )
    second = await client.post(
        f"/groups/{group_id}/settle", headers={"Idempotency-Key": key}, json=body
    )
    assert first.status_code == 200 and second.status_code == 200
    assert first.json() == second.json()

    balance_after = await client.get(f"/accounts/{x['id']}/balance")
    # x owed 500 and paid it once -- not twice, so the balance moved by
    # exactly 500, not 1000.
    assert balance_after.json()["balance_minor"] == -500


async def test_voice_split_parses_payer_total_and_participants(client: AsyncClient):
    x = await create_account(client, allow_negative=True)
    y = await create_account(client, allow_negative=True)

    resp = await client.post(
        "/bill-splits/parse-voice",
        json={
            "utterance": "I paid 500 for dinner with Priya",
            "speaker_account_id": x["id"],
            "speaker_name": "You",
            "contacts": [{"account_id": y["id"], "name": "Priya"}],
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["payer_account_id"] == x["id"]
    assert body["total_minor"] == 50_000
    assert body["participant_account_ids"] == [y["id"]]
