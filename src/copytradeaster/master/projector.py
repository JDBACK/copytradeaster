"""Master projector: raw WS payloads and REST snapshots to normalized MasterState and deltas."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from decimal import Decimal

from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.domain import models as dm
from copytradeaster.logging_utils import get_logger
from copytradeaster.master import events as _ev
from copytradeaster.storage import repositories as sr

log = get_logger(__name__)
symbols_for_raw = _ev.symbols_for_raw
_BOUNDARY_SENSITIVE = frozenset({"ORDER_TRADE_UPDATE", "ACCOUNT_CONFIG_UPDATE"})
_CLOSING_SIDES = frozenset({(dm.PosSide.LONG, dm.Side.SELL), (dm.PosSide.SHORT, dm.Side.BUY)})


def as_protective(o) -> dm.ProtectiveOrder:
    head = (str(o.client_order_id), int(o.order_id), str(o.type), o.side, o.stop_price)
    tail = (bool(o.reduce_only), bool(o.close_position), str(o.working_type), o.orig_qty)
    return dm.ProtectiveOrder(*head, *tail)


def _pick_protective(orders: list, *order_types: str) -> dm.ProtectiveOrder | None:
    # Aster HEDGE protective orders can omit reduceOnly/closePosition and rely on side+positionSide.
    for ot in order_types:
        cands = [
            o
            for o in orders
            if o.type == ot
            and (o.reduce_only or o.close_position or (o.position_side, o.side) in _CLOSING_SIDES)
        ]
        if cands:
            return as_protective(max(cands, key=lambda x: x.update_time))
    return None


@dataclass(slots=True)
class MasterState:
    """Normalized master account snapshot with REST generation fence."""

    available_usdt: Decimal = Decimal(0)
    positions: dict[dm.PositionKey, dm.PositionState] = field(default_factory=dict)
    event_time: int = 0
    generation: int = 0
    equity_usdt: Decimal | None = None
    is_scrolled: bool = False
    visible_keys: frozenset[dm.PositionKey] | None = None
    stream_is_live: bool = True
    open_episode_keys: frozenset[dm.PositionKey] | None = None

    def snapshot_copy(self) -> MasterState:
        """Return an isolated copy safe to read after ``_state_lock`` releases."""
        pos = {k: replace(p) for k, p in self.positions.items()}
        return MasterState(
            self.available_usdt,
            pos,
            self.event_time,
            self.generation,
            self.equity_usdt,
            self.is_scrolled,
            self.visible_keys,
            self.stream_is_live,
            self.open_episode_keys,
        )


@dataclass(slots=True)
class MasterDelta:
    changed_symbols: frozenset[str]
    state: MasterState


class MasterProjector:
    """Projects deduplicated Aster master WS events and REST rebuilds into MasterState."""

    def __init__(
        self,
        events: sr.MasterEventRepo,
        trades: sr.CopyTradeRepo,
        links: sr.OrderLinkRepo,
        settings: sr.SettingsRepo,
        on_delta: Callable[[MasterDelta], Awaitable[None]],
        on_critical: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._events, self._trades, self._links, self._settings = events, trades, links, settings
        self._on_delta, self._on_critical = on_delta, on_critical
        self.state = MasterState()
        self._last_event_time: int | None = None
        self._generation = self._authoritative_cutoff_ms = 0
        self._dirty_symbols: set[str] = set()
        self._au_drift: dict[dm.PositionKey, Decimal] = {}
        self._state_lock = asyncio.Lock()
        self._last_emitted_state: MasterState | None = None

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def dirty_symbols(self) -> frozenset[str]:
        if "*" in self._dirty_symbols:
            return frozenset({"*"})
        return frozenset(self._dirty_symbols | {k.symbol for k in self._au_drift if k.symbol})

    def mark_dirty(self, *symbols: str) -> None:
        norm = {s for s in symbols if s} or {"*"}
        if "*" in norm:
            self._dirty_symbols = {"*"}
        elif "*" not in self._dirty_symbols:
            self._dirty_symbols.update(norm)

    async def apply_raw(self, raw: dict, *, generation: int | None = None) -> None:
        """Persist and apply one WS frame inside the current REST generation."""
        crit: str | None = None
        pending: MasterDelta | None = None
        async with self._state_lock:
            et, ts, key, payload = _ev.event_identity(raw)
            if (event_id := await self._events.append(et, ts, payload, key)) is None:
                log.debug("duplicate event dropped: %s", key)
                return
            if generation is not None and generation != self._generation:
                log.info(
                    "pre-boundary dropped: gen=%d cur=%d %s", generation, self._generation, key
                )
                await self._events.mark_processed(event_id)
                return
            if self._dirty_symbols:
                await self._events.mark_processed(event_id)
                crit = "dirty-master-event"
            elif (
                et in _BOUNDARY_SENSITIVE
                and self._authoritative_cutoff_ms > 0
                and ts <= self._authoritative_cutoff_ms
            ):
                self.mark_dirty(*symbols_for_raw(raw))
                await self._events.mark_processed(event_id)
                crit = "stale-event-after-snapshot"
                log.warning(
                    "delayed event dropped: E=%d cutoff=%d %s",
                    ts,
                    self._authoritative_cutoff_ms,
                    key,
                )
            else:
                is_tr = et == "ORDER_TRADE_UPDATE" and str(raw.get("o", {}).get("x", "")) == "TRADE"
                if self._last_event_time is not None and ts < self._last_event_time and not is_tr:
                    log.debug("out-of-order event ignored: E=%s < %s", ts, self._last_event_time)
                    await self._events.mark_processed(event_id)
                    return
                if not is_tr or self._last_event_time is None or ts > self._last_event_time:
                    self._last_event_time = max(ts, self._last_event_time or 0)
                self.state.event_time = int(time.time() * 1000)
                emit: frozenset[str] = frozenset()
                if (handler := _ev.EVENT_HANDLERS.get(et)) is not None:
                    emit, crit = await handler(self, raw, event_id)
                await self._events.mark_processed(event_id)
                if emit:
                    snap = self._last_emitted_state = self.state.snapshot_copy()
                    pending = MasterDelta(emit, snap)

        if pending is not None:
            await self._on_delta(pending)
        if crit is not None and self._on_critical is not None:
            await self._on_critical(crit)

    async def rebuild_full(self, client: AsterClient, account_id: str) -> MasterState:
        """Authoritative REST snapshot of balance, positions, protective orders, and episodes."""
        async with self._state_lock:
            generation = self._generation + 1
            self.mark_dirty("*")
            balances = await client.balance(account_id)
            available, equity, has_total_mb = Decimal(0), Decimal(0), False
            for b in balances:
                if b.asset == "USDT":
                    available = b.available_balance
                    total_mb = getattr(b, "total_margin_balance", None)
                    if total_mb is not None:
                        equity, has_total_mb = Decimal(str(total_mb)), True
                    else:
                        equity = getattr(b, "balance", available) + getattr(
                            b, "cross_un_pnl", Decimal(0)
                        )
                    break
            rows = await client.position_risk(account_id)
            open_orders: dict[str, list] = {}
            for sym in sorted({str(p.symbol) for p in rows if p.position_amt != 0}):
                for dto in await client.open_orders(account_id, symbol=sym):
                    open_orders.setdefault(str(dto.symbol), []).append(dto)
            positions: dict[dm.PositionKey, dm.PositionState] = {}
            held_keys: set[dm.PositionKey] = set()
            for p in rows:
                key = dm.PositionKey(str(p.symbol), p.position_side)
                same = [
                    o
                    for o in open_orders.get(key.symbol, [])
                    if o.position_side in (dm.PosSide.BOTH, key.pos_side)
                ]
                stop = _pick_protective(same, "STOP_MARKET", "STOP")
                tp = _pick_protective(same, "TAKE_PROFIT_MARKET", "TAKE_PROFIT")
                if p.position_amt == 0 and key.pos_side == dm.PosSide.BOTH and not (stop or tp):
                    continue
                if p.position_amt != 0:
                    held_keys.add(key)
                upnl = getattr(p, "un_realized_profit", Decimal(0))
                margin = dm.normalize_margin_type(getattr(p, "margin_type", None))
                iso = getattr(p, "isolated_margin", None)
                iso_wallet = getattr(p, "isolated_wallet", None)
                nums = (
                    p.position_amt,
                    p.entry_price,
                    int(p.leverage),
                    p.mark_price,
                    p.liquidation_price,
                )
                positions[key] = dm.PositionState(
                    key,
                    *nums,
                    stop,
                    tp,
                    unrealized_profit=upnl,
                    margin_type=margin,
                    isolated_margin=iso,
                    isolated_wallet=iso_wallet,
                )
            # Aster E timestamps use server time; local clock drift makes local cutoffs unsafe.
            completed_ms = await client.server_time()
            if not has_total_mb:
                equity += sum(
                    (
                        pos.unrealized_profit
                        for pos in positions.values()
                        if pos.qty != 0 and pos.margin_type == "ISOLATED"
                    ),
                    Decimal(0),
                )
            snapshot = MasterState(
                available, positions, completed_ms, generation, equity_usdt=equity
            )
            await self._sync_episodes_from_snapshot(held_keys, state=snapshot)
            self.state, self._generation = snapshot, generation
            self._authoritative_cutoff_ms = self._last_event_time = completed_ms
            self._dirty_symbols.clear()
            self._au_drift.clear()
            return self.state

    async def refresh_mark_prices(
        self,
        client: AsterClient,
        account_id: str,
        symbols: frozenset[str] | set[str],
        *,
        target_state: MasterState | None = None,
    ) -> None:
        """Refresh mark prices, leverage, and margin mode for symbols entering risk decisions."""
        fetched: list = []
        for sym in {s for s in symbols if s and s != "*"}:
            fetched.extend(await client.position_risk(account_id, sym))

        def _apply(state: MasterState) -> None:
            refreshed = False
            for dto in fetched:
                key = dm.PositionKey(str(dto.symbol), dto.position_side)
                if (pos := state.positions.get(key)) is None:
                    continue
                if dto.mark_price > 0:
                    pos.mark_price, refreshed = dto.mark_price, True
                pos.leverage = int(dto.leverage)
                pos.margin_type = dm.normalize_margin_type(getattr(dto, "margin_type", None))
                pos.isolated_margin = getattr(dto, "isolated_margin", None)
                pos.isolated_wallet = getattr(dto, "isolated_wallet", None)
            if refreshed:
                state.event_time = int(time.time() * 1000)

        async with self._state_lock:
            if target_state is None or self.state.generation == target_state.generation:
                _apply(self.state)
            if target_state is not None:
                _apply(target_state)
            elif (
                (last := self._last_emitted_state) is not None
                and last is not self.state
                and last.generation == self.state.generation
            ):
                _apply(last)

    async def _sync_episodes_from_snapshot(
        self, held_keys: set[dm.PositionKey], *, state: MasterState | None = None
    ) -> None:
        snapshot = state or self.state
        seen = {(k.symbol, k.pos_side.value) for k in held_keys}
        for key in held_keys:
            pos = snapshot.positions.get(key)
            sign = 0 if pos is None or pos.qty == 0 else (1 if pos.qty > 0 else -1)
            active = await self._trades.active_trade(key.symbol, key.pos_side.value)
            if active is not None and sign != 0:
                tid, active_dir = int(active["trade_id"]), 0
                with suppress(KeyError, IndexError, TypeError, ValueError):
                    active_dir = int(active["direction"])
                if active_dir == 0:
                    await self._trades.set_direction(tid, sign)
                elif active_dir != sign:
                    await self._trades.close_trade(tid)
                    active = None
            if active is None:
                await self._trades.open_trade(key.symbol, key.pos_side.value, None, direction=sign)
        for row in await self._trades.all_open():
            if (str(row["symbol"]), str(row["pos_side"])) not in seen:
                await self._trades.close_trade(int(row["trade_id"]))
