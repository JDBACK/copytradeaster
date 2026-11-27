"""Episode-bound external close latch and own-protective-fill provenance guards.

An authoritative follower ``non-zero -> flat`` transition without a newer
confirmed engine close whose executed quantity covers the prior quantity or a
linked protective ``FILLED`` order latches an episode-bound block so manual
closes are never silently re-opened (and manual reopens in the same episode are
closed, not adopted).
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any

from copytradeaster.domain.models import AccountState, PositionKey
from copytradeaster.logging_utils import error_category, get_logger, safe_fragment
from copytradeaster.master.projector import MasterState
from copytradeaster.storage.repositories import (
    CommandRepo,
    CopyTradeRepo,
    OrderLinkRepo,
    SyncBasisRepo,
)

log = get_logger(__name__)


def close_covers_qty(close_row: Any, previous_qty: Decimal) -> bool:
    """A new partial-reduction cursor cannot explain a fully flat leg."""
    if close_row is None:
        return False
    try:
        close_qty = Decimal(str(close_row["executed_qty"]))
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return False
    return close_qty.is_finite() and close_qty >= abs(previous_qty) > 0


async def _active_trade_id(
    trades: CopyTradeRepo,
    key: PositionKey,
    cache: dict[PositionKey, int | None] | None = None,
) -> int | None:
    if cache is not None and key in cache:
        return cache[key]
    trade = await trades.active_trade(key.symbol, key.pos_side.value)
    trade_id = int(trade["trade_id"]) if trade is not None else None
    if cache is not None:
        cache[key] = trade_id
    return trade_id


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
    """True when a protective order (stop OR take-profit) of the active episode already FILLED."""
    trade_id = await _active_trade_id(trades, key, active_trade_cache)
    if trade_id is None:
        return False
    if basis is not None and await basis.is_own_protective_filled(
        account_id, key.symbol, key.pos_side.value, trade_id
    ):
        return True
    rows = await links.by_trade(trade_id)
    protective_links = [
        r for r in rows if r["account_id"] == account_id and r["kind"] in ("PLACE_STOP", "PLACE_TP")
    ]
    if not protective_links:
        return False
    client = client_lookup(account_id)
    if client is None:
        return False
    for row in protective_links:
        coid = str(row["follower_client_order_id"])
        try:
            order = await client.query_order(account_id, key.symbol, orig_client_order_id=coid)
        except Exception as exc:  # noqa: BLE001 - defensive
            log.warning(
                "protective query failed for %s: %s",
                safe_fragment(coid),
                error_category(exc),
            )
            continue
        if order is not None and order.status == "FILLED":
            if basis is not None:
                await basis.mark_own_protective_filled(
                    account_id, key.symbol, key.pos_side.value, trade_id
                )
            return True
    return False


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
            if (
                transitioned_flat
                and not already_blocked
                and not engine_close_proves_flat
                and not await ended_by_own_protective(
                    account_id,
                    key,
                    basis=basis,
                    trades=trades,
                    links=links,
                    client_lookup=client_lookup,
                    active_trade_cache=active_trade_cache,
                )
            ):
                await basis.mark_external_close(
                    account_id,
                    key.symbol,
                    key.pos_side.value,
                    trade_id,
                )
                log.info(
                    "external follower close latched account_id=%s symbol=%s side=%s trade_id=%s",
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
    "close_covers_qty",
    "ended_by_own_protective",
    "external_close_block_reason",
    "observe_external_follower_closes",
    "own_protective_filled",
]
