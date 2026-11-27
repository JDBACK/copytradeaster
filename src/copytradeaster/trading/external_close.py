"""Episode-bound external close latch and own-protective/liquidation provenance guards.

An authoritative follower ``non-zero -> flat`` transition without a newer
confirmed engine close whose executed quantity covers the prior quantity is
classified strictly into:

- ``OWN_PROTECTIVE_OR_LIQ_CLOSE`` (linked ``PLACE_STOP`` / ``PLACE_TP`` order
  ``FILLED``, OR exchange liquidation / ADL order proven from recent exchange
  history): latches ``own_protective_filled`` with durable cause (``SL`` /
  ``TP`` / ``LIQUIDATION``), keeping automatic re-entry OFF while allowing an
  optional operator ``Re-Entry Prompt``;
- ``MANUAL_EXTERNAL_CLOSE`` (no proven protective fill or liquidation, or
  exchange history unreadable — fail-closed): latches ``external_close_blocked``
  for the rest of the leader episode and NEVER emits a ``Re-Entry Prompt``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from copytradeaster.domain.models import AccountState, PositionKey, PosSide, Side
from copytradeaster.logging_utils import error_category, get_logger, safe_fragment
from copytradeaster.master.projector import MasterState
from copytradeaster.storage.repositories import (
    CommandRepo,
    CopyTradeRepo,
    OrderLinkRepo,
    SyncBasisRepo,
)

log = get_logger(__name__)

LIQUIDATION_CLIENT_ORDER_PREFIXES = ("autoclose-", "adl_autoclose")
EPISODE_TIME_SKEW_MS = 5_000
EPOCH_MS_FLOOR = 1_000_000_000_000
RECENT_ORDERS_LIMIT = 50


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


def close_covers_qty(close_row: Any, previous_qty: Decimal) -> bool:
    """A new partial-reduction cursor cannot explain a fully flat leg."""
    if close_row is None:
        return False
    try:
        close_qty = Decimal(str(close_row["executed_qty"]))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return False
    return close_qty.is_finite() and close_qty >= abs(previous_qty) > 0


async def _active_trade(
    trades: CopyTradeRepo,
    key: PositionKey,
    cache: dict[PositionKey, int | None] | None = None,
) -> tuple[int | None, Any | None]:
    trade = await trades.active_trade(key.symbol, key.pos_side.value)
    trade_id = int(trade["trade_id"]) if trade is not None else None
    if cache is not None:
        cache[key] = trade_id
    return trade_id, trade


async def _active_trade_id(
    trades: CopyTradeRepo,
    key: PositionKey,
    cache: dict[PositionKey, int | None] | None = None,
) -> int | None:
    if cache is not None and key in cache:
        return cache[key]
    trade_id, _ = await _active_trade(trades, key, cache)
    return trade_id


def _field(obj: Any, attr: str, *alt_keys: str) -> Any:
    if isinstance(obj, dict):
        for key in (attr, *alt_keys):
            if key in obj and obj[key] is not None:
                return obj[key]
        return None
    for name in (attr, *alt_keys):
        val = getattr(obj, name, None)
        if val is not None:
            return val
    return None


def _row_field(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, default)


def _safe_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return dec if dec.is_finite() else None


def _iso_to_epoch_ms(value: Any) -> int | None:
    if value is None:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.astimezone(UTC).timestamp() * 1000)


def _parse_ack_evidence(raw: Any) -> set[str]:
    if not raw:
        return set()
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return set()
    if not isinstance(parsed, list):
        return set()
    return {str(item).strip() for item in parsed if str(item).strip()}


def _is_liquidation_or_adl_order(order: Any) -> bool:
    order_type = str(_field(order, "type") or "").strip().upper()
    if order_type == "LIQUIDATION":
        return True
    coid = str(
        _field(
            order,
            "client_order_id",
            "clientOrderId",
            "orig_client_order_id",
            "origClientOrderId",
        )
        or ""
    ).strip()
    lower = coid.lower()
    return lower.startswith(LIQUIDATION_CLIENT_ORDER_PREFIXES)


def _order_evidence_id(order: Any) -> str:
    oid = _field(order, "order_id", "orderId")
    try:
        oid_int = int(oid) if oid is not None else 0
    except (TypeError, ValueError):
        oid_int = 0
    if oid_int > 0:
        return f"oid:{oid_int}"
    coid = str(
        _field(
            order,
            "client_order_id",
            "clientOrderId",
            "orig_client_order_id",
            "origClientOrderId",
        )
        or ""
    ).strip()
    if coid:
        return f"coid:{coid}"
    return "liq:unknown"


def _expected_closing_side(
    key: PositionKey,
    previous_qty: Decimal | None,
    trade: Any | None,
) -> Side | None:
    if key.pos_side == PosSide.LONG:
        return Side.SELL
    if key.pos_side == PosSide.SHORT:
        return Side.BUY
    if previous_qty is not None and previous_qty != 0:
        return Side.SELL if previous_qty > 0 else Side.BUY
    direction = _row_field(trade, "direction", 0)
    try:
        direction_int = int(direction or 0)
    except (TypeError, ValueError):
        direction_int = 0
    if direction_int > 0:
        return Side.SELL
    if direction_int < 0:
        return Side.BUY
    return None


def _order_matches_leg_close(
    order: Any,
    key: PositionKey,
    *,
    closing_side: Side | None,
    min_order_id: int,
    min_epoch_ms: int | None,
    ack_evidence: set[str],
) -> bool:
    if not _is_liquidation_or_adl_order(order):
        return False

    symbol = str(_field(order, "symbol") or "").strip().upper()
    if symbol and symbol != key.symbol:
        return False

    raw_pos_side = _field(order, "position_side", "positionSide")
    if raw_pos_side is not None:
        order_ps = (
            raw_pos_side.value
            if isinstance(raw_pos_side, PosSide)
            else str(raw_pos_side).strip().upper()
        )
        if order_ps != key.pos_side.value:
            return False

    status = str(_field(order, "status") or "").strip().upper()
    executed_qty = _safe_decimal(_field(order, "executed_qty", "executedQty"))
    filled = status == "FILLED" or (
        status in {"EXPIRED", "CANCELED", "PARTIALLY_FILLED"}
        and executed_qty is not None
        and executed_qty > 0
    )
    if not filled:
        return False

    if closing_side is not None:
        raw_side = _field(order, "side")
        if raw_side is not None:
            order_side = (
                raw_side.value if isinstance(raw_side, Side) else str(raw_side).strip().upper()
            )
            if order_side != closing_side.value:
                return False

    evidence = _order_evidence_id(order)
    if evidence in ack_evidence:
        return False
    coid = str(
        _field(
            order,
            "client_order_id",
            "clientOrderId",
            "orig_client_order_id",
            "origClientOrderId",
        )
        or ""
    ).strip()
    if coid and f"coid:{coid}" in ack_evidence:
        return False

    raw_oid = _field(order, "order_id", "orderId")
    try:
        order_id = int(raw_oid) if raw_oid is not None else 0
    except (TypeError, ValueError):
        order_id = 0
    if order_id > 0 and min_order_id > 0 and order_id <= min_order_id:
        return False

    raw_update_time = _field(order, "update_time", "updateTime", "time")
    try:
        update_ms = int(raw_update_time) if raw_update_time is not None else 0
    except (TypeError, ValueError):
        update_ms = 0
    return not (
        min_epoch_ms is not None and update_ms >= EPOCH_MS_FLOOR and update_ms < min_epoch_ms
    )


async def _find_liquidation_or_adl_order(
    client: Any,
    account_id: str,
    key: PositionKey,
    *,
    trade: Any | None,
    link_rows: list[Any],
    link_floor_id: int,
    ack_evidence: set[str],
    previous_qty: Decimal | None,
) -> Any | None:
    """Query recent exchange order/trade history for liquidation or ADL provenance.

    Fails closed (returns None -> MANUAL_EXTERNAL_CLOSE) whenever exchange
    history is unavailable, unreadable, or lacks a matching liquidation/ADL order.
    """
    if client is None:
        return None
    closing_side = _expected_closing_side(key, previous_qty, trade)
    opened_ms = _iso_to_epoch_ms(_row_field(trade, "opened_at"))
    min_epoch_ms = opened_ms - EPISODE_TIME_SKEW_MS if opened_ms is not None else None

    open_coids = {
        str(_row_field(r, "follower_client_order_id") or "")
        for r in link_rows
        if _row_field(r, "account_id") == account_id
        and _row_field(r, "kind") == "MARKET_OPEN"
        and int(_row_field(r, "id", 0) or 0) > link_floor_id
    }
    open_coids.discard("")
    # A liquidation/ADL order can only close a position this follower actually held
    # in the active episode (either observed non-zero -> flat, or has a bot MARKET_OPEN
    # link in this episode after the last operator re-entry confirmation).
    if not open_coids and (previous_qty is None or previous_qty == 0):
        return None

    orders: list[Any] = []
    all_orders_fn = getattr(client, "all_orders", None)
    if callable(all_orders_fn):
        try:
            fetched = await all_orders_fn(account_id, key.symbol, limit=RECENT_ORDERS_LIMIT)
        except Exception as exc:  # noqa: BLE001 - fail closed to manual
            log.warning(
                "all_orders liquidation check failed account_id=%s symbol=%s: %s",
                safe_fragment(account_id),
                safe_fragment(key.symbol),
                error_category(exc),
            )
            return None
        if not isinstance(fetched, list):
            return None
        orders = fetched
    else:
        user_trades_fn = getattr(client, "user_trades", None)
        query_order_fn = getattr(client, "query_order", None)
        if not callable(user_trades_fn):
            return None
        try:
            trades_list = await user_trades_fn(account_id, key.symbol, limit=RECENT_ORDERS_LIMIT)
        except Exception as exc:  # noqa: BLE001 - fail closed to manual
            log.warning(
                "user_trades liquidation check failed account_id=%s symbol=%s: %s",
                safe_fragment(account_id),
                safe_fragment(key.symbol),
                error_category(exc),
            )
            return None
        if not isinstance(trades_list, list):
            return None
        seen_oids: set[int] = set()
        for fill in trades_list:
            if _is_liquidation_or_adl_order(fill):
                orders.append(fill)
                continue
            oid = _field(fill, "order_id", "orderId")
            if oid is None or not callable(query_order_fn):
                continue
            try:
                oid_int = int(oid)
            except (TypeError, ValueError):
                continue
            if oid_int <= 0 or oid_int in seen_oids:
                continue
            seen_oids.add(oid_int)
            try:
                order = await query_order_fn(account_id, key.symbol, order_id=oid_int)
            except Exception as exc:  # noqa: BLE001 - fail closed
                log.warning(
                    "query_order liquidation check failed account_id=%s symbol=%s: %s",
                    safe_fragment(account_id),
                    safe_fragment(key.symbol),
                    error_category(exc),
                )
                return None
            if order is not None:
                orders.append(order)

    min_order_id = 0
    if open_coids:
        for candidate in orders:
            coid = str(_field(candidate, "client_order_id", "clientOrderId") or "")
            if coid in open_coids:
                raw_oid = _field(candidate, "order_id", "orderId")
                try:
                    oid_int = int(raw_oid) if raw_oid is not None else 0
                except (TypeError, ValueError):
                    oid_int = 0
                if oid_int > min_order_id:
                    min_order_id = oid_int

    for order in orders:
        if _order_matches_leg_close(
            order,
            key,
            closing_side=closing_side,
            min_order_id=min_order_id,
            min_epoch_ms=min_epoch_ms,
            ack_evidence=ack_evidence,
        ):
            return order
    return None


async def classify_external_close_cause(
    account_id: str,
    key: PositionKey,
    *,
    basis: SyncBasisRepo | None,
    trades: CopyTradeRepo,
    links: OrderLinkRepo,
    client_lookup: Callable[[str], Any],
    active_trade_cache: dict[PositionKey, int | None] | None = None,
    previous_qty: Decimal | None = None,
) -> ExternalCloseClassification:
    """Classify an external follower close as OWN_PROTECTIVE_OR_LIQ_CLOSE or MANUAL.

    Checks (a) durable ``own_protective_filled`` provenance, (b) linked
    ``PLACE_STOP`` / ``PLACE_TP`` orders with ``status == 'FILLED'`` placed
    after any operator re-entry watermark, and (c) recent exchange liquidation
    or ADL orders for this leg during the active episode. Fails closed to
    ``MANUAL_EXTERNAL_CLOSE`` whenever provenance cannot be proven.
    """
    trade_id, trade = await _active_trade(trades, key, active_trade_cache)
    if trade_id is None:
        return ExternalCloseClassification(
            category=ExternalCloseCategory.MANUAL_EXTERNAL_CLOSE,
            cause=ExternalCloseCause.MANUAL,
            trade_id=None,
        )

    obs = (
        await basis.episode_observation(account_id, key.symbol, key.pos_side.value, trade_id)
        if basis is not None
        else None
    )
    if obs is not None and bool(_row_field(obs, "own_protective_filled", 0)):
        raw_cause = str(_row_field(obs, "own_protective_cause") or ExternalCloseCause.SL.value)
        try:
            stored_cause = ExternalCloseCause(raw_cause.upper())
        except ValueError:
            stored_cause = ExternalCloseCause.SL
        return ExternalCloseClassification(
            category=ExternalCloseCategory.OWN_PROTECTIVE_OR_LIQ_CLOSE,
            cause=stored_cause,
            trade_id=trade_id,
            evidence_order_id=(
                None
                if _row_field(obs, "own_protective_evidence") is None
                else str(_row_field(obs, "own_protective_evidence"))
            ),
        )

    link_floor_id = int(_row_field(obs, "reentry_link_floor_id", 0) or 0)
    ack_evidence = _parse_ack_evidence(_row_field(obs, "reentry_ack_evidence"))

    rows = await links.by_trade(trade_id)
    protective_links = [
        r
        for r in rows
        if _row_field(r, "account_id") == account_id
        and _row_field(r, "kind") in ("PLACE_STOP", "PLACE_TP")
        and int(_row_field(r, "id", link_floor_id + 1) or (link_floor_id + 1)) > link_floor_id
    ]
    client = client_lookup(account_id)
    if client is None:
        return ExternalCloseClassification(
            category=ExternalCloseCategory.MANUAL_EXTERNAL_CLOSE,
            cause=ExternalCloseCause.MANUAL,
            trade_id=trade_id,
        )

    for row in protective_links:
        coid = str(_row_field(row, "follower_client_order_id") or "")
        if not coid or coid in ack_evidence or f"coid:{coid}" in ack_evidence:
            continue
        try:
            order = await client.query_order(account_id, key.symbol, orig_client_order_id=coid)
        except Exception as exc:  # noqa: BLE001 - defensive
            log.warning(
                "protective query failed for %s: %s",
                safe_fragment(coid),
                error_category(exc),
            )
            continue
        if order is not None and str(_field(order, "status") or "").upper() == "FILLED":
            cause = (
                ExternalCloseCause.TP
                if _row_field(row, "kind") == "PLACE_TP"
                else ExternalCloseCause.SL
            )
            if basis is not None:
                await basis.mark_own_protective_filled(
                    account_id,
                    key.symbol,
                    key.pos_side.value,
                    trade_id,
                    cause=cause.value,
                    evidence=coid,
                )
            return ExternalCloseClassification(
                category=ExternalCloseCategory.OWN_PROTECTIVE_OR_LIQ_CLOSE,
                cause=cause,
                trade_id=trade_id,
                evidence_order_id=coid,
            )

    liq_order = await _find_liquidation_or_adl_order(
        client,
        account_id,
        key,
        trade=trade,
        link_rows=rows,
        link_floor_id=link_floor_id,
        ack_evidence=ack_evidence,
        previous_qty=previous_qty,
    )
    if liq_order is not None:
        evidence = _order_evidence_id(liq_order)
        if basis is not None:
            await basis.mark_own_protective_filled(
                account_id,
                key.symbol,
                key.pos_side.value,
                trade_id,
                cause=ExternalCloseCause.LIQUIDATION.value,
                evidence=evidence,
            )
        log.info(
            "exchange liquidation/ADL close latched account_id=%s symbol=%s side=%s"
            " trade_id=%s evidence=%s",
            safe_fragment(account_id),
            safe_fragment(key.symbol),
            key.pos_side.value,
            trade_id,
            safe_fragment(evidence),
        )
        return ExternalCloseClassification(
            category=ExternalCloseCategory.OWN_PROTECTIVE_OR_LIQ_CLOSE,
            cause=ExternalCloseCause.LIQUIDATION,
            trade_id=trade_id,
            evidence_order_id=evidence,
        )

    return ExternalCloseClassification(
        category=ExternalCloseCategory.MANUAL_EXTERNAL_CLOSE,
        cause=ExternalCloseCause.MANUAL,
        trade_id=trade_id,
    )


async def ended_by_own_protective(
    account_id: str,
    key: PositionKey,
    *,
    basis: SyncBasisRepo | None,
    trades: CopyTradeRepo,
    links: OrderLinkRepo,
    client_lookup: Callable[[str], Any],
    active_trade_cache: dict[PositionKey, int | None] | None = None,
) -> bool:
    """True when own SL/TP or exchange liquidation/ADL already closed the active episode."""
    classification = await classify_external_close_cause(
        account_id,
        key,
        basis=basis,
        trades=trades,
        links=links,
        client_lookup=client_lookup,
        active_trade_cache=active_trade_cache,
    )
    return classification.category is ExternalCloseCategory.OWN_PROTECTIVE_OR_LIQ_CLOSE


async def own_protective_filled(
    account_id: str,
    key: PositionKey,
    *,
    basis: SyncBasisRepo | None,
    trades: CopyTradeRepo,
    active_trade_cache: dict[PositionKey, int | None] | None = None,
) -> bool:
    if basis is None:
        return False
    trade_id = await _active_trade_id(trades, key, active_trade_cache)
    return trade_id is not None and await basis.is_own_protective_filled(
        account_id, key.symbol, key.pos_side.value, trade_id
    )


async def external_close_block_reason(
    account_id: str,
    key: PositionKey,
    *,
    basis: SyncBasisRepo | None,
    trades: CopyTradeRepo,
    active_trade_cache: dict[PositionKey, int | None] | None = None,
) -> str | None:
    if basis is None:
        return None
    trade_id = await _active_trade_id(trades, key, active_trade_cache)
    if trade_id is None:
        return None
    return await basis.external_close_block_reason(
        account_id,
        key.symbol,
        key.pos_side.value,
        trade_id,
    )


async def observe_external_follower_closes(
    account_id: str,
    master: MasterState,
    actual: AccountState,
    *,
    whitelist: set[str],
    basis: SyncBasisRepo | None,
    trades: CopyTradeRepo,
    commands: CommandRepo,
    links: OrderLinkRepo,
    client_lookup: Callable[[str], Any],
    active_trade_cache: dict[PositionKey, int | None] | None = None,
    allow_dynamic_symbols: bool = False,
    filters_by_symbol: dict[str, Any] | None = None,
) -> None:
    """Latch a proven external non-zero -> flat follower transition."""
    if basis is None:
        return
    dynamic = allow_dynamic_symbols or "*" in whitelist
    for key, master_pos in master.positions.items():
        if master_pos.qty == 0:
            continue
        if dynamic:
            if filters_by_symbol is not None and key.symbol not in filters_by_symbol:
                continue
        elif key.symbol not in whitelist:
            continue
        trade_id = await _active_trade_id(trades, key, active_trade_cache)
        if trade_id is None:
            continue
        position = actual.positions.get(key)
        qty = position.qty if position is not None else Decimal(0)
        close_row = await commands.latest_confirmed_market_close_for_leg(
            account_id,
            trade_id,
            key.symbol,
            key.pos_side.value,
        )
        close_key = str(close_row["command_key"]) if close_row is not None else None
        previous = await basis.episode_observation(
            account_id,
            key.symbol,
            key.pos_side.value,
            trade_id,
        )
        if previous is not None:
            previous_qty = Decimal(str(previous["last_observed_qty"]))
            already_blocked = bool(previous["external_close_blocked"])
            transitioned_flat = previous_qty != 0 and qty == 0
            close_cursor_advanced = (
                close_key is not None and close_key != previous["last_engine_close_key"]
            )
            engine_close_proves_flat = close_cursor_advanced and close_covers_qty(
                close_row, previous_qty
            )
            if transitioned_flat and not already_blocked and not engine_close_proves_flat:
                classification = await classify_external_close_cause(
                    account_id,
                    key,
                    basis=basis,
                    trades=trades,
                    links=links,
                    client_lookup=client_lookup,
                    active_trade_cache=active_trade_cache,
                    previous_qty=previous_qty,
                )
                if classification.category is ExternalCloseCategory.MANUAL_EXTERNAL_CLOSE:
                    await basis.mark_external_close(
                        account_id,
                        key.symbol,
                        key.pos_side.value,
                        trade_id,
                    )
                    log.info(
                        "external follower close latched account_id=%s symbol=%s side=%s"
                        " trade_id=%s",
                        safe_fragment(account_id),
                        safe_fragment(key.symbol),
                        key.pos_side.value,
                        trade_id,
                    )
        if (
            previous is None
            or Decimal(str(previous["last_observed_qty"])) != qty
            or previous["last_engine_close_key"] != close_key
        ):
            await basis.observe_episode_qty(
                account_id,
                key.symbol,
                key.pos_side.value,
                trade_id,
                qty,
                close_key,
            )


__all__ = [
    "ExternalCloseCategory",
    "ExternalCloseCause",
    "ExternalCloseClassification",
    "classify_external_close_cause",
    "close_covers_qty",
    "ended_by_own_protective",
    "external_close_block_reason",
    "observe_external_follower_closes",
    "own_protective_filled",
]
