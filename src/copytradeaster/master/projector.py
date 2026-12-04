"""Master projector: raw WS payloads -> normalized MasterState + deltas.

Raw events are persisted first (dedup by UNIQUE dedup_key); duplicates and
out-of-order (E older than last processed) events are ignored. Trade episodes:
a copy_trade opens on 0->non-zero (or sign flip) position fill and closes when
the position returns to zero.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal

from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.domain.models import (
    PositionKey,
    PositionState,
    PosSide,
    ProtectiveOrder,
    Side,
    normalize_margin_type,
)
from copytradeaster.logging_utils import get_logger
from copytradeaster.storage.repositories import (
    CopyTradeRepo,
    MasterEventRepo,
    OrderLinkRepo,
    SettingsRepo,
)

log = get_logger(__name__)


@dataclass(slots=True)
class MasterState:
    available_usdt: Decimal = Decimal(0)
    positions: dict[PositionKey, PositionState] = field(default_factory=dict)
    """Wall-clock ms of the last applied WS event; 0 = snapshot/manual (fresh)."""
    event_time: int = 0
    """Monotonic process-local generation of the last authoritative REST boundary."""
    generation: int = 0
    equity_usdt: Decimal | None = None
    is_scrolled: bool = False
    visible_keys: frozenset[PositionKey] | None = None
    stream_is_live: bool = True
    open_episode_keys: frozenset[PositionKey] | None = None

    def snapshot_copy(self) -> MasterState:
        """Return an isolated deep copy safe to read after ``_state_lock`` releases."""
        return MasterState(
            available_usdt=self.available_usdt,
            positions={
                key: PositionState(
                    key=pos.key,
                    qty=pos.qty,
                    entry_price=pos.entry_price,
                    leverage=pos.leverage,
                    mark_price=pos.mark_price,
                    liquidation_price=pos.liquidation_price,
                    stop=pos.stop,
                    take_profit=pos.take_profit,
                    extra_stops=pos.extra_stops,
                    extra_tps=pos.extra_tps,
                    unrealized_profit=pos.unrealized_profit,
                    margin_type=pos.margin_type,
                    isolated_margin=pos.isolated_margin,
                    deposit_share=pos.deposit_share,
                    isolated_wallet=pos.isolated_wallet,
                )
                for key, pos in self.positions.items()
            },
            event_time=self.event_time,
            generation=self.generation,
            equity_usdt=self.equity_usdt,
            is_scrolled=self.is_scrolled,
            visible_keys=self.visible_keys,
            stream_is_live=self.stream_is_live,
            open_episode_keys=self.open_episode_keys,
        )


@dataclass(slots=True)
class MasterDelta:
    changed_symbols: frozenset[str]
    state: MasterState


def _pos_side(raw_ps: str) -> PosSide:
    try:
        return PosSide(raw_ps or "BOTH")
    except ValueError:
        return PosSide.BOTH


def _last_fill_price(o: dict) -> Decimal:
    """L = last fill price of THIS trade event; ap is a cumulative order
    average and must not be used for incremental averaging."""
    value = o.get("L") or o.get("ap") or "0"
    return Decimal(str(value))


def _event_identity(raw: dict) -> tuple[str, int, str]:
    event_type = str(raw.get("e", ""))
    event_time = int(raw.get("E", 0))
    if event_type == "ORDER_TRADE_UPDATE":
        order = raw.get("o", {})
        # trade id t distinguishes two partial fills of one order in the same
        # millisecond E; without it the durable ledger would lose a fill.
        dedup_key = f"{event_type}:{event_time}:{order.get('i')}:{order.get('x')}:{order.get('t')}"
    else:
        dedup_key = f"{event_type}:{event_time}"
    return event_type, event_time, dedup_key


def symbols_for_raw(raw: dict) -> frozenset[str]:
    """Extract affected master symbols for dirty/recovery diagnostics."""
    event_type = str(raw.get("e", ""))
    symbols: set[str] = set()
    if event_type == "ORDER_TRADE_UPDATE":
        symbol = str(raw.get("o", {}).get("s", ""))
        if symbol:
            symbols.add(symbol)
    elif event_type == "ACCOUNT_UPDATE":
        symbols.update(
            str(position.get("s", ""))
            for position in raw.get("a", {}).get("P", [])
            if position.get("s")
        )
    elif event_type == "ACCOUNT_CONFIG_UPDATE":
        symbol = str(raw.get("ac", {}).get("s", ""))
        if symbol:
            symbols.add(symbol)
    return frozenset(symbols or {"*"})


class MasterProjector:
    def __init__(
        self,
        events: MasterEventRepo,
        trades: CopyTradeRepo,
        links: OrderLinkRepo,
        settings: SettingsRepo,
        on_delta: Callable[[MasterDelta], Awaitable[None]],
        on_critical: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._events = events
        self._trades = trades
        self._links = links
        self._settings = settings
        self._on_delta = on_delta
        self._on_critical = on_critical
        self.state = MasterState()
        self._last_event_time: int | None = None
        self._generation = 0
        self._authoritative_cutoff_ms = 0
        self._dirty_symbols: set[str] = set()
        # ACCOUNT_UPDATE-only position drift (e.g. AU arriving ~7ms before its
        # matching ORDER_TRADE_UPDATE x=TRADE). Included in `dirty_symbols` so
        # F3 brownout fail-closed admission & sweep healing stay intact if TRADE
        # is truly dropped, while allowing the matching TRADE/STOP/TP frames to
        # apply and auto-heal without panicking into dirty-master-event.
        self._au_drift: dict[PositionKey, Decimal] = {}
        self._state_lock = asyncio.Lock()
        self._last_emitted_state: MasterState | None = None

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def dirty_symbols(self) -> frozenset[str]:
        if "*" in self._dirty_symbols:
            return frozenset({"*"})
        return frozenset(self._dirty_symbols | {key.symbol for key in self._au_drift if key.symbol})

    def mark_dirty(self, *symbols: str) -> None:
        normalized = {symbol for symbol in symbols if symbol}
        if not normalized:
            normalized = {"*"}
        if "*" in normalized:
            self._dirty_symbols = {"*"}
        elif "*" not in self._dirty_symbols:
            self._dirty_symbols.update(normalized)

    # --- entry points -----------------------------------------------------------

    async def apply_raw(self, raw: dict, *, generation: int | None = None) -> None:
        """Persist and apply one WS frame inside the current REST generation.

        Frames tagged before a completed rebuild are audit-recorded but never
        mutate the new state. A delayed frame from the current generation whose
        exchange timestamp predates the completed snapshot is also discarded,
        marks the master dirty, and requests another authoritative rebuild.
        """
        critical_reason: str | None = None
        pending_delta: MasterDelta | None = None
        async with self._state_lock:
            event_type, event_time, dedup_key = _event_identity(raw)
            event_id = await self._events.append(
                event_type,
                event_time,
                json.dumps(raw, separators=(",", ":")),
                dedup_key,
            )
            if event_id is None:
                log.debug("duplicate event dropped: %s", dedup_key)
                return

            if generation is not None and generation != self._generation:
                log.info(
                    "pre-boundary event invalidated: event_generation=%d current=%d key=%s",
                    generation,
                    self._generation,
                    dedup_key,
                )
                await self._events.mark_processed(event_id)
                return

            symbols = symbols_for_raw(raw)
            boundary_sensitive = event_type in {
                "ORDER_TRADE_UPDATE",
                "ACCOUNT_CONFIG_UPDATE",
            }
            if self._dirty_symbols:
                await self._events.mark_processed(event_id)
                critical_reason = "dirty-master-event"
            elif (
                boundary_sensitive
                and self._authoritative_cutoff_ms > 0
                and event_time <= self._authoritative_cutoff_ms
            ):
                self.mark_dirty(*symbols)
                await self._events.mark_processed(event_id)
                critical_reason = "stale-event-after-snapshot"
                log.warning(
                    "delayed master event discarded after REST boundary: E=%d cutoff=%d key=%s",
                    event_time,
                    self._authoritative_cutoff_ms,
                    dedup_key,
                )
            else:
                raw_o = raw.get("o", {}) if event_type == "ORDER_TRADE_UPDATE" else {}
                is_trade = event_type == "ORDER_TRADE_UPDATE" and str(raw_o.get("x", "")) == "TRADE"
                if (
                    self._last_event_time is not None
                    and event_time < self._last_event_time
                    and not is_trade
                ):
                    # Out-of-order TRADE is valid only within one WS generation.
                    # Across an authoritative boundary it is handled above.
                    log.debug(
                        "out-of-order event ignored: E=%s < %s",
                        event_time,
                        self._last_event_time,
                    )
                    await self._events.mark_processed(event_id)
                    return
                if (
                    not is_trade
                    or self._last_event_time is None
                    or event_time > self._last_event_time
                ):
                    self._last_event_time = max(event_time, self._last_event_time or 0)
                self.state.event_time = int(time.time() * 1000)

                emit_symbols: frozenset[str] = frozenset()
                if event_type == "ORDER_TRADE_UPDATE":
                    emit_symbols = await self._on_order_update(raw["o"], event_id)
                    if _requires_authoritative_rebuild(raw["o"]):
                        critical_reason = f"position-changing-order:{raw['o'].get('x', '')}"
                elif event_type == "ACCOUNT_UPDATE":
                    await self._on_account_update(raw.get("a", {}), event_id)
                elif event_type == "ACCOUNT_CONFIG_UPDATE":
                    emit_symbols = await self._on_config_update(raw, event_id)
                    critical_reason = "account-config-update"
                elif event_type == "MARGIN_CALL":
                    await self._on_margin_call(raw, event_id)
                    critical_reason = "margin_call"
                else:
                    await self._events.mark_processed(event_id)
                if emit_symbols:
                    snapshot = self.state.snapshot_copy()
                    self._last_emitted_state = snapshot
                    pending_delta = MasterDelta(changed_symbols=emit_symbols, state=snapshot)

        # Emit and rebuild outside _state_lock: App's callback may enqueue to
        # DeltaDispatcher or re-enter rebuild_full(), and slow followers must
        # never hold _state_lock while WS frames arrive.
        if pending_delta is not None:
            await self._on_delta(pending_delta)
        if critical_reason is not None:
            await self._request_critical_rebuild(critical_reason)

    async def rebuild_full(self, client: AsterClient, account_id: str) -> MasterState:
        """REST snapshot: balance + positionRisk + openOrders -> MasterState.

        Authoritative recovery source: also re-syncs copy_trades episode
        lifecycle, so a master close missed while offline does not leave a
        stale OPEN episode (which would poison sizing and the own-fill guard).
        """
        async with self._state_lock:
            # Publish the next generation only after every authoritative read
            # and durable episode sync has completed. Frames received while
            # the boundary is in flight retain the previous generation and
            # therefore cannot mutate the completed snapshot.
            generation = self._generation + 1
            self.mark_dirty("*")

            balances = await client.balance(account_id)
            available = Decimal(0)
            equity = Decimal(0)
            has_total_margin_balance = False
            for b in balances:
                if b.asset == "USDT":
                    available = b.available_balance
                    total_margin_balance = getattr(b, "total_margin_balance", None)
                    if total_margin_balance is not None:
                        equity = Decimal(str(total_margin_balance))
                        has_total_margin_balance = True
                    else:
                        equity = getattr(b, "balance", available) + getattr(
                            b, "cross_un_pnl", Decimal(0)
                        )
                    break
            position_rows = await client.position_risk(account_id)
            # The copy engine mirrors held state, not pending master entry orders.
            # Querying only symbols with non-flat positions preserves every
            # protective order relevant to replication and permits the documented
            # symbol-scoped allOrders recovery path when Testnet openOrders is down.
            held_symbols = sorted({str(p.symbol) for p in position_rows if p.position_amt != 0})
            orders = []
            for symbol in held_symbols:
                orders.extend(await client.open_orders(account_id, symbol=symbol))
            positions: dict[PositionKey, PositionState] = {}
            open_orders: dict[str, list] = {str(o.symbol): [] for o in orders}
            for dto in orders:
                open_orders.setdefault(str(dto.symbol), []).append(dto)
            held_keys: set[PositionKey] = set()
            for p in position_rows:
                key = PositionKey(symbol=str(p.symbol), pos_side=p.position_side)
                same_symbol = [
                    o
                    for o in open_orders.get(str(p.symbol), [])
                    if _matches_position_side(o.position_side, key.pos_side)
                ]
                stop = _pick_protective(same_symbol, "STOP_MARKET") or _pick_protective(
                    same_symbol, "STOP"
                )
                tp = _pick_protective(same_symbol, "TAKE_PROFIT_MARKET") or _pick_protective(
                    same_symbol, "TAKE_PROFIT"
                )
                if (
                    p.position_amt == 0
                    and key.pos_side == PosSide.BOTH
                    and stop is None
                    and tp is None
                ):
                    continue
                if p.position_amt != 0:
                    held_keys.add(key)
                positions[key] = PositionState(
                    key=key,
                    qty=p.position_amt,
                    entry_price=p.entry_price,
                    leverage=int(p.leverage),
                    mark_price=p.mark_price,
                    liquidation_price=p.liquidation_price,
                    stop=stop,
                    take_profit=tp,
                    unrealized_profit=getattr(p, "un_realized_profit", Decimal(0)),
                    margin_type=normalize_margin_type(getattr(p, "margin_type", None)),
                    isolated_margin=getattr(p, "isolated_margin", None),
                    isolated_wallet=getattr(p, "isolated_wallet", None),
                )
            # E timestamps are in Aster server time. A local wall-clock cutoff
            # is unsafe within the allowed clock-drift window: a client clock
            # behind Aster could accept a delayed pre-snapshot fill as new.
            completed_at_ms = await client.server_time()
            if not has_total_margin_balance:
                isolated_un_pnl = sum(
                    (
                        pos.unrealized_profit
                        for pos in positions.values()
                        if pos.qty != 0 and pos.margin_type == "ISOLATED"
                    ),
                    Decimal(0),
                )
                equity += isolated_un_pnl
            snapshot_state = MasterState(
                available_usdt=available,
                positions=positions,
                event_time=completed_at_ms,
                generation=generation,
                equity_usdt=equity,
            )
            await self._sync_episodes_from_snapshot(held_keys, state=snapshot_state)
            self.state = snapshot_state
            self._generation = generation
            self._authoritative_cutoff_ms = completed_at_ms
            self._last_event_time = completed_at_ms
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
        """Refresh mark prices and margin mode for symbols entering risk decisions.

        The user stream carries position/account changes but not a continuously
        authoritative mark price. A symbol-scoped `positionRisk` read is cheap
        compared with a full account rebuild and prevents a profit-locking stop
        from being judged against an old entry/fill mark.
        """
        requested = {symbol for symbol in symbols if symbol and symbol != "*"}
        fetched: list = []
        for symbol in requested:
            fetched.extend(await client.position_risk(account_id, symbol))

        def _apply_to(state: MasterState) -> bool:
            refreshed_any = False
            for dto in fetched:
                key = PositionKey(symbol=str(dto.symbol), pos_side=dto.position_side)
                position = state.positions.get(key)
                if position is None:
                    continue
                if dto.mark_price > 0:
                    position.mark_price = dto.mark_price
                    refreshed_any = True
                position.leverage = int(dto.leverage)
                position.margin_type = normalize_margin_type(getattr(dto, "margin_type", None))
                position.isolated_margin = getattr(dto, "isolated_margin", None)
                position.isolated_wallet = getattr(dto, "isolated_wallet", None)
            if refreshed_any:
                state.event_time = int(time.time() * 1000)
            return refreshed_any

        async with self._state_lock:
            if target_state is None or self.state.generation == target_state.generation:
                _apply_to(self.state)
            if target_state is not None:
                _apply_to(target_state)
            elif (
                self._last_emitted_state is not None
                and self._last_emitted_state is not self.state
                and self._last_emitted_state.generation == self.state.generation
            ):
                _apply_to(self._last_emitted_state)

    async def _sync_episodes_from_snapshot(
        self,
        held_keys: set[PositionKey],
        *,
        state: MasterState | None = None,
    ) -> None:
        """Close OPEN episodes whose exchange position is gone; open one where
        the exchange holds a position without an active episode. A direction
        mismatch (position sign flipped while we were away) closes the stale
        episode and opens a new one for the new side."""
        snapshot = state or self.state
        seen: dict[tuple[str, str], PositionKey] = {
            (k.symbol, k.pos_side.value): k for k in held_keys
        }
        for key in held_keys:
            pos = snapshot.positions.get(key)
            pos_sign = 0 if pos is None or pos.qty == 0 else (1 if pos.qty > 0 else -1)
            active = await self._trades.active_trade(key.symbol, key.pos_side.value)
            if active is not None and pos_sign != 0:
                try:
                    active_direction = int(active["direction"])
                except (KeyError, IndexError, TypeError, ValueError):
                    active_direction = 0
                if active_direction == 0:
                    await self._trades.set_direction(int(active["trade_id"]), pos_sign)
                    active_direction = pos_sign
                    log.info(
                        "snapshot backfilled direction for episode %s: %s",
                        active["trade_id"],
                        pos_sign,
                    )
                if active_direction != 0 and active_direction != pos_sign:
                    await self._trades.close_trade(int(active["trade_id"]))
                    log.info(
                        "snapshot flipped %s %s: closed episode %s (dir=%s -> %s)",
                        key.symbol,
                        key.pos_side.value,
                        active["trade_id"],
                        active_direction,
                        pos_sign,
                    )
                    active = None
            if active is None:
                trade_id = await self._trades.open_trade(
                    key.symbol,
                    key.pos_side.value,
                    None,
                    direction=pos_sign,
                )
                log.info(
                    "snapshot opened %s %s (trade_id=%s)",
                    key.symbol,
                    key.pos_side.value,
                    trade_id,
                )
        open_rows = await self._trades.all_open()
        for row in open_rows:
            leg = (str(row["symbol"]), str(row["pos_side"]))
            if leg not in seen:
                await self._trades.close_trade(int(row["trade_id"]))
                log.info("snapshot closed stale episode %s (%s)", row["trade_id"], leg)

    # --- handlers -----------------------------------------------------------------

    async def _on_order_update(self, o: dict, event_id: int) -> frozenset[str]:
        symbol = str(o.get("s", ""))
        execution_type = str(o.get("x", ""))
        order_type = str(o.get("ot", ""))
        status = str(o.get("X", ""))
        coid = str(o.get("c", ""))
        pos_side = _pos_side(str(o.get("ps", "BOTH")))
        changed = False

        if execution_type == "TRADE":
            changed |= await self._apply_fill(symbol, pos_side, o, event_id)
        elif execution_type in ("NEW", "CANCELED") and order_type in (
            "STOP_MARKET",
            "TAKE_PROFIT_MARKET",
            "STOP",
            "TAKE_PROFIT",
        ):
            changed |= await self._update_protective(symbol, pos_side, order_type, status, coid, o)

        await self._events.mark_processed(event_id)
        if (changed or execution_type == "TRADE") and symbol:
            return frozenset({symbol})
        return frozenset()

    async def _apply_fill(self, symbol: str, pos_side: PosSide, o: dict, event_id: int) -> bool:
        """Update position from a TRADE fill; manage trade episodes."""
        last_qty = Decimal(str(o.get("l", "0")))
        side_str = str(o.get("S", "BUY"))
        # Binance semantics: S is the ORDER side. LONG leg: BUY opens / SELL
        # closes; SHORT leg: SELL opens / BUY closes. The previous code overrode
        # direction by pos_side and turned closing fills into opens (live TP-fill
        # incident: master flat on the exchange, projector re-opened it).
        direction = 1 if side_str == "BUY" else -1
        key = PositionKey(symbol=symbol, pos_side=pos_side)
        current = self.state.positions.get(key)
        old_qty = current.qty if current is not None else Decimal(0)
        new_qty = old_qty + direction * last_qty

        # Episode semantics around a sign flip: LONG episode -> SHORT episode.
        # The old side is CLOSED and the new side OPENS its own episode, so
        # bookkeeping (and the zero_target markers cleared by open_trade)
        # matches the Coordinator comment "master flipped". Without this the
        # flip inherited the previous episode and a sticky dust-flat marker of
        # the old side could block the reversed entry.
        flipped = old_qty != 0 and old_qty * new_qty < 0
        active = await self._trades.active_trade(symbol, pos_side.value)
        if (old_qty == 0 or flipped) and active is None:
            trade_id = await self._trades.open_trade(
                symbol, pos_side.value, event_id, direction=1 if new_qty > 0 else -1
            )
            log.info("master opened %s %s (trade_id=%s)", symbol, pos_side.value, trade_id)
        elif flipped and active is not None:
            await self._trades.close_trade(int(active["trade_id"]))
            log.info(
                "master flipped %s %s: closed episode %s",
                symbol,
                pos_side.value,
                active["trade_id"],
            )
            trade_id = await self._trades.open_trade(
                symbol, pos_side.value, event_id, direction=1 if new_qty > 0 else -1
            )
            log.info("master opened %s %s (trade_id=%s)", symbol, pos_side.value, trade_id)
        if new_qty == 0 and active is not None and not flipped:
            await self._trades.close_trade(int(active["trade_id"]))
            log.info(
                "master closed %s %s (trade_id=%s)", symbol, pos_side.value, active["trade_id"]
            )
        # a closing fill (or flip) invalidates the leg's protective orders: the
        # exchange expires them server-side and a stale level here would poison
        # the next episode's sizing (live incident: 0.277 BTC sized off a dead stop)
        if (
            current is not None
            and (new_qty == 0 or new_qty * old_qty < 0)
            and (current.stop is not None or current.take_profit is not None)
        ):
            current.stop = None
            current.take_profit = None

        if current is None:
            current = PositionState(
                key=key,
                qty=new_qty,
                entry_price=_last_fill_price(o),
                leverage=0,
                mark_price=_last_fill_price(o),
                liquidation_price=Decimal(0),
            )
            self.state.positions[key] = current
        else:
            current.qty = new_qty
            increasing = new_qty * old_qty >= 0 and abs(new_qty) > abs(old_qty)
            flipped = old_qty != 0 and new_qty * old_qty < 0
            fill_price = _last_fill_price(o)
            if flipped:
                # flip: the remaining position was opened by THIS fill
                current.entry_price = fill_price
            elif increasing:
                # average in with the LAST fill price (L); ap is the cumulative
                # order average - using it re-averages already-counted fills
                total = abs(old_qty) + last_qty
                if fill_price > 0 and total > 0:
                    current.entry_price = (
                        abs(old_qty) * current.entry_price + last_qty * fill_price
                    ) / total
            # reductions keep the entry price: exits do not re-average it
        expected_au = self._au_drift.get(key)
        if expected_au is not None and new_qty == expected_au:
            self._au_drift.pop(key, None)
        realized = str(o.get("rp", ""))
        if realized:
            log.debug("fill rp=%s", realized)
        return True

    async def _update_protective(
        self, symbol: str, pos_side: PosSide, order_type: str, status: str, coid: str, o: dict
    ) -> bool:
        key = PositionKey(symbol=symbol, pos_side=pos_side)
        pos = self.state.positions.get(key)
        slot_name = "stop" if order_type in ("STOP_MARKET", "STOP") else "take_profit"
        current: ProtectiveOrder | None = getattr(pos, slot_name) if pos else None

        if status == "CANCELED" or status == "EXPIRED":
            if current is not None and current.client_order_id == coid:
                setattr(pos, slot_name, None)
                log.info("master %s removed (%s)", slot_name, symbol)
                return True
            return False
        if status == "NEW":
            prot = ProtectiveOrder(
                client_order_id=coid,
                order_id=int(o.get("i", 0)),
                type=order_type,
                side=_side_enum(str(o.get("S", "SELL"))),
                stop_price=Decimal(str(o.get("sp", "0"))),
                reduce_only=bool(o.get("R", False)),
                close_position=bool(o.get("cp", False)),
                working_type=str(o.get("wt", "CONTRACT_PRICE")),
                orig_qty=Decimal(str(o.get("q", "0"))),
            )
            if pos is None:
                pos = PositionState(
                    key=key,
                    qty=Decimal(0),
                    entry_price=Decimal(0),
                    leverage=0,
                    mark_price=Decimal(0),
                    liquidation_price=Decimal(0),
                )
                self.state.positions[key] = pos
            setattr(pos, slot_name, prot)
            log.info("master %s placed (%s @ %s)", slot_name, symbol, prot.stop_price)
            return True
        return False

    async def _on_account_update(self, a: dict, event_id: int) -> None:
        """USDT balance is applied; position rows are INFORMATIONAL only.

        ORDER_TRADE_UPDATE TRADE deltas are the single mutator of positions -
        applying both the absolute snapshot and the delta double-counts the
        same fill (live incident: TP fill re-opened a closed position because
        ACCOUNT_UPDATE preceded the TRADE event). Drift is logged and marks
        the symbol dirty so the sweep's dirty_symbols boundary heals it
        (F3: WS brownout drops FILL frames while ACCOUNT_UPDATEs arrive);
        reconnect/boot and the periodic snapshot boundary are the remaining
        healing paths.
        """
        for b in a.get("B", []):
            if str(b.get("a")) == "USDT":
                self.state.available_usdt = Decimal(str(b.get("wb", "0")))
        for p in a.get("P", []):
            symbol = str(p.get("s", ""))
            key = PositionKey(symbol=symbol, pos_side=_pos_side(str(p.get("ps", "BOTH"))))
            qty = Decimal(str(p.get("pa", "0")))
            pos = self.state.positions.get(key)
            projected = pos.qty if pos is not None else Decimal(0)
            if projected != qty:
                log.warning(
                    "master position drift %s/%s: stream=%s exchange=%s "
                    "(marked au_drift; matching TRADE or sweep boundary will heal)",
                    symbol,
                    key.pos_side.value,
                    projected,
                    qty,
                )
                # F3 brownout hole: recorded in _au_drift (exposed via dirty_symbols)
                # so entry admission stays fail-closed and periodic sweep heals if
                # the TRADE frame was genuinely dropped, without discarding a
                # normal TRADE frame that arrives milliseconds after ACCOUNT_UPDATE.
                if symbol:
                    self._au_drift[key] = qty
            else:
                self._au_drift.pop(key, None)
        await self._events.mark_processed(event_id)

    async def _on_config_update(self, body: dict, event_id: int) -> frozenset[str]:
        ac = body.get("ac")
        emit_symbols: frozenset[str] = frozenset()
        if ac is not None:
            symbol = str(ac.get("s", ""))
            leverage = int(ac.get("l", 0))
            changed = False
            for key, pos in self.state.positions.items():
                if key.symbol == symbol:
                    pos.leverage = leverage
                    changed = True
            if changed and symbol:
                emit_symbols = frozenset({symbol})
        ai = body.get("ai")
        if ai is not None and bool(ai.get("d")):
            log.warning("position mode switch detected - full rebuild required")
        await self._events.mark_processed(event_id)
        return emit_symbols

    async def _on_margin_call(self, raw: dict, event_id: int) -> None:
        log.critical("MARGIN CALL: %s", json.dumps(raw))
        await self._settings.set_flag("degraded", f"margin_call:{raw.get('E', '')}")
        await self._events.mark_processed(event_id)

    async def _request_critical_rebuild(self, reason: str) -> None:
        if self._on_critical is not None:
            await self._on_critical(reason)

    # --- snapshot refresh ----------------------------------------------------------

    async def _refresh_and_emit(self, client: AsterClient | None, symbols: set[str]) -> None:
        """WS-only refresh; REST snapshot happens via rebuild_full/reconciler."""
        await self._emit(frozenset(symbols))

    async def _emit(self, symbols: frozenset[str]) -> None:
        if not symbols:
            return
        snapshot = self.state.snapshot_copy()
        self._last_emitted_state = snapshot
        await self._on_delta(MasterDelta(changed_symbols=symbols, state=snapshot))


def _pick_protective(orders: list, order_type: str) -> ProtectiveOrder | None:
    """Newest conditional protective order of `order_type` for a leg.

    HEDGE script protection carries a concrete positionSide and quantity with
    NEITHER reduceOnly NOR closePosition - requiring those flags hid real
    stops from REST recovery. Accept an order when it is explicitly protective
    (reduce_only/close_position) OR closes against its leg side."""
    candidates = [
        o
        for o in orders
        if o.type == order_type and (o.reduce_only or o.close_position or _closes_leg(o))
    ]
    if not candidates:
        return None
    latest = max(candidates, key=lambda o: o.update_time)
    return ProtectiveOrder(
        client_order_id=str(latest.client_order_id),
        order_id=int(latest.order_id),
        type=str(latest.type),
        side=latest.side,
        stop_price=latest.stop_price,
        reduce_only=bool(latest.reduce_only),
        close_position=bool(latest.close_position),
        working_type=str(latest.working_type),
        orig_qty=latest.orig_qty,
    )


def _closes_leg(order) -> bool:
    if order.position_side == PosSide.LONG:
        return order.side == Side.SELL
    if order.position_side == PosSide.SHORT:
        return order.side == Side.BUY
    return False


def _side_enum(side: str):
    from copytradeaster.domain.models import Side

    try:
        return Side(side)
    except ValueError:
        return Side.SELL


_KNOWN_EXECUTION_TYPES = {"NEW", "CANCELED", "CALCULATED", "EXPIRED", "TRADE", "AMENDMENT"}


def _requires_authoritative_rebuild(order: dict) -> bool:
    """Identify liquidation/ADL and defensively unknown position-changing x."""
    execution_type = str(order.get("x", ""))
    status = str(order.get("X", ""))
    client_order_id = str(order.get("c", ""))
    if execution_type == "CALCULATED":
        return True
    if status in {"NEW_INSURANCE", "NEW_ADL"}:
        return True
    if client_order_id.startswith(("autoclose-", "adl_autoclose")):
        return True
    return bool(execution_type) and execution_type not in _KNOWN_EXECUTION_TYPES


def _matches_position_side(order_ps, key_pos: PosSide) -> bool:
    if key_pos == PosSide.BOTH:
        return order_ps == PosSide.BOTH
    return order_ps in (key_pos, PosSide.BOTH)
