from datetime import UTC, datetime, timedelta

from app.db.models import SubscriptionStatus
from app.services.subscriptions import next_state_after_charge

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def test_successful_charge_resets_failure_count_and_advances_schedule():
    status, failures, next_run = next_state_after_charge(
        current_failure_count=2, current_next_run_at=NOW, interval_seconds=86_400,
        success=True, max_failures=3,
    )
    assert status == SubscriptionStatus.ACTIVE
    assert failures == 0
    assert next_run == NOW + timedelta(seconds=86_400)


def test_failed_charge_increments_failures_but_stays_active_under_threshold():
    status, failures, next_run = next_state_after_charge(
        current_failure_count=0, current_next_run_at=NOW, interval_seconds=60,
        success=False, max_failures=3,
    )
    assert status == SubscriptionStatus.ACTIVE
    assert failures == 1
    assert next_run == NOW + timedelta(seconds=60)


def test_failed_charge_pauses_at_max_failures():
    status, failures, _ = next_state_after_charge(
        current_failure_count=2, current_next_run_at=NOW, interval_seconds=60,
        success=False, max_failures=3,
    )
    assert status == SubscriptionStatus.PAUSED
    assert failures == 3


def test_schedule_always_advances_exactly_one_interval_on_failure():
    """No exponential backoff, by design — see next_state_after_charge's
    docstring for why a fixed schedule is the deliberate choice here."""
    _, _, next_run = next_state_after_charge(
        current_failure_count=0, current_next_run_at=NOW, interval_seconds=30,
        success=False, max_failures=5,
    )
    assert next_run == NOW + timedelta(seconds=30)
