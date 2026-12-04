"""AsterDex Mainnet E2E scenarios S9–S10: Tier-2 mid-profit hedge and crash replay."""

from __future__ import annotations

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
from _mainnet_e2e_flatten import verify_all_flat_mainnet
from _mainnet_e2e_guards import (
    FOLLOWER_ID,
    LIVE_CRASH_LOG_PATH,
    TIER2_BTC_THRESHOLD_USDT,
    WATCHED_SYMBOLS,
    compute_slippage_bps,
    enforce_qty_cap,
    round_tick,
)
from _mainnet_e2e_report import load_crash_sequence_steps
from _mainnet_e2e_stack import MainnetRunContext

from copytradeaster.domain.models import PosSide, Side, normalize_margin_type


async def run_s9_to_s10(ctx: MainnetRunContext) -> None:
    app, audit, pub_http = ctx.app, ctx.audit, ctx.pub_http
    PentagonSide, ScreenState, PositionTracker = (
        ctx.PentagonSide,
        ctx.ScreenState,
        ctx.PositionTracker,
    )
    btc_flt = ctx.filters_map["BTCUSDT"]
    # S9: REAL TIER-2 SIZE (0.008 BTC > $400) + Mid-Profit Hedge Parity (0.004 L / -0.004 S)
    # =====================================================================
    s9_t0 = time.perf_counter()
    s9a_start_ms = int(time.time() * 1000)
    eq_s9a = await ctx.check_equity(audit, "before_S9a")
    leader_eq_s9a = float((eq_s9a * D("100")).quantize(D("0.01")))
    btc_mark_s9a = await _fetch_live_mark(pub_http, "BTCUSDT")

    s9a_qty = D("0.008")
    enforce_qty_cap("BTCUSDT", s9a_qty)
    assert s9a_qty * btc_mark_s9a > TIER2_BTC_THRESHOLD_USDT, (
        f"0.008 BTC notional {s9a_qty * btc_mark_s9a} <= $400 Tier-2 threshold"
    )
    s9a_entry = round_tick(btc_mark_s9a * D("0.994"), btc_flt.tick_size)
    s9a_sl = round_tick(btc_mark_s9a * D("0.985"), btc_flt.tick_size, down=True)
    s9a_tp = round_tick(btc_mark_s9a * D("1.060"), btc_flt.tick_size)

    s9a_pos_data = ctx.build_scaled_leader_pos(
        "BTCUSDT",
        PentagonSide.LONG,
        target_follower_qty=s9a_qty,
        step=btc_flt.step_size,
        leverage=50,
        entry_price=s9a_entry,
        mark_price=btc_mark_s9a,
        extra_margin_follower_usdt=D("0.60"),
        sl_price=s9a_sl,
        tp_price=s9a_tp,
    )
    _, s9a_lat = await ctx.push_confirmed([s9a_pos_data], assets_value_usdt=leader_eq_s9a)

    p9a = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
    assert p9a is not None and p9a.position_amt == s9a_qty, f"S9a qty mismatch: {p9a}"
    assert p9a.leverage == 50 and normalize_margin_type(p9a.margin_type) == "ISOLATED"
    s9a_notional = (p9a.position_amt * p9a.entry_price).quantize(D("0.01"))
    assert s9a_notional > TIER2_BTC_THRESHOLD_USDT
    base_im_s9a = s9a_notional / D("50")
    assert p9a.isolated_wallet is not None and p9a.isolated_wallet > base_im_s9a + D("2.00"), (
        f"S9a entry_offset top-up missing: wallet={p9a.isolated_wallet} base={base_im_s9a}"
    )
    assert p9a.liquidation_price > 0 and p9a.liquidation_price < s9a_sl, (
        f"S9a Tier-2 liq={p9a.liquidation_price} MUST be safely below SL={s9a_sl}"
    )
    rep_s9a = await app.reconcile_all(reason="s9a-tier2-steady")
    assert rep_s9a.per_account == {FOLLOWER_ID: 0}, f"S9a steady cmds: {rep_s9a}"

    s9a_open_ord = await ctx.latest_exchange_order("BTCUSDT", "MARKET_OPEN")
    s9a_slip = compute_slippage_bps(Side.BUY, btc_mark_s9a, p9a.entry_price)
    ctx.tier2_btc_slippage_bps.append(str(s9a_slip))

    # Close Tier-2 0.008 BTC cleanly -> verify FLAT!
    btc_mark_s9a_close = await _fetch_live_mark(pub_http, "BTCUSDT")
    await ctx.push_confirmed(
        [],
        screen_state=ScreenState.NO_POSITIONS,
        position_count=0,
        assets_value_usdt=leader_eq_s9a,
    )
    await verify_all_flat_mainnet(
        audit, FOLLOWER_ID, watched_symbols=WATCHED_SYMBOLS, verification_rounds=1, sleep_s=0.0
    )
    s9a_close_ord = await ctx.latest_exchange_order("BTCUSDT", "MARKET_CLOSE")
    s9a_close_slip = (
        compute_slippage_bps(Side.SELL, btc_mark_s9a_close, s9a_close_ord.avg_price)
        if s9a_close_ord is not None and s9a_close_ord.avg_price > 0
        else D("0")
    )
    ctx.tier2_btc_slippage_bps.append(str(s9a_close_slip))
    s9a_fills = _summarize_fills(
        await _fetch_order_fills(audit, FOLLOWER_ID, "BTCUSDT", start_ms=s9a_start_ms - 5000)
    )

    # S9b: Mid-Profit Hedge Parity (0.004 LONG + -0.004 SHORT)
    eq_s9b = await ctx.check_equity(audit, "mid_S9b_before_hedge")
    leader_eq_s9b = float((eq_s9b * D("100")).quantize(D("0.01")))
    btc_mark_s9b = await _fetch_live_mark(pub_http, "BTCUSDT")
    s9b_qty = D("0.004")
    enforce_qty_cap("BTCUSDT", s9b_qty)

    l_entry = round_tick(btc_mark_s9b * D("0.985"), btc_flt.tick_size)
    l_sl = round_tick(btc_mark_s9b * D("0.978"), btc_flt.tick_size, down=True)
    l_tp = round_tick(btc_mark_s9b * D("1.060"), btc_flt.tick_size)
    s_entry = round_tick(btc_mark_s9b * D("1.003"), btc_flt.tick_size)
    s_sl = round_tick(btc_mark_s9b * D("1.015"), btc_flt.tick_size)
    s_tp = round_tick(btc_mark_s9b * D("0.960"), btc_flt.tick_size, down=True)

    s9b_long = ctx.build_scaled_leader_pos(
        "BTCUSDT",
        PentagonSide.LONG,
        target_follower_qty=s9b_qty,
        step=btc_flt.step_size,
        leverage=50,
        entry_price=l_entry,
        mark_price=btc_mark_s9b,
        extra_margin_follower_usdt=D("0.50"),
        sl_price=l_sl,
        tp_price=l_tp,
    )
    s9b_short = ctx.build_scaled_leader_pos(
        "BTCUSDT",
        PentagonSide.SHORT,
        target_follower_qty=s9b_qty,
        step=btc_flt.step_size,
        leverage=50,
        entry_price=s_entry,
        mark_price=btc_mark_s9b,
        extra_margin_follower_usdt=D("0.60"),
        sl_price=s_sl,
        tp_price=s_tp,
    )
    _, s9b_lat = await ctx.push_confirmed([s9b_long, s9b_short], assets_value_usdt=leader_eq_s9b)

    p9b_l = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
    p9b_s = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.SHORT)
    assert p9b_l is not None and p9b_l.position_amt == s9b_qty
    assert p9b_s is not None and p9b_s.position_amt == -s9b_qty
    assert p9b_l.leverage == 50 and p9b_s.leverage == 50
    assert p9b_l.liquidation_price > 0 and p9b_l.liquidation_price < l_sl, (
        f"S9b Long liq={p9b_l.liquidation_price} not below SL={l_sl}"
    )
    assert p9b_s.liquidation_price > s_sl, (
        f"S9b Short liq={p9b_s.liquidation_price} not above SL={s_sl}"
    )
    rep_s9b = await app.reconcile_all(reason="s9b-hedge-steady")
    assert rep_s9b.per_account == {FOLLOWER_ID: 0}, f"S9b steady cmds: {rep_s9b}"

    # Close BOTH hedge legs cleanly -> verify FLAT!
    await ctx.push_confirmed(
        [],
        screen_state=ScreenState.NO_POSITIONS,
        position_count=0,
        assets_value_usdt=leader_eq_s9b,
    )
    await verify_all_flat_mainnet(
        audit, FOLLOWER_ID, watched_symbols=WATCHED_SYMBOLS, verification_rounds=1, sleep_s=0.0
    )
    await ctx.check_equity(audit, "after_S9")
    ctx.results["scenarios"]["S9"] = {
        "status": "PASS",
        "duration_ms": round((time.perf_counter() - s9_t0) * 1000.0, 1),
        "tier2_0008": {
            "open_oid": int(s9a_open_ord.order_id) if s9a_open_ord else None,
            "close_oid": int(s9a_close_ord.order_id) if s9a_close_ord else None,
            "qty": str(p9a.position_amt),
            "notional_usdt": str(s9a_notional),
            "entry_price": str(p9a.entry_price),
            "isolated_wallet": str(p9a.isolated_wallet),
            "liquidation_price": str(p9a.liquidation_price),
            "sl_price": str(s9a_sl),
            "open_slippage_bps": str(s9a_slip),
            "close_slippage_bps": str(s9a_close_slip),
            "latency_ms": s9a_lat,
            "fills": s9a_fills,
        },
        "mid_profit_hedge_0004": {
            "long_qty": str(p9b_l.position_amt),
            "short_qty": str(p9b_s.position_amt),
            "long_wallet": str(p9b_l.isolated_wallet),
            "long_liq": str(p9b_l.liquidation_price),
            "long_sl": str(l_sl),
            "short_wallet": str(p9b_s.isolated_wallet),
            "short_liq": str(p9b_s.liquidation_price),
            "short_sl": str(s_sl),
            "latency_ms": s9b_lat,
        },
        "summary": (
            f"Tier-2 0.008 BTC (${s9a_notional}>$400) wallet={p9a.isolated_wallet} "
            f"liq={p9a.liquidation_price}<SL={s9a_sl} slip={s9a_slip}/{s9a_close_slip}bps; "
            f"Hedge +0.004/-0.004 liq parity verified"
        ),
    }
    print(f"[S9 PASS] {ctx.results['scenarios']['S9']['summary']}")

    # =====================================================================
    # S10: Real-Data Mini-Replay of Today's 17:42–18:08 MSK Crash Sequence (0.001–0.003 BTC)
    # =====================================================================
    s10_t0 = time.perf_counter()
    s10_start_ms = int(time.time() * 1000)
    eq_s10 = await ctx.check_equity(audit, "before_S10")
    leader_eq_s10 = float((eq_s10 * D("100")).quantize(D("0.01")))
    crash_source, crash_steps = load_crash_sequence_steps(LIVE_CRASH_LOG_PATH)

    replay_tracker = PositionTracker(confirm_frames=2)
    ctx.active_tracker_ref[0] = replay_tracker
    s10_step_records: list[dict[str, Any]] = []
    cum_extra_margin = D("0")
    s10_anchor_mark = await _fetch_live_mark(pub_http, "BTCUSDT")
    prev_s10_wallet: D | None = None
    prev_s10_liq: D | None = None

    for step in crash_steps:
        live_mark = await _fetch_live_mark(pub_http, "BTCUSDT")
        if step.action == "close":
            _, step_lat = await ctx.push_confirmed(
                [],
                screen_state=ScreenState.NO_POSITIONS,
                position_count=0,
                assets_value_usdt=leader_eq_s10,
                tracker_obj=replay_tracker,
            )
            assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG) is None
            close_ord = await ctx.latest_exchange_order("BTCUSDT", "MARKET_CLOSE")
            close_slip = (
                compute_slippage_bps(Side.SELL, live_mark, close_ord.avg_price)
                if close_ord is not None and close_ord.avg_price > 0
                else D("0")
            )
            s10_step_records.append(
                {
                    "step": step.step_no,
                    "source_ts_msk": step.source_timestamp_msk,
                    "action": step.action,
                    "qty": "0",
                    "order_id": int(close_ord.order_id) if close_ord else None,
                    "latency_ms": step_lat,
                    "slippage_bps": str(close_slip),
                }
            )
            continue

        if step.action == "open":
            cum_extra_margin = step.extra_margin_delta_usdt
        elif step.action == "partial_close":
            cum_extra_margin = (cum_extra_margin * D("0.5")).quantize(D("0.01"))
        elif step.action in {"scale_in", "add_margin"}:
            cum_extra_margin = (cum_extra_margin + step.extra_margin_delta_usdt).quantize(D("0.01"))

        sl_px = (
            round_tick(
                s10_anchor_mark * (D("1") - step.sl_offset_pct),
                btc_flt.tick_size,
                down=True,
            )
            if step.sl_offset_pct is not None
            else None
        )
        if sl_px is not None and sl_px >= live_mark * D("0.99"):
            sl_px = round_tick(live_mark * D("0.97"), btc_flt.tick_size, down=True)

        step_pos = ctx.build_scaled_leader_pos(
            "BTCUSDT",
            PentagonSide.LONG,
            target_follower_qty=step.target_btc_qty,
            step=btc_flt.step_size,
            leverage=50,
            entry_price=s10_anchor_mark,
            mark_price=live_mark,
            extra_margin_follower_usdt=cum_extra_margin,
            sl_price=sl_px,
            tp_price=None,
        )
        _, step_lat = await ctx.push_confirmed(
            [step_pos],
            assets_value_usdt=leader_eq_s10,
            tracker_obj=replay_tracker,
        )
        live_p = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
        assert live_p is not None and live_p.position_amt == step.target_btc_qty, (
            f"S10 step {step.step_no} ({step.action}) qty={live_p} != {step.target_btc_qty}"
        )
        if step.action == "add_margin" and prev_s10_wallet is not None:
            assert (
                live_p.isolated_wallet is not None
                and live_p.isolated_wallet >= prev_s10_wallet + D("1.00")
            ), (
                f"S10 defensive margin top-up missing: "
                f"before={prev_s10_wallet} after={live_p.isolated_wallet}"
            )
            if prev_s10_liq is not None and prev_s10_liq > 0:
                assert live_p.liquidation_price < prev_s10_liq
        prev_s10_wallet = live_p.isolated_wallet
        prev_s10_liq = live_p.liquidation_price
        rec: dict[str, Any] = {
            "step": step.step_no,
            "source_ts_msk": step.source_timestamp_msk,
            "action": step.action,
            "qty": str(live_p.position_amt),
            "isolated_wallet": str(live_p.isolated_wallet),
            "liquidation_price": str(live_p.liquidation_price),
            "sl_price": str(sl_px) if sl_px is not None else None,
            "latency_ms": step_lat,
        }
        if step.action in {"open", "scale_in"}:
            ord_obj = await ctx.latest_exchange_order("BTCUSDT", "MARKET_OPEN")
            rec["order_id"] = int(ord_obj.order_id) if ord_obj else None
            if ord_obj is not None and ord_obj.avg_price > 0:
                rec["slippage_bps"] = str(
                    compute_slippage_bps(Side.BUY, live_mark, ord_obj.avg_price)
                )
        elif step.action == "partial_close":
            ord_obj = await ctx.latest_exchange_order("BTCUSDT", "MARKET_CLOSE")
            rec["order_id"] = int(ord_obj.order_id) if ord_obj else None
            if ord_obj is not None and ord_obj.avg_price > 0:
                rec["slippage_bps"] = str(
                    compute_slippage_bps(Side.SELL, live_mark, ord_obj.avg_price)
                )
        elif step.action == "sl_trail":
            stops = await _leg_orders(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET")
            assert len(stops) == 1 and stops[0].stop_price == sl_px
            rec["stop_order_id"] = int(stops[0].order_id)
        s10_step_records.append(rec)

    await verify_all_flat_mainnet(
        audit, FOLLOWER_ID, watched_symbols=WATCHED_SYMBOLS, verification_rounds=1, sleep_s=0.0
    )
    s10_fills = _summarize_fills(
        await _fetch_order_fills(audit, FOLLOWER_ID, "BTCUSDT", start_ms=s10_start_ms - 5000)
    )
    await ctx.check_equity(audit, "after_S10")
    ctx.results["scenarios"]["S10"] = {
        "status": "PASS",
        "duration_ms": round((time.perf_counter() - s10_t0) * 1000.0, 1),
        "crash_sequence_source": crash_source,
        "steps_executed": len(s10_step_records),
        "steps": s10_step_records,
        "fills": s10_fills,
        "summary": (
            f"{len(s10_step_records)} crash steps replayed ({crash_source}), "
            f"total fee={s10_fills['commission']} USDT, 100% FLAT"
        ),
    }
    print(f"[S10 PASS] {ctx.results['scenarios']['S10']['summary']}")
