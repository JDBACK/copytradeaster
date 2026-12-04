"""Shared strict value coercion, UTC time helpers, and bounded TTL storage."""

from __future__ import annotations

import inspect
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

MAX_BUILDER_FEE_RATE = Decimal("0.001")


def parse_strict_decimal(
    value: Any,
    *,
    allow_none: bool = False,
    min_value: Decimal | None = None,
    max_value: Decimal | None = None,
    inclusive_min: bool = True,
) -> Decimal | None:
    """Parse str/int/Decimal into a finite Decimal; reject bool and float."""
    if value is None:
        if allow_none:
            return None
        raise ValueError("decimal value is required")
    if isinstance(value, (bool, float)):
        raise TypeError("float/bool is forbidden, use Decimal/str/int")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError, AttributeError) as exc:
        raise ValueError("invalid decimal value") from exc
    if (
        not dec.is_finite()
        or (min_value is not None and (dec < min_value if inclusive_min else dec <= min_value))
        or (max_value is not None and dec > max_value)
    ):
        raise ValueError("decimal value out of range or non-finite")
    return dec


def decimal_or_none(value: Any) -> Decimal | None:
    try:
        return parse_strict_decimal(value, allow_none=True)
    except (TypeError, ValueError):
        return None


def parse_strict_bool(value: Any) -> bool:
    """Accept bool or case-insensitive 'true'/'false'; reject all other values."""
    if type(value) is bool:
        return value
    if isinstance(value, str) and (low := value.strip().lower()) in {"true", "false"}:
        return low == "true"
    raise ValueError("invalid boolean value")


def validate_evm_address(value: Any, *, checksum: bool = False) -> str:
    """Validate a 20-byte 0x-prefixed hex EVM address."""
    text = value.strip() if isinstance(value, str) else ""
    if len(text) != 42 or not text.startswith("0x"):
        raise ValueError("invalid EVM address")
    try:
        int(text[2:], 16)
    except ValueError:
        raise ValueError("invalid EVM address") from None
    if not checksum:
        return text
    from eth_utils import to_checksum_address

    return to_checksum_address(text)


def validate_builder_fee_rate(
    value: Any, *, allow_zero: bool = True, max_cap: Decimal = MAX_BUILDER_FEE_RATE
) -> Decimal:
    """Validate a Futures Builder fee rate against the fail-closed cap."""
    rate = parse_strict_decimal(
        value, min_value=Decimal(0), max_value=max_cap, inclusive_min=allow_zero
    )
    assert rate is not None
    return rate


def now_utc_iso() -> str:
    return datetime.now(UTC).isoformat()


def as_utc_datetime(value: Any) -> datetime | None:
    """Parse datetime, epoch seconds/milliseconds, or ISO string into UTC."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, (int, float)):
            raw = float(value)
            parsed = datetime.fromtimestamp(raw / 1000 if raw > 10_000_000_000 else raw, tz=UTC)
        else:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (OverflowError, OSError, ValueError):
        return None
    return (parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed).astimezone(UTC)


def as_utc_iso(value: datetime | str | None = None) -> str:
    if value is None:
        return now_utc_iso()
    return str(value) if (parsed := as_utc_datetime(value)) is None else parsed.isoformat()


async def maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class BoundedTTLMap[K, V]:
    """Bounded in-RAM LRU map with monotonic TTL expiration."""

    def __init__(
        self, *, ttl_s: float, max_entries: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        if ttl_s <= 0 or max_entries <= 0:
            raise ValueError("ttl_s and max_entries must be positive")
        self._ttl_s, self._max_entries, self._clock = float(ttl_s), int(max_entries), clock
        self._entries: OrderedDict[K, tuple[V, float]] = OrderedDict()

    def prune(self, now: float | None = None) -> int:
        ts = self._clock() if now is None else now
        expired = [k for k, (_, exp) in self._entries.items() if exp <= ts]
        for k in expired:
            del self._entries[k]
        return len(expired)

    def get(self, key: K, now: float | None = None) -> V | None:
        ts = self._clock() if now is None else now
        if (item := self._entries.get(key)) is None or item[1] <= ts:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return item[0]

    def set(
        self, key: K, value: V, *, ttl_s: float | None = None, now: float | None = None
    ) -> None:
        ts = self._clock() if now is None else now
        self.prune(ts)
        self._entries.pop(key, None)
        while len(self._entries) >= self._max_entries:
            self._entries.popitem(last=False)
        self._entries[key] = (value, ts + (self._ttl_s if ttl_s is None else float(ttl_s)))

    def pop(self, key: K, default: V | None = None) -> V | None:
        return default if (item := self._entries.pop(key, None)) is None else item[0]

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, key: object) -> bool:
        return key in self._entries
