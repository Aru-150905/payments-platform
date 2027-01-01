"""Load a small, readable story into a running stack, for screenshots and demos.

Needs `make api relay worker fraud` running. Run: python -m scripts.seed_demo_data
Safe to run more than once: accounts are reused by owner and name, idempotency keys
are unique per run, and it waits out the API's rate limit instead of failing.

Story:
- a funding account tops up three friends' wallets (authorize + capture)
- everyday payments to a cafe and a bookshop, one voided
- rohan pays six times within a minute, so the fraud consumer flags him (velocity rule)
- a monthly streaming subscription
- a "Goa trip" group: two bill splits, then the smart settlement plan
- a small order book: the platform issues 20 shares, two investors buy 17 at two prices
"""

from __future__ import annotations

import os
import sys
import time
import uuid

import httpx

API = os.environ.get("API", "http://localhost:8000")
KEY = os.environ.get("API_KEY", "dev-local-key")
RUN = time.strftime("%H%M%S")
MONTH_S = 30 * 24 * 3600
client = httpx.Client(base_url=API, headers={"X-API-Key": KEY}, timeout=15)


def call(method: str, path: str, body: dict | None = None) -> dict:
    # Every write gets a fresh Idempotency-Key; reads ignore the header.
    headers = {"Idempotency-Key": f"seed-{RUN}-{uuid.uuid4().hex[:8]}"}
    r = client.request(method, path, json=body, headers=headers)
    while r.status_code == 429:  # the API's own rate limiter: wait it out
        time.sleep(r.json().get("retry_after_ms", 1000) / 1000 + 0.2)
        r = client.request(method, path, json=body, headers=headers)
    if r.status_code >= 400:
        sys.exit(f"{method} {path} -> {r.status_code}: {r.text}")
    return r.json()


def account(owner: str, name: str = "wallet", negative: bool = False) -> str:
    """Create the INR account, or reuse it if an earlier run already made it."""
    for existing in call("GET", f"/accounts?owner_id={owner}"):
        if existing["name"] == name and existing["currency"] == "INR":
            return existing["id"]
    body = {"owner_id": owner, "name": name, "currency": "INR", "allow_negative": negative}
    return call("POST", "/accounts", body)["id"]


def pay(payer: str, payee: str, rupees: float, capture: bool = True) -> str:
    body = {"payer_account_id": payer, "payee_account_id": payee,
            "amount_minor": round(rupees * 100)}
    p = call("POST", "/payments", body)
    call("POST", f"/payments/{p['id']}/{'capture' if capture else 'void'}")
    return p["id"]


def split(group: str, payer: str, what: str, rupees: int, members: list[str]) -> None:
    """An equal split; the payer's own share is included so the shares sum to the bill."""
    each = rupees * 100 // len(members)
    call("POST", "/bill-splits", {
        "payer_account_id": payer, "description": what, "total_minor": each * len(members),
        "group_id": group, "shares": [{"account_id": m, "share_minor": each} for m in members]})


def order(instrument: str, cash: str, side: str, qty: int, price: int | None = None) -> None:
    body = {"instrument_id": instrument, "cash_account_id": cash, "side": side,
            "quantity": qty, "order_type": "limit" if price else "market"}
    if price:
        body["limit_price_minor"] = price
    call("POST", "/orders", body)


def main() -> None:
    bank = account("bank", "funding", negative=True)
    aditi, rohan, meera = account("aditi"), account("rohan"), account("meera")
    cafe, books, stream = account("chai-point"), account("bookshop"), account("streamflix")

    for friend in (aditi, rohan, meera):
        pay(bank, friend, 5000)
    pay(aditi, cafe, 180)
    pay(meera, books, 649)
    pay(aditi, books, 320, capture=False)  # voided: she changed her mind
    for _ in range(6):  # velocity rule: 5+ payments from one account within 60 s
        pay(rohan, cafe, 40)

    call("POST", "/subscriptions", {"payer_account_id": meera, "payee_account_id": stream,
                                    "amount_minor": 19900, "interval_seconds": MONTH_S})

    friends = [aditi, rohan, meera]
    group = call("POST", "/groups", {"name": "Goa trip", "member_account_ids": friends})["id"]
    split(group, aditi, "Beach shack dinner", 2400, friends)
    split(group, rohan, "Scooter rental", 900, friends)
    plan = call("GET", f"/groups/{group}/settlement")

    # Instrument symbols are unique, so each run lists a new one.
    inst = call("POST", "/instruments", {"symbol": f"ACME{RUN}", "quote_currency": "INR"})["id"]
    issuer = account("platform", "issuer-cash", negative=True)  # only the platform can issue
    investor_a = account("investor-a", negative=True)
    investor_b = account("investor-b", negative=True)
    order(inst, issuer, "sell", 10, 25000)
    order(inst, issuer, "sell", 10, 26000)
    order(inst, investor_a, "buy", 12, 26000)  # fills 10 @ 250.00, then 2 @ 260.00
    order(inst, investor_b, "buy", 5)  # market order: 5 more @ 260.00

    print(f"seeded run {RUN}; Goa trip settlement: {len(plan['transfers'])} transfers")


if __name__ == "__main__":
    main()
