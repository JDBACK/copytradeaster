"""Pure replay planning over durable projection boundaries."""

from __future__ import annotations

from copytradeaster.history.models import ImportDelta, ProjectionBoundary, ReplayDecision


def choose_replay_range(
    *,
    latest: ProjectionBoundary | None,
    origin: ProjectionBoundary | None,
    delta: ImportDelta,
    fallback_start_ms: int,
) -> ReplayDecision:
    """Plan where a projection replay must restart from boundaries and an import delta."""
    if type(fallback_start_ms) is not int or fallback_start_ms < 0:
        raise ValueError("replay fallback must be a nonnegative time")
    if latest is None:
        return ReplayDecision(start_ms=fallback_start_ms, from_origin=False)
    late = min(
        (
            t
            for t in (delta.dirty_from_ms, delta.changed_from_ms, delta.coverage_changed_from_ms)
            if t is not None
        ),
        default=None,
    )
    origin_start = origin.cutoff_ms if origin is not None else fallback_start_ms
    if late is not None and late <= latest.cutoff_ms:
        return ReplayDecision(start_ms=origin_start, from_origin=True, refresh_origin_seed=True)
    if latest.mode == "partial":
        return ReplayDecision(start_ms=origin_start, from_origin=True)
    return ReplayDecision(start_ms=latest.cutoff_ms + 1, from_origin=False)
