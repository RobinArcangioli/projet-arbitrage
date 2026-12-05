"""Lifecycle of one opportunity (specification section 3.5).

An opportunity of a key ``(asset, buy exchange, sell exchange)`` is *above* when its
latest evaluation exists (both books valid, depth and minimums satisfied) and
``net_bps >= min_net_profit_bps`` and ``net_profit_usdc >= min_net_profit_usdc``.

* start: the first evaluation above the threshold;
* open: once it has lasted ``min_persistence_ms`` (``OpportunityOpened``, alert 1);
* peak: the evaluation with the highest ``net_bps`` while above (first one on a tie);
* end: the instant it fell below the threshold, unless it is above again within
  ``close_grace_ms``, in which case the dip is part of the same opportunity;
* an opportunity shorter than ``min_persistence_ms`` is discarded, otherwise it is
  closed (``OpportunityClosed``: ``[threshold : max]`` and the duration, alert 2).

Evaluations change only on book updates, so between two updates the state holds: the
end is the time of the evaluation that went below, not of the last one above. Time also
matters without any update (persistence reached, grace expired): ``tick`` handles it and
is called periodically by the engine. Persistence and the end are computed from the
recorded instants, so a late tick does not change the recorded range or duration.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from arbitrage.clock import NS_PER_MS
from arbitrage.engine.types import (
    CloseReason,
    OpportunityClosed,
    OpportunityDiscarded,
    OpportunityEvent,
    OpportunityKey,
    OpportunityOpened,
    PairEvaluation,
)


class TrackerState(StrEnum):
    IDLE = "idle"
    PENDING = "pending"  # above the threshold for less than min_persistence_ms
    OPEN = "open"  # persisted: alerted and to be recorded when it ends


@dataclass(slots=True)
class _Run:
    """The opportunity in progress."""

    started_mono_ns: int
    started_utc_ns: int
    latest: PairEvaluation  # latest evaluation above the threshold
    peak: PairEvaluation
    opened: bool = False
    below_since: tuple[int, int] | None = None  # (mono, utc) of the drop under the threshold


class OpportunityTracker:
    def __init__(
        self,
        key: OpportunityKey,
        *,
        threshold_bps: Decimal,
        min_net_profit_usdc: Decimal,
        reference_size_usdc: Decimal,
        min_persistence_ms: int,
        close_grace_ms: int,
    ) -> None:
        self.key = key
        self._threshold_bps = threshold_bps
        self._min_profit_usdc = min_net_profit_usdc
        self._reference_size_usdc = reference_size_usdc
        self._persistence_ns = min_persistence_ms * NS_PER_MS
        self._grace_ns = close_grace_ms * NS_PER_MS
        self._run: _Run | None = None

    @property
    def state(self) -> TrackerState:
        if self._run is None:
            return TrackerState.IDLE
        return TrackerState.OPEN if self._run.opened else TrackerState.PENDING

    def is_above(self, evaluation: PairEvaluation | None) -> bool:
        return (
            evaluation is not None
            and evaluation.net_bps >= self._threshold_bps
            and evaluation.net_profit_usdc >= self._min_profit_usdc
        )

    def observe(
        self, evaluation: PairEvaluation | None, now_mono_ns: int, now_utc_ns: int
    ) -> list[OpportunityEvent]:
        """A new evaluation of the pair (``None``: the pair cannot be evaluated)."""
        events: list[OpportunityEvent] = []
        run = self._run
        if run is not None and self._grace_expired(run, now_mono_ns):
            events += self._end(run, CloseReason.BELOW_THRESHOLD)  # a tick came late
            run = None
        above = evaluation if self.is_above(evaluation) else None
        if run is None:
            if above is not None:
                run = self._run = _Run(now_mono_ns, now_utc_ns, latest=above, peak=above)
                events += self._open_if_persisted(run, now_mono_ns, now_utc_ns)
            return events
        if above is not None:
            run.below_since = None
            run.latest = above
            if above.net_bps > run.peak.net_bps:
                run.peak = above
            events += self._open_if_persisted(run, now_mono_ns, now_utc_ns)
        elif run.below_since is None:
            # Above from the start until now: persistence may have been reached meanwhile.
            events += self._open_if_persisted(run, now_mono_ns, now_utc_ns)
            run.below_since = (now_mono_ns, now_utc_ns)
        return events

    def tick(self, now_mono_ns: int, now_utc_ns: int) -> list[OpportunityEvent]:
        """Time passing without a new evaluation."""
        run = self._run
        if run is None:
            return []
        if run.below_since is None:
            return self._open_if_persisted(run, now_mono_ns, now_utc_ns)
        if self._grace_expired(run, now_mono_ns):
            return self._end(run, CloseReason.BELOW_THRESHOLD)
        return []

    def shutdown(self, now_mono_ns: int, now_utc_ns: int) -> list[OpportunityEvent]:
        """Close the current opportunity, if any, because the service stops."""
        events = self.tick(now_mono_ns, now_utc_ns)
        run = self._run
        if run is not None:
            if run.below_since is None:
                run.below_since = (now_mono_ns, now_utc_ns)
            events += self._end(run, CloseReason.SHUTDOWN)
        return events

    # -- internals -----------------------------------------------------------------------

    def _grace_expired(self, run: _Run, now_mono_ns: int) -> bool:
        return run.below_since is not None and now_mono_ns - run.below_since[0] >= self._grace_ns

    def _open_if_persisted(
        self, run: _Run, now_mono_ns: int, now_utc_ns: int
    ) -> list[OpportunityEvent]:
        if run.opened or now_mono_ns - run.started_mono_ns < self._persistence_ns:
            return []
        run.opened = True
        return [
            OpportunityOpened(
                key=self.key,
                threshold_bps=self._threshold_bps,
                min_net_profit_usdc=self._min_profit_usdc,
                reference_size_usdc=self._reference_size_usdc,
                started_utc_ns=run.started_utc_ns,
                opened_utc_ns=now_utc_ns,
                evaluation=run.latest,
            )
        ]

    def _end(self, run: _Run, reason: CloseReason) -> list[OpportunityEvent]:
        self._run = None
        end_mono_ns, end_utc_ns = run.below_since or (run.started_mono_ns, run.started_utc_ns)
        duration_ms = (end_mono_ns - run.started_mono_ns) / NS_PER_MS
        if not run.opened:
            return [OpportunityDiscarded(key=self.key, duration_ms=duration_ms)]
        return [
            OpportunityClosed(
                key=self.key,
                threshold_bps=self._threshold_bps,
                min_net_profit_usdc=self._min_profit_usdc,
                reference_size_usdc=self._reference_size_usdc,
                started_utc_ns=run.started_utc_ns,
                ended_utc_ns=end_utc_ns,
                duration_ms=duration_ms,
                peak=run.peak,
                reason=reason,
            )
        ]
