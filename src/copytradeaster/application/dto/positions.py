"""Read-only follower position DTOs and protection state enums."""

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


__all__ = [
    "PositionPageDTO",
    "PositionProtectionState",
    "PositionSide",
    "PositionSummaryDTO",
]
