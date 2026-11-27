"""Strict Pydantic V2 wire models for the authenticated Signal Bridge v1 API.

Matches the locked v1 publisher contract in ``pentagonstream.signal_bridge``
(``POST /bridge/v1/master-state`` and ``POST /bridge/v1/heartbeat``).
All monetary/price/quantity values are parsed strictly into finite ``Decimal``
values (floats, booleans, NaN, Infinity, and out-of-range values are rejected).
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

BRIDGE_SCHEMA_VERSION = 1
MAX_POSITIONS_PER_PAYLOAD = 500
MAX_EVENTS_PER_PAYLOAD = 500
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,32}$")


def _parse_strict_int(value: Any, *, field_name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer")
    if value < minimum:
        raise ValueError(f"{field_name} must be >= {minimum}")
    return value


def _parse_strict_bool(value: Any, *, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean")
    return value


def _parse_strict_decimal(
    value: Any,
    *,
    field_name: str,
    allow_zero: bool = True,
) -> Decimal:
    if isinstance(value, (bool, float)):
        raise ValueError(f"{field_name} must be a decimal string or integer (float/bool forbidden)")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError(f"{field_name} must be a non-empty decimal string")
        try:
            dec = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError(f"{field_name} is not a valid decimal") from exc
    else:
        raise ValueError(f"{field_name} must be a decimal string or integer")

    if not dec.is_finite():
        raise ValueError(f"{field_name} must be finite")
    if allow_zero:
        if dec < Decimal(0):
            raise ValueError(f"{field_name} must be >= 0")
    elif dec <= Decimal(0):
        raise ValueError(f"{field_name} must be > 0")
    return dec


def _parse_nonempty_str(value: Any, *, field_name: str, max_len: int = 128) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty")
    if len(cleaned) > max_len or not cleaned.isprintable():
        raise ValueError(f"{field_name} must be printable and at most {max_len} characters")
    return cleaned


def _parse_symbol(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("symbol must be a string")
    normalized = value.strip().upper()
    if not _SYMBOL_RE.fullmatch(normalized):
        raise ValueError("symbol must be 2..32 uppercase alphanumeric characters")
    return normalized


class BridgePositionPayload(BaseModel):
    """One leader position row inside a v1 ``master-state`` payload."""

    model_config = ConfigDict(extra="forbid")

    symbol: str
    pos_side: Literal["LONG", "SHORT"]
    margin_type: Literal["ISOLATED", "CROSSED"]
    leverage: int
    qty: Decimal
    entry_price: Decimal
    mark_price: Decimal
    margin_usdt: Decimal
    deposit_share: Decimal | None = None
    tp_price: Decimal | None = None
    sl_price: Decimal | None = None
    est_liq_price: Decimal | None = None

    @field_validator("symbol", mode="before")
    @classmethod
    def _validate_symbol(cls, value: Any) -> str:
        return _parse_symbol(value)

    @field_validator("pos_side", mode="before")
    @classmethod
    def _validate_pos_side(cls, value: Any) -> str:
        if not isinstance(value, str) or value not in {"LONG", "SHORT"}:
            raise ValueError("pos_side must be 'LONG' or 'SHORT'")
        return value

    @field_validator("margin_type", mode="before")
    @classmethod
    def _validate_margin_type(cls, value: Any) -> str:
        if not isinstance(value, str) or value not in {"ISOLATED", "CROSSED"}:
            raise ValueError("margin_type must be 'ISOLATED' or 'CROSSED'")
        return value

    @field_validator("leverage", mode="before")
    @classmethod
    def _validate_leverage(cls, value: Any) -> int:
        return _parse_strict_int(value, field_name="leverage", minimum=1)

    @field_validator("qty", mode="before")
    @classmethod
    def _validate_qty(cls, value: Any) -> Decimal:
        return _parse_strict_decimal(value, field_name="qty", allow_zero=False)

    @field_validator("entry_price", mode="before")
    @classmethod
    def _validate_entry_price(cls, value: Any) -> Decimal:
        return _parse_strict_decimal(value, field_name="entry_price", allow_zero=False)

    @field_validator("mark_price", mode="before")
    @classmethod
    def _validate_mark_price(cls, value: Any) -> Decimal:
        return _parse_strict_decimal(value, field_name="mark_price", allow_zero=True)

    @field_validator("margin_usdt", mode="before")
    @classmethod
    def _validate_margin_usdt(cls, value: Any) -> Decimal:
        return _parse_strict_decimal(value, field_name="margin_usdt", allow_zero=True)

    @field_validator("deposit_share", mode="before")
    @classmethod
    def _validate_deposit_share(cls, value: Any) -> Decimal | None:
        if value is None:
            return None
        return _parse_strict_decimal(value, field_name="deposit_share", allow_zero=True)

    @field_validator("tp_price", mode="before")
    @classmethod
    def _validate_tp_price(cls, value: Any) -> Decimal | None:
        if value is None:
            return None
        return _parse_strict_decimal(value, field_name="tp_price", allow_zero=False)

    @field_validator("sl_price", mode="before")
    @classmethod
    def _validate_sl_price(cls, value: Any) -> Decimal | None:
        if value is None:
            return None
        return _parse_strict_decimal(value, field_name="sl_price", allow_zero=False)

    @field_validator("est_liq_price", mode="before")
    @classmethod
    def _validate_est_liq_price(cls, value: Any) -> Decimal | None:
        if value is None:
            return None
        return _parse_strict_decimal(value, field_name="est_liq_price", allow_zero=True)


class BridgeEventPayload(BaseModel):
    """One informational leader event attached to a v1 ``master-state`` payload."""

    model_config = ConfigDict(extra="forbid")

    event_type: str
    symbol: str
    pos_side: Literal["LONG", "SHORT"]
    occurred_at_ms: int

    @field_validator("event_type", mode="before")
    @classmethod
    def _validate_event_type(cls, value: Any) -> str:
        return _parse_nonempty_str(value, field_name="event_type", max_len=64)

    @field_validator("symbol", mode="before")
    @classmethod
    def _validate_symbol(cls, value: Any) -> str:
        return _parse_symbol(value)

    @field_validator("pos_side", mode="before")
    @classmethod
    def _validate_pos_side(cls, value: Any) -> str:
        if not isinstance(value, str) or value not in {"LONG", "SHORT"}:
            raise ValueError("pos_side must be 'LONG' or 'SHORT'")
        return value

    @field_validator("occurred_at_ms", mode="before")
    @classmethod
    def _validate_occurred_at_ms(cls, value: Any) -> int:
        return _parse_strict_int(value, field_name="occurred_at_ms", minimum=0)


class BridgeMasterStatePayload(BaseModel):
    """Locked v1 ``POST /bridge/v1/master-state`` request body."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    source: str
    epoch: str
    seq: int
    sent_at_ms: int
    captured_at_ms: int
    stream_is_live: bool
    is_scrolled: bool
    position_count: int | None = None
    assets_value_usdt: Decimal | None = None
    positions: list[BridgePositionPayload] = Field(default_factory=list)
    events: list[BridgeEventPayload] = Field(default_factory=list)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _validate_schema_version(cls, value: Any) -> int:
        parsed = _parse_strict_int(value, field_name="schema_version", minimum=1)
        if parsed != BRIDGE_SCHEMA_VERSION:
            raise ValueError(f"unsupported schema_version: {parsed}")
        return parsed

    @field_validator("source", mode="before")
    @classmethod
    def _validate_source(cls, value: Any) -> str:
        return _parse_nonempty_str(value, field_name="source", max_len=64)

    @field_validator("epoch", mode="before")
    @classmethod
    def _validate_epoch(cls, value: Any) -> str:
        return _parse_nonempty_str(value, field_name="epoch", max_len=128)

    @field_validator("seq", mode="before")
    @classmethod
    def _validate_seq(cls, value: Any) -> int:
        return _parse_strict_int(value, field_name="seq", minimum=1)

    @field_validator("sent_at_ms", mode="before")
    @classmethod
    def _validate_sent_at_ms(cls, value: Any) -> int:
        return _parse_strict_int(value, field_name="sent_at_ms", minimum=0)

    @field_validator("captured_at_ms", mode="before")
    @classmethod
    def _validate_captured_at_ms(cls, value: Any) -> int:
        return _parse_strict_int(value, field_name="captured_at_ms", minimum=0)

    @field_validator("stream_is_live", mode="before")
    @classmethod
    def _validate_stream_is_live(cls, value: Any) -> bool:
        return _parse_strict_bool(value, field_name="stream_is_live")

    @field_validator("is_scrolled", mode="before")
    @classmethod
    def _validate_is_scrolled(cls, value: Any) -> bool:
        return _parse_strict_bool(value, field_name="is_scrolled")

    @field_validator("position_count", mode="before")
    @classmethod
    def _validate_position_count(cls, value: Any) -> int | None:
        if value is None:
            return None
        return _parse_strict_int(value, field_name="position_count", minimum=0)

    @field_validator("assets_value_usdt", mode="before")
    @classmethod
    def _validate_assets_value_usdt(cls, value: Any) -> Decimal | None:
        if value is None:
            return None
        return _parse_strict_decimal(value, field_name="assets_value_usdt", allow_zero=True)

    @model_validator(mode="after")
    def _validate_collections(self) -> BridgeMasterStatePayload:
        if len(self.positions) > MAX_POSITIONS_PER_PAYLOAD:
            raise ValueError(f"positions exceeds maximum count ({MAX_POSITIONS_PER_PAYLOAD})")
        if len(self.events) > MAX_EVENTS_PER_PAYLOAD:
            raise ValueError(f"events exceeds maximum count ({MAX_EVENTS_PER_PAYLOAD})")
        seen: set[tuple[str, str]] = set()
        for pos in self.positions:
            key = (pos.symbol, pos.pos_side)
            if key in seen:
                raise ValueError(f"duplicate position key in payload: {pos.symbol}:{pos.pos_side}")
            seen.add(key)
        return self


class BridgeHeartbeatPayload(BaseModel):
    """Locked v1 ``POST /bridge/v1/heartbeat`` request body."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    source: str
    epoch: str
    seq: int
    sent_at_ms: int
    stream_is_live: bool
    active_positions: int

    @field_validator("schema_version", mode="before")
    @classmethod
    def _validate_schema_version(cls, value: Any) -> int:
        parsed = _parse_strict_int(value, field_name="schema_version", minimum=1)
        if parsed != BRIDGE_SCHEMA_VERSION:
            raise ValueError(f"unsupported schema_version: {parsed}")
        return parsed

    @field_validator("source", mode="before")
    @classmethod
    def _validate_source(cls, value: Any) -> str:
        return _parse_nonempty_str(value, field_name="source", max_len=64)

    @field_validator("epoch", mode="before")
    @classmethod
    def _validate_epoch(cls, value: Any) -> str:
        return _parse_nonempty_str(value, field_name="epoch", max_len=128)

    @field_validator("seq", mode="before")
    @classmethod
    def _validate_seq(cls, value: Any) -> int:
        return _parse_strict_int(value, field_name="seq", minimum=0)

    @field_validator("sent_at_ms", mode="before")
    @classmethod
    def _validate_sent_at_ms(cls, value: Any) -> int:
        return _parse_strict_int(value, field_name="sent_at_ms", minimum=0)

    @field_validator("stream_is_live", mode="before")
    @classmethod
    def _validate_stream_is_live(cls, value: Any) -> bool:
        return _parse_strict_bool(value, field_name="stream_is_live")

    @field_validator("active_positions", mode="before")
    @classmethod
    def _validate_active_positions(cls, value: Any) -> int:
        return _parse_strict_int(value, field_name="active_positions", minimum=0)


__all__ = [
    "BRIDGE_SCHEMA_VERSION",
    "MAX_EVENTS_PER_PAYLOAD",
    "MAX_POSITIONS_PER_PAYLOAD",
    "BridgeEventPayload",
    "BridgeHeartbeatPayload",
    "BridgeMasterStatePayload",
    "BridgePositionPayload",
]
