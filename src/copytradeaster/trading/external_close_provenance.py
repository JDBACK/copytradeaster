"""Exchange liquidation/ADL provenance parsing for external-close classification."""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any

from copytradeaster.domain.coercion import as_utc_datetime, decimal_or_none
from copytradeaster.domain.models import PositionKey, PosSide, Side
from copytradeaster.logging_utils import error_category, get_logger, safe_fragment

log = get_logger(__name__)
LIQUIDATION_CLIENT_ORDER_PREFIXES = ("autoclose-", "adl_autoclose")
EPISODE_TIME_SKEW_MS = 5_000
EPOCH_MS_FLOOR = 1_000_000_000_000
RECENT_ORDERS_LIMIT = 50
_COID_KEYS = ("client_order_id", "clientOrderId", "orig_client_order_id", "origClientOrderId")
_CLOSE_STATUSES = frozenset({"FILLED", "EXPIRED", "CANCELED", "PARTIALLY_FILLED"})


class ExternalCloseCategory(StrEnum):
    MANUAL_EXTERNAL_CLOSE = "MANUAL_EXTERNAL_CLOSE"
    OWN_PROTECTIVE_OR_LIQ_CLOSE = "OWN_PROTECTIVE_OR_LIQ_CLOSE"


class ExternalCloseCause(StrEnum):
    SL = "SL"
    TP = "TP"
    LIQUIDATION = "LIQUIDATION"
    MANUAL = "MANUAL"


@dataclass(frozen=True, slots=True)
class ExternalCloseClassification:
    category: ExternalCloseCategory
    cause: ExternalCloseCause
    trade_id: int | None = None
    evidence_order_id: str | None = None


def field_of(obj: Any, attr: str, *alt_keys: str) -> Any:
    if isinstance(obj, dict):
        return next((obj[k] for k in (attr, *alt_keys) if k in obj and obj[k] is not None), None)
    return next((v for n in (attr, *alt_keys) if (v := getattr(obj, n, None)) is not None), None)


def row_field(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, default)


def parse_ack_evidence(raw: Any) -> set[str]:
    if not raw:
        return set()
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return set()
    if not isinstance(parsed, list):
        return set()
    return {s for item in parsed if (s := str(item).strip())}


def _int_field(order: Any, *keys: str) -> int:
    raw = field_of(order, *keys)
    try:
        return int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        return 0


def _order_coid(order: Any) -> str:
    return str(field_of(order, *_COID_KEYS) or "").strip()


def is_liquidation_or_adl_order(order: Any) -> bool:
    if str(field_of(order, "type") or "").strip().upper() == "LIQUIDATION":
        return True
    return _order_coid(order).lower().startswith(LIQUIDATION_CLIENT_ORDER_PREFIXES)


def order_evidence_id(order: Any) -> str:
    if (oid := _int_field(order, "order_id", "orderId")) > 0:
        return f"oid:{oid}"
    if coid := _order_coid(order):
        return f"coid:{coid}"
    return "liq:unknown"


def _expected_closing_side(
    key: PositionKey, previous_qty: Decimal | None, trade: Any | None
) -> Side | None:
    if key.pos_side == PosSide.LONG:
        return Side.SELL
    if key.pos_side == PosSide.SHORT:
        return Side.BUY
    if previous_qty is not None and previous_qty != 0:
        return Side.SELL if previous_qty > 0 else Side.BUY
    try:
        d = int(row_field(trade, "direction", 0) or 0)
    except (TypeError, ValueError):
        return None
    return Side.SELL if d > 0 else (Side.BUY if d < 0 else None)


def _is_order_acked(order: Any, ack_evidence: set[str]) -> bool:
    if order_evidence_id(order) in ack_evidence:
        return True
    coid = _order_coid(order)
    return bool(coid and (coid in ack_evidence or f"coid:{coid}" in ack_evidence))


def _in_episode_window(order: Any, *, min_order_id: int, min_epoch_ms: int | None) -> bool:
    oid = _int_field(order, "order_id", "orderId")
    upd = _int_field(order, "update_time", "updateTime", "time")
    if min_order_id > 0:
        if oid > 0:
            if oid <= min_order_id:
                return False
        elif not (min_epoch_ms is not None and upd >= EPOCH_MS_FLOOR and upd >= min_epoch_ms):
            return False
        return not (min_epoch_ms is not None and upd >= EPOCH_MS_FLOOR and upd < min_epoch_ms)
    return min_epoch_ms is not None and upd >= EPOCH_MS_FLOOR and upd >= min_epoch_ms


def _strictly_older(older: Any, newer: Any) -> bool:
    o_oid, n_oid = (
        _int_field(older, "order_id", "orderId"),
        _int_field(newer, "order_id", "orderId"),
    )
    o_ms = _int_field(older, "update_time", "updateTime", "time")
    n_ms = _int_field(newer, "update_time", "updateTime", "time")
    if o_oid > 0 and n_oid > 0:
        return o_oid < n_oid if o_oid != n_oid else (o_ms > 0 and n_ms > 0 and o_ms < n_ms)
    return o_ms >= EPOCH_MS_FLOOR and n_ms >= EPOCH_MS_FLOOR and o_ms < n_ms


def _executed_close_qty(
    order: Any,
    key: PositionKey,
    *,
    closing_side: Side | None,
    open_coids: set[str],
    min_order_id: int,
    min_epoch_ms: int | None,
) -> Decimal | None:
    if (coid := _order_coid(order)) and coid in open_coids:
        return None
    sym = str(field_of(order, "symbol") or "").strip().upper()
    if sym and sym != key.symbol:
        return None
    if (raw_ps := field_of(order, "position_side", "positionSide")) is not None:
        ps = raw_ps.value if isinstance(raw_ps, PosSide) else str(raw_ps).strip().upper()
        if ps != key.pos_side.value:
            return None
    st = str(field_of(order, "status") or "").strip().upper()
    qty = decimal_or_none(field_of(order, "executed_qty", "executedQty"))
    if st not in _CLOSE_STATUSES or qty is None or qty <= 0:
        return None
    if closing_side is not None and (raw_side := field_of(order, "side")) is not None:
        side = raw_side.value if isinstance(raw_side, Side) else str(raw_side).strip().upper()
        if side != closing_side.value:
            return None
    if not _in_episode_window(order, min_order_id=min_order_id, min_epoch_ms=min_epoch_ms):
        return None
    return qty


async def _fetch_recent_orders(client: Any, aid: str, sym: str) -> list[Any] | None:
    sa, ss = safe_fragment(aid), safe_fragment(sym)
    if callable(all_orders := getattr(client, "all_orders", None)):
        try:
            fetched = await all_orders(aid, sym, limit=RECENT_ORDERS_LIMIT)
        except Exception as exc:
            log.warning("all_orders liq check failed %s %s: %s", sa, ss, error_category(exc))
            return None
        return fetched if isinstance(fetched, list) else None
    if not callable(user_trades := getattr(client, "user_trades", None)):
        return None
    try:
        fills = await user_trades(aid, sym, limit=RECENT_ORDERS_LIMIT)
    except Exception as exc:
        log.warning("user_trades liq check failed %s %s: %s", sa, ss, error_category(exc))
        return None
    if not isinstance(fills, list):
        return None
    query_order = getattr(client, "query_order", None)
    orders: list[Any] = []
    seen_oids: set[int] = set()
    for fill in fills:
        if is_liquidation_or_adl_order(fill):
            orders.append(fill)
            continue
        oid = _int_field(fill, "order_id", "orderId")
        if oid <= 0 or oid in seen_oids or not callable(query_order):
            continue
        seen_oids.add(oid)
        try:
            order = await query_order(aid, sym, order_id=oid)
        except Exception as exc:
            log.warning("query_order liq check failed %s %s: %s", sa, ss, error_category(exc))
            return None
        if order is not None:
            orders.append(order)
    return orders


async def find_liquidation_or_adl_order(
    client: Any,
    account_id: str,
    key: PositionKey,
    *,
    trade: Any | None,
    link_rows: list[Any],
    link_floor_id: int,
    ack_evidence: set[str],
    previous_qty: Decimal | None,
    engine_close_qty: Decimal = Decimal(0),
    engine_close_coids: set[str] | frozenset[str] = frozenset(),
) -> Any | None:
    """Query recent exchange history for liquidation/ADL provenance; fail closed on doubt."""
    if client is None:
        return None
    closing_side = _expected_closing_side(key, previous_qty, trade)
    opened_dt = as_utc_datetime(row_field(trade, "opened_at"))
    min_epoch_ms = (
        int(opened_dt.timestamp() * 1000) - EPISODE_TIME_SKEW_MS if opened_dt is not None else None
    )
    open_coids = {
        coid
        for r in link_rows
        if row_field(r, "account_id") == account_id
        and row_field(r, "kind") == "MARKET_OPEN"
        and int(row_field(r, "id", 0) or 0) > link_floor_id
        and (coid := str(row_field(r, "follower_client_order_id") or ""))
    }
    if not open_coids and (previous_qty is None or previous_qty == 0):
        return None
    if (orders := await _fetch_recent_orders(client, account_id, key.symbol)) is None:
        return None

    min_order_id, inferred_side = 0, closing_side
    if open_coids:
        for cand in orders:
            if _order_coid(cand) in open_coids:
                min_order_id = max(min_order_id, _int_field(cand, "order_id", "orderId"))
                if inferred_side is None and (rs := field_of(cand, "side")) is not None:
                    s_str = rs.value if isinstance(rs, Side) else str(rs).strip().upper()
                    inferred_side = (
                        Side.SELL
                        if s_str == Side.BUY.value
                        else (Side.BUY if s_str == Side.SELL.value else None)
                    )

    unack_liqs: list[tuple[Any, Decimal]] = []
    non_liqs: list[Any] = []
    for order in orders:
        qty = _executed_close_qty(
            order,
            key,
            closing_side=inferred_side,
            open_coids=open_coids,
            min_order_id=min_order_id,
            min_epoch_ms=min_epoch_ms,
        )
        if qty is None:
            continue
        if is_liquidation_or_adl_order(order):
            if not _is_order_acked(order, ack_evidence):
                unack_liqs.append((order, qty))
        elif _order_coid(order) not in engine_close_coids:
            non_liqs.append(order)

    if not unack_liqs:
        return None
    latest_liq, _ = max(
        unack_liqs,
        key=lambda it: (
            _int_field(it[0], "order_id", "orderId"),
            _int_field(it[0], "update_time", "updateTime", "time"),
        ),
    )
    if any(not _strictly_older(other, latest_liq) for other in non_liqs):
        return None
    contributing = [
        (o, q) for o, q in unack_liqs if all(_strictly_older(other, o) for other in non_liqs)
    ]
    if not contributing:
        return None
    if previous_qty is not None and abs(previous_qty) > 0:
        req = max(Decimal(0), abs(previous_qty) - max(Decimal(0), engine_close_qty))
        if sum((q for _, q in contributing), Decimal(0)) < req:
            return None
    return latest_liq
