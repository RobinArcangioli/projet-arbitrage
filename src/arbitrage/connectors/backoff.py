"""Exponential reconnection backoff with jitter."""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, field

_MAX_EXPONENT = 30  # keeps 2**n finite; the delay is capped long before anyway


@dataclass(frozen=True)
class ExponentialBackoff:
    """``delay(n)`` for the n-th consecutive failed attempt (n >= 1).

    The un-jittered delay doubles at each attempt, starting at ``initial_s`` and capped at
    ``max_s``. "Equal jitter" is then applied: the returned delay is uniformly distributed
    in [base / 2, base], which spreads reconnections while keeping a guaranteed minimum.
    """

    initial_s: float
    max_s: float
    rng: Callable[[], float] = field(default=random.random)

    def __post_init__(self) -> None:
        if self.initial_s <= 0 or self.max_s < self.initial_s:
            raise ValueError("require 0 < initial_s <= max_s")

    def delay(self, attempt: int) -> float:
        if attempt < 1:
            raise ValueError("attempt starts at 1")
        base = min(self.max_s, self.initial_s * 2.0 ** min(attempt - 1, _MAX_EXPONENT))
        jitter: float = self.rng()
        return base / 2 + jitter * base / 2
