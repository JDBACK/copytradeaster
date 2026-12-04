"""AsterDex Mainnet E2E scenarios S1–S3: open parity, TP/SL trails, margin sync, scale-in."""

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
from _mainnet_e2e_guards import FOLLOWER_ID, compute_slippage_bps, round_tick
from _mainnet_e2e_stack import MainnetRunContext

from copytradeaster.domain.models import PosSide, Side, normalize_margin_type


async def run_s1_to_s3(ctx: MainnetRunContext) -> Any:
    app, audit, pub_http = ctx.app, ctx.audit, ctx.pub_http
    PentagonSide, btc_flt = ctx.PentagonSide, ctx.filters_map["BTCUSDT"]
    # S1: SignalBridge + PositionTracker(2) Open (0.001 BTC LONG 50x) + Margin Parity
    # =====================================================================
    s1_t0 = time.perf_counter()
    s1_start_ms = int(time.time() * 1000)
    eq_s1 = await ctx.check_equity(audit, "before_S1")
    btc_mark_s1 = await _fetch_live_mark(pub_http, "BTCUSDT")
    leader_eq_s1 = float((eq_s1 * D("100")).quantize(D("0.01")))

    btc_long_s1 = ctx.build_scaled_leader_pos(
        "BTCUSDT",
        PentagonSide.LONG,
        target_follower_qty=D("0.001"),
        step=btc_flt.step_size,
        leverage=50,
        entry_price=btc_mark_s1,
        mark_price=btc_mark_s1,
        extra_margin_follower_usdt=D("1.50"),
        sl_price=None,
        tp_price=None,
    )
    _, s1_lat_ms = await ctx.push_confirmed([btc_long_s1], assets_value_usdt=leader_eq_s1)

    assert app.ready is True and app._master_entry_admitted() is True
    pos_s1 = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
    assert pos_s1 is not None and pos_s1.position_amt == D("0.001"), f"S1 pos={pos_s1}"
    assert normalize_margin_type(pos_s1.margin_type) == "ISOLATED"
    assert pos_s1.leverage == 50
    base_im_s1 = D("0.001") * pos_s1.entry_price / D("50")
    assert pos_s1.isolated_wallet is not None and pos_s1.isolated_wallet >= base_im_s1 + D(
        "1.00"
    ), f"S1 margin parity top-up missing: wallet={pos_s1.isolated_wallet} base={base_im_s1}"
    assert await _leg_orders(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET") == []
    assert (
        await _leg_orders(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "TAKE_PROFIT_MARKET") == []
    )

    # Steady-state reconcile MUST emit 0 commands (proves uPnL immunity & 0 SAFETY_NAKED).
    await asyncio.sleep(1.0)
    rep_s1 = await app.reconcile_all(reason="s1-steady")
    assert rep_s1.per_account == {FOLLOWER_ID: 0}, f"S1 steady sweep cmds: {rep_s1}"

    s1_open_ord = await ctx.latest_exchange_order("BTCUSDT", "MARKET_OPEN")
    s1_open_oid = int(s1_open_ord.order_id) if s1_open_ord is not None else None
    s1_slip = compute_slippage_bps(Side.BUY, btc_mark_s1, pos_s1.entry_price)
    ctx.small_btc_slippage_bps.append(str(s1_slip))
    s1_fills = _summarize_fills(
        await _fetch_order_fills(
            audit, FOLLOWER_ID, "BTCUSDT", start_ms=s1_start_ms - 5000, order_id=s1_open_oid
        )
    )
    await ctx.check_equity(audit, "after_S1")
    ctx.results["scenarios"]["S1"] = {
        "status": "PASS",
        "duration_ms": round((time.perf_counter() - s1_t0) * 1000.0, 1),
        "bridge_latency_ms": s1_lat_ms,
        "order_id": s1_open_oid,
        "qty": str(pos_s1.position_amt),
        "leverage": pos_s1.leverage,
        "entry_price": str(pos_s1.entry_price),
        "ref_mark": str(btc_mark_s1),
        "slippage_bps": str(s1_slip),
        "isolated_wallet": str(pos_s1.isolated_wallet),
        "liquidation_price": str(pos_s1.liquidation_price),
        "steady_sweep_cmds": rep_s1.per_account[FOLLOWER_ID],
        "fills": s1_fills,
        "summary": (
            f"0.001 BTC LONG 50x ISO oid={s1_open_oid} wallet={pos_s1.isolated_wallet} "
            f"slip={s1_slip}bps lat={s1_lat_ms}ms fee={s1_fills['commission']} steady=0"
        ),
    }
    print(f"[S1 PASS] {ctx.results['scenarios']['S1']['summary']}")

    # =====================================================================
    # S2: TP/SL Attach + Rapid Replace-Before-Cancel SL Trail x3 + Live Margin Top-Up (+$1.50)
    # =====================================================================
    s2_t0 = time.perf_counter()
    await ctx.check_equity(audit, "before_S2")
    btc_mark_s2 = await _fetch_live_mark(pub_http, "BTCUSDT")
    sl1 = round_tick(btc_mark_s2 * D("0.960"), btc_flt.tick_size, down=True)
    tp1 = round_tick(btc_mark_s2 * D("1.060"), btc_flt.tick_size)

    cur_btc_long = btc_long_s1.model_copy(
        update={
            "mark_price": float(btc_mark_s2),
            "sl_price": float(sl1),
            "tp_price": float(tp1),
        }
    )
    await ctx.push_confirmed([cur_btc_long], assets_value_usdt=leader_eq_s1)

    stops_s2 = await _leg_orders(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET")
    tps_s2 = await _leg_orders(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "TAKE_PROFIT_MARKET")
    assert len(stops_s2) == 1 and stops_s2[0].stop_price == sl1
    assert len(tps_s2) == 1 and tps_s2[0].stop_price == tp1
    tp1_oid = int(tps_s2[0].order_id)

    trail_evidence: list[dict[str, Any]] = []
    prev_sl_oid = int(stops_s2[0].order_id)
    prev_sl_coid = str(stops_s2[0].client_order_id)
    sl_cur = sl1
    for step_idx in range(1, 4):
        sl_next = round_tick(sl_cur + D("50"), btc_flt.tick_size)
        assert sl_next < btc_mark_s2 * D("0.99")
        cur_btc_long = cur_btc_long.model_copy(update={"sl_price": float(sl_next)})
        _, trail_lat = await ctx.push_confirmed([cur_btc_long], assets_value_usdt=leader_eq_s1)

        live_stops = await _leg_orders(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET")
        live_tps = await _leg_orders(
            audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "TAKE_PROFIT_MARKET"
        )
        assert len(live_stops) == 1 and live_stops[0].stop_price == sl_next
        assert int(live_stops[0].order_id) != prev_sl_oid
        assert len(live_tps) == 1 and int(live_tps[0].order_id) == tp1_oid
        old_q = await audit.query_order(FOLLOWER_ID, "BTCUSDT", orig_client_order_id=prev_sl_coid)
        assert old_q is None or old_q.status in {"CANCELED", "EXPIRED"}

        # Verify replace-before-cancel order in durable execution_commands journal!
        new_row = await app.db.fetchone(
            "SELECT rowid, status FROM execution_commands WHERE client_order_id=?",
            (str(live_stops[0].client_order_id),),
        )
        cancel_row = await app.db.fetchone(
            "SELECT rowid, status FROM execution_commands "
            "WHERE account_id=? AND kind='CANCEL_ORDER' AND payload LIKE ? "
            "ORDER BY rowid DESC LIMIT 1",
            (FOLLOWER_ID, f"%{prev_sl_coid}%"),
        )
        assert new_row is not None and cancel_row is not None
        assert str(new_row["status"]) == "CONFIRMED"
        assert str(cancel_row["status"]) == "CONFIRMED"
        assert int(new_row["rowid"]) < int(cancel_row["rowid"]), (
            f"S2 replace-before-cancel order violation: new={new_row} cancel={cancel_row}"
        )
        trail_evidence.append(
            {
                "trail": step_idx,
                "old_oid": prev_sl_oid,
                "new_oid": int(live_stops[0].order_id),
                "new_sl": str(sl_next),
                "latency_ms": trail_lat,
                "new_before_cancel_proved": True,
            }
        )
        prev_sl_oid = int(live_stops[0].order_id)
        prev_sl_coid = str(live_stops[0].client_order_id)
        sl_cur = sl_next

    # Live Margin Top-Up (+$1.50 follower margin -> lowers liquidationPrice below SL!)
    pos_before_topup = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
    assert pos_before_topup is not None and pos_before_topup.isolated_wallet is not None
    wallet_before_s2 = pos_before_topup.isolated_wallet
    liq_before_s2 = pos_before_topup.liquidation_price

    leader_add_s2 = float(
        (D("1.50") * (D(str(cur_btc_long.size)) / D("0.001"))).quantize(D("0.01"))
    )
    cur_btc_long = cur_btc_long.model_copy(
        update={"margin_usdt": round(cur_btc_long.margin_usdt + leader_add_s2, 2)}
    )
    await ctx.push_confirmed([cur_btc_long], assets_value_usdt=leader_eq_s1)

    pos_after_topup = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
    assert pos_after_topup is not None and pos_after_topup.isolated_wallet is not None
    assert pos_after_topup.isolated_wallet >= wallet_before_s2 + D("1.20"), (
        f"S2 margin top-up failed: before={wallet_before_s2} "
        f"after={pos_after_topup.isolated_wallet}"
    )
    assert pos_after_topup.liquidation_price < liq_before_s2, (
        f"S2 liq did not drop: before={liq_before_s2} after={pos_after_topup.liquidation_price}"
    )
    assert pos_after_topup.liquidation_price < sl_cur, (
        f"S2 liq {pos_after_topup.liquidation_price} not below SL {sl_cur}"
    )
    rep_s2 = await app.reconcile_all(reason="s2-steady")
    assert rep_s2.per_account == {FOLLOWER_ID: 0}, f"S2 steady sweep cmds: {rep_s2}"

    await ctx.check_equity(audit, "after_S2")
    ctx.results["scenarios"]["S2"] = {
        "status": "PASS",
        "duration_ms": round((time.perf_counter() - s2_t0) * 1000.0, 1),
        "tp_oid": tp1_oid,
        "tp_price": str(tp1),
        "sl_trails": trail_evidence,
        "wallet_before": str(wallet_before_s2),
        "wallet_after": str(pos_after_topup.isolated_wallet),
        "liq_before": str(liq_before_s2),
        "liq_after": str(pos_after_topup.liquidation_price),
        "sl_final": str(sl_cur),
        "summary": (
            f"TP oid={tp1_oid}, 3x replace-before-cancel SL trails (0 dupes), "
            f"wallet {wallet_before_s2}->{pos_after_topup.isolated_wallet}, "
            f"liq {liq_before_s2}->{pos_after_topup.liquidation_price} < SL {sl_cur}"
        ),
    }
    print(f"[S2 PASS] {ctx.results['scenarios']['S2']['summary']}")

    # =====================================================================
    # S3: Scale-In (0.001 -> 0.002 BTC) w/ Elevated Wallet + Margin Sync + Partial Close
    # =====================================================================
    s3_t0 = time.perf_counter()
    s3_start_ms = int(time.time() * 1000)
    eq_s3 = await ctx.check_equity(audit, "before_S3")
    btc_mark_s3 = await _fetch_live_mark(pub_http, "BTCUSDT")
    leader_eq_s3 = float((eq_s3 * D("100")).quantize(D("0.01")))

    # Target 0.002 BTC with total extra margin $4.60 (~$7.00 total wallet > ~$5.40 pre-sync).
    btc_long_s3a = ctx.build_scaled_leader_pos(
        "BTCUSDT",
        PentagonSide.LONG,
        target_follower_qty=D("0.002"),
        step=btc_flt.step_size,
        leverage=50,
        entry_price=btc_mark_s3,
        mark_price=btc_mark_s3,
        extra_margin_follower_usdt=D("4.60"),
        sl_price=sl_cur,
        tp_price=tp1,
    )
    _, s3a_lat = await ctx.push_confirmed([btc_long_s3a], assets_value_usdt=leader_eq_s3)

    pos_s3a = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
    assert pos_s3a is not None and pos_s3a.position_amt == D("0.002"), (
        f"S3 scale-in failed: pos={pos_s3a}"
    )
    assert pos_s3a.isolated_wallet is not None
    assert pos_s3a.isolated_wallet > pos_after_topup.isolated_wallet + D("2.00"), (
        f"S3 post-scale margin sync missing: wallet={pos_s3a.isolated_wallet} "
        f"prev={pos_after_topup.isolated_wallet}"
    )
    s3a_ord = await ctx.latest_exchange_order("BTCUSDT", "MARKET_OPEN")
    rep_s3a = await app.reconcile_all(reason="s3a-steady")
    assert rep_s3a.per_account == {FOLLOWER_ID: 0}, f"S3a steady cmds: {rep_s3a}"

    # Partial Close: 0.002 -> 0.001 BTC
    btc_long_s3b = ctx.build_scaled_leader_pos(
        "BTCUSDT",
        PentagonSide.LONG,
        target_follower_qty=D("0.001"),
        step=btc_flt.step_size,
        leverage=50,
        entry_price=btc_mark_s3,
        mark_price=btc_mark_s3,
        extra_margin_follower_usdt=D("1.80"),
        sl_price=sl_cur,
        tp_price=tp1,
    )
    _, s3b_lat = await ctx.push_confirmed([btc_long_s3b], assets_value_usdt=leader_eq_s3)
    pos_s3b = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
    assert pos_s3b is not None and pos_s3b.position_amt == D("0.001"), (
        f"S3 partial close failed: pos={pos_s3b}"
    )
    s3b_ord = await ctx.latest_exchange_order("BTCUSDT", "MARKET_CLOSE")
    cur_btc_long = btc_long_s3b

    s3_fills = _summarize_fills(
        await _fetch_order_fills(audit, FOLLOWER_ID, "BTCUSDT", start_ms=s3_start_ms - 5000)
    )
    await ctx.check_equity(audit, "after_S3")
    ctx.results["scenarios"]["S3"] = {
        "status": "PASS",
        "duration_ms": round((time.perf_counter() - s3_t0) * 1000.0, 1),
        "scale_in_oid": int(s3a_ord.order_id) if s3a_ord is not None else None,
        "partial_close_oid": int(s3b_ord.order_id) if s3b_ord is not None else None,
        "qty_scaled": str(pos_s3a.position_amt),
        "wallet_scaled": str(pos_s3a.isolated_wallet),
        "qty_after_partial": str(pos_s3b.position_amt),
        "scale_in_lat_ms": s3a_lat,
        "partial_close_lat_ms": s3b_lat,
        "fills": s3_fills,
        "summary": (
            f"0.001->0.002 (wallet={pos_s3a.isolated_wallet}) -> 0.001 BTC, "
            f"lat={s3a_lat}/{s3b_lat}ms"
        ),
    }
    print(f"[S3 PASS] {ctx.results['scenarios']['S3']['summary']}")

    return cur_btc_long
