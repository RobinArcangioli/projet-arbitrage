from __future__ import annotations

import pytest

from arbitrage.connectors.backoff import ExponentialBackoff


def test_doubles_then_caps_without_jitter_extremes() -> None:
    low = ExponentialBackoff(1.0, 8.0, rng=lambda: 0.0)
    high = ExponentialBackoff(1.0, 8.0, rng=lambda: 1.0)
    assert [low.delay(n) for n in range(1, 6)] == [0.5, 1.0, 2.0, 4.0, 4.0]
    assert [high.delay(n) for n in range(1, 6)] == [1.0, 2.0, 4.0, 8.0, 8.0]


def test_jitter_stays_within_half_to_full_base() -> None:
    backoff = ExponentialBackoff(1.0, 60.0)
    for attempt in range(1, 10):
        base = min(60.0, 2.0 ** (attempt - 1))
        for _ in range(50):
            assert base / 2 <= backoff.delay(attempt) <= base


def test_huge_attempt_number_does_not_overflow() -> None:
    assert ExponentialBackoff(1.0, 60.0, rng=lambda: 1.0).delay(10_000) == 60.0


@pytest.mark.parametrize(("initial", "maximum"), [(0.0, 1.0), (2.0, 1.0), (-1.0, 5.0)])
def test_invalid_bounds(initial: float, maximum: float) -> None:
    with pytest.raises(ValueError, match="0 < initial_s <= max_s"):
        ExponentialBackoff(initial, maximum)


def test_attempt_starts_at_one() -> None:
    with pytest.raises(ValueError, match="attempt starts at 1"):
        ExponentialBackoff(1.0, 2.0).delay(0)
