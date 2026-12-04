"""Pure coverage/quantity proof before publishing complete episode history."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal

from copytradeaster.domain.models import PosSide
from copytradeaster.history.models import Episode
from copytradeaster.history.reader import Span, Window


class HistoryReconciliationError(ValueError):
    """Current evidence cannot certify the projected history."""


def require_coverage(window: Window | Span, complete: Sequence[tuple[int, int]]) -> None:
    cursor = window.start
    for start, end in sorted(complete):
        if end < cursor:
            continue
        if start > cursor:
            break
        cursor = end + 1
        if cursor > window.end:
            return
    raise HistoryReconciliationError("fill coverage has a gap")


def require_ending_quantities(eps: Sequence[Episode], ending: Mapping[PosSide, Decimal]) -> None:
    for leg, qty in ending.items():
        if not isinstance(qty, Decimal) or not qty.is_finite():
            raise HistoryReconciliationError("ending quantity must be exact")
        if leg != PosSide.BOTH and qty < 0:
            raise HistoryReconciliationError("negative hedge quantity")
    quantities, active = dict.fromkeys(ending, Decimal(0)), set()
    for ep in eps:
        if ep.position_side not in ending:
            raise HistoryReconciliationError("ending snapshot missing leg")
        if ep.closed_at is not None:
            if ep.remaining_qty != 0:
                raise HistoryReconciliationError("closed episode has nonzero remainder")
            continue
        if ep.remaining_qty is None:
            raise HistoryReconciliationError("projected remainder is unknown")
        if ep.position_side in active:
            raise HistoryReconciliationError("multiple open episodes on one leg")
        active.add(ep.position_side)
        sign = -1 if ep.position_side == PosSide.BOTH and ep.direction == "short" else 1
        quantities[ep.position_side] = sign * ep.remaining_qty
    if quantities != dict(ending):
        raise HistoryReconciliationError("projected quantity differs from authoritative snapshot")
