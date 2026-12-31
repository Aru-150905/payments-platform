"""
Randomised settling, checked against an independent model.

test_settlement_safety.py pins one bug per test. This file covers what those
cannot: tangled groups where share payments, settle-up transfers, double
clicks, stale plans and network retries all land at once. The seed is in the
test id, so any failure can be replayed exactly.

After every storm, whatever the interleaving was:
  1. No response is a 5xx, and every refusal is a 409 or 422.
  2. cash moved + what is still owed == what was owed at the start, per person.
  3. Nobody has paid out more than the shares they owed.
  4. No payment is stuck half way, and stored balances match the ledger.
"""

from __future__ import annotations

import asyncio
import random
import uuid
from collections import Counter, defaultdict

import pytest
from httpx import AsyncClient
from sqlalchemy import func, or_, select

from app.core.config import settings
from app.db.base import SessionLocal
from app.db.models import Balance, LedgerEntry, Payment, PaymentStatus
from tests.integration.conftest import create_account, unique
from tests.integration.test_groups import create_split

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch) -> None:
    """One storm sends more than a minute's allowance of requests on purpose.
    Autouse, so it runs before `client` starts the app and builds the limiter."""
    monkeypatch.setattr(settings, "rate_limit_max_requests", 100_000)


class Model:
    """What each person should owe, worked out without the app's own code."""

    def __init__(self) -> None:
        self.net: Counter[str] = Counter()
        self.gross_owed: Counter[str] = Counter()
        self.share_ids: list[str] = []

    def add(self, split: dict) -> None:
        payer = split["payer_account_id"]
        for share in split["shares"]:
            if share["account_id"] == payer:
                continue
            self.net[payer] += share["share_minor"]
            self.net[share["account_id"]] -= share["share_minor"]
            self.gross_owed[share["account_id"]] += share["share_minor"]
            self.share_ids.append(share["id"])


async def new_group(client: AsyncClient, people: list[dict]) -> str:
    resp = await client.post(
        "/groups", json={"name": "Storm", "member_account_ids": [p["id"] for p in people]}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def random_splits(client, rng, people, group_id, model, count) -> None:
    for _ in range(count):
        payer = rng.choice(people)
        sharers = rng.sample(people, rng.randint(2, len(people)))
        shares = [(p, rng.randint(1, 50_000)) for p in sharers]
        model.add(
            await create_split(
                client, payer=payer, shares=shares,
                total_minor=sum(minor for _, minor in shares), group_id=group_id,
            )
        )


async def plan(client: AsyncClient, group_id: str) -> dict:
    resp = await client.get(f"/groups/{group_id}/settlement")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def pay_transfer(client, group_id, transfer, key=None):
    return await client.post(
        f"/groups/{group_id}/settle", json=transfer,
        headers={"Idempotency-Key": key or unique("idem")},
    )


async def pay_share(client, share_id, key=None):
    return await client.post(
        f"/bill-splits/shares/{share_id}/settle",
        headers={"Idempotency-Key": key or unique("idem")},
    )


async def cash_moves(people: list[dict]) -> tuple[Counter, Counter]:
    """(net cash change, total paid out) per account from captured payments,
    after checking that nothing is stuck and the ledger agrees."""
    ids = [uuid.UUID(p["id"]) for p in people]
    async with SessionLocal() as session:
        payments = (
            await session.execute(
                select(Payment).where(
                    or_(Payment.payer_account_id.in_(ids), Payment.payee_account_id.in_(ids))
                )
            )
        ).scalars().all()
        stored = dict(
            (
                await session.execute(
                    select(Balance.account_id, Balance.balance_minor)
                    .where(Balance.account_id.in_(ids))
                )
            ).all()
        )
        derived = dict(
            (
                await session.execute(
                    select(LedgerEntry.account_id, func.sum(LedgerEntry.amount_minor))
                    .where(LedgerEntry.account_id.in_(ids))
                    .group_by(LedgerEntry.account_id)
                )
            ).all()
        )

    assert {p.status for p in payments} <= {PaymentStatus.CAPTURED}
    net: Counter[str] = Counter()
    paid_out: Counter[str] = Counter()
    for p in payments:
        net[str(p.payer_account_id)] -= p.amount_minor
        net[str(p.payee_account_id)] += p.amount_minor
        paid_out[str(p.payer_account_id)] += p.amount_minor
    for account_id in ids:
        assert stored[account_id] == int(derived.get(account_id, 0)) == net[str(account_id)]
    return net, paid_out


async def check_books(client, people, models: dict[str, Model]) -> None:
    """Invariants 2 to 4. `models` maps each group to its model, because the
    same people can owe each other in more than one group."""
    cash, paid_out = await cash_moves(people)
    still_owed: Counter[str] = Counter()
    for group_id in models:
        for account_id, minor in (await plan(client, group_id))["net_balances"].items():
            still_owed[account_id] += minor
    for person in people:
        account_id = person["id"]
        assert cash[account_id] + still_owed[account_id] == sum(
            m.net[account_id] for m in models.values()
        )
        assert paid_out[account_id] <= sum(m.gross_owed[account_id] for m in models.values())


async def drain(client, group_id) -> None:
    """Follow the app's own plan until nobody owes anything."""
    transfers = (await plan(client, group_id))["transfers"]
    for transfer in transfers:
        resp = await pay_transfer(client, group_id, transfer)
        assert resp.status_code == 200, resp.text
    assert (await plan(client, group_id))["net_balances"] == {}


def assert_clean(responses, allowed=frozenset({200, 409})) -> None:
    bad = [(r.status_code, r.text) for r in responses if r.status_code not in allowed]
    assert not bad, bad[:3]


@pytest.mark.parametrize("seed", range(6))
async def test_storm_of_mixed_settlements_never_overcharges(client: AsyncClient, seed: int):
    rng = random.Random(seed)
    people = [await create_account(client, allow_negative=True) for _ in range(6)]
    group_id, model = await new_group(client, people), Model()
    await random_splits(client, rng, people, group_id, model, count=10)

    start = await plan(client, group_id)
    assert start["net_balances"] == {a: n for a, n in model.net.items() if n}
    assert len(start["transfers"]) < len(people)

    # Even seeds pay shares first, so the storm starts with a stale plan.
    if seed % 2 == 0:
        for share_id in rng.sample(model.share_ids, 5):
            assert (await pay_share(client, share_id)).status_code == 200

    calls = []
    for transfer in start["transfers"]:
        key = unique("idem")
        calls += [pay_transfer(client, group_id, transfer, key) for _ in range(3)]  # retries
        calls += [pay_transfer(client, group_id, transfer) for _ in range(2)]  # double clicks
    for share_id in rng.sample(model.share_ids, 8):
        calls += [pay_share(client, share_id) for _ in range(2)]
    rng.shuffle(calls)
    responses = await asyncio.gather(*calls)

    assert_clean(responses)
    assert any(r.status_code == 200 for r in responses)
    await check_books(client, people, {group_id: model})

    await drain(client, group_id)
    cash, _ = await cash_moves(people)
    assert {a: cash[a] for a in model.net} == dict(model.net)


@pytest.mark.parametrize("seed", range(3))
async def test_group_stays_correct_over_several_rounds(client: AsyncClient, seed: int):
    """New bills keep arriving after earlier ones were settled, and part
    payments leave odd remainders behind for the next round."""
    rng = random.Random(100 + seed)
    people = [await create_account(client, allow_negative=True) for _ in range(5)]
    group_id, model = await new_group(client, people), Model()

    for _ in range(4):
        await random_splits(client, rng, people, group_id, model, count=4)
        calls = []
        for transfer in (await plan(client, group_id))["transfers"]:
            part = dict(transfer, amount_minor=rng.randint(1, transfer["amount_minor"]))
            calls += [pay_transfer(client, group_id, t) for t in (part, transfer, part)]
        assert_clean(await asyncio.gather(*calls))
        await check_books(client, people, {group_id: model})

    await drain(client, group_id)
    cash, _ = await cash_moves(people)
    assert {a: cash[a] for a in model.net} == dict(model.net)


async def test_opposite_debts_in_many_groups_settle_at_once_without_deadlock(client: AsyncClient):
    """x owes y in half the groups and y owes x in the rest. Different groups
    take different locks, so these payments really do run in parallel, and each
    one touches the same two balances from the opposite end."""
    x = await create_account(client, allow_negative=True)
    y = await create_account(client, allow_negative=True)
    models: dict[str, Model] = {}
    calls = []
    for i in range(16):
        debtor, creditor = (x, y) if i % 2 else (y, x)
        group_id, model = await new_group(client, [x, y]), Model()
        model.add(
            await create_split(
                client, payer=creditor, shares=[(debtor, 100 + i)],
                total_minor=100 + i, group_id=group_id,
            )
        )
        models[group_id] = model
        calls.append(
            pay_transfer(client, group_id, {
                "debtor_account_id": debtor["id"], "creditor_account_id": creditor["id"],
                "amount_minor": 100 + i,
            })
        )

    responses = await asyncio.gather(*calls)

    assert [r.status_code for r in responses] == [200] * 16
    await check_books(client, [x, y], models)


async def test_failed_payments_in_a_storm_leave_no_trace(client: AsyncClient):
    """One member has no money and another has a spending limit. Their attempts
    must fail without marking anything paid, while everyone else's go through."""
    rng = random.Random(7)
    rich = [await create_account(client, allow_negative=True) for _ in range(3)]
    broke = await create_account(client, allow_negative=False)
    capped = await create_account(client, allow_negative=True)
    resp = await client.put(f"/accounts/{capped['id']}/limit", json={"daily_limit_minor": 10})
    assert resp.status_code == 200, resp.text
    people = [*rich, broke, capped]
    group_id, model = await new_group(client, people), Model()
    for _ in range(6):
        shares = [(p, rng.randint(1_000, 9_000)) for p in people]
        model.add(
            await create_split(
                client, payer=rng.choice(rich), shares=shares,
                total_minor=sum(minor for _, minor in shares), group_id=group_id,
            )
        )

    outcomes = defaultdict(set)

    async def attempt(transfer):
        resp = await pay_transfer(client, group_id, transfer)
        outcomes[transfer["debtor_account_id"]].add(resp.status_code)
        return resp

    transfers = (await plan(client, group_id))["transfers"]
    assert_clean(
        await asyncio.gather(*(attempt(t) for t in transfers for _ in range(3))),
        allowed=frozenset({200, 409, 422}),
    )

    assert outcomes[broke["id"]] == {422}
    assert outcomes[capped["id"]] == {422}
    await check_books(client, people, {group_id: model})
    left = (await plan(client, group_id))["net_balances"]
    assert left[broke["id"]] == model.net[broke["id"]]
    assert left[capped["id"]] == model.net[capped["id"]]


async def pay(client, payer, payee, amount):
    return await client.post(
        "/payments",
        headers={"Idempotency-Key": unique("idem")},
        json={
            "payer_account_id": payer["id"], "payee_account_id": payee["id"],
            "amount_minor": amount,
        },
    )


async def test_people_paying_each_other_at_once_do_not_deadlock(client: AsyncClient):
    """Plain payments share the locking that settling relies on."""
    rng = random.Random(11)
    people = [await create_account(client, allow_negative=True) for _ in range(3)]
    responses = await asyncio.gather(
        *(pay(client, *rng.sample(people, 2), rng.randint(1, 500)) for _ in range(40))
    )
    assert [r.status_code for r in responses] == [201] * 40


async def test_simultaneous_payments_cannot_slip_past_a_spending_limit(client: AsyncClient):
    x = await create_account(client, allow_negative=True)
    y = await create_account(client, allow_negative=True)
    await client.put(f"/accounts/{x['id']}/limit", json={"daily_limit_minor": 500})

    responses = await asyncio.gather(*(pay(client, x, y, 100) for _ in range(12)))

    assert Counter(r.status_code for r in responses) == {201: 5, 422: 7}
