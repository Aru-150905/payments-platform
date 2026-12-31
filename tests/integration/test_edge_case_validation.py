"""
Integration tests against the real API + Postgres.

Every test here targets one specific edge case found by manually probing the
running API with malformed-but-plausible input: a payee that doesn't exist,
an account paying in a currency it isn't denominated in, a spending limit
set on an account that was never created. In every case the account/currency
reference reaches a real `ForeignKey`/business-rule check somewhere below
the API layer, and the bug was never "it isn't checked" — it's that the
check fired too late, in a place already committed to a DIFFERENT meaning
for the exception it raised (see payments.validate_transfer_accounts()'s
docstring), so the client got a raw 500 or a ledger-internals error message
instead of a clean 4xx.

`test_bad_subscription_does_not_block_a_sibling_subscription_in_the_same_tick`
is the odd one out: it bypasses subscriptions.create_subscription() and
inserts a Subscription row directly, because the fix on the CREATE path
(validate_transfer_accounts equivalent) means the API can no longer produce
the row this test needs — the row it simulates is "some other kind of
ledger failure future code introduces," not "a bad account got past
creation." That's exactly why app/services/subscriptions.py's charge_due()
was widened to catch ledger.LedgerError/payments.PaymentError generally
rather than just the two failure modes known today: this test is what
verifies the WIDENING, independent of any specific way to trigger it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient

from app.db.base import SessionLocal
from app.db.models import Subscription
from app.services import subscriptions
from tests.integration.conftest import create_account, unique

pytestmark = pytest.mark.integration


# --------------------------------------------------------------------------
# payments — nonexistent account / currency mismatch
# --------------------------------------------------------------------------

async def test_payment_with_nonexistent_payee_is_a_clean_400(client: AsyncClient, payer_payee):
    payer, _payee = payer_payee
    resp = await client.post(
        "/payments",
        headers={"Idempotency-Key": unique("idem")},
        json={
            "payer_account_id": payer["id"],
            "payee_account_id": str(uuid.uuid4()),
            "amount_minor": 100,
            "currency": "INR",
        },
    )
    assert resp.status_code == 400, resp.text
    assert "not found" in resp.json()["detail"]


async def test_payment_with_currency_mismatched_payer_is_a_clean_400(client: AsyncClient):
    usd_payer = await create_account(client, allow_negative=True, currency="USD")
    inr_payee = await create_account(client, allow_negative=False, currency="INR")

    resp = await client.post(
        "/payments",
        headers={"Idempotency-Key": unique("idem")},
        json={
            "payer_account_id": usd_payer["id"],
            "payee_account_id": inr_payee["id"],
            "amount_minor": 100,
            "currency": "INR",
        },
    )
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    # The bug this guards against: the OLD failure mode was a 400 that leaked
    # ledger.py's internal accounting language ("postings do not net to zero
    # within each currency/instrument") instead of naming the actual mistake.
    assert "denominated" in detail
    assert "postings" not in detail


# --------------------------------------------------------------------------
# subscriptions — nonexistent account / currency mismatch
# --------------------------------------------------------------------------

async def test_subscription_with_nonexistent_payee_is_a_clean_400(
    client: AsyncClient, payer_payee
):
    payer, _payee = payer_payee
    resp = await client.post(
        "/subscriptions",
        headers={"Idempotency-Key": unique("idem")},
        json={
            "payer_account_id": payer["id"],
            "payee_account_id": str(uuid.uuid4()),
            "amount_minor": 100,
            "currency": "INR",
            "interval_seconds": 86400,
        },
    )
    assert resp.status_code == 400, resp.text
    assert "not found" in resp.json()["detail"]


async def test_subscription_with_currency_mismatched_payee_is_a_clean_400(client: AsyncClient):
    payer = await create_account(client, allow_negative=True, currency="INR")
    usd_payee = await create_account(client, allow_negative=False, currency="USD")

    resp = await client.post(
        "/subscriptions",
        headers={"Idempotency-Key": unique("idem")},
        json={
            "payer_account_id": payer["id"],
            "payee_account_id": usd_payee["id"],
            "amount_minor": 100,
            "currency": "INR",
            "interval_seconds": 86400,
        },
    )
    assert resp.status_code == 400, resp.text
    assert "denominated" in resp.json()["detail"]


# --------------------------------------------------------------------------
# bill splits — nonexistent share account
# --------------------------------------------------------------------------

async def test_bill_split_with_nonexistent_share_account_is_a_clean_400(
    client: AsyncClient, payer_payee
):
    payer, _payee = payer_payee
    resp = await client.post(
        "/bill-splits",
        headers={"Idempotency-Key": unique("idem")},
        json={
            "payer_account_id": payer["id"],
            "description": "Dinner",
            "total_minor": 100,
            "currency": "INR",
            "shares": [{"account_id": str(uuid.uuid4()), "share_minor": 100}],
        },
    )
    assert resp.status_code == 400, resp.text
    assert "not found" in resp.json()["detail"]


# --------------------------------------------------------------------------
# spending limits — nonexistent account
# --------------------------------------------------------------------------

async def test_set_limit_on_nonexistent_account_is_a_clean_404(client: AsyncClient):
    resp = await client.put(
        f"/accounts/{uuid.uuid4()}/limit", json={"daily_limit_minor": 1000}
    )
    assert resp.status_code == 404, resp.text
    assert "not found" in resp.json()["detail"]


# --------------------------------------------------------------------------
# scheduler poison-pill isolation
# --------------------------------------------------------------------------

async def test_bad_subscription_does_not_block_a_sibling_subscription_in_the_same_tick(
    client: AsyncClient, payer_payee
):
    payer, payee = payer_payee

    good = await client.post(
        "/subscriptions",
        headers={"Idempotency-Key": unique("idem")},
        json={
            "payer_account_id": payer["id"],
            "payee_account_id": payee["id"],
            "amount_minor": 100,
            "currency": "INR",
            "interval_seconds": 1,
        },
    )
    assert good.status_code == 201, good.text
    good_id = uuid.UUID(good.json()["id"])

    # Inserted directly, bypassing create_subscription()'s own validation —
    # simulating a failure mode that fix doesn't cover. Both accounts are
    # real (payee_account_id still has to satisfy the accounts.id foreign
    # key — Postgres itself won't take a bogus one, confirmed above), but
    # the subscription's OWN currency doesn't match either account's, which
    # is exactly what create_and_authorize()'s validate_transfer_accounts()
    # rejects with a PaymentError once charge_due() reaches it. This is what
    # exercises charge_due()'s broadened except clause on its own merits.
    async with SessionLocal() as session, session.begin():
        bad = Subscription(
            idempotency_key=unique("idem"),
            payer_account_id=uuid.UUID(payer["id"]),
            payee_account_id=uuid.UUID(payee["id"]),
            amount_minor=100,
            currency="USD",  # payer/payee are both INR — see payer_payee fixture
            interval_seconds=1,
            next_run_at=datetime.now(UTC),
        )
        session.add(bad)
        await session.flush()
        bad_id = bad.id

    async with SessionLocal() as session, session.begin():
        good_sub = await session.get(Subscription, good_id)
        bad_sub = await session.get(Subscription, bad_id)
        # charge_due() never commits (same convention as every other service
        # function) — calling it twice in one transaction is exactly what
        # subscription_scheduler.tick() does for every due subscription in
        # one batch, which is the scenario this test is standing in for.
        good_success = await subscriptions.charge_due(session, good_sub)
        bad_success = await subscriptions.charge_due(session, bad_sub)

    assert good_success is True
    assert bad_success is False

    async with SessionLocal() as session:
        good_after = await session.get(Subscription, good_id)
        bad_after = await session.get(Subscription, bad_id)
        # Both advanced past cycle 0 — the bad one failing did not roll back
        # (or prevent) the good one's charge in the same transaction.
        assert good_after.cycle_number == 1
        assert bad_after.cycle_number == 1
        assert bad_after.failure_count == 1


async def test_charge_due_treats_spending_limit_exceeded_as_a_failed_cycle_not_a_crash(
    client: AsyncClient, payer_payee
):
    """
    Regression test for a bug introduced and caught within this same change:
    the fix above widened charge_due()'s except clause from
    (InsufficientFunds, SpendingLimitExceeded) to (LedgerError, PaymentError)
    to also cover currency mismatches — but SpendingLimitExceeded is its own
    Exception subclass (app/services/limits.py), not a LedgerError or a
    PaymentError, so that widening silently stopped catching it. `ruff`
    caught the resulting unused `limits` import in subscriptions.py; this
    test is what pins the actual behavior so a future refactor of that
    except clause can't reintroduce the same gap silently.
    """
    payer, payee = payer_payee
    limit_resp = await client.put(f"/accounts/{payer['id']}/limit", json={"daily_limit_minor": 1})
    assert limit_resp.status_code == 200, limit_resp.text

    async with SessionLocal() as session, session.begin():
        sub = Subscription(
            idempotency_key=unique("idem"),
            payer_account_id=uuid.UUID(payer["id"]),
            payee_account_id=uuid.UUID(payee["id"]),
            amount_minor=100,  # well over the daily_limit_minor=1 just set
            currency="INR",
            interval_seconds=1,
            next_run_at=datetime.now(UTC),
        )
        session.add(sub)
        await session.flush()
        sub_id = sub.id

    async with SessionLocal() as session, session.begin():
        row = await session.get(Subscription, sub_id)
        success = await subscriptions.charge_due(session, row)  # must not raise

    assert success is False
    async with SessionLocal() as session:
        after = await session.get(Subscription, sub_id)
        assert after.cycle_number == 1
        assert after.failure_count == 1
