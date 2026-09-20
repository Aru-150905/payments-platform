from app.services.fraud import score_amount_anomaly, score_rapid_void, score_velocity


def test_velocity_under_threshold_is_silent():
    assert score_velocity(3, window_s=60, threshold=5) is None


def test_velocity_at_threshold_fires():
    detail = score_velocity(5, window_s=60, threshold=5)
    assert detail is not None
    assert "5 payments" in detail
    assert "60s" in detail


def test_amount_anomaly_needs_minimum_history():
    # Only two prior payments; min_history is 3 — must not fire no matter
    # how large the amount is.
    assert score_amount_anomaly(100_000, [100, 100], multiplier=5.0, min_history=3) is None


def test_amount_anomaly_fires_past_multiplier():
    history = [100, 100, 100]  # average 100
    detail = score_amount_anomaly(1_000, history, multiplier=5.0, min_history=3)
    assert detail is not None
    assert "10.0x" in detail


def test_amount_anomaly_silent_within_multiplier():
    history = [100, 100, 100]
    assert score_amount_anomaly(400, history, multiplier=5.0, min_history=3) is None


def test_rapid_void_under_threshold_is_silent():
    assert score_rapid_void(2, window_s=300, threshold=3) is None


def test_rapid_void_at_threshold_fires():
    detail = score_rapid_void(3, window_s=300, threshold=3)
    assert detail is not None
    assert "3 voided payments" in detail
