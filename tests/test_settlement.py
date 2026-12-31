from app.domain.settlement import Transfer, simplify_debts


def _total_moved(transfers: list[Transfer]) -> int:
    return sum(t.amount_minor for t in transfers)


def test_empty_balances_produce_no_transfers():
    assert simplify_debts({}) == []


def test_all_zero_balances_produce_no_transfers():
    assert simplify_debts({"a": 0, "b": 0}) == []


def test_simple_pair_is_one_transfer():
    # a owes b 500.
    result = simplify_debts({"a": -500, "b": 500})
    assert result == [Transfer(debtor="a", creditor="b", amount_minor=500)]


def test_chain_collapses_to_one_transfer_when_middle_person_nets_to_zero():
    """
    The exact case this feature was asked for: x owes y 500, y owes z 500.
    y is owed 500 and owes 500 -- nets to zero, needs no transfer. What's
    left is x owes z 500, in ONE transfer instead of the original two.
    """
    net = {"x": -500, "y": 0, "z": 500}
    result = simplify_debts(net)
    assert result == [Transfer(debtor="x", creditor="z", amount_minor=500)]


def test_three_debtors_two_creditors_settles_in_at_most_n_minus_one_transfers():
    # a owes 300, b owes 200, c owes 100 (total owed: 600)
    # d is owed 400, e is owed 200 (total owed to: 600)
    net = {"a": -300, "b": -200, "c": -100, "d": 400, "e": 200}
    result = simplify_debts(net)
    # 5 people with a nonzero balance -> at most 4 transfers.
    assert len(result) <= 4
    _assert_settles_every_balance(net, result)


def test_unequal_amounts_still_net_out_exactly():
    net = {"a": -700, "b": -300, "c": 1000}
    result = simplify_debts(net)
    _assert_settles_every_balance(net, result)


def test_every_transfer_amount_is_positive():
    net = {"a": -500, "b": -300, "c": 400, "d": 400}
    for t in simplify_debts(net):
        assert t.amount_minor > 0


def _assert_settles_every_balance(net: dict[str, int], transfers: list[Transfer]) -> None:
    """
    The one invariant that actually matters: replaying every transfer against
    the starting balances must bring every account to exactly zero. This is
    checked directly rather than trusting the algorithm's own bookkeeping,
    the same way app/domain/matching.py's tests check fills against the book
    rather than trusting match()'s internal state.
    """
    ending = dict(net)
    for t in transfers:
        ending[t.debtor] += t.amount_minor
        ending[t.creditor] -= t.amount_minor
    assert all(balance == 0 for balance in ending.values())
