"""Signal Bridge runtime integration helpers for App."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable, Iterable
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from copytradeaster.bridge.server import SignalBridgeServer
from copytradeaster.bridge.source import SignalBridgeSource, parse_bridge_symbol_aliases
from copytradeaster.domain.models import PosSide, isolated_collateral
from copytradeaster.logging_utils import error_category, get_logger, safe_fragment
from copytradeaster.notifications.models import NotificationSeverity
from copytradeaster.trading import master_boundary as _mb
from copytradeaster.trading import sweep as _sw

if TYPE_CHECKING:
    from copytradeaster.app import App
    from copytradeaster.trading.coordinator import FollowerRuntime

log = get_logger(__name__)
BRIDGE_CATALOG_ACCOUNT = "__bridge_catalog__"
UNKNOWN_SYMBOL_FILTER_REFRESH_COOLDOWN_S = 60.0


class BridgeCatalogClient:
    """Resolve signed leverageBracket probes through an active follower in signal_bridge mode."""

    def __init__(self, app: App) -> None:
        self._app = app

    async def leverage_bracket(self, _account_id: str, symbol: str):
        followers = self._app.follower_registry.snapshot()
        ordered = sorted(followers, key=lambda fr: 0 if fr.execution_mode == "REAL" else 1)
        if not ordered:
            raise KeyError("no follower account available for leverage catalog")
        last_exc: Exception | None = None
        for fr in ordered:
            try:
                return await fr.client.leverage_bracket(fr.account_id, symbol)
            except Exception as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc


def init_bridge(
    app: App,
    *,
    bridge_port: int | None = None,
    bridge_clock: Callable[[], float] | None = None,
) -> None:
    """Initialize Signal Bridge source and server on App when configured."""
    cfg = app.cfg
    app.bridge_source = None
    app.bridge_server = None
    if cfg.master_source != "signal_bridge":
        if cfg.bridge_enabled:
            log.warning("CT_BRIDGE_ENABLED=true is ignored while CT_MASTER_SOURCE=aster_ws")
        return
    bridge_token = cfg.bridge_token_value()
    if cfg.position_mode != "HEDGE":
        raise ValueError("CT_MASTER_SOURCE=signal_bridge requires CT_POSITION_MODE=HEDGE")
    app.bridge_source = SignalBridgeSource(
        trades=app.trades,
        on_delta=app._on_bridge_delta,
        stale_seconds=float(cfg.bridge_stale_seconds),
        on_state_change=app._sync_bridge_state_to_projector,
        on_contact=app._on_bridge_contact,
        clock=bridge_clock or time.monotonic,
        symbol_aliases=parse_bridge_symbol_aliases(cfg.bridge_symbol_aliases),
        known_symbols_provider=lambda: app._filters().keys(),
        live_mark_provider=app._fetch_bridge_alias_mark,
        settings=app.settings,
    )
    app.bridge_server = SignalBridgeServer(
        app.bridge_source,
        token=bridge_token,
        host=cfg.bridge_bind_host,
        port=cfg.bridge_port if bridge_port is None else bridge_port,
        follower_snapshot_provider=app._bridge_follower_snapshot,
    )
    app._bridge_snapshot_refresh_at = {}


async def refresh_filters_cache(app: App, *, force: bool = False) -> bool:
    """Refresh cached exchangeInfo symbol filters without clobbering on transient errors."""
    exchange_info_fn = getattr(app.master_client, "exchange_info", None)
    if not callable(exchange_info_fn):
        return False
    async with app._filters_refresh_lock:
        try:
            try:
                info = await exchange_info_fn(force=force)
            except TypeError:
                info = await exchange_info_fn()
            tradable = info.tradable_filters()
        except Exception as exc:
            log.warning("exchangeInfo filter refresh failed: %s", error_category(exc))
            return False
        if tradable:
            app._filters_cache = tradable
            return True
        return False


async def maybe_refresh_filters_for_symbols(app: App, symbols: Iterable[str]) -> bool:
    """Rate-limited on-demand exchangeInfo refresh when dynamic mode sees an unlisted symbol."""
    if not (app.cfg.allow_dynamic_symbols or "*" in app.cfg.symbol_whitelist):
        return False
    missing = [
        sym
        for raw in symbols
        if (sym := str(raw or "").strip().upper()) and sym != "*" and sym not in app._filters_cache
    ]
    if not missing:
        return False
    now = time.monotonic()
    if (
        app._unknown_symbol_filter_refresh_at > 0.0
        and now - app._unknown_symbol_filter_refresh_at < UNKNOWN_SYMBOL_FILTER_REFRESH_COOLDOWN_S
    ):
        return False
    app._unknown_symbol_filter_refresh_at = now
    return await app._refresh_filters_cache(force=True)


async def fetch_bridge_alias_mark(app: App, symbol: str) -> Decimal | None:
    sym = symbol.strip().upper()
    prices = await app.master_client.mark_prices([sym])
    return prices.get(sym)


async def _recent_fill_note(app: App, account_id: str) -> str:
    try:
        for row in await app.commands.recent(20):
            if str(row["account_id"]) != account_id or str(row["status"]) != "CONFIRMED":
                continue
            kind, raw = str(row["kind"]), row["payload"]
            sym, detail = "", ""
            if isinstance(raw, str) and raw:
                with contextlib.suppress(Exception):
                    pd = json.loads(raw)
                    sym = str(pd.get("symbol") or "")
                    if kind in ("MARKET_OPEN", "MARKET_CLOSE") and pd.get("quantity"):
                        detail = f" {pd['quantity']}"
                    elif kind == "ADJUST_MARGIN" and pd.get("amount"):
                        sgn = "+" if str(pd.get("type", "1")) == "1" else "-"
                        detail = f" {sgn}${pd['amount']}"
                    elif kind in ("PLACE_STOP", "PLACE_TP") and pd.get("stopPrice"):
                        detail = f" @ {pd['stopPrice']}"
            return f"{kind} {sym}{detail}".strip()
    except Exception:
        return ""
    return ""


async def bridge_follower_snapshot(
    app: App,
    account_id: str | None = None,
    refresh: bool = False,
) -> dict[str, Any] | None:
    """Build a read-only follower snapshot for the Signal Bridge live panel."""
    followers = app.follower_registry.snapshot()
    target_fr: FollowerRuntime | None
    if account_id:
        target_fr = app.follower_registry.get(account_id)
    else:
        real = [fr for fr in followers if fr.execution_mode == "REAL"]
        target_fr = real[0] if real else (followers[0] if followers else None)
    if target_fr is None:
        return None

    aid = target_fr.account_id
    cached = app.follower_snapshots.get(aid)
    now_mono = time.monotonic()
    last_ref = getattr(app, "_bridge_snapshot_refresh_at", {}).get(aid, 0.0)
    if cached is None or (refresh and (now_mono - last_ref) >= 2.0):
        try:
            scope = await _sw.sweep_snapshot_scope(app)
            await app.coordinator.snapshot_follower(
                target_fr, snapshot_scope=scope or (), scoped_only=True
            )
            if hasattr(app, "_bridge_snapshot_refresh_at"):
                app._bridge_snapshot_refresh_at[aid] = time.monotonic()
            cached = app.follower_snapshots.get(aid)
        except Exception as exc:
            log.warning(
                "bridge follower-snapshot refresh failed for %s: %s",
                safe_fragment(aid),
                error_category(exc),
            )
    if cached is None:
        return None

    state = cached.state
    positions_out: list[dict[str, Any]] = []
    upnl_sum = Decimal(0)
    used_margin_sum = Decimal(0)
    for key, pos in sorted(state.positions.items(), key=lambda kv: (kv[0].symbol, kv[0].pos_side.value)):
        if pos.qty == 0:
            continue
        qty_abs = abs(pos.qty)
        if key.pos_side == PosSide.LONG:
            side_str = "Long"
        elif key.pos_side == PosSide.SHORT:
            side_str = "Short"
        else:
            side_str = "Long" if pos.qty > 0 else "Short"
        margin_mode_str = "Cross" if (pos.margin_type or "").upper() == "CROSSED" else "Isolated"
        collateral = isolated_collateral(pos)
        if collateral is None or collateral <= 0:
            collateral = qty_abs * pos.entry_price / Decimal(max(1, pos.leverage))
        used_margin_sum += collateral
        upnl_sum += pos.unrealized_profit
        positions_out.append(
            {
                "symbol": key.symbol,
                "side": side_str,
                "margin_mode": margin_mode_str,
                "leverage": int(pos.leverage),
                "qty": format(qty_abs, "f"),
                "margin_usdt": format(collateral, "f"),
                "entry_price": format(pos.entry_price, "f"),
                "mark_price": format(pos.mark_price, "f"),
                "est_liq_price": (
                    format(pos.liquidation_price, "f")
                    if pos.liquidation_price is not None and pos.liquidation_price > 0
                    else "0"
                ),
                "unrealized_pnl_usdt": format(pos.unrealized_profit, "f"),
                "tp_price": (
                    format(pos.take_profit.stop_price, "f") if pos.take_profit is not None else None
                ),
                "sl_price": format(pos.stop.stop_price, "f") if pos.stop is not None else None,
            }
        )

    equity = (
        state.equity_usdt
        if state.equity_usdt is not None
        else (state.available_usdt + used_margin_sum + upnl_sum)
    )
    wallet = equity - upnl_sum
    is_mainnet = bool(app.cfg.network_profile.is_mainnet)
    return {
        "account_id": aid,
        "venue": "AsterDex Mainnet" if is_mainnet else "AsterDex Testnet",
        "is_mainnet": is_mainnet,
        "captured_at_utc": cached.captured_at.isoformat(),
        "available_usdt": format(state.available_usdt, "f"),
        "wallet_usdt": format(wallet, "f"),
        "equity_usdt": format(equity, "f"),
        "unrealized_pnl_usdt": format(upnl_sum, "f"),
        "last_fill_note": await _recent_fill_note(app, aid),
        "positions": positions_out,
    }


async def on_bridge_contact(app: App, is_initial: bool, recovered: bool) -> None:
    if app.stop_event.is_set():
        return
    source = getattr(app, "bridge_source", None)
    if source is None or not source.is_fresh():
        return
    was_ready = app._ready
    app._entry_admission_ready = True
    app._ready = True
    app._bridge_stale_notified = False
    await app.settings.set_flag("ready", "true")
    degraded_reason = str(await app.settings.get_flag("degraded_reason") or "")
    if not degraded_reason or degraded_reason.startswith("bridge-"):
        await app.settings.clear_degraded()
    _sw.publish_system_state_change(app)
    if not was_ready or is_initial or recovered:
        await app._emit_notification(
            event_key=(
                f"app:{app._notification_token}:bridge-ready:"
                f"{safe_fragment(source.epoch, 'init')}:{source.last_seq}"
            ),
            kind="engine.ready",
            severity=NotificationSeverity.INFO,
            text="Движок готов к работе (Signal Bridge активен).",
        )
        log.info(
            "READY signal_bridge epoch=%s seq=%d active_positions=%d",
            source.epoch,
            source.last_seq,
            source.active_position_count(),
        )


async def check_bridge_health(app: App) -> bool:
    source = getattr(app, "bridge_source", None)
    if source is None:
        return False
    if not source.is_fresh():
        reason = (
            "bridge-awaiting-initial-state" if not source.has_initial_state else "bridge-stale"
        )
        if app._ready or app._entry_admission_ready:
            log.warning("signal bridge stale (%s); switching to close-only", reason)
            set_nr = getattr(app, "_set_master_not_ready", None)
            if callable(set_nr):
                await set_nr(reason)
            else:
                await _mb.set_master_not_ready(app, reason)
            _sw.publish_system_state_change(app)
            if not app._bridge_stale_notified:
                app._bridge_stale_notified = True
                await app._emit_notification(
                    event_key=(
                        f"degraded:{reason}:{app._notification_token}:"
                        f"{safe_fragment(source.epoch, 'none')}:{source.last_seq}"
                    ),
                    kind="engine.degraded",
                    severity=NotificationSeverity.WARN,
                    text=(
                        "Signal Bridge не отвечает; новые входы заблокированы "
                        "(режим close-only) до восстановления heartbeat."
                    ),
                )
        return False
    return True


async def bridge_watchdog_loop(app: App) -> None:
    interval = max(float(getattr(app, "_bridge_watchdog_interval_s", 1.0)), 0.05)
    while not app.stop_event.is_set():
        try:
            await asyncio.wait_for(app.stop_event.wait(), timeout=interval)
            return
        except TimeoutError:
            pass
        try:
            await app._check_bridge_health()
        except Exception as exc:
            log.error("signal bridge watchdog error: %s", error_category(exc))
