"""Position boundary evidence for a serial history capture/import/recheck cycle."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext

from copytradeaster.aster.models import PositionDTO, UserTradeDTO
from copytradeaster.domain.models import PosSide, Side
from copytradeaster.history.models import PositionSeed
from copytradeaster.history.reader import Span, Window
from copytradeaster.history.reconcile import HistoryReconciliationError


@dataclass(frozen=True, slots=True)
class SnapshotLeg:
    side: PosSide
    quantity: Decimal
    entry_price: Decimal
    updated_at: int


@dataclass(frozen=True, slots=True)
class PositionBoundary:
    symbol: str
    request_started: int
    response_received: int
    legs: tuple[SnapshotLeg, ...]

    @classmethod
    def from_positions(
        cls,
        symbol: str,
        rows: Sequence[PositionDTO],
        *,
        request_started: int,
        response_received: int,
    ) -> PositionBoundary:
        if not 0 <= request_started <= response_received:
            raise HistoryReconciliationError("invalid snapshot clock interval")
        legs: list[SnapshotLeg] = []
        for r in rows:
            if r.symbol != symbol or r.update_time is None:
                raise HistoryReconciliationError("snapshot scope/time unavailable")
            if not r.position_amt.is_finite() or not r.entry_price.is_finite():
                raise HistoryReconciliationError("invalid snapshot quantity/price")
            if (r.position_side == PosSide.LONG and r.position_amt < 0) or (
                r.position_side == PosSide.SHORT and r.position_amt > 0
            ):
                raise HistoryReconciliationError(f"invalid {r.position_side.value} sign")
            qty = r.position_amt if r.position_side == PosSide.BOTH else abs(r.position_amt)
            legs.append(SnapshotLeg(r.position_side, qty, r.entry_price, r.update_time))
        sides = {g.side for g in legs}
        if len(sides) != len(legs) or sides not in ({PosSide.BOTH}, {PosSide.LONG, PosSide.SHORT}):
            raise HistoryReconciliationError("snapshot does not contain one complete position mode")
        ordered = tuple(sorted(legs, key=lambda g: g.side))
        return cls(symbol, request_started, response_received, ordered)

    def prove_unchanged(
        self, after: PositionBoundary, cutoff: int, *, clock_margin_ms: int = 2000
    ) -> None:
        if clock_margin_ms < 0:
            raise ValueError("negative clock margin")
        if self.symbol != after.symbol or self.legs != after.legs:
            raise HistoryReconciliationError("position changed during history capture")
        if cutoff < self.response_received or after.request_started < cutoff + clock_margin_ms:
            raise HistoryReconciliationError("history cutoff is not bracketed by snapshots")
        if any(leg.updated_at > cutoff for leg in self.legs):
            raise HistoryReconciliationError("snapshot contains changes after history cutoff")

    def quantities(self) -> dict[PosSide, Decimal]:
        return {leg.side: leg.quantity for leg in self.legs}


def derive_starting_seeds(
    symbol: str,
    ending: Mapping[PosSide, Decimal],
    fills: Sequence[UserTradeDTO],
    *,
    placeholder_ref: Callable[[PosSide], str],
) -> dict[PosSide, PositionSeed]:
    """Walk authoritative ending quantities back over fills for the active position-mode book."""
    quantities, seen = dict(ending), {}
    with localcontext(prec=80):
        for f in fills:
            if f.symbol != symbol:
                raise HistoryReconciliationError("fill symbol outside snapshot scope")
            # Aster's fill stream interleaves position-mode eras; skip fills from other books.
            if f.position_side not in quantities:
                continue
            if f.trade_id in seen:
                if seen[f.trade_id] != f:
                    raise HistoryReconciliationError("conflicting fill identity")
                continue
            seen[f.trade_id] = f
            delta = f.qty if f.side == Side.BUY else -f.qty
            quantities[f.position_side] -= -delta if f.position_side == PosSide.SHORT else delta
    if any(leg != PosSide.BOTH and q < 0 for leg, q in quantities.items()):
        raise HistoryReconciliationError("history cannot explain hedge snapshot")
    return {
        leg: PositionSeed(q, placeholder_ref(leg) if q != 0 else None)
        for leg, q in quantities.items()
    }


def infer_starting_seeds(
    boundary: PositionBoundary,
    window: Window | Span,
    fills: Sequence[UserTradeDTO],
    *,
    placeholder_ref: Callable[[PosSide], str],
) -> dict[PosSide, PositionSeed]:
    """Infer starting seeds after boundary and window coverage have been proven."""
    if any(not window.start <= f.time <= window.end for f in fills):
        raise HistoryReconciliationError("fill outside import boundary")
    return derive_starting_seeds(
        boundary.symbol, boundary.quantities(), fills, placeholder_ref=placeholder_ref
    )
