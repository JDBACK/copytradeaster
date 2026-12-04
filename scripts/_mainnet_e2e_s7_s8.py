"""AsterDex Mainnet E2E scenarios S7–S8: live STOP_MARKET re-entry and stale watchdog."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal as D
from typing import Any

import httpx
from _mainnet_e2e_exchange import (
    _fetch_live_mark,
    _fetch_order_fills,
    _find_pos,
    _leg_orders,
    _summarize_fills,
)
from _mainnet_e2e_flatten import verify_all_flat_mainnet
from _mainnet_e2e_guards import FOLLOWER_ID, OWNER_TG_ID, WATCHED_SYMBOLS, round_tick
from _mainnet_e2e_stack import MainnetRunContext

from copytradeaster.bridge import HEALTH_PATH
from copytradeaster.bridge.protocol import BridgePositionPayload
from copytradeaster.bridge.source import _to_position_state
from copytradeaster.domain.models import PosSide
from copytradeaster.notifications.worker import reentry_keyboard


async def run_s7_to_s8(
    ctx: MainnetRunContext, cur_btc_long: Any, eth_scaled_s6: Any, leader_eq_s6: float
) -> None:
    app, audit, runtime, service, pub_http = (
        ctx.app,
        ctx.audit,
        ctx.runtime,
        ctx.service,
        ctx.pub_http,
    )
    ScreenState, btc_flt = ctx.ScreenState, ctx.filters_map["BTCUSDT"]
    # S7: Real Mainnet STOP_MARKET Trigger + External Close Latch + Re-Entry Prompt + Confirm
    # =====================================================================
    s7_t0 = time.perf_counter()
    s7_start_ms = int(time.time() * 1000)
    await ctx.check_equity(audit, "before_S7")
    assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG) is not None

    filled_sl_order_id: int | None = None
    filled_sl_coid: str | None = None
    tracked_sl_coids: list[str] = []
    sl_deadline = time.monotonic() + 120.0
    ratchet_step = 0
    last_eq_check = time.monotonic()

    while time.monotonic() < sl_deadline:
        if time.monotonic() - last_eq_check >= 15.0:
            await ctx.check_equity(audit, f"S7_wait_{ratchet_step}")
            last_eq_check = time.monotonic()

        live_pos = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
        if live_pos is None:
            for cand_coid in reversed(tracked_sl_coids):
                q = await audit.query_order(FOLLOWER_ID, "BTCUSDT", orig_client_order_id=cand_coid)
                if q is not None and str(q.status).upper() == "FILLED":
                    filled_sl_order_id = int(q.order_id)
                    filled_sl_coid = cand_coid
                    break
            if filled_sl_order_id is None:
                active_tr = await app.trades.active_trade("BTCUSDT", "LONG")
                if active_tr is not None:
                    for lnk in reversed(await app.links.by_trade(int(active_tr["trade_id"]))):
                        if lnk["account_id"] == FOLLOWER_ID and lnk["kind"] == "PLACE_STOP":
                            coid = str(lnk["follower_client_order_id"])
                            q = await audit.query_order(
                                FOLLOWER_ID, "BTCUSDT", orig_client_order_id=coid
                            )
                            if q is not None and str(q.status).upper() == "FILLED":
                                filled_sl_order_id = int(q.order_id)
                                filled_sl_coid = coid
                                break
            if filled_sl_order_id is not None:
                break
            raise AssertionError(
                "S7: BTCUSDT:LONG became flat without confirmed FILLED bot STOP_MARKET"
            )

        mark_now = await _fetch_live_mark(pub_http, "BTCUSDT")
        elapsed_wait = time.monotonic() - (sl_deadline - 120.0)
        offset = D("5.0") if elapsed_wait < 20.0 else D("2.0")
        tight_sl = round_tick(mark_now - offset, btc_flt.tick_size, down=True)
        if tight_sl >= mark_now - btc_flt.tick_size:
            tight_sl = round_tick(
                mark_now - btc_flt.tick_size * D("2"), btc_flt.tick_size, down=True
            )

        existing_stops = await _leg_orders(
            audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET"
        )
        for s_ord in existing_stops:
            if s_ord.client_order_id not in tracked_sl_coids:
                tracked_sl_coids.append(s_ord.client_order_id)

        need_ratchet = not existing_stops or (tight_sl > existing_stops[-1].stop_price + D("1.0"))
        if need_ratchet:
            ratchet_step += 1
            cur_btc_long = cur_btc_long.model_copy(
                update={"mark_price": float(mark_now), "sl_price": float(tight_sl)}
            )
            print(f"[S7 ratchet #{ratchet_step}] mark={mark_now} pushing tight SL={tight_sl}")
            await ctx.push_confirmed(
                [cur_btc_long, eth_scaled_s6],
                position_count=2,
                assets_value_usdt=leader_eq_s6,
            )
            for s_ord in await _leg_orders(
                audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET"
            ):
                if s_ord.client_order_id not in tracked_sl_coids:
                    tracked_sl_coids.append(s_ord.client_order_id)

        await asyncio.sleep(2.0)

    assert filled_sl_order_id is not None and filled_sl_coid is not None, (
        "S7 timed out waiting for live Mainnet STOP_MARKET trigger"
    )
    assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG) is None

    # Reconcile -> observe own-SL close, keep auto re-entry OFF, emit durable REENTRY_PROMPT!
    await runtime.reconcile_all()
    assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG) is None

    pending_prompts = await app.reentry_prompts.pending_for_account(FOLLOWER_ID)
    assert len(pending_prompts) == 1, f"S7 expected 1 prompt, got {pending_prompts}"
    prompt = pending_prompts[0]
    assert prompt.symbol == "BTCUSDT" and prompt.pos_side == "LONG" and prompt.cause == "SL"
    assert prompt.telegram_user_id == OWNER_TG_ID

    outbox_prompts = await app.db.fetchall(
        "SELECT * FROM notification_outbox WHERE account_id=? AND kind='REENTRY_PROMPT'",
        (FOLLOWER_ID,),
    )
    assert len(outbox_prompts) == 1
    assert outbox_prompts[0]["action"] == "reentry_prompt"
    assert outbox_prompts[0]["trade_ref"] == prompt.token
    kb = reentry_keyboard(prompt.token)
    assert kb is not None
    kb_labels = [btn.text for row in kb.inline_keyboard for btn in row]
    assert kb_labels == ["🔄 Перезайти обратно", "⏭ Пропустить"]

    rep_s7_hold = await app.reconcile_all(reason="s7-hold-flat")
    assert rep_s7_hold.per_account == {FOLLOWER_ID: 0}
    assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG) is None

    # Restore safe SL on leader (must NOT auto-reenter latched follower!).
    mark_reenter = await _fetch_live_mark(pub_http, "BTCUSDT")
    safe_reenter_sl = round_tick(mark_reenter * D("0.960"), btc_flt.tick_size, down=True)
    cur_btc_long = cur_btc_long.model_copy(
        update={"mark_price": float(mark_reenter), "sl_price": float(safe_reenter_sl)}
    )
    await ctx.push_confirmed(
        [cur_btc_long, eth_scaled_s6],
        position_count=2,
        assets_value_usdt=leader_eq_s6,
    )
    assert await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG) is None

    # Operator confirms re-entry -> immediate live Mainnet re-entry + fresh STOP_MARKET!
    decision = await service.confirm_reentry(OWNER_TG_ID, prompt.token)
    assert decision.decision == "confirmed" and decision.cause == "SL"

    pos_s7_re = await _find_pos(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG)
    assert pos_s7_re is not None and pos_s7_re.position_amt == D("0.001")
    re_stops = await _leg_orders(audit, FOLLOWER_ID, "BTCUSDT", PosSide.LONG, "STOP_MARKET")
    assert len(re_stops) == 1 and re_stops[0].stop_price == safe_reenter_sl
    re_ord = await ctx.latest_exchange_order("BTCUSDT", "MARKET_OPEN")
    s7_sl_fills = _summarize_fills(
        await _fetch_order_fills(
            audit,
            FOLLOWER_ID,
            "BTCUSDT",
            start_ms=s7_start_ms - 5000,
            order_id=filled_sl_order_id,
        )
    )

    await ctx.check_equity(audit, "after_S7")
    ctx.results["scenarios"]["S7"] = {
        "status": "PASS",
        "duration_ms": round((time.perf_counter() - s7_t0) * 1000.0, 1),
        "ratchet_steps": ratchet_step,
        "filled_sl_oid": filled_sl_order_id,
        "filled_sl_fills": s7_sl_fills,
        "kb_labels": kb_labels,
        "reentered_qty": str(pos_s7_re.position_amt),
        "reentered_oid": int(re_ord.order_id) if re_ord is not None else None,
        "reentered_sl_oid": int(re_stops[0].order_id),
        "summary": (
            f"Real Mainnet STOP_MARKET FILLED oid={filled_sl_order_id} "
            f"(ratchets={ratchet_step}), auto-reentry=OFF, REENTRY_PROMPT 2-btn -> "
            f"confirm_reentry re-opened 0.001 BTC + fresh SL oid={re_stops[0].order_id}"
        ),
    }
    print(f"[S7 PASS] {ctx.results['scenarios']['S7']['summary']}")

    # =====================================================================
    # S8: Stale Heartbeat Watchdog (4s -> Close-Only blocking XAUUSDT -> Recovery READY)
    # =====================================================================
    s8_t0 = time.perf_counter()
    await ctx.check_equity(audit, "before_S8")
    await ctx.publisher.close()
    ctx.publisher = None

    stale_deadline = time.monotonic() + 12.0
    while time.monotonic() < stale_deadline:
        await app._check_bridge_health()
        if not app.ready and not app._master_entry_admitted():
            break
        await asyncio.sleep(0.5)
    assert app.ready is False and app._master_entry_admitted() is False
    assert await app.settings.get_flag("degraded_reason") == "bridge-stale"

    auth_headers = {"Authorization": f"Bearer {ctx.bridge_token}"}
    async with httpx.AsyncClient(base_url=app.bridge_server.base_url, timeout=5.0) as bcli:
        health_stale = (await bcli.get(HEALTH_PATH, headers=auth_headers)).json()
        assert health_stale["bridge_stale"] is True

    # Attempt reconcile with new XAUUSDT leg while stale -> MUST block entry (0 XAUUSDT)!
    xau_mark = await _fetch_live_mark(pub_http, "XAUUSDT")
    stale_snap = app.bridge_source.state.snapshot_copy()
    xau_key, xau_pos_state = _to_position_state(
        BridgePositionPayload.model_validate(
            {
                "symbol": "XAUUSDT",
                "pos_side": "LONG",
                "margin_type": "ISOLATED",
                "leverage": 10,
                "qty": "0.1",
                "entry_price": format(xau_mark, "f"),
                "mark_price": format(xau_mark, "f"),
                "margin_usdt": "500",
                "deposit_share": "0.20000000",
            }
        )
    )
    stale_snap.positions[xau_key] = xau_pos_state
    await app.reconciler.reconcile(stale_snap, reason="s8-stale-block-xau")
    assert await _find_pos(audit, FOLLOWER_ID, "XAUUSDT", PosSide.LONG) is None

    # Restart publisher -> new-epoch heartbeat alone MUST keep bridge stale until resync!
    ctx.publisher = ctx.SignalBridgePublisher(
        base_url=app.bridge_server.base_url,
        token=ctx.bridge_token,
        heartbeat_seconds=1.5,
        timeout_seconds=10.0,
        state_provider=lambda: (True, len(ctx.active_tracker_ref[0].active_positions)),
    )
    await ctx.publisher.start()
    hb_deadline = time.monotonic() + 6.0
    while time.monotonic() < hb_deadline:
        if app.bridge_source._resync_required:
            break
        await asyncio.sleep(0.15)
    assert app.bridge_source._resync_required is True
    assert app.bridge_source.is_fresh() is False
    assert app.ready is False and app._master_entry_admitted() is False

    # Deliver fresh master-state frame under the new epoch -> resync & recover READY!
    await ctx.push_confirmed(
        [cur_btc_long, eth_scaled_s6],
        position_count=2,
        assets_value_usdt=leader_eq_s6,
    )
    rec_deadline = time.monotonic() + 10.0
    while time.monotonic() < rec_deadline:
        if app.ready and app._master_entry_admitted() and app.bridge_source.is_fresh():
            break
        await asyncio.sleep(0.2)
    assert app.bridge_source._resync_required is False
    assert app.bridge_source.is_fresh() is True
    assert app.ready is True and app._master_entry_admitted() is True

    # Clean close all legs before S9 Tier-2 size test so full ~24 USDT equity is free!
    await ctx.push_confirmed(
        [],
        screen_state=ScreenState.NO_POSITIONS,
        position_count=0,
        assets_value_usdt=leader_eq_s6,
    )
    await verify_all_flat_mainnet(
        audit, FOLLOWER_ID, watched_symbols=WATCHED_SYMBOLS, verification_rounds=1, sleep_s=0.0
    )
    await ctx.check_equity(audit, "after_S8")
    ctx.results["scenarios"]["S8"] = {
        "status": "PASS",
        "duration_ms": round((time.perf_counter() - s8_t0) * 1000.0, 1),
        "stale_blocked_xau": True,
        "new_epoch_hb_required_resync": True,
        "recovered_ready": True,
        "summary": (
            "bridge_stale=4s -> Close-Only blocked XAUUSDT -> new-epoch hb held stale -> "
            "master-state resync READY"
        ),
    }
    print(f"[S8 PASS] {ctx.results['scenarios']['S8']['summary']}")
