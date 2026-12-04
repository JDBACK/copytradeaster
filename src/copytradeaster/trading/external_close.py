"""Episode-bound external close latch and own-protective/liquidation provenance guards."""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.domain.coercion import decimal_or_none
from copytradeaster.domain.models import AccountState, PositionKey
from copytradeaster.logging_utils import error_category, get_logger, safe_fragment
from copytradeaster.master.projector import MasterState
from copytradeaster.storage import repositories as sr
from copytradeaster.trading.external_close_provenance import (
    EPISODE_TIME_SKEW_MS as EPISODE_TIME_SKEW_MS,
)
from copytradeaster.trading.external_close_provenance import (
    LIQUIDATION_CLIENT_ORDER_PREFIXES as LIQUIDATION_CLIENT_ORDER_PREFIXES,
)
from copytradeaster.trading.external_close_provenance import (
    ExternalCloseCategory,
    ExternalCloseCause,
    ExternalCloseClassification,
    field_of,
    find_liquidation_or_adl_order,
    order_evidence_id,
    parse_ack_evidence,
    row_field,
)

log = get_logger(__name__)
type _Cache = dict[PositionKey, int | None] | None


def close_covers_qty(close_row: Any, previous_qty: Decimal) -> bool:
    """Return True when a confirmed close covers the full prior leg quantity."""
    if close_row is None:
        return False
    try:
        close_qty = Decimal(str(close_row["executed_qty"]))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return False
    return close_qty.is_finite() and close_qty >= abs(previous_qty) > 0


async def _active_trade(
    trades: sr.CopyTradeRepo, key: PositionKey, cache: _Cache = None
) -> tuple[int | None, Any | None]:
    trade = await trades.active_trade(key.symbol, key.pos_side.value)
    tid = int(trade["trade_id"]) if trade is not None else None
    if cache is not None:
        cache[key] = tid
    return tid, trade


async def _active_trade_id(
    trades: sr.CopyTradeRepo, key: PositionKey, cache: _Cache = None
) -> int | None:
    if cache is not None and key in cache:
        return cache[key]
    tid, _ = await _active_trade(trades, key, cache)
    return tid


async def classify_external_close_cause(
    account_id: str,
    key: PositionKey,
    *,
    basis: sr.SyncBasisRepo | None,
    trades: sr.CopyTradeRepo,
    links: sr.OrderLinkRepo,
    client_lookup: Callable[[str], Any],
    active_trade_cache: _Cache = None,
    previous_qty: Decimal | None = None,
    engine_close_qty: Decimal = Decimal(0),
    engine_close_coids: set[str] | frozenset[str] = frozenset(),
) -> ExternalCloseClassification:
    """Classify an external close as OWN_PROTECTIVE_OR_LIQ_CLOSE or fail-closed MANUAL."""
    tid, trade = await _active_trade(trades, key, active_trade_cache)
    manual = ExternalCloseClassification(
        ExternalCloseCategory.MANUAL_EXTERNAL_CLOSE, ExternalCloseCause.MANUAL, tid
    )
    if tid is None:
        return manual
    sym, ps = key.symbol, key.pos_side.value
    obs = await basis.episode_observation(account_id, sym, ps, tid) if basis is not None else None
    if obs is not None and bool(row_field(obs, "own_protective_filled", 0)):
        raw_cause = str(row_field(obs, "own_protective_cause") or ExternalCloseCause.SL.value)
        try:
            stored_cause = ExternalCloseCause(raw_cause.upper())
        except ValueError:
            stored_cause = ExternalCloseCause.SL
        raw_ev = row_field(obs, "own_protective_evidence")
        return ExternalCloseClassification(
            ExternalCloseCategory.OWN_PROTECTIVE_OR_LIQ_CLOSE,
            stored_cause,
            tid,
            None if raw_ev is None else str(raw_ev),
        )
    link_floor_id = int(row_field(obs, "reentry_link_floor_id", 0) or 0)
    ack_ev = parse_ack_evidence(row_field(obs, "reentry_ack_evidence"))
    rows = await links.by_trade(tid)
    prot_links = [
        r
        for r in rows
        if row_field(r, "account_id") == account_id
        and row_field(r, "kind") in ("PLACE_STOP", "PLACE_TP")
        and int(row_field(r, "id", link_floor_id + 1) or (link_floor_id + 1)) > link_floor_id
    ]
    if (client := client_lookup(account_id)) is None:
        return manual
    for row in prot_links:
        coid = str(row_field(row, "follower_client_order_id") or "")
        if not coid or coid in ack_ev or f"coid:{coid}" in ack_ev:
            continue
        try:
            order = await client.query_order(account_id, sym, orig_client_order_id=coid)
        except Exception as exc:
            log.warning("protective query failed %s: %s", safe_fragment(coid), error_category(exc))
            continue
        if order is not None and str(field_of(order, "status") or "").upper() == "FILLED":
            cause = (
                ExternalCloseCause.TP
                if row_field(row, "kind") == "PLACE_TP"
                else ExternalCloseCause.SL
            )
            if basis is not None:
                await basis.mark_own_protective_filled(
                    account_id, sym, ps, tid, cause=cause.value, evidence=coid
                )
            return ExternalCloseClassification(
                ExternalCloseCategory.OWN_PROTECTIVE_OR_LIQ_CLOSE, cause, tid, coid
            )
    liq = await find_liquidation_or_adl_order(
        client,
        account_id,
        key,
        trade=trade,
        link_rows=rows,
        link_floor_id=link_floor_id,
        ack_evidence=ack_ev,
        previous_qty=previous_qty,
        engine_close_qty=engine_close_qty,
        engine_close_coids=engine_close_coids,
    )
    if liq is not None:
        ev = order_evidence_id(liq)
        if basis is not None:
            await basis.mark_own_protective_filled(
                account_id, sym, ps, tid, cause=ExternalCloseCause.LIQUIDATION.value, evidence=ev
            )
        log.info(
            "exchange liquidation/ADL close latched %s %s %s trade_id=%s evidence=%s",
            safe_fragment(account_id),
            safe_fragment(sym),
            ps,
            tid,
            safe_fragment(ev),
        )
        return ExternalCloseClassification(
            ExternalCloseCategory.OWN_PROTECTIVE_OR_LIQ_CLOSE,
            ExternalCloseCause.LIQUIDATION,
            tid,
            ev,
        )
    return manual


async def ended_by_own_protective(
    account_id: str,
    key: PositionKey,
    *,
    basis: sr.SyncBasisRepo | None,
    trades: sr.CopyTradeRepo,
    links: sr.OrderLinkRepo,
    client_lookup: Callable[[str], Any],
    active_trade_cache: _Cache = None,
) -> bool:
    """True when own SL/TP or exchange liquidation/ADL already closed the active episode."""
    res = await classify_external_close_cause(
        account_id,
        key,
        basis=basis,
        trades=trades,
        links=links,
        client_lookup=client_lookup,
        active_trade_cache=active_trade_cache,
    )
    return res.category is ExternalCloseCategory.OWN_PROTECTIVE_OR_LIQ_CLOSE


async def own_protective_filled(
    account_id: str,
    key: PositionKey,
    *,
    basis: sr.SyncBasisRepo | None,
    trades: sr.CopyTradeRepo,
    active_trade_cache: _Cache = None,
) -> bool:
    if basis is None or (tid := await _active_trade_id(trades, key, active_trade_cache)) is None:
        return False
    return await basis.is_own_protective_filled(account_id, key.symbol, key.pos_side.value, tid)


async def external_close_block_reason(
    account_id: str,
    key: PositionKey,
    *,
    basis: sr.SyncBasisRepo | None,
    trades: sr.CopyTradeRepo,
    active_trade_cache: _Cache = None,
) -> str | None:
    if basis is None or (tid := await _active_trade_id(trades, key, active_trade_cache)) is None:
        return None
    return await basis.external_close_block_reason(account_id, key.symbol, key.pos_side.value, tid)


async def _recent_close_coverage(
    commands: sr.CommandRepo,
    account_id: str,
    tid: int,
    sym: str,
    ps: str,
    prev_close_key: Any,
    close_row: Any,
) -> tuple[Decimal, set[str]]:
    qty, coids = Decimal(0), set()
    if callable(since_fn := getattr(commands, "confirmed_market_closes_since_for_leg", None)):
        rows = await since_fn(
            account_id,
            tid,
            sym,
            ps,
            after_command_key=None if prev_close_key is None else str(prev_close_key),
        )
    else:
        rows = [close_row] if close_row is not None else []
    for r in rows:
        if (q := decimal_or_none(row_field(r, "executed_qty"))) is not None and q > 0:
            qty += q
        if coid := str(row_field(r, "client_order_id") or "").strip():
            coids.add(coid)
    return qty, coids


async def _immediate_post_open_qty(
    commands: sr.CommandRepo,
    links: sr.OrderLinkRepo,
    account_id: str,
    tid: int,
    sym: str,
    ps: str,
    close_row: Any,
    prev: Any,
) -> Decimal | None:
    if not callable(open_fn := getattr(commands, "latest_confirmed_market_open_for_leg", None)):
        return None
    if (open_row := await open_fn(account_id, tid, sym, ps)) is None:
        return None
    open_qty = decimal_or_none(row_field(open_row, "executed_qty"))
    if open_qty is None or open_qty <= 0:
        try:
            payload = json.loads(str(row_field(open_row, "payload") or "{}"))
        except (TypeError, ValueError):
            payload = {}
        open_qty = decimal_or_none(payload.get("quantity"))
    if open_qty is None or open_qty <= 0:
        return None
    o_rid = int(row_field(open_row, "cmd_rowid", 0) or 0)
    c_rid = int(row_field(close_row, "cmd_rowid", 0) or 0)
    if close_row is not None and not (o_rid > 0 and c_rid < o_rid):
        return None
    floor_id = int(row_field(prev, "reentry_link_floor_id", 0) or 0)
    if floor_id > 0:
        ocoid = str(row_field(open_row, "client_order_id") or "")
        if not any(
            row_field(r, "account_id") == account_id
            and row_field(r, "kind") == "MARKET_OPEN"
            and int(row_field(r, "id", 0) or 0) > floor_id
            and (not ocoid or str(row_field(r, "follower_client_order_id") or "") == ocoid)
            for r in await links.by_trade(tid)
        ):
            return None
    return open_qty


async def observe_external_follower_closes(
    account_id: str,
    master: MasterState,
    actual: AccountState,
    *,
    whitelist: set[str],
    basis: sr.SyncBasisRepo | None,
    trades: sr.CopyTradeRepo,
    commands: sr.CommandRepo,
    links: sr.OrderLinkRepo,
    client_lookup: Callable[[str], Any],
    active_trade_cache: _Cache = None,
    allow_dynamic_symbols: bool = False,
    filters_by_symbol: dict[str, Any] | None = None,
) -> None:
    """Latch a proven external non-zero to flat follower transition."""
    if basis is None:
        return
    dynamic = allow_dynamic_symbols or "*" in whitelist
    for key, mpos in master.positions.items():
        if mpos.qty == 0:
            continue
        if dynamic:
            if filters_by_symbol is not None and key.symbol not in filters_by_symbol:
                continue
        elif key.symbol not in whitelist:
            continue
        if (tid := await _active_trade_id(trades, key, active_trade_cache)) is None:
            continue
        sym, ps = key.symbol, key.pos_side.value
        qty = pos.qty if (pos := actual.positions.get(key)) is not None else Decimal(0)
        close_row = await commands.latest_confirmed_market_close_for_leg(account_id, tid, sym, ps)
        close_key = str(close_row["command_key"]) if close_row is not None else None
        prev = await basis.episode_observation(account_id, sym, ps, tid)
        already_blocked = prev is not None and bool(prev["external_close_blocked"])
        already_own = prev is not None and bool(prev["own_protective_filled"])
        prev_qty, transitioned_flat, proved = Decimal(0), False, False
        close_qty, close_coids = Decimal(0), set()
        if prev is not None:
            prev_qty = Decimal(str(prev["last_observed_qty"]))
            transitioned_flat = prev_qty != 0 and qty == 0
            if close_key is not None and close_key != prev["last_engine_close_key"]:
                close_qty, close_coids = await _recent_close_coverage(
                    commands, account_id, tid, sym, ps, prev["last_engine_close_key"], close_row
                )
                proved = close_covers_qty(close_row, prev_qty) or (close_qty >= abs(prev_qty) > 0)
        imm_flat = False
        if (
            qty == 0
            and not transitioned_flat
            and not already_blocked
            and not already_own
            and not await basis.is_zero_target(account_id, sym, ps)
            and (
                oq := await _immediate_post_open_qty(
                    commands, links, account_id, tid, sym, ps, close_row, prev
                )
            )
            is not None
        ):
            imm_flat, prev_qty = True, oq
        if (transitioned_flat and not already_blocked and not proved) or imm_flat:
            if prev is None:
                await basis.observe_episode_qty(account_id, sym, ps, tid, qty, close_key)
            res = await classify_external_close_cause(
                account_id,
                key,
                basis=basis,
                trades=trades,
                links=links,
                client_lookup=client_lookup,
                active_trade_cache=active_trade_cache,
                previous_qty=prev_qty,
                engine_close_qty=close_qty if transitioned_flat else Decimal(0),
                engine_close_coids=close_coids if transitioned_flat else frozenset(),
            )
            if res.category is ExternalCloseCategory.MANUAL_EXTERNAL_CLOSE:
                await basis.mark_external_close(account_id, sym, ps, tid)
                log.info(
                    "external close latched %s %s %s trade_id=%s",
                    safe_fragment(account_id),
                    safe_fragment(sym),
                    ps,
                    tid,
                )
        if (
            prev is None
            or Decimal(str(prev["last_observed_qty"])) != qty
            or (prev["last_engine_close_key"] != close_key)
        ):
            await basis.observe_episode_qty(account_id, sym, ps, tid, qty, close_key)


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
