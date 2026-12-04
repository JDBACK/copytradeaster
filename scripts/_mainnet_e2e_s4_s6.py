"""AsterDex Mainnet E2E scenarios S4–S6: Hedge+commodities, scrolled freeze, external close."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal as D
from typing import Any

from _mainnet_e2e_exchange import (
    _fetch_live_mark,
    _fetch_order_fills,
    _find_pos,
    _leg_orders,
    _summarize_fills,
)
from _mainnet_e2e_guards import FOLLOWER_ID, enforce_qty_cap, round_tick
from _mainnet_e2e_stack import MainnetRunContext

from copytradeaster.aster.trading_api import PlaceOrderRequest
from copytradeaster.domain.models import PosSide, Side, normalize_margin_type


async def run_s4_to_s6(ctx: MainnetRunContext, cur_btc_long: Any) -> tuple[Any, Any, float]:
    app, audit, runtime, pub_http = ctx.app, ctx.audit, ctx.runtime, ctx.pub_http
    PentagonSide = ctx.PentagonSide
    btc_flt = ctx.filters_map["BTCUSDT"]
    eth_flt = ctx.filters_map["ETHUSDT"]
    cl_flt = ctx.filters_map["CLUSDT"]
    bz_flt = ctx.filters_map["BZUSDT"]
    # S4: Simultaneous Hedge Mode (BTC L+S) + Real Mainnet CLUSDT (0.07) & BZUSDT (0.07) 50x
    # =====================================================================
    s4_t0 = time.perf_counter()
    s4_start_ms = int(time.time() * 1000)
    eq_s4 = await ctx.check_equity(audit, "before_S4")
    leader_eq_s4 = float((eq_s4 * D("100")).quantize(D("0.01")))
    btc_mark_s4 = await _fetch_live_mark(pub_http, "BTCUSDT")
    cl_mark_s4 = await _fetch_live_mark(pub_http, "CLUSDT")
    bz_mark_s4 = await _fetch_live_mark(pub_http, "BZUSDT")

    short_sl_s4 = round_tick(btc_mark_s4 * D("1.045"), btc_flt.tick_size)
    btc_short_s4 = ctx.build_scaled_leader_pos(
        "BTCUSDT",
        PentagonSide.SHORT,
        target_follower_qty=D("0.001"),
        step=btc_flt.step_size,
        leverage=50,
        entry_price=btc_mark_s4,
        mark_price=btc_mark_s4,
        extra_margin_follower_usdt=D("2.40"),
        sl_price=short_sl_s4,
        tp_price=None,
    )
    cl_qty_s4 = D("0.070")
    bz_qty_s4 = D("0.07")
    cl_long_s4 = ctx.build_scaled_leader_pos(
        "CLUSDT",
        PentagonSide.LONG,
        target_follower_qty=cl_qty_s4,
        step=cl_flt.step_size,
        leverage=50,
        entry_price=cl_mark_s4,
        mark_price=cl_mark_s4,
        sl_price=None,
        tp_price=None,
    )
    bz_long_s4 = ctx.build_scaled_leader_pos(
        "BZUSDT",
        PentagonSide.LONG,
        target_follower_qty=bz_qty_s4,
        step=bz_flt.step_size,
        leverage=50,
        entry_price=bz_mark_s4,
        mark_price=bz_mark_s4,
        sl_price=None,
        tp_price=None,
    )
    _, s4_lat = await ctx.push_confirmed(
        [cur_btc_long, btc_short_s4, cl_long_s4, bz_long_s4],
        assets_value_usdt=leader_eq_s4,
    )

    pos_s4_btc_l = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
    pos_s4_btc_s = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.SHORT)
    pos_s4_cl = await _find_pos(audit, FOLLOWER_ID, "CLUSDT", PosSide.LONG)
    pos_s4_bz = await _find_pos(audit, FOLLOWER_ID, "BZUSDT", PosSide.LONG)
    assert pos_s4_btc_l is not None and pos_s4_btc_l.position_amt == D("0.001")
    assert pos_s4_btc_s is not None and pos_s4_btc_s.position_amt == D("-0.001")
    assert pos_s4_cl is not None and pos_s4_cl.position_amt == cl_qty_s4
    assert pos_s4_bz is not None and pos_s4_bz.position_amt == bz_qty_s4
    assert pos_s4_cl.leverage == 50 and pos_s4_bz.leverage == 50
    assert normalize_margin_type(pos_s4_cl.margin_type) == "ISOLATED"
    assert normalize_margin_type(pos_s4_bz.margin_type) == "ISOLATED"

    cl_liq_dist_pct = (
        (pos_s4_cl.entry_price - pos_s4_cl.liquidation_price) / pos_s4_cl.entry_price * D("100")
    ).quantize(D("0.001"))
    bz_liq_dist_pct = (
        (pos_s4_bz.entry_price - pos_s4_bz.liquidation_price) / pos_s4_bz.entry_price * D("100")
    ).quantize(D("0.001"))

    cl_open_ord = await ctx.latest_exchange_order("CLUSDT", "MARKET_OPEN")
    bz_open_ord = await ctx.latest_exchange_order("BZUSDT", "MARKET_OPEN")
    cl_open_fills = _summarize_fills(
        await _fetch_order_fills(
            audit,
            FOLLOWER_ID,
            "CLUSDT",
            start_ms=s4_start_ms - 5000,
            order_id=int(cl_open_ord.order_id) if cl_open_ord else None,
        )
    )
    bz_open_fills = _summarize_fills(
        await _fetch_order_fills(
            audit,
            FOLLOWER_ID,
            "BZUSDT",
            start_ms=s4_start_ms - 5000,
            order_id=int(bz_open_ord.order_id) if bz_open_ord else None,
        )
    )
    cl_fee_rate = (
        (D(cl_open_fills["commission"]) / D(cl_open_fills["quote_qty"]) * D("100")).quantize(
            D("0.0001")
        )
        if D(cl_open_fills["quote_qty"]) > 0
        else D("0")
    )
    bz_fee_rate = (
        (D(bz_open_fills["commission"]) / D(bz_open_fills["quote_qty"]) * D("100")).quantize(
            D("0.0001")
        )
        if D(bz_open_fills["quote_qty"]) > 0
        else D("0")
    )

    # Close CLUSDT and BZUSDT cleanly right after recording Mainnet measurements
    # (protects BZUSDT's tight 0.50% liq distance from overnight/intraday oil ticks!).
    await ctx.push_confirmed([cur_btc_long, btc_short_s4], assets_value_usdt=leader_eq_s4)
    assert await _find_pos(audit, FOLLOWER_ID, "CLUSDT", PosSide.LONG) is None
    assert await _find_pos(audit, FOLLOWER_ID, "BZUSDT", PosSide.LONG) is None

    await ctx.check_equity(audit, "after_S4")
    ctx.results["scenarios"]["S4"] = {
        "status": "PASS",
        "duration_ms": round((time.perf_counter() - s4_t0) * 1000.0, 1),
        "bridge_latency_ms": s4_lat,
        "btc_long_qty": str(pos_s4_btc_l.position_amt),
        "btc_short_qty": str(pos_s4_btc_s.position_amt),
        "clusdt": {
            "order_id": int(cl_open_ord.order_id) if cl_open_ord else None,
            "qty": str(pos_s4_cl.position_amt),
            "leverage": pos_s4_cl.leverage,
            "entry_price": str(pos_s4_cl.entry_price),
            "isolated_wallet": str(pos_s4_cl.isolated_wallet),
            "liquidation_price": str(pos_s4_cl.liquidation_price),
            "liq_distance_pct": str(cl_liq_dist_pct),
            "commission": cl_open_fills["commission"],
            "fee_rate_pct": str(cl_fee_rate),
        },
        "bzusdt": {
            "order_id": int(bz_open_ord.order_id) if bz_open_ord else None,
            "qty": str(pos_s4_bz.position_amt),
            "leverage": pos_s4_bz.leverage,
            "entry_price": str(pos_s4_bz.entry_price),
            "isolated_wallet": str(pos_s4_bz.isolated_wallet),
            "liquidation_price": str(pos_s4_bz.liquidation_price),
            "liq_distance_pct": str(bz_liq_dist_pct),
            "commission": bz_open_fills["commission"],
            "fee_rate_pct": str(bz_fee_rate),
        },
        "summary": (
            f"Hedge BTC +0.001/-0.001 + CL 0.070@50x (liq_dist={cl_liq_dist_pct}%, "
            f"fee={cl_fee_rate}%) + BZ 0.07@50x (liq_dist={bz_liq_dist_pct}%, "
            f"fee={bz_fee_rate}%)"
        ),
    }
    print(f"[S4 PASS] {ctx.results['scenarios']['S4']['summary']}")

    # =====================================================================
    # S5: Scrolled Viewport Freeze (is_scrolled=True, Kick 1-Card Simulation)
    # =====================================================================
    s5_t0 = time.perf_counter()
    await ctx.check_equity(audit, "before_S5")
    short_sl_s5 = round_tick(short_sl_s4 - D("50"), btc_flt.tick_size)
    btc_short_s5 = btc_short_s4.model_copy(update={"sl_price": float(short_sl_s5)})

    # Show ONLY BTCUSDT:SHORT with position_count=2 -> BTCUSDT:LONG is hidden/frozen!
    _, s5_lat = await ctx.push_confirmed(
        [btc_short_s5],
        position_count=2,
        assets_value_usdt=leader_eq_s4,
    )
    assert app.bridge_source.state.is_scrolled is True
    pos_s5_long = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
    pos_s5_short = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.SHORT)
    assert pos_s5_long is not None and pos_s5_long.position_amt == D("0.001")
    assert pos_s5_short is not None and pos_s5_short.position_amt == D("-0.001")
    short_stops_s5 = await _leg_orders(audit, FOLLOWER_ID, "BTCUSDT", PosSide.SHORT, "STOP_MARKET")
    assert len(short_stops_s5) == 1 and short_stops_s5[0].stop_price == short_sl_s5

    # Unscroll back cleanly
    await ctx.push_confirmed(
        [cur_btc_long, btc_short_s5],
        position_count=2,
        assets_value_usdt=leader_eq_s4,
    )
    assert app.bridge_source.state.is_scrolled is False
    await ctx.check_equity(audit, "after_S5")
    ctx.results["scenarios"]["S5"] = {
        "status": "PASS",
        "duration_ms": round((time.perf_counter() - s5_t0) * 1000.0, 1),
        "bridge_latency_ms": s5_lat,
        "frozen_btc_long_qty": str(pos_s5_long.position_amt),
        "updated_btc_short_sl": str(short_sl_s5),
        "ghost_closes": 0,
        "summary": (
            f"is_scrolled=True (1-card): hidden BTC LONG={pos_s5_long.position_amt} frozen, "
            f"visible SHORT SL updated -> {short_sl_s5}"
        ),
    }
    print(f"[S5 PASS] {ctx.results['scenarios']['S5']['summary']}")

    # =====================================================================
    # S6: Manual External Close Protection (ETHUSDT 0.004 ETH)
    # =====================================================================
    s6_t0 = time.perf_counter()
    eq_s6 = await ctx.check_equity(audit, "before_S6")
    leader_eq_s6 = float((eq_s6 * D("100")).quantize(D("0.01")))
    eth_mark_s6 = await _fetch_live_mark(pub_http, "ETHUSDT")
    eth_qty_s6 = D("0.004")
    if eth_qty_s6 * eth_mark_s6 < eth_flt.min_notional:
        eth_qty_s6 = D("0.005")
    enforce_qty_cap("ETHUSDT", eth_qty_s6)

    eth_long_s6 = ctx.build_scaled_leader_pos(
        "ETHUSDT",
        PentagonSide.LONG,
        target_follower_qty=eth_qty_s6,
        step=eth_flt.step_size,
        leverage=20,
        entry_price=eth_mark_s6,
        mark_price=eth_mark_s6,
        sl_price=None,
        tp_price=None,
    )
    # Close BTCUSDT:SHORT simultaneously here so S7 has a clean isolated BTCUSDT:LONG leg.
    await ctx.push_confirmed(
        [cur_btc_long, eth_long_s6],
        position_count=2,
        assets_value_usdt=leader_eq_s6,
    )
    eth_opened = await _find_pos(audit, FOLLOWER_ID, "ETHUSDT", PosSide.LONG)
    assert eth_opened is not None and eth_opened.position_amt == eth_qty_s6
    assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.SHORT) is None

    # Simulate manual user UI close via raw REST outside copytradeaster!
    manual_close = await audit.place_order(
        FOLLOWER_ID,
        PlaceOrderRequest(
            symbol="ETHUSDT",
            side=Side.SELL,
            type="MARKET",
            quantity=abs(eth_opened.position_amt),
            reduce_only=False,
            position_side=PosSide.LONG,
            new_client_order_id=f"mnet-manual-{time.time_ns()}"[:36],
            new_order_resp_type="RESULT",
        ),
    )
    await asyncio.sleep(1.0)
    assert await _find_pos(audit, FOLLOWER_ID, "ETHUSDT", PosSide.LONG) is None

    # Leader scales in on ETHUSDT:LONG -> follower MUST remain 0 FLAT with 0 REENTRY_PROMPT!
    eth_scaled_s6 = eth_long_s6.model_copy(
        update={
            "size": round(eth_long_s6.size * 1.25, 6),
            "margin_usdt": round(eth_long_s6.margin_usdt * 1.25, 2),
        }
    )
    await ctx.push_confirmed(
        [cur_btc_long, eth_scaled_s6],
        position_count=2,
        assets_value_usdt=leader_eq_s6,
    )
    await runtime.reconcile_all()

    assert await _find_pos(audit, FOLLOWER_ID, "ETHUSDT", PosSide.LONG) is None
    eth_prompts = await app.db.fetchall(
        "SELECT * FROM reentry_prompts WHERE account_id=? AND symbol='ETHUSDT'",
        (FOLLOWER_ID,),
    )
    eth_outbox = await app.db.fetchall(
        "SELECT * FROM notification_outbox WHERE account_id=? AND kind='REENTRY_PROMPT' "
        "AND text LIKE '%ETHUSDT%'",
        (FOLLOWER_ID,),
    )
    assert len(eth_prompts) == 0 and len(eth_outbox) == 0
    await ctx.check_equity(audit, "after_S6")
    ctx.results["scenarios"]["S6"] = {
        "status": "PASS",
        "duration_ms": round((time.perf_counter() - s6_t0) * 1000.0, 1),
        "eth_opened_qty": str(eth_qty_s6),
        "manual_close_oid": int(manual_close.order_id),
        "eth_qty_after_scalein": "0",
        "reentry_prompts": 0,
        "summary": (
            f"ETH {eth_qty_s6} manually closed (oid={manual_close.order_id}), "
            f"stayed FLAT after leader scale-in with 0 REENTRY_PROMPT"
        ),
    }
    print(f"[S6 PASS] {ctx.results['scenarios']['S6']['summary']}")

    return cur_btc_long, eth_scaled_s6, leader_eq_s6
