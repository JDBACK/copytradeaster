"""Activity timeline, trade history, episode money, and event feed DTOs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from copytradeaster.application.dto.positions import PositionSide


class ActivityCategory(StrEnum):
    """High-level grouping for the read-only Activity timeline."""

    TRADE = "trade"
    SYSTEM = "system"


class ActivityStatus(StrEnum):
    """Terminal or in-flight state exposed to the Mini App."""

    COMPLETED = "completed"
    PENDING = "pending"
    FAILED = "failed"


class ActivityFilter(StrEnum):
    """Filter values accepted by the activity use case and HTTP endpoint."""

    ALL = "all"
    TRADE = "trade"
    SYSTEM = "system"


@dataclass(frozen=True, slots=True)
class ActivityItem:
    """Safe Activity DTO shown in the Mini App timeline."""

    category: ActivityCategory
    title: str
    status: ActivityStatus
    symbol: str | None = None
    occurred_at: datetime | None = None
    pending_age: int | None = None
    remediation: str | None = None


@dataclass(frozen=True, slots=True)
class ActivityPage:
    items: tuple[ActivityItem, ...] = ()
    page: int = 0
    has_previous: bool = False
    has_next: bool = False
    filter: ActivityFilter = ActivityFilter.ALL


class HistoryQuality(StrEnum):
    """Episode completeness as proven by the history layer."""

    COMPLETE = "complete"
    PARTIAL_HISTORY = "partial_history"


class TradeState(StrEnum):
    OPEN = "open"
    CLOSED = "closed"


class EpisodeSource(StrEnum):
    COPY = "copy"
    EXTERNAL = "external"
    MIXED = "mixed"
    UNKNOWN = "unknown"


class MoneyState(StrEnum):
    """Per-component money completeness as proven by the C5 accountant."""

    COMPLETE = "complete"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class MoneyComponent:
    """One proven cost component: canonical amount plus its own proof state."""

    known_amount: str
    state: MoneyState
    issues: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EpisodeMoneyView:
    """Proof-driven money for one episode (C5, plan §23.6)."""

    gross: str
    net: str | None
    commission: MoneyComponent
    funding: MoneyComponent
    builder: MoneyComponent
    result_state: str = "gross_only"
    issues: tuple[str, ...] = ()
    as_of: datetime | None = None
    revision: int = 0


@dataclass(frozen=True, slots=True)
class TradeListItem:
    """One follower episode for the closed/open lists."""

    trade_ref: str
    symbol: str
    quantity_asset: str | None
    side: PositionSide | None
    state: TradeState
    source: EpisodeSource
    opened_at: datetime | None
    closed_at: datetime | None
    executed_qty: str | None
    realized_pnl_gross_usdt: str
    net_pnl_usdt: str | None
    quality: HistoryQuality
    result_state: str = "gross_only"
    money: EpisodeMoneyView | None = None
    average_entry: str | None = None
    average_exit: str | None = None


@dataclass(frozen=True, slots=True)
class TradeListPage:
    items: tuple[TradeListItem, ...] = ()
    next_cursor: str | None = None
    as_of: datetime | None = None
    coverage_from: datetime | None = None
    coverage_complete: bool = False


@dataclass(frozen=True, slots=True)
class FillFacts:
    """One episode share of one exchange execution (C2, plan §23.3)."""

    trade_id: str
    order_id: str
    side: str
    quantity: str
    price: str
    realized_pnl: str
    executed_at: datetime
    allocated_quantity: str
    role: str
    allocated_realized_pnl: str
    position_side: str


@dataclass(frozen=True, slots=True)
class TradeEventItem:
    """Structured user event: the frontend formats copy, never facts."""

    event_ref: str
    kind: str
    trade_ref: str | None
    occurred_at: datetime
    facts: dict[str, str | int | bool | None]
    text: str = ""


@dataclass(frozen=True, slots=True)
class TradeEventsPage:
    """One episode's fills plus its user events, paged independently."""

    fills: tuple[FillFacts, ...] = ()
    events: tuple[TradeEventItem, ...] = ()
    next_cursor: str | None = None
    fills_cursor: str | None = None
    events_cursor: str | None = None
    next_fills_cursor: str | None = None
    next_events_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class PendingOperation:
    """One unsettled journal command, without ids or payloads."""

    symbol: str | None
    operation: str
    state: str
    age_seconds: int


@dataclass(frozen=True, slots=True)
class ActivityFeedPage:
    items: tuple[TradeEventItem, ...] = ()
    next_cursor: str | None = None
    high_water: int = 0
    latest_seq: int = 0
    pending: tuple[PendingOperation, ...] = ()


@dataclass(frozen=True, slots=True)
class TradeDetailDTO:
    """One episode with its money breakdown and provenance."""

    trade: TradeListItem
    entry_qty: str
    exit_qty: str
    remaining_qty: str | None
    average_entry: str | None
    average_exit: str | None
    duration_ms: int | None
    revision: int
    position_side: str
    result_state: str = "gross_only"
    money: EpisodeMoneyView | None = None


__all__ = [
    "ActivityCategory",
    "ActivityFeedPage",
    "ActivityFilter",
    "ActivityItem",
    "ActivityPage",
    "ActivityStatus",
    "EpisodeMoneyView",
    "EpisodeSource",
    "FillFacts",
    "HistoryQuality",
    "MoneyComponent",
    "MoneyState",
    "PendingOperation",
    "TradeDetailDTO",
    "TradeEventItem",
    "TradeEventsPage",
    "TradeListItem",
    "TradeListPage",
    "TradeState",
]
