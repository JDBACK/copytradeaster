"""Follower episode values; exchange facts remain separate from projections."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from copytradeaster.domain.models import PosSide

TradeSource = Literal["copy", "external", "mixed", "unknown"]
LIVE_ELIGIBLE_MS = 300_000
_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class PositionSeed:
    quantity: Decimal | None
    public_ref: str | None = None

    def __post_init__(self) -> None:
        if self.quantity is not None and (
            not isinstance(self.quantity, Decimal) or not self.quantity.is_finite()
        ):
            raise ValueError("seed quantity must be a finite Decimal or unknown")
        if self.quantity != _ZERO and not self.public_ref:
            raise ValueError("partial history requires a stable placeholder ref")


@dataclass(frozen=True, slots=True)
class FillAllocation:
    trade_id: int
    order_id: int
    quantity: Decimal
    role: Literal["entry", "exit", "unknown"]
    occurred_at: int


@dataclass(frozen=True, slots=True)
class Episode:
    public_ref: str
    symbol: str
    position_side: PosSide
    direction: Literal["long", "short", "unknown"]
    opened_at: int | None
    closed_at: int | None
    remaining_qty: Decimal | None
    entry_qty: Decimal = _ZERO
    entry_quote: Decimal = _ZERO
    exit_qty: Decimal = _ZERO
    exit_quote: Decimal = _ZERO
    realized_pnl_gross: Decimal = _ZERO
    source: TradeSource = "unknown"
    quality: Literal["complete", "partial_history"] = "complete"
    allocations: tuple[FillAllocation, ...] = ()

    @property
    def average_entry(self) -> Decimal | None:
        if self.quality != "complete" or not self.entry_qty:
            return None
        return self.entry_quote / self.entry_qty

    @property
    def average_exit(self) -> Decimal | None:
        return self.exit_quote / self.exit_qty if self.exit_qty else None


@dataclass(frozen=True, slots=True)
class ImportDelta:
    inserted_count: int
    changed_from_ms: int | None
    coverage_changed: bool
    coverage_changed_from_ms: int | None
    verified_through_ms: int | None
    facts_revision: int
    dirty_from_ms: int | None = None
    requests: int = 0


@dataclass(frozen=True, slots=True)
class ProjectionBoundary:
    account_id: str
    environment: str
    symbol: str
    cutoff_ms: int
    mode: Literal["settled", "partial"]
    seeds: tuple[tuple[PosSide, PositionSeed], ...]
    coverage_revision: int
    version: int = 1

    def seed_map(self) -> dict[PosSide, PositionSeed]:
        return dict(self.seeds)


@dataclass(frozen=True, slots=True)
class TradeResolutionDTO:
    ref: str
    kind: Literal["canonical", "alias", "split", "merge"]
    targets: tuple[str, ...]
    reason: str
    revision: int


@dataclass(frozen=True, slots=True)
class ReplayDecision:
    start_ms: int
    from_origin: bool
    refresh_origin_seed: bool = False


@dataclass(frozen=True, slots=True)
class EpisodeTransition:
    ref: str
    symbol: str
    leg: PosSide
    trade_id: int
    order_id: int
    role: Literal["entry", "exit"]
    occurred_at: int
    qty: Decimal
    remainder: Decimal | None
    price: Decimal
    closed_gross: Decimal


@dataclass(frozen=True, slots=True)
class ProjectionResult:
    episodes: tuple[Episode, ...]
    transitions: tuple[EpisodeTransition, ...]
