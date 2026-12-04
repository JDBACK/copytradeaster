from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import _campaign_helpers as _ch  # noqa: E402
import _common as _cm  # noqa: E402

from copytradeaster.config import Settings  # noqa: E402
from copytradeaster.domain.models import PosSide, RiskPolicy, Side  # noqa: E402
from copytradeaster.storage.database import Database  # noqa: E402
from copytradeaster.storage.repositories import AccountRepo, SettingsRepo  # noqa: E402

SYMBOL = _ch.SYMBOL
_flatten_account = _ch.flatten_account


def _parser() -> argparse.ArgumentParser:
    p = _ch.add_campaign_args(
        argparse.ArgumentParser(description="signed testnet + shadow copy load campaign"),
        cycles=100,
        timeout=60.0,
        stop_pct=Decimal("0.04"),
    )
    p.add_argument("--followers", type=int, default=30)
    p.add_argument("--stop-distance", type=Decimal, default=None)
    return p


async def _clone_real_accounts(_cfg: Settings, source_path: Path, run_path: Path) -> None:
    await _cm.clone_real_accounts_db(source_path, run_path)


async def _seed_shadow_followers(db_path: Path, total: int) -> list[str]:
    db = Database(db_path)
    await db.connect()
    try:
        await db.migrate()
        rows = await db.fetchall(
            "SELECT id FROM accounts WHERE role='follower' "
            "AND COALESCE(execution_mode, 'REAL')='REAL' ORDER BY id"
        )
        if total < len(rows):
            raise RuntimeError(f"requested {total} followers but source has {len(rows)} REAL")
        shadow_n = total - len(rows)
        acct_repo, settings = AccountRepo(db), SettingsRepo(db)
        policy = RiskPolicy(
            risk_percent=Decimal("0.01"), max_leverage=20, max_entry_deviation_pct=Decimal("0.01")
        )
        for i in range(1, shadow_n + 1):
            aid = f"shadow-{i:03d}"
            await acct_repo.upsert(aid, "follower", aid, f"shadow://{aid}", execution_mode="SHADOW")
            await settings.upsert_policy(policy, aid)
        out = [str(r["id"]) for r in rows] + [f"shadow-{i:03d}" for i in range(1, shadow_n + 1)]
    finally:
        await db.close()
    _cm.chmod_db_private(db_path)
    return out


def _observer_poll_interval(follower_count: int) -> float:
    return 0.5 if follower_count <= 5 else max(2.0, 0.25 * follower_count)


async def _wait_followers_idle(app) -> None:
    async def _one(fr) -> None:
        await app.executor.wait_until_idle(fr.account_id)
        async with fr.lock:
            return

    await asyncio.gather(*(_one(fr) for fr in app.followers))


async def _follower_state(
    app, want_open: bool, want_protection: bool | None = None, *, symbol: str = SYMBOL
) -> bool:
    await _wait_followers_idle(app)
    if not app._ingest_queue.empty():
        return False
    for fr in app.followers:
        if not await _ch.follower_matches(fr, want_open, want_protection, symbol):
            return False
    return True


async def _wait_follower_state_with_recovery(
    app,
    main,
    *,
    want_open: bool,
    want_protection: bool | None,
    timeout: float,
    description: str,
    retry_stats: dict[str, int],
    symbol: str = SYMBOL,
) -> None:
    started, recovered, matched, polls = time.monotonic(), False, set(), 0
    count = len(app.followers)
    poll_iv, recover_s = _observer_poll_interval(count), max(8.0, 0.5 * count)
    while time.monotonic() - started < timeout:
        await _wait_followers_idle(app)
        if app._ingest_queue.empty():
            polls += 1
            for fr in (f for f in app.followers if f.account_id not in matched):
                if await _ch.follower_matches(fr, want_open, want_protection, symbol):
                    matched.add(fr.account_id)
            if len(matched) == count:
                if polls == 1 or await _follower_state(
                    app, want_open, want_protection, symbol=symbol
                ):
                    return
                matched.clear()
        if (
            not recovered
            and time.monotonic() - started >= recover_s
            and bool(await _ch.position(main, "main", symbol)) == want_open
        ):
            await app.projector.rebuild_full(main, "main")
            reason = f"hybrid-load-authoritative:{description}"
            await app.reconciler.reconcile(
                app.projector.state, reason=reason, snapshot_scope={symbol}
            )
            retry_stats["authoritative_recoveries"] += 1
            recovered = True
        await asyncio.sleep(poll_iv)
    raise TimeoutError(f"timed out waiting for {description}")


async def _run_cycle(
    app,
    main,
    cyc: int,
    sym: str,
    qty: Decimal,
    flt,
    hedge: bool,
    ps: PosSide,
    args: argparse.Namespace,
    stats: dict[str, int],
) -> float:
    t0, ms = time.monotonic(), int(time.time() * 1000)

    async def wait_fol(w_open: bool, w_prot: bool, lbl: str) -> None:
        await _wait_follower_state_with_recovery(
            app,
            main,
            want_open=w_open,
            want_protection=w_prot,
            timeout=args.timeout,
            description=f"{lbl} cycle {cyc}",
            retry_stats=stats,
            symbol=sym,
        )

    await _ch.submit_master_order(
        main, _cm.order_req(sym, Side.BUY, "MARKET", qty, ps, f"hl-open-{cyc}-{ms}"), stats
    )
    pos = (
        await _ch.wait_until(lambda: _ch.position(main, "main", sym), args.timeout, f"open {cyc}")
    )[0]
    ref = pos.mark_price if pos.mark_price > 0 else pos.entry_price
    stop_p = _ch.compute_trigger_price(ref, flt.tick_size, -1, args.stop_pct, args.stop_distance)
    amt = abs(pos.position_amt)
    stop_req = _cm.order_req(
        sym, Side.SELL, "STOP_MARKET", amt, ps, f"hl-stop-{cyc}-{ms}", not hedge, stop_p
    )
    stop_coid = await _ch.submit_master_order(main, stop_req, stats)
    await wait_fol(True, True, "follower open/protection")
    if not await _ch.follower_protection_complete(app, sym):
        raise RuntimeError(f"incomplete follower protection after open, cycle {cyc}")

    resize = _cm.snap_down(amt / 2, flt.step_size)
    if resize < flt.min_qty:
        raise RuntimeError(f"quantity {pos.position_amt} is too small for resize phase")
    for lbl, side, ro in (("reduce", Side.SELL, not hedge), ("grow", Side.BUY, False)):
        coid = f"hl-{lbl}-{cyc}-{time.time_ns()}"
        await _ch.submit_master_order(
            main, _cm.order_req(sym, side, "MARKET", resize, ps, coid, ro), stats
        )
        await wait_fol(True, True, f"follower {lbl}/protection")
        if not await _ch.follower_protection_complete(app, sym):
            raise RuntimeError(f"incomplete follower protection after {lbl}, cycle {cyc}")

    pos = (await _ch.position(main, "main", sym))[0]
    orders = await main.open_orders("main", sym)
    live_stop = next((o for o in orders if o.client_order_id == stop_coid), None)
    if live_stop is None:
        raise RuntimeError(f"master stop disappeared before cancel, cycle {cyc}")
    await _ch.cancel_master_order(main, sym, live_stop.client_order_id, stats)
    await asyncio.sleep(0.5)
    close_req = _cm.order_req(
        sym, Side.SELL, "MARKET", abs(pos.position_amt), ps, f"hl-close-{cyc}-{ms}", not hedge
    )
    await _ch.submit_master_order(main, close_req, stats)
    await wait_fol(False, False, "follower flat")
    if app._ingest_dropped:
        raise RuntimeError(f"master ingest dropped {app._ingest_dropped} events")
    return time.monotonic() - t0


async def run(args: argparse.Namespace) -> dict[str, object]:
    cfg = _cm.require_testnet(Settings(), "hybrid_load_test.py")
    if args.followers <= 0 or args.cycles <= 0:
        raise ValueError("followers and cycles must be positive")
    if args.quantity is not None and args.quantity <= 0:
        raise ValueError("quantity must be positive")
    if args.max_followers is not None and args.max_followers < args.followers:
        raise ValueError("--max-followers must be >= --followers")

    sym, run_db, report_path = _ch.campaign_paths(args, "hybrid-load")
    await _clone_real_accounts(cfg, args.source_db or cfg.db_path, run_db)
    await _seed_shadow_followers(run_db, args.followers)
    modes = await _ch.preflight(cfg, run_db)

    eff_max = args.max_followers or max(cfg.max_followers, args.followers)
    upd = {
        "db_path": run_db,
        "max_followers": eff_max,
        "shadow_accounts_enabled": True,
        "shadow_auto_trigger_conditionals": False,
        "log_level": "WARNING",
        "follower_snapshot_symbols": [sym],
    }
    run_cfg = cfg.model_copy(update=upd)
    from copytradeaster.app import App

    app = App(run_cfg)
    app.coordinator._on_notify = app.executor._on_confirmed = None
    cycles: list[dict[str, object]] = []
    stats = _ch.empty_retry_stats()
    result: dict[str, object] = {
        "symbol": sym,
        "run_db": str(run_db),
        "cycles_requested": args.cycles,
        "cycles_completed": 0,
    }
    try:
        await app.start()
        reals = [f.account_id for f in app.followers if f.execution_mode == "REAL"]
        shadows = [f.account_id for f in app.followers if f.execution_mode == "SHADOW"]
        if len(app.followers) != args.followers:
            raise RuntimeError(f"follower count mismatch: {len(app.followers)} != {args.followers}")
        flt, mark, qty, hedge, ps = await _ch.prepare_symbol(app.master_client, sym, args.quantity)
        if qty < flt.min_qty or qty * mark < flt.min_notional:
            raise RuntimeError(f"quantity {qty} @ mark {mark} fails {sym} filters")

        for cyc in range(1, args.cycles + 1):
            dt = await _run_cycle(
                app, app.master_client, cyc, sym, qty, flt, hedge, ps, args, stats
            )
            cycles.append({"cycle": cyc, "elapsed_s": round(dt, 3)})
            if cyc % 10 == 0 or cyc == 1:
                row = {
                    "symbol": sym,
                    "progress": f"{cyc}/{args.cycles}",
                    "elapsed_s": round(dt, 3),
                    "real_followers": len(reals),
                    "shadow_followers": len(shadows),
                }
                print(json.dumps(row, sort_keys=True), flush=True)

        health, final_audit = await _ch.check_final_clean(app, "hybrid pre-cleanup")
        vals = sorted(float(c["elapsed_s"]) for c in cycles)

        def pct(f: float) -> float:
            return vals[min(int((len(vals) - 1) * f), len(vals) - 1)]

        result.update(
            started_at=datetime.now(UTC).isoformat(),
            quantity=str(qty),
            rest_base_url=run_cfg.rest_base_url,
            max_followers_effective=eff_max,
            followers_requested=args.followers,
            followers_loaded=len(app.followers),
            real_followers=reals,
            shadow_followers=shadows,
            cycles_completed=len(cycles),
            cycles=cycles,
            cycle_latency_s={"p50": pct(0.50), "p95": pct(0.95), "max": max(vals)},
            command_counts_before_cleanup=health["status_counts"],
            journal_health=health,
            master_retry_stats=stats,
            shadow_signed_requests=app.shadow_exchange.signed_requests,
            shadow_metrics=dict(app.shadow_exchange.metrics),
            ingest_dropped=app._ingest_dropped,
            audit_before_cleanup=final_audit,
        )
    except Exception as exc:
        result.update(
            error=f"{type(exc).__name__}: {exc}",
            cycles_completed=len(cycles),
            cycles=cycles,
            master_retry_stats=stats,
        )
        raise
    finally:
        sh_err, sh_aud = [], {}
        for fr in (f for f in app.followers if f.execution_mode == "SHADOW"):
            try:
                await _flatten_account(fr.client, fr.account_id, "hs-clean")
                sh_aud[fr.account_id] = await _cm.audit_account_state(
                    fr.client, fr.account_id, "SHADOW"
                )
            except Exception as exc:
                sh_err.append(f"{fr.account_id}: {exc}")
        try:
            await app.stop()
        except Exception as exc:
            sh_err.append(f"app.stop: {exc}")
        await _ch.finalize_campaign(
            run_cfg, run_db, modes, report_path, result, shadow_errors=sh_err, shadow_audit=sh_aud
        )
    return result


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_ch.run_campaign_cli(_parser(), run)))
