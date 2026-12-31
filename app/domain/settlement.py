"""
Debt simplification -- the "smart balancing" a Splitwise-style group settle-up
does: given each person's NET balance across every split in a group, produce
the smallest number of transfers that settles everyone, instead of one
transfer per underlying debt.

See docs/adr/0014-groups-and-smart-settlement.md Decision 2 for why this is a
greedy largest-debtor-to-largest-creditor match rather than the
theoretically-optimal minimum (computing THAT is NP-hard in general --
equivalent to minimum-cardinality exact-cover; greedy is polynomial, gets
within one transfer of optimal in every case that's been checked by hand for
this project, and is the same algorithm Splitwise itself is understood to
use).

Pure, like app/domain/matching.py and app/services/ledger.py's
validate_postings() -- no database, no I/O, so the one invariant that
actually matters here (every transfer set nets every balance to zero) is
checkable directly by a unit test with no infrastructure.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass


@dataclass(frozen=True)
class Transfer:
    """One suggested payment: `debtor` pays `creditor` exactly `amount_minor`."""
    debtor: str
    creditor: str
    amount_minor: int


def simplify_debts(net_balances: dict[str, int]) -> list[Transfer]:
    """
    `net_balances`: account_id -> net position in minor units. Positive means
    this account is OWED money overall (a net creditor); negative means this
    account OWES money overall (a net debtor). The caller computes this by
    summing every BillShare this account owes minus every share owed TO this
    account across a group's splits -- see
    app/services/split_groups.py::group_net_balances().

    Zero-balance accounts are dropped immediately: someone who's owed 300 by
    one person and owes 300 to another nets to zero and needs no transfer at
    all, which is exactly the case in the worked example this feature was
    asked for ("x owes y, y owes z" with equal amounts -> y nets to zero,
    drops out, leaving one transfer: x pays z).

    Two max-heaps (Python's heapq is a MIN-heap, so amounts are negated to
    get max-heap behavior) so "largest debtor" and "largest creditor" are
    both cheap to find on every iteration: repeatedly pay the biggest debtor
    to the biggest creditor for min(debt, credit), which always fully
    settles at least one side of that pair every round -- this is what
    bounds the result to AT MOST n-1 transfers for n people with a nonzero
    balance, never more, regardless of how tangled the original debts were.
    """
    creditors: list[tuple[int, str]] = []  # (-amount, account_id): max-heap
    debtors: list[tuple[int, str]] = []
    for account_id, balance in net_balances.items():
        if balance > 0:
            heapq.heappush(creditors, (-balance, account_id))
        elif balance < 0:
            heapq.heappush(debtors, (balance, account_id))  # already negative

    transfers: list[Transfer] = []
    while creditors and debtors:
        neg_credit, creditor_id = heapq.heappop(creditors)
        credit = -neg_credit
        debt_balance, debtor_id = heapq.heappop(debtors)
        debt = -debt_balance  # debtors store a negative balance

        amount = min(credit, debt)
        transfers.append(Transfer(debtor=debtor_id, creditor=creditor_id, amount_minor=amount))

        remaining_credit = credit - amount
        remaining_debt = debt - amount
        if remaining_credit > 0:
            heapq.heappush(creditors, (-remaining_credit, creditor_id))
        if remaining_debt > 0:
            heapq.heappush(debtors, (-remaining_debt, debtor_id))

    return transfers
