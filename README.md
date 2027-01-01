# payments-platform

[![ci](https://github.com/Aru-150905/payments-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/Aru-150905/payments-platform/actions/workflows/ci.yml)

**Arihant Rakhecha**

A modular-monolith payments and trading backend built on a shared double-entry
ledger. Python, FastAPI, PostgreSQL, Kafka and Redis.

- **Money can't go missing:** every transaction's ledger entries sum to zero in
  each currency, and a reconciliation job checks stored balances against the ledger.
- **Retries are safe:** creating a payment or an order needs an
  `Idempotency-Key`, enforced by a unique index.
- **A Kafka outage can't fail a payment:** events are saved to PostgreSQL in the
  same transaction and published afterwards (transactional outbox).
- **Trading uses the same ledger:** orders match by price, then time, and trades
  settle as ledger entries.

## What it looks like

Screenshots of the local web console (`make web`) after `python -m scripts.seed_demo_data`, which
loads a small story: three friends top up their wallets, pay a cafe and a bookshop, one payment
is voided, one friend pays six times in a minute, a Goa trip is split between them, and a small order book trades.

| | |
|---|---|
| ![Accounts: every INR balance sums to zero](docs/images/accounts.jpg) | ![Group settlement: four debts become two transfers](docs/images/group-settlement.jpg) |
| **Accounts.** The INR balances add up to exactly zero: the bank's -15,000.00 funded everyone else. Share positions are ledger accounts too. | **Smart settlement.** Two bill splits leave four debts; netting them first needs only two transfers. |
| ![Fraud review: velocity rule flags six quick payments](docs/images/fraud-review.jpg) | ![Trading: order book and last price](docs/images/trading.jpg) |
| **Fraud review.** A separate Kafka consumer flagged rohan's payments for velocity: six in under a minute, over the threshold of five. It holds them for review; it never blocks a payment by itself. | **Trading.** 20 shares offered at 250 and 260; a limit buy and a market buy filled 17 across both price levels, settling cash and shares in the ledger. |

## Status

| Milestone | What it covers | State |
|---|---|---|
| M1 | Compose stack, event envelope, producer, consumer | Done |
| M2 | Double-entry ledger, payment state machine, idempotency, transactional outbox and relay | Done |
| M3 | Consumer retries with backoff, dead-letter queue, replay tool | **Not built yet**; the `payments.dlq.v1` topic exists but nothing writes to it |
| M4 | Read model built from the event stream, balance reconciliation, `processed_events` retention | Done |
| M5 | Redis rate limiter, producer circuit breaker, API key auth, k6 load tests, Prometheus and Grafana | Done |
| M6 | Trading: instruments, orders, matching engine, trades settling into the ledger | Done |
| M7 | Dockerfile, Terraform for AWS and Redpanda Cloud, CI/CD workflows, runbook | Written; `terraform apply` is deliberately left out, see [`infra/terraform`](infra/terraform/README.md) |

## Run

Needs Docker and Python 3.12, the version CI uses. The pinned packages do not
install on 3.15.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env

make up        # infrastructure
make topics    # declare Kafka topics explicitly
make migrate   # alembic upgrade head
make seed      # platform clearing account
```

Three processes, three terminals:

```bash
make api       # FastAPI      :8000
make relay     # outbox -> Kafka
make worker    # Kafka -> read model
```

Then:

```bash
make demo                      # accounts, payment, idempotent retry, capture, 409
bash scripts/demo_trading.sh   # instrument, crossing orders, trade settled in the ledger
python -m scripts.seed_demo_data  # readable demo data for the web console (needs make fraud too)
```

Optional extras:

| Command | What you get |
|---|---|
| `make web` | A local web console at http://localhost:5500 (needs `make api`) |
| `make ui` | Kafka UI at http://localhost:8080, to watch `payments.payment.v1` fill up |
| `make observability` | Prometheus at http://localhost:9090 and Grafana at http://localhost:3000 |
| `make reconcile` | Checks stored balances against the ledger |
| `make load-test` | k6 load test (needs `make api` and k6 installed) |

## Architecture

```
        HTTP
          |
          v
   +--------------+     one DB transaction     +---------------+
   |  FastAPI     |--------------------------->|  PostgreSQL   |
   |  (no Kafka)  |   payment + ledger entries |               |
   +--------------+   + outbox row            |  outbox_events|
                                               +-------+-------+
                                                       |  poll (FOR UPDATE SKIP LOCKED)
                                                       v
                                               +---------------+
                                               |  relay        |
                                               +-------+-------+
                                                       | publish (acks=all, idempotent)
                                                       v
                                               +---------------+
                                               |  Kafka        |
                                               | payments.*.v1 |
                                               +-------+-------+
                                                       | consumer group
                                                       v
                                               +---------------+
                                               |  worker       |
                                               | dedup on      |
                                               | processed_    |
                                               | events        |
                                               +---------------+
```

The API never talks to Kafka. That is the point: a broker outage cannot fail a
write, because the event is already durable in Postgres and the relay will catch
up when Kafka returns.

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q                 # 143 unit tests, no database or Kafka required
pytest -q -m integration  # 72 integration tests, need the compose stack migrated and seeded
ruff check .
```

The ledger invariants, the state machines and the order matcher are pure
functions on purpose, so the rules that matter most are tested in seconds.
CI runs both suites on every push to `main` and on every pull request.

## Design decisions

Each decision record says what was rejected and why:

- [0001: Kafka over RabbitMQ](docs/adr/0001-kafka-over-rabbitmq.md)
- [0002: Transactional outbox](docs/adr/0002-transactional-outbox.md)
- [0003: Modular monolith, not microservices](docs/adr/0003-modular-monolith.md)
- [0004: Money as integer minor units](docs/adr/0004-integer-minor-units.md)
- [0005: Integration test isolation](docs/adr/0005-integration-test-isolation.md)
- [0006: Read model from the event stream](docs/adr/0006-read-model-projection.md)
- [0007: Rate limiting, circuit breaking, metrics and auth](docs/adr/0007-observability.md)
- [0008: Matching engine](docs/adr/0008-matching-engine.md)
- [0009: Deployment](docs/adr/0009-deployment.md)
- [0010: Fraud detection](docs/adr/0010-fraud-detection.md)
- [0011: Recurring payments](docs/adr/0011-recurring-payments.md)
- [0012: Bill splitting](docs/adr/0012-bill-splitting.md)
- [0013: Spending limits](docs/adr/0013-spending-limits.md)
- [0014: Groups and smart settlement](docs/adr/0014-groups-and-smart-settlement.md)

For operations, see the [runbook](docs/runbook.md).

## Invariants worth stating out loud

1. `SUM(ledger_entries.amount_minor)` over any `transaction_id` is exactly 0
   in each currency.
2. `balances.balance_minor` equals `SUM(ledger_entries.amount_minor)` for that
   account. `make reconcile` verifies this and reports any drift.
3. Ledger entries are append-only. Corrections are reversing transactions.
4. Money is BIGINT minor units. No floats anywhere.
5. Creating a payment or an order is idempotent, enforced by a unique index,
   not by an application-level "check then insert".

## Beyond the roadmap

Five features added outside the M1-M7 plan. Each has its own ADR and migration,
and reuses the existing ledger, payment and outbox code:

| Feature | What it is | Run it | ADR |
|---|---|---|---|
| Fraud review | A consumer scores every authorized payment (velocity, amount-vs-history, rapid authorize/void) and holds suspicious ones for human approve/block | `make fraud` | [0010](docs/adr/0010-fraud-detection.md) |
| Recurring payments | `POST /subscriptions` + a scheduler that charges due cycles, pausing after repeated failures | `make scheduler` | [0011](docs/adr/0011-recurring-payments.md) |
| Bill splitting | Record a shared expense, get a free rule-based split suggestion from a text description, settle each share as an ordinary payment | no extra process — API only | [0012](docs/adr/0012-bill-splitting.md) |
| Spending limits | Optional daily/monthly caps per account, checked before a payment ever reaches the ledger | no extra process — API only | [0013](docs/adr/0013-spending-limits.md) |
| Groups and smart settlement | Named groups of accounts, contact search by name, splits drafted from a spoken or typed sentence, and a settle-up plan that nets debts into at most one transfer fewer than the people involved | no extra process — API only | [0014](docs/adr/0014-groups-and-smart-settlement.md) |

All five are in the local console (`make web`) and have unit tests that need no
database. Voice input uses the browser's own speech recognition, so it works in
Chrome only; typing the sentence works everywhere.

## Known gaps

- **Failed events are logged and skipped.** Retries and the dead-letter queue
  are M3, which isn't built yet.
- The relay polls every 500 ms when idle instead of using LISTEN/NOTIFY.
- There is no schema registry; event payloads are free-form JSON.
- Auth is a single static API key, with no per-user identity or permissions.
- List endpoints return a fixed maximum number of rows, with no pagination.
- Group balances are not separated by currency, so a group that mixes currencies
  gets a wrong total (see ADR 0014).
