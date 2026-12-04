"""Aster V3 error types, unknown-outcome checks, order requests, and wire codecs."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from copytradeaster.aster.models import OrderDTO
from copytradeaster.domain.coercion import validate_builder_fee_rate, validate_evm_address
from copytradeaster.domain.models import PosSide, Side

UNKNOWN_HTTP_STATUSES = frozenset({502, 503, 504})
UNKNOWN_ASTER_CODES = frozenset({-1000, -1006, -1007})
UNKNOWN_CODES = UNKNOWN_ASTER_CODES
GET_MAX_RETRIES = 2
GET_RETRY_BACKOFF_S: tuple[float, ...] = (0.2, 0.4)
CONDITIONAL_ORDER_TYPES = frozenset({"STOP_MARKET", "STOP", "TAKE_PROFIT_MARKET", "TAKE_PROFIT"})
_VALID_TIF = frozenset({"GTC", "IOC", "FOK", "GTX", "GTD"})
_ZERO = Decimal(0)


class AsterError(Exception):
    """Error returned by Aster V3 REST/transport endpoints."""

    def __init__(self, code: int, msg: str, http_status: int | None = None) -> None:
        super().__init__(f"{code}: {msg}")
        self.code, self.msg, self.http_status = code, msg, http_status


class RateLimitError(AsterError):
    """HTTP 429/418 rate-limit rejection."""


def is_unknown_outcome(exc: AsterError) -> bool:
    """Return whether an AsterError leaves exchange mutation outcome ambiguous."""
    if (
        exc.code in UNKNOWN_ASTER_CODES
        or exc.http_status in UNKNOWN_HTTP_STATUSES
        or (exc.code == 0 and exc.http_status == 500)
    ):
        return True
    msg = exc.msg.lower()
    return exc.code == 0 and ("timeout" in msg or "timed out" in msg)


def is_retryable_get_error(exc: AsterError) -> bool:
    """Return True for transient unknown/5xx failures safe to retry on idempotent GETs."""
    return not isinstance(exc, RateLimitError) and is_unknown_outcome(exc)


def position_margin_params(
    symbol: str,
    amount: Decimal,
    *,
    add: bool,
    position_side: PosSide | str | None = None,
) -> dict[str, str]:
    """Build validated POST /fapi/v3/positionMargin query parameters."""
    norm_sym = str(symbol or "").strip().upper()
    if not norm_sym:
        raise ValueError("symbol is required")
    if isinstance(amount, (bool, float)):
        raise TypeError("amount float/bool is forbidden, use Decimal/str/int")
    try:
        amt = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("amount must be a valid decimal") from exc
    if not amt.is_finite() or amt <= 0:
        raise ValueError("amount must be finite and positive")
    params = {"symbol": norm_sym, "amount": format(abs(amt), "f"), "type": "1" if add else "2"}
    if position_side is not None:
        ps = (
            position_side.value
            if isinstance(position_side, PosSide)
            else str(position_side).strip().upper()
        )
        if ps in {"LONG", "SHORT"}:
            params["positionSide"] = ps
        elif ps not in {"", "BOTH"}:
            raise ValueError(f"invalid position_side: {position_side!r}")
    return params


def _dec(v: Decimal | None) -> str | None:
    return format(v, "f") if v is not None else None


@dataclass(frozen=True)
class PlaceOrderRequest:
    """Validated Aster V3 order placement request."""

    symbol: str
    side: Side
    type: str
    quantity: Decimal | None = None
    price: Decimal | None = None
    stop_price: Decimal | None = None
    reduce_only: bool = False
    close_position: bool = False
    position_side: PosSide = PosSide.BOTH
    new_client_order_id: str = ""
    new_order_resp_type: str = "ACK"
    working_type: str | None = None
    time_in_force: str | None = None
    builder: str | None = None
    fee_rate: Decimal | None = None

    def __post_init__(self) -> None:
        if (self.builder is not None) != (self.fee_rate is not None):
            raise ValueError("builder and feeRate must be set together")
        if self.time_in_force is not None:
            tif = self.time_in_force.strip().upper()
            if tif not in _VALID_TIF:
                raise ValueError("invalid timeInForce")
            object.__setattr__(self, "time_in_force", tif)
        if self.builder is not None:
            object.__setattr__(self, "builder", validate_evm_address(self.builder))
            object.__setattr__(self, "fee_rate", validate_builder_fee_rate(self.fee_rate))

    def to_params(self) -> dict[str, str]:
        params = {"symbol": self.symbol, "side": self.side.value, "type": self.type}
        for key, encode in _OPTIONAL_ORDER_PARAMS:
            if (val := encode(self)) is not None:
                params[key] = val
        return params


_OPTIONAL_ORDER_PARAMS: tuple[tuple[str, Callable[[PlaceOrderRequest], str | None]], ...] = (
    ("quantity", lambda r: _dec(r.quantity)),
    ("price", lambda r: _dec(r.price)),
    ("stopPrice", lambda r: _dec(r.stop_price)),
    ("reduceOnly", lambda r: "true" if r.reduce_only else None),
    ("closePosition", lambda r: "true" if r.close_position else None),
    ("positionSide", lambda r: r.position_side.value if r.position_side != PosSide.BOTH else None),
    ("newClientOrderId", lambda r: r.new_client_order_id or None),
    ("newOrderRespType", lambda r: r.new_order_resp_type),
    ("workingType", lambda r: r.working_type if r.type in CONDITIONAL_ORDER_TYPES else None),
    ("timeInForce", lambda r: r.time_in_force),
    ("builder", lambda r: r.builder),
    ("feeRate", lambda r: _dec(r.fee_rate)),
)


def order_dto_from_request(
    symbol: str,
    coid: str,
    req: PlaceOrderRequest | None = None,
    oid: int = 0,
    status: str = "DRY_RUN",
    update_time: int = 0,
    cond_ro: bool = False,
) -> OrderDTO:
    r = req or PlaceOrderRequest(symbol, Side.BUY, "CANCELED_DRY_RUN")
    ro = r.reduce_only or (cond_ro and (r.close_position or r.type in CONDITIONAL_ORDER_TYPES))
    row: dict[str, Any] = {"orderId": oid, "clientOrderId": coid, "symbol": symbol, "side": r.side}
    row |= {"type": r.type, "status": status, "origQty": r.quantity or _ZERO, "executedQty": _ZERO}
    row |= {"avgPrice": _ZERO, "price": r.price or _ZERO, "stopPrice": r.stop_price or _ZERO}
    row |= {"reduceOnly": ro, "closePosition": r.close_position, "positionSide": r.position_side}
    wt = r.working_type or "MARK_PRICE"
    row |= {"workingType": wt, "timeInForce": "GTC", "updateTime": update_time}
    return OrderDTO.model_validate(row)


def wrap_transport_error(exc: Exception) -> AsterError:
    """Wrap httpx transport failures as UNKNOWN AsterError with host+path only (SEC-01)."""
    url = getattr(getattr(exc, "request", None), "url", None)
    hp = f"{getattr(url, 'host', '') or ''}{getattr(url, 'path', '') or ''}" if url else ""
    target = f" ({hp})" if hp else ""
    is_to = isinstance(exc, httpx.TimeoutException)
    code, label = (-1007, "transport timeout") if is_to else (-1006, "transport error")
    return AsterError(code, f"{label}: {type(exc).__name__}{target}", None)


def safe_json(resp: httpx.Response) -> dict | list:
    try:
        return resp.json()
    except ValueError:
        msg = f"non-json response (http {resp.status_code}): {resp.text[:200]}"
        raise AsterError(0, msg, resp.status_code) from None


def order_id_params(symbol: str, coid: str | None, order_id: int | None) -> dict[str, str]:
    params = {"symbol": symbol}
    if coid is not None:
        params["origClientOrderId"] = coid
    elif order_id is not None:
        params["orderId"] = str(order_id)
    return params


def history_params(
    start: int | None,
    end: int | None,
    limit: int,
    symbol: str | None = None,
    req_sym: bool = False,
    from_id: int | None = None,
    income_type: str | None = None,
) -> dict[str, str]:
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("history limit must be between 1 and 1000")
    params = {"limit": str(limit)}
    for name, val in (("startTime", start), ("endTime", end), ("fromId", from_id)):
        if val is not None:
            if type(val) is not int or val < 0:
                raise ValueError("invalid fromId" if name == "fromId" else "invalid history time")
            params[name] = str(val)
    if start is not None and end is not None and not 0 <= end - start <= 7 * 86400000:
        raise ValueError("history window must be ordered and at most seven days")
    if from_id is not None and (start is not None or end is not None):
        raise ValueError("fromId cannot be combined with time bounds")
    if req_sym and not symbol:
        raise ValueError("history symbol required")
    for k, v in (("symbol", symbol), ("incomeType", income_type)):
        if v is not None:
            params[k] = v
    return params


def iter_records[T: BaseModel](
    dto: type[T],
    body: object,
    keys: tuple[str, ...],
    label: str,
    skip_non_dict: bool = False,
    empty_msg: str | None = None,
) -> Iterator[T]:
    """Normalize Aster list/dict/wrapped-dict responses and yield validated DTOs."""
    err = f"invalid {label} response"
    raw: object = body
    if isinstance(body, dict):
        for key in keys:
            if (nested := body.get(key)) is not None:
                if isinstance(nested, (list, dict)):
                    raw = nested
                break
    if not isinstance(raw, (list, dict)):
        raise AsterError(-1000, err)
    records = raw if isinstance(raw, list) else [raw]
    if empty_msg and not records:
        raise AsterError(-1000, empty_msg)
    for rec in records:
        if not isinstance(rec, dict):
            if skip_non_dict:
                continue
            raise AsterError(-1000, err)
        try:
            yield dto.model_validate(rec)
        except (ValidationError, ValueError):
            raise AsterError(-1000, err) from None
