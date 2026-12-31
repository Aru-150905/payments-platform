from app.services.limits import would_exceed


def test_no_limit_configured_never_exceeds():
    assert would_exceed(spent_so_far=10_000_000, new_amount=10_000_000, limit=None) is False


def test_under_limit_does_not_exceed():
    assert would_exceed(spent_so_far=300, new_amount=200, limit=1000) is False


def test_exactly_at_limit_does_not_exceed():
    """The limit is a ceiling you may fully use, not a strict less-than."""
    assert would_exceed(spent_so_far=800, new_amount=200, limit=1000) is False


def test_over_limit_by_one_paisa_exceeds():
    assert would_exceed(spent_so_far=800, new_amount=201, limit=1000) is True
