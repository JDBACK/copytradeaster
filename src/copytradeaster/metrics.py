"""Bounded in-RAM load-gate metrics recorder."""

from __future__ import annotations

import math
import time
from collections import deque
from typing import Any

_SERIES_KEYS = ("reconcile_duration_s", "follower_duration_s", "limiter_request_wait_s") + (
    "limiter_order_wait_s",
    "ingest_age_s",
)
_GAUGE_KEYS = (
    "ingest_depth",
    "ingest_pending_generations",
    "ingest_dropped_total",
    "postfill_pending",
)


def _quantile(ordered: list[float], q: float) -> float | None:
    if not ordered:
        return None
    rank = int(math.ceil(q * len(ordered))) - 1
    return ordered[min(max(rank, 0), len(ordered) - 1)]


def _describe(samples: deque[float]) -> dict[str, Any]:
    ordered = sorted(samples)
    return {
        "count": len(ordered),
        "p50": _quantile(ordered, 0.50),
        "p95": _quantile(ordered, 0.95),
        "p99": _quantile(ordered, 0.99),
        "max": ordered[-1] if ordered else None,
    }


class EngineMetrics:
    """Single-loop bounded metrics recorder for load-gate snapshots."""

    def __init__(self, *, max_samples: int = 1024) -> None:
        self._series: dict[str, deque[float]] = {k: deque(maxlen=max_samples) for k in _SERIES_KEYS}
        self._weights: deque[tuple[float, int]] = deque(maxlen=8192)
        self._gauges: dict[str, int] = dict.fromkeys(_GAUGE_KEYS, 0)

    def observe_reconcile(self, duration_s: float) -> None:
        self._series["reconcile_duration_s"].append(max(float(duration_s), 0.0))

    def observe_follower(self, duration_s: float) -> None:
        self._series["follower_duration_s"].append(max(float(duration_s), 0.0))

    def observe_limiter_wait(self, kind: str, waited_s: float) -> None:
        key = "limiter_order_wait_s" if kind == "order" else "limiter_request_wait_s"
        self._series[key].append(max(float(waited_s), 0.0))

    def observe_request_weight(self, weight: int, *, now: float | None = None) -> None:
        self._weights.append((time.monotonic() if now is None else now, int(weight)))

    def observe_ingest_age(self, age_s: float) -> None:
        self._series["ingest_age_s"].append(max(float(age_s), 0.0))

    def set_ingest(self, depth: int, pending_generations: int, dropped_total: int) -> None:
        self._gauges["ingest_depth"] = max(int(depth), 0)
        self._gauges["ingest_pending_generations"] = max(int(pending_generations), 0)
        self._gauges["ingest_dropped_total"] = max(int(dropped_total), 0)

    def set_postfill_pending(self, pending: int) -> None:
        self._gauges["postfill_pending"] = max(int(pending), 0)

    def request_weight_per_min(self, *, now: float | None = None) -> int:
        cutoff = (time.monotonic() if now is None else now) - 60.0
        return sum(weight for ts, weight in self._weights if ts >= cutoff)

    def snapshot(self) -> dict[str, Any]:
        return {
            **{key: _describe(samples) for key, samples in self._series.items()},
            "request_weight_per_min": self.request_weight_per_min(),
            **self._gauges,
        }
