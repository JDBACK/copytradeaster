"""Standalone, ultra-defensive real-money AsterDex Mainnet S0–S10 E2E runner.

Usage (ONLY after audit approval and explicit operator authorization):
    CT_RUN_REAL_MAINNET_E2E=YES_REAL_MONEY uv run python scripts/run_mainnet_pentagon_e2e.py
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import statistics
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from _mainnet_e2e_exchange import (  # noqa: E402
    _import_pentagonstream,
    _prepare_isolated_mainnet_db,
    _summarize_fills,
)
from _mainnet_e2e_flatten import (  # noqa: E402
    compute_total_equity_usdt,
    flatten_all_mainnet_positions,
    verify_all_flat_mainnet,
)
from _mainnet_e2e_guards import (  # noqa: E402
    AGENT_CRED_PATH,
    E2E_DB_PATH,
    ENV_GATE_NAME,
    ENV_GATE_VALUE,
    EXPECTED_AGENT_NAME,
    EXPECTED_SIGNER_ADDRESS,
    EXPECTED_USER_ADDRESS,
    FOLLOWER_ID,
    FORBIDDEN_DB_NAMES,
    HARD_MAX_LOSS_USDT,
    MAINNET_REST_URL,
    MAINNET_TRADING_CHAIN_ID,
    QTY_CAPS,
    REPORT_MD_PATH,
    RESULTS_JSON_PATH,
    TIER2_BTC_THRESHOLD_USDT,
    WATCHED_SYMBOLS,
    CircuitBreakerTrippedError,
    CrashReplayStep,
    EquityCheckpoint,
    FlatAuditResult,
    FlattenVerificationError,
    LossCircuitBreaker,
    MainnetAgentCreds,
    MainnetGateError,
    SafetyCapError,
    compute_slippage_bps,
    enforce_qty_cap,
    load_mainnet_agent,
    require_live_mainnet_gate,
    round_tick,
    sanitize_for_output,
    validate_isolated_db_path,
)
from _mainnet_e2e_report import (  # noqa: E402
    _write_secure_file,
    load_crash_sequence_steps,
    render_markdown_report,
)
from _mainnet_e2e_s0 import run_s0_bootstrap  # noqa: E402
from _mainnet_e2e_s1_s3 import run_s1_to_s3  # noqa: E402
from _mainnet_e2e_s4_s6 import run_s4_to_s6  # noqa: E402
from _mainnet_e2e_s7_s8 import run_s7_to_s8  # noqa: E402
from _mainnet_e2e_s9_s10 import run_s9_to_s10  # noqa: E402
from _mainnet_e2e_stack import MainnetRunContext, boot_bridge_stack  # noqa: E402

from copytradeaster.aster.rate_limits import RateLimits  # noqa: E402
from copytradeaster.aster.trading_api import AsterClient  # noqa: E402
from copytradeaster.credentials.service import SqliteCredentials  # noqa: E402
from copytradeaster.storage.database import Database  # noqa: E402
from copytradeaster.storage.repositories import NonceStore  # noqa: E402

__all__ = [
    "ENV_GATE_NAME",
    "ENV_GATE_VALUE",
    "EXPECTED_AGENT_NAME",
    "EXPECTED_SIGNER_ADDRESS",
    "EXPECTED_USER_ADDRESS",
    "FORBIDDEN_DB_NAMES",
    "HARD_MAX_LOSS_USDT",
    "QTY_CAPS",
    "TIER2_BTC_THRESHOLD_USDT",
    "CircuitBreakerTrippedError",
    "CrashReplayStep",
    "EquityCheckpoint",
    "FlatAuditResult",
    "FlattenVerificationError",
    "LossCircuitBreaker",
    "MainnetAgentCreds",
    "MainnetGateError",
    "SafetyCapError",
    "compute_slippage_bps",
    "compute_total_equity_usdt",
    "enforce_qty_cap",
    "flatten_all_mainnet_positions",
    "load_crash_sequence_steps",
    "load_mainnet_agent",
    "main",
    "render_markdown_report",
    "require_live_mainnet_gate",
    "round_tick",
    "run_mainnet_e2e",
    "sanitize_for_output",
    "validate_isolated_db_path",
    "verify_all_flat_mainnet",
]


async def run_mainnet_e2e() -> dict[str, Any]:
    require_live_mainnet_gate()
    creds = load_mainnet_agent(AGENT_CRED_PATH)
    ps = _import_pentagonstream()
    enc_key_hex = secrets.token_hex(32)
    bridge_token = f"mnet-e2e-{secrets.token_hex(16)}"
    secrets_to_scrub = [creds.signer_key, enc_key_hex, bridge_token]
    await _prepare_isolated_mainnet_db(E2E_DB_PATH, bytes.fromhex(enc_key_hex), creds)

    run_start_ms = int(time.time() * 1000)
    results: dict[str, Any] = {
        "started_at_utc": datetime.now(UTC).isoformat(),
        "finished_at_utc": None,
        "network": "MAINNET",
        "rest_base_url": MAINNET_REST_URL,
        "trading_chain_id": MAINNET_TRADING_CHAIN_ID,
        "user_address": creds.user_address,
        "signer_address": creds.signer_address,
        "agent_name": creds.agent_name,
        "hard_max_loss_usdt": str(HARD_MAX_LOSS_USDT),
        "qty_caps": {k: str(v) for k, v in QTY_CAPS.items()},
        "scenarios": {},
        "equity_checkpoints": [],
        "flat_audit": {},
        "summary": {},
        "error": None,
    }
    pub_http = httpx.AsyncClient(timeout=httpx.Timeout(15.0))
    audit_http = httpx.AsyncClient(timeout=httpx.Timeout(20.0))
    ctx = MainnetRunContext(results, creds, enc_key_hex, bridge_token, pub_http, audit_http, *ps)
    try:
        agent_ip_tokens = await run_s0_bootstrap(ctx)
        await boot_bridge_stack(ctx, agent_ip_tokens)
        cur_btc_long = await run_s1_to_s3(ctx)
        cur_btc_long, eth_scaled_s6, leader_eq_s6 = await run_s4_to_s6(ctx, cur_btc_long)
        await run_s7_to_s8(ctx, cur_btc_long, eth_scaled_s6, leader_eq_s6)
        await run_s9_to_s10(ctx)
    except BaseException as exc:
        results["error"] = f"{type(exc).__name__}: {exc}"
        print(f"[ABORT / ERROR] {results['error']}", file=sys.stderr)
        raise
    finally:
        if ctx.publisher is not None:
            with contextlib.suppress(Exception):
                await ctx.publisher.close()
        if ctx.process is not None:
            with contextlib.suppress(Exception):
                await ctx.process.shutdown()

        cleanup_db = Database(E2E_DB_PATH)
        await cleanup_db.connect()
        try:
            cleanup_creds = SqliteCredentials(
                cleanup_db,
                bytes.fromhex(enc_key_hex),
                trading_chain_id=MAINNET_TRADING_CHAIN_ID,
            )
            await cleanup_creds.load()
            cleanup_client = AsterClient(
                audit_http,
                MAINNET_REST_URL,
                RateLimits(2400, 1200, 300),
                cleanup_creds,
                cleanup_creds,
                NonceStore(cleanup_db),
                dry_run=False,
            )
            if ctx.orders_authorized_and_started:
                flat_res = await flatten_all_mainnet_positions(
                    cleanup_client,
                    FOLLOWER_ID,
                    watched_symbols=WATCHED_SYMBOLS,
                    max_rounds=5,
                    verification_rounds=3,
                    sleep_s=0.8,
                )
            else:
                flat_res = FlatAuditResult(
                    is_flat=False,
                    flatten_rounds=0,
                    verification_rounds=0,
                    canceled_order_ids=[],
                    closed_positions=[],
                    remaining_positions=[],
                    remaining_orders=[],
                    watched_symbols_checked=list(WATCHED_SYMBOLS),
                )
            results["flat_audit"] = {
                "is_flat": flat_res.is_flat,
                "flatten_rounds": flat_res.flatten_rounds,
                "verification_rounds": flat_res.verification_rounds,
                "canceled_order_ids": flat_res.canceled_order_ids,
                "closed_positions": flat_res.closed_positions,
                "remaining_positions": flat_res.remaining_positions,
                "remaining_orders": flat_res.remaining_orders,
                "watched_symbols_checked": flat_res.watched_symbols_checked,
            }

            end_equity, end_wallet = await compute_total_equity_usdt(cleanup_client, FOLLOWER_ID)
            all_trades_by_symbol: dict[str, Any] = {}
            total_comm = D("0")
            total_rpnl = D("0")
            total_trade_count = 0
            all_order_ids: set[int] = set()
            for sym in ("BTCUSDT", "ETHUSDT", "CLUSDT", "BZUSDT"):
                with contextlib.suppress(Exception):
                    sym_trades = await cleanup_client.user_trades(
                        FOLLOWER_ID, sym, start_time=run_start_ms - 5000, limit=1000
                    )
                    sym_sum = _summarize_fills(sym_trades)
                    all_trades_by_symbol[sym] = sym_sum
                    total_comm += D(sym_sum["commission"])
                    total_rpnl += D(sym_sum["realized_pnl"])
                    total_trade_count += int(sym_sum["fill_count"])
                    for tr in sym_trades:
                        all_order_ids.add(int(tr.order_id))

            start_eq_val = ctx.breaker.start_equity_usdt if ctx.breaker is not None else end_equity
            net_delta = (end_equity - start_eq_val).quantize(D("0.0001"))
            all_11_passed = all(
                results["scenarios"].get(f"S{i}", {}).get("status") == "PASS" for i in range(11)
            )
            verdict = (
                "GO"
                if (
                    all_11_passed
                    and flat_res.is_flat
                    and (ctx.breaker is None or ctx.breaker.tripped_stage is None)
                    and results["error"] is None
                )
                else "NO-GO"
            )
            results["finished_at_utc"] = datetime.now(UTC).isoformat()
            results["equity_checkpoints"] = [
                {
                    "stage": cp.stage,
                    "timestamp_utc": cp.timestamp_utc,
                    "wallet_balance_usdt": cp.wallet_balance_usdt,
                    "equity_usdt": cp.equity_usdt,
                    "loss_usdt": cp.loss_usdt,
                    "breached": cp.breached,
                }
                for cp in (ctx.breaker.checkpoints if ctx.breaker is not None else [])
            ]
            results["user_trades_summary"] = all_trades_by_symbol
            results["summary"] = {
                "verdict": verdict,
                "scenarios_passed": sum(
                    1
                    for i in range(11)
                    if results["scenarios"].get(f"S{i}", {}).get("status") == "PASS"
                ),
                "scenarios_total": 11,
                "start_equity_usdt": format(start_eq_val.quantize(D("0.0001")), "f"),
                "end_equity_usdt": format(end_equity.quantize(D("0.0001")), "f"),
                "end_wallet_usdt": format(end_wallet.quantize(D("0.0001")), "f"),
                "net_delta_usdt": format(net_delta, "f"),
                "total_commission_usdt": format(total_comm, "f"),
                "total_realized_pnl_usdt": format(total_rpnl, "f"),
                "total_user_trades": total_trade_count,
                "unique_filled_order_ids": sorted(all_order_ids),
                "max_drawdown_usdt": (
                    format(ctx.breaker.max_observed_loss_usdt, "f")
                    if ctx.breaker is not None
                    else "0"
                ),
                "circuit_breaker_tripped": bool(
                    ctx.breaker is not None and ctx.breaker.tripped_stage is not None
                ),
                "circuit_breaker_stage": ctx.breaker.tripped_stage
                if ctx.breaker is not None
                else None,
                "latency_summary_ms": {
                    "count": len(ctx.latencies_ms),
                    "min": min(ctx.latencies_ms) if ctx.latencies_ms else None,
                    "median": round(statistics.median(ctx.latencies_ms), 1)
                    if ctx.latencies_ms
                    else None,
                    "max": max(ctx.latencies_ms) if ctx.latencies_ms else None,
                },
                "slippage_summary": {
                    "small_btc_bps": ctx.small_btc_slippage_bps,
                    "tier2_btc_bps": ctx.tier2_btc_slippage_bps,
                },
            }

            safe_results = sanitize_for_output(results, secrets_to_scrub)
            _write_secure_file(
                RESULTS_JSON_PATH,
                json.dumps(safe_results, indent=2, sort_keys=True) + "\n",
            )
            _write_secure_file(
                REPORT_MD_PATH,
                sanitize_for_output(render_markdown_report(safe_results), secrets_to_scrub),
            )
            print(
                f"\n[MAINNET E2E COMPLETE] verdict={verdict} "
                f"start={results['summary']['start_equity_usdt']} "
                f"end={results['summary']['end_equity_usdt']} "
                f"delta={results['summary']['net_delta_usdt']} "
                f"fees={results['summary']['total_commission_usdt']} "
                f"flat={flat_res.is_flat} "
                f"report={REPORT_MD_PATH}"
            )
        finally:
            with contextlib.suppress(Exception):
                await cleanup_db.close()
            with contextlib.suppress(Exception):
                await audit_http.aclose()
            with contextlib.suppress(Exception):
                await pub_http.aclose()

    return results


def main() -> int:
    try:
        asyncio.run(run_mainnet_e2e())
        return 0
    except MainnetGateError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"MAINNET E2E FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
