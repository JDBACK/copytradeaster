"""Episode-bound external close latch and own-protective-fill provenance guards."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.domain.models import AccountState, PositionKey
from copytradeaster.logging_utils import error_category, get_logger, safe_fragment
from copytradeaster.master.projector import MasterState
from copytradeaster.storage import repositories as sr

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


async def _active_trade_id(
    trades: sr.CopyTradeRepo, key: PositionKey, cache: _Cache = None
) -> int | None:
    if cache is not None and key in cache:
        return cache[key]
    row = await trades.active_trade(key.symbol, key.pos_side.value)
    tid = int(row["trade_id"]) if row is not None else None
    if cache is not None:
        cache[key] = tid
    return tid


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
    """True when a protective stop or take-profit of the active episode already FILLED."""
    if (tid := await _active_trade_id(trades, key, active_trade_cache)) is None:
        return False
    aid, sym, ps = account_id, key.symbol, key.pos_side.value
    if basis is not None and await basis.is_own_protective_filled(aid, sym, ps, tid):
        return True
    rows = await links.by_trade(tid)
    prot = [r for r in rows if r["account_id"] == aid and r["kind"] in ("PLACE_STOP", "PLACE_TP")]
    if not prot or (client := client_lookup(aid)) is None:
        return False
    for row in prot:
        coid = str(row["follower_client_order_id"])
        try:
            order = await client.query_order(aid, sym, orig_client_order_id=coid)
        except Exception as exc:
            log.warning("protective query failed %s: %s", safe_fragment(coid), error_category(exc))
            continue
        if order is not None and order.status == "FILLED":
            if basis is not None:
                await basis.mark_own_protective_filled(aid, sym, ps, tid)
            return True
    return False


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
) -> None:
    """Latch a proven external non-zero to flat follower transition."""
    if basis is None:
        return
    pkw = dict(basis=basis, trades=trades, links=links, client_lookup=client_lookup)
    pkw["active_trade_cache"] = active_trade_cache
    for key, mpos in master.positions.items():
        if key.symbol not in whitelist or mpos.qty == 0:
            continue
        if (tid := await _active_trade_id(trades, key, active_trade_cache)) is None:
            continue
        sym, ps = key.symbol, key.pos_side.value
        qty = pos.qty if (pos := actual.positions.get(key)) is not None else Decimal(0)
        close_row = await commands.latest_confirmed_market_close_for_leg(account_id, tid, sym, ps)
        close_key = str(close_row["command_key"]) if close_row is not None else None
        prev = await basis.episode_observation(account_id, sym, ps, tid)
        prev_qty = Decimal(str(prev["last_observed_qty"])) if prev is not None else None
        if prev is not None and prev_qty is not None:
            new_close = close_key is not None and close_key != prev["last_engine_close_key"]
            proved = new_close and close_covers_qty(close_row, prev_qty)
            flat_drop = prev_qty != 0 and qty == 0 and not bool(prev["external_close_blocked"])
            if (
                flat_drop
                and not proved
                and not await ended_by_own_protective(account_id, key, **pkw)
            ):
                await basis.mark_external_close(account_id, sym, ps, tid)
                sa, ss = safe_fragment(account_id), safe_fragment(sym)
                log.info("external close latched %s %s %s trade_id=%s", sa, ss, ps, tid)
        if prev is None or prev_qty != qty or prev["last_engine_close_key"] != close_key:
            await basis.observe_episode_qty(account_id, sym, ps, tid, qty, close_key)
