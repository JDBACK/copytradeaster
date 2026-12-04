"""Position summaries, activity timeline, trade history, episode money, and event feed DTOs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from copytradeaster.application.dto.status import SystemState


class PositionSide(StrEnum):
    LONG = "LONG"
    SHORT = "SHORT"


class PositionProtectionState(StrEnum):
    PROTECTED = "protected"
    MISSING_STOP = "missing_stop"
    PARTIAL_STOP = "partial_stop"
    DUPLICATE_STOP = "duplicate_stop"
    UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True, slots=True)
class PositionSummaryDTO:
    symbol: str
    side: PositionSide
    qty: Decimal
    entry_price: Decimal
    mark_price: Decimal
    unrealized_profit: Decimal
    leverage: int
    protection_state: PositionProtectionState
    stop_price: Decimal | None = None
    take_profit_price: Decimal | None = None
    risk_to_stop_usdt: Decimal | None = None
    quantity_asset: str | None = None
    trade_ref: str | None = None


@dataclass(frozen=True, slots=True)
class PositionPageDTO:
    positions: tuple[PositionSummaryDTO, ...] = ()
    count: int = 0
    system_state: SystemState = SystemState.UNKNOWN
    snapshot_captured_at: datetime | None = None
    is_stale: bool = False
    message: str | None = None


class ActivityCategory(StrEnum):
    TRADE = "trade"
    SYSTEM = "system"


class ActivityStatus(StrEnum):
    COMPLETED = "completed"
    PENDING = "pending"
    FAILED = "failed"


class ActivityFilter(StrEnum):
    ALL = "all"
    TRADE = "trade"
    SYSTEM = "system"


@dataclass(frozen=True, slots=True)
class ActivityItem:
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
    COMPLETE = "complete"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class MoneyComponent:
    known_amount: str
    state: MoneyState
    issues: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EpisodeMoneyView:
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
    event_ref: str
    kind: str
    trade_ref: str | None
    occurred_at: datetime
    facts: dict[str, str | int | bool | None]
    text: str = ""


@dataclass(frozen=True, slots=True)
class TradeEventsPage:
    fills: tuple[FillFacts, ...] = ()
    events: tuple[TradeEventItem, ...] = ()
    next_cursor: str | None = None
    fills_cursor: str | None = None
    events_cursor: str | None = None
    next_fills_cursor: str | None = None
    next_events_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class PendingOperation:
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
