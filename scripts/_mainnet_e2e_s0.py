"""AsterDex Mainnet E2E scenario S0: account bootstrap and Post-Only GTX zero-fee proof."""

from __future__ import annotations

import asyncio
import os
import time
from decimal import Decimal as D
from pathlib import Path

from _mainnet_e2e_exchange import (
    _fetch_order_fills,
    _parse_ip_whitelist,
    _place_gtx_with_retries,
    _summarize_fills,
)
from _mainnet_e2e_flatten import compute_total_equity_usdt, verify_all_flat_mainnet
from _mainnet_e2e_guards import (
    E2E_DB_PATH,
    FOLLOWER_ID,
    HARD_MAX_LOSS_USDT,
    MAINNET_REST_URL,
    MAINNET_TRADING_CHAIN_ID,
    WATCHED_SYMBOLS,
    LossCircuitBreaker,
)
from _mainnet_e2e_stack import MainnetRunContext

from copytradeaster.aster.rate_limits import RateLimits
from copytradeaster.aster.trading_api import AsterClient
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import PosSide, Side
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import NonceStore


async def run_s0_bootstrap(ctx: MainnetRunContext) -> list[str]:
    s0_t0 = time.perf_counter()
    s0_start_ms = int(time.time() * 1000)
    pre_db = Database(E2E_DB_PATH)
    await pre_db.connect()
    agent_ip_tokens: list[str] = []
    try:
        pre_creds = SqliteCredentials(
            pre_db,
            bytes.fromhex(ctx.enc_key_hex),
            trading_chain_id=MAINNET_TRADING_CHAIN_ID,
        )
        await pre_creds.load()
        pre_client = AsterClient(
            ctx.audit_http,
            MAINNET_REST_URL,
            RateLimits(2400, 1200, 300),
            pre_creds,
            pre_creds,
            NonceStore(pre_db),
            dry_run=False,
        )

        # Refuse to run if account is NOT flat at start (never clobber user trades!).
        pre_audit = await verify_all_flat_mainnet(
            pre_client,
            FOLLOWER_ID,
            watched_symbols=WATCHED_SYMBOLS,
            verification_rounds=1,
            sleep_s=0.0,
        )
        assert pre_audit.is_flat
        ctx.orders_authorized_and_started = True

        start_equity, start_wallet = await compute_total_equity_usdt(pre_client, FOLLOWER_ID)
        if start_equity < D("18"):
            raise RuntimeError(f"Mainnet starting equity too low for S0–S10: {start_equity}")
        ctx.breaker = LossCircuitBreaker(start_equity, HARD_MAX_LOSS_USDT)
        await ctx.check_equity(pre_client, "before_S0")

        agent_dto = await pre_client.agent(FOLLOWER_ID)
        agent_ip_tokens = _parse_ip_whitelist(agent_dto.ip_whitelist)
        print(
            f"[S0 AGENT] name={agent_dto.agent_name} read={agent_dto.can_read} "
            f"perp={agent_dto.can_perp_trade} withdraw={agent_dto.can_withdraw} "
            f"ip_whitelist_count={len(agent_ip_tokens)}"
        )

        multi_before = await pre_client.get_multi_assets_mode(FOLLOWER_ID)
        if multi_before:
            await pre_client.set_multi_assets_mode(FOLLOWER_ID, False)
        multi_after = await pre_client.get_multi_assets_mode(FOLLOWER_ID)
        assert multi_after is False, f"S0 multiAssetsMargin stayed {multi_after}"

        dual_before = await pre_client.get_position_mode(FOLLOWER_ID)
        if not dual_before:
            await pre_client.set_position_mode(FOLLOWER_ID, True)
        dual_after = await pre_client.get_position_mode(FOLLOWER_ID)
        assert dual_after is True, f"S0 dualSidePosition stayed {dual_after}"

        await pre_client.set_margin_type(FOLLOWER_ID, "BTCUSDT", "ISOLATED")
        await pre_client.set_leverage(FOLLOWER_ID, "BTCUSDT", 50)

        ex_info = await pre_client.exchange_info(force=True)
        btc_tick = ex_info.tradable_filters()["BTCUSDT"].tick_size

        gtx_open = await _place_gtx_with_retries(
            pre_client,
            ctx.pub_http,
            FOLLOWER_ID,
            symbol="BTCUSDT",
            side=Side.BUY,
            pos_side=PosSide.LONG,
            quantity=D("0.001"),
            tick_size=btc_tick,
            max_attempts=12,
            per_attempt_timeout_s=5.0,
            total_timeout_s=45.0,
            repeg_drift_s=1.2,
            allow_market_fallback=False,
        )
        assert gtx_open["filled"] is True, f"S0 GTX open did not fill: {gtx_open}"

        gtx_close = await _place_gtx_with_retries(
            pre_client,
            ctx.pub_http,
            FOLLOWER_ID,
            symbol="BTCUSDT",
            side=Side.SELL,
            pos_side=PosSide.LONG,
            quantity=D(gtx_open["executed_qty"]),
            tick_size=btc_tick,
            max_attempts=12,
            per_attempt_timeout_s=5.0,
            total_timeout_s=45.0,
            repeg_drift_s=1.2,
            allow_market_fallback=True,
        )
        assert gtx_close["filled"] is True, f"S0 GTX close failed: {gtx_close}"

        await verify_all_flat_mainnet(
            pre_client,
            FOLLOWER_ID,
            watched_symbols=WATCHED_SYMBOLS,
            verification_rounds=1,
            sleep_s=0.0,
        )
        await asyncio.sleep(0.5)
        open_fills = await _fetch_order_fills(
            pre_client,
            FOLLOWER_ID,
            "BTCUSDT",
            start_ms=s0_start_ms - 5000,
            order_id=gtx_open["order_id"],
        )
        close_fills = await _fetch_order_fills(
            pre_client,
            FOLLOWER_ID,
            "BTCUSDT",
            start_ms=s0_start_ms - 5000,
            order_id=gtx_close["order_id"],
        )
        open_fill_sum = _summarize_fills(open_fills)
        close_fill_sum = _summarize_fills(close_fills)
        assert D(open_fill_sum["commission"]) == D("0"), (
            f"S0 GTX open expected 0.0000 commission, got {open_fill_sum}"
        )
        if not gtx_close["used_market_fallback"]:
            assert D(close_fill_sum["commission"]) == D("0"), (
                f"S0 GTX close expected 0.0000 commission, got {close_fill_sum}"
            )

        await ctx.check_equity(pre_client, "after_S0")
        s0_dur = round((time.perf_counter() - s0_t0) * 1000.0, 1)
        ctx.results["scenarios"]["S0"] = {
            "status": "PASS",
            "duration_ms": s0_dur,
            "multi_assets_before": multi_before,
            "multi_assets_after": multi_after,
            "dual_side_before": dual_before,
            "dual_side_after": dual_after,
            "agent_ip_whitelist_configured": bool(agent_ip_tokens),
            "gtx_open": gtx_open,
            "gtx_close": gtx_close,
            "gtx_open_fills": open_fill_sum,
            "gtx_close_fills": close_fill_sum,
            "gtx_open_commission": open_fill_sum["commission"],
            "gtx_close_commission": close_fill_sum["commission"],
            "summary": (
                f"multiAssets {multi_before}->{multi_after}, "
                f"dual {dual_before}->{dual_after}, "
                f"GTX open oid={gtx_open['order_id']} fee={open_fill_sum['commission']} "
                f"({gtx_open['fill_time_ms']}ms), "
                f"close oid={gtx_close['order_id']} fee={close_fill_sum['commission']} "
                f"(fallback={gtx_close['used_market_fallback']})"
            ),
        }
        print(f"[S0 PASS] {ctx.results['scenarios']['S0']['summary']}")
    finally:
        await pre_db.close()

    # Re-enforce 0600 on DB + WAL/SHM before Mainnet file hygiene preflight.
    if os.name == "posix":
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{E2E_DB_PATH}{suffix}")
            if p.exists():
                os.chmod(p, 0o600)

    return agent_ip_tokens
