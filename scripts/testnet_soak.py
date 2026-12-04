from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import _campaign_helpers as _ch  # noqa: E402
import _common as _cm  # noqa: E402
import hybrid_load_test as _hl  # noqa: E402

from copytradeaster.app import App  # noqa: E402
from copytradeaster.config import Settings  # noqa: E402
from copytradeaster.domain.models import Side  # noqa: E402
from copytradeaster.storage.database import Database  # noqa: E402
from copytradeaster.storage.repositories import SettingsRepo  # noqa: E402

MIN_ACCEPTED_DURATION_S = 2 * 60 * 60


def _parser() -> argparse.ArgumentParser:
    p = _ch.add_campaign_args(
        argparse.ArgumentParser(description="two-hour signed Stage 1 testnet soak"),
        cycles=6,
        timeout=90.0,
        stop_pct=Decimal("0.04"),
    )
    p.add_argument("--duration", type=int, default=MIN_ACCEPTED_DURATION_S)
    for flag, val in (
        ("--moved-stop-pct", "0.035"),
        ("--tp-pct", "0.04"),
        ("--moved-tp-pct", "0.035"),
    ):
        p.add_argument(flag, type=Decimal, default=Decimal(val))
    return p


def _new_app(cfg: Settings) -> App:
    app = App(cfg)
    app.coordinator._on_notify = None
    return app


async def _slot_matches(fr, sym: str, stop_p: Decimal, tp_p: Decimal | None) -> bool:
    poss, orders = await _ch._fetch_state(fr, sym)
    if sum(1 for p in poss if p.position_amt != 0) != 1:
        return False
    bot = [o for o in orders if o.client_order_id.startswith("ct")]
    stops = [o for o in bot if o.type in {"STOP_MARKET", "STOP"}]
    tps = [o for o in bot if o.type in {"TAKE_PROFIT_MARKET", "TAKE_PROFIT"}]
    if len(stops) != 1 or stops[0].stop_price != stop_p:
        return False
    return not tps if tp_p is None else (len(tps) == 1 and tps[0].stop_price == tp_p)


async def _poll_followers(
    app: App, check_one: Callable, timeout: float, desc: str, iv: float, *, reverify: bool = False
) -> dict[str, Any]:
    obs: dict[str, Any] = {}
    polls = 0

    async def _step() -> bool:
        nonlocal polls
        polls += 1
        for fr in (f for f in app.followers if f.account_id not in obs):
            ok, val = await check_one(fr)
            if ok:
                obs[fr.account_id] = val
        if len(obs) < len(app.followers):
            return False
        if not reverify or polls == 1 or all([(await check_one(f))[0] for f in app.followers]):
            return True
        obs.clear()
        return False

    await _ch.wait_until(_step, timeout, desc, interval=iv)
    return obs


async def _cycle(app: App, cyc: int, sym: str, args: argparse.Namespace) -> dict:
    main, timeout = app.master_client, args.timeout
    flt, _mark, qty, hedge, ps = await _ch.prepare_symbol(main, sym, args.quantity)
    half = _cm.snap_down(qty / 2, flt.step_size)
    if qty < flt.min_qty or half < flt.min_qty:
        raise RuntimeError(f"quantity {qty} cannot execute the resize phase on {sym}")
    stats, stamp, t0 = _ch.empty_retry_stats(), time.time_ns(), time.monotonic()
    iv = _hl._observer_poll_interval(len(app.followers))

    async def send(
        side: Side, kind: str, q: Decimal, tag: str, ro: bool = False, stop_p: Decimal | None = None
    ) -> str:
        req = _cm.order_req(sym, side, kind, q, ps, f"soak-{tag}-{cyc}-{stamp}", ro, stop_p)
        return await _ch.submit_master_order(main, req, stats)

    async def wait_fol(w_open: bool, w_prot: bool, desc: str) -> None:
        await _hl._wait_follower_state_with_recovery(
            app,
            main,
            want_open=w_open,
            want_protection=w_prot,
            timeout=timeout,
            description=f"soak {desc} {cyc}",
            retry_stats=stats,
            symbol=sym,
        )

    async def wait_slots(sp: Decimal, tp: Decimal | None, desc: str) -> None:
        async def _one(fr) -> tuple[bool, bool]:
            ok = await _slot_matches(fr, sym, sp, tp)
            return ok, ok

        await _poll_followers(app, _one, timeout, f"soak {desc} {cyc}", iv, reverify=True)

    async def wait_qty(pred: Callable[[str, Decimal], bool], desc: str) -> dict[str, Decimal]:
        async def _one(fr) -> tuple[bool, Decimal]:
            rows = await fr.client.position_risk(fr.account_id, sym)
            q = sum((abs(p.position_amt) for p in rows if p.position_amt != 0), Decimal(0))
            return pred(fr.account_id, q), q

        return await _poll_followers(app, _one, timeout, f"soak {desc} {cyc}", iv)

    async def ensure_prot(stage: str) -> None:
        if not await _ch.follower_protection_complete(app, sym):
            raise RuntimeError(f"incomplete protection after {stage}, soak cycle {cyc}")

    await send(Side.BUY, "MARKET", qty, "open")
    pos = (await _ch.wait_until(lambda: _ch.position(main, "main", sym), timeout, f"open {cyc}"))[0]
    ref = pos.mark_price if pos.mark_price > 0 else pos.entry_price
    stop_p = _ch.compute_trigger_price(ref, flt.tick_size, -1, args.stop_pct)
    stop_coid = await send(
        Side.SELL, "STOP_MARKET", abs(pos.position_amt), "stop", not hedge, stop_p
    )
    await wait_fol(True, True, "follower entry")
    await wait_slots(stop_p, None, "initial stop")
    init_q = await wait_qty(lambda _a, _q: True, "init qty")

    await send(Side.SELL, "MARKET", half, "reduce", not hedge)
    red_q = await wait_qty(lambda a, q: 0 < q < init_q[a], "reduce")
    await ensure_prot("reduce")
    await send(Side.BUY, "MARKET", half, "grow")
    await wait_qty(lambda a, q: q > red_q[a], "grow")
    await ensure_prot("grow")

    async def move(
        kind: str,
        old_p: Decimal,
        pct: Decimal,
        d: int,
        old_id: str,
        tag: str,
        sp: Decimal,
        tp: Decimal | None,
    ) -> tuple[Decimal, str]:
        cand = _ch.compute_trigger_price(ref, flt.tick_size, d, pct)
        tgt = cand if cand != old_p else _cm.snap_down(old_p - flt.tick_size * d, flt.tick_size)
        coid = await send(Side.SELL, kind, qty, tag, not hedge, tgt)
        await _ch.cancel_master_order(main, sym, old_id, stats)
        await wait_slots(*((tgt, tp) if kind == "STOP_MARKET" else (sp, tgt)), f"moved {tag}")
        return tgt, coid

    moved_s, new_s = await move(
        "STOP_MARKET", stop_p, args.moved_stop_pct, -1, stop_coid, "stop2", stop_p, None
    )
    tp_p = _ch.compute_trigger_price(ref, flt.tick_size, 1, args.tp_pct)
    tp_coid = await send(Side.SELL, "TAKE_PROFIT_MARKET", qty, "tp", not hedge, tp_p)
    await wait_slots(moved_s, tp_p, "initial TP")
    _, new_tp = await move(
        "TAKE_PROFIT_MARKET", tp_p, args.moved_tp_pct, 1, tp_coid, "tp2", moved_s, tp_p
    )

    await _ch.cancel_master_order(main, sym, new_s, stats)
    await _ch.cancel_master_order(main, sym, new_tp, stats)
    pos = (await _ch.position(main, "main", sym))[0]
    await send(Side.SELL, "MARKET", abs(pos.position_amt), "close", not hedge)
    await wait_fol(False, False, "follower flat")
    return {
        "cycle": cyc,
        "symbol": sym,
        "quantity": str(qty),
        "elapsed_s": round(time.monotonic() - t0, 3),
        "master_retry_stats": stats,
    }


async def _kill_and_recover(cfg: Settings, sym: str, timeout: float) -> dict:
    async def read_flags() -> dict[str, str | None]:
        db = Database(cfg.db_path)
        await db.connect()
        try:
            r = SettingsRepo(db)
            return {
                k: await r.get_flag(k)
                for k in ("runtime_id", "heartbeat_at", "ready", "degraded_active")
            }
        finally:
            await db.close()

    env = {
        **os.environ,
        "CT_DB_PATH": str(cfg.db_path.resolve()),
        "CT_LOG_LEVEL": "WARNING",
        "CT_POSITION_MODE": cfg.position_mode,
        "CT_MAX_FOLLOWERS": str(cfg.max_followers),
        # pydantic-settings decodes list env values as JSON before field validation.
        "CT_FOLLOWER_SNAPSHOT_SYMBOLS": json.dumps([sym]),
    }
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "copytradeaster",
        "run",
        env=env,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:

        async def _ready():
            st = await read_flags()
            ok = (
                st["ready"] == "true"
                and int(time.time() * 1000) - int(st["heartbeat_at"] or 0) < 15_000
            )
            return st if ok else None

        ready = await _ch.wait_until(_ready, max(90.0, timeout), "child App READY", interval=1.0)
    except Exception as exc:
        if child.returncode is None:
            child.kill()
        _, err = await child.communicate()
        raise RuntimeError(
            f"child App failed: {(err or b'').decode(errors='replace')[-1000:]}"
        ) from exc
    child.kill()
    rc, stale_s = await child.wait(), max(2 * cfg.reconcile_interval_s, 30) + 2
    await asyncio.sleep(stale_s)
    stale = await read_flags()
    age_ms = int(time.time() * 1000) - int(stale["heartbeat_at"] or 0)
    if stale["ready"] != "true" or age_ms <= stale_s * 1000:
        raise RuntimeError(f"SIGKILL stale-heartbeat proof failed: state={stale}, age={age_ms}")
    return {
        "child_ready": ready,
        "return_code": rc,
        "stale_state": stale,
        "heartbeat_age_ms": age_ms,
    }


async def run(args: argparse.Namespace) -> dict:
    if os.environ.get("CT_TESTNET") != "1" or os.environ.get("CT_SOAK") != "1":
        raise RuntimeError("signed soak requires CT_TESTNET=1 and CT_SOAK=1")
    if args.duration <= 0 or args.cycles < 2:
        raise ValueError("duration must be positive and cycles must be >= 2")
    if args.quantity is not None and args.quantity <= 0:
        raise ValueError("quantity must be positive")
    cfg = _cm.require_testnet(Settings(), "testnet_soak.py")
    sym, run_db, report_path = _ch.campaign_paths(args, "testnet-soak")
    await _hl._clone_real_accounts(cfg, args.source_db or cfg.db_path, run_db)
    modes = await _ch.preflight(cfg, run_db)
    upd: dict[str, object] = {
        "db_path": run_db,
        "log_level": "WARNING",
        "follower_snapshot_symbols": [sym],
    }
    if args.max_followers is not None:
        upd["max_followers"] = args.max_followers
    run_cfg = cfg.model_copy(update=upd)

    app: App | None = _new_app(run_cfg)
    t_wall, t0 = datetime.now(UTC), time.monotonic()
    events, cycles, audits = [], [], []
    result: dict = {
        "started_at": t_wall.isoformat(),
        "symbol": sym,
        "duration_requested_s": args.duration,
        "run_db": str(run_db),
        "cycles": cycles,
        "events": events,
        "periodic_flat_audits": audits,
    }
    try:
        await app.start()
        events.append({"event": "initial-ready", "at_s": 0})
        offsets = [args.duration * i / args.cycles for i in range(args.cycles)]
        rec_at, rst_at, kill_at = args.duration * 0.27, args.duration * 0.45, args.duration * 0.65
        next_audit, cidx, done = 300.0, 0, set()

        async def restart(
            cur: App | None, after_stop: Callable | None = None
        ) -> tuple[App, object]:
            if cur is not None:
                await cur.stop()
            extra = await after_stop() if after_stop is not None else None
            fresh = _new_app(run_cfg)
            await fresh.start()
            return fresh, extra

        while True:
            el = time.monotonic() - t0
            if cidx < args.cycles and el >= offsets[cidx]:
                cyc = await _cycle(app, cidx + 1, sym, args)
                cyc["campaign_at_s"] = round(time.monotonic() - t0, 3)
                cycles.append(cyc)
                cidx += 1
                print(json.dumps({"soak_cycle": cyc}, sort_keys=True), flush=True)
                continue
            if "rec" not in done and el >= rec_at:
                old = app._stream_reconnect_count
                await app.master_client.close_listen_key("main")
                await _ch.wait_until(
                    lambda a=app, o=old: asyncio.sleep(0, result=a._stream_reconnect_count > o),
                    max(90.0, args.timeout),
                    "soak forced reconnect",
                )
                done.add("rec")
                events.append({"event": "forced-reconnect", "at_s": round(el, 3)})
                continue
            if "rst" not in done and el >= rst_at:
                app, _ = await restart(app)
                done.add("rst")
                events.append({"event": "graceful-restart", "at_s": round(el, 3)})
                continue
            if "kill" not in done and el >= kill_at:
                cur, app = app, None
                app, crash = await restart(
                    cur, lambda: _kill_and_recover(run_cfg, sym, args.timeout)
                )
                done.add("kill")
                events.append({"event": "sigkill-recovery", "at_s": round(el, 3), "proof": crash})
                continue
            if el >= next_audit:
                audit = await _ch.audit_app(app)
                if dirty := {a: s for a, s in audit.items() if s["positions"] or s["open_orders"]}:
                    raise RuntimeError(f"idle soak audit is not flat/order-free: {dirty}")
                audits.append({"at_s": round(el, 3), "accounts": len(audit)})
                next_audit = el + 300
            if el >= args.duration and cidx == args.cycles:
                break
            await asyncio.sleep(min(10.0, max(args.duration - el, 0.1)))

        health, final_audit = await _ch.check_final_clean(app, "final soak")
        result.update(
            accepted_two_hour_duration=args.duration >= MIN_ACCEPTED_DURATION_S,
            max_followers_effective=run_cfg.max_followers,
            followers=[f.account_id for f in app.followers],
            stream_connect_count_final_runtime=app._stream_connect_count,
            stream_reconnect_count_final_runtime=app._stream_reconnect_count,
            ingest_dropped_final_runtime=app._ingest_dropped,
            command_counts_before_cleanup=health["status_counts"],
            journal_health=health,
            in_flight_before_cleanup=health["in_flight_count"],
            audit_before_cleanup=final_audit,
        )
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        result["finished_at"] = datetime.now(UTC).isoformat()
        result["duration_actual_s"] = round(time.monotonic() - t0, 3)
        result["metrics"] = app.metrics.snapshot() if app is not None else None
        stop_err: list[str] = []
        if app is not None:
            try:
                await app.stop()
            except Exception as exc:
                stop_err.append(f"app.stop: {exc}")
        await _ch.finalize_campaign(
            run_cfg, run_db, modes, report_path, result, shadow_errors=stop_err
        )
    return result


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_ch.run_campaign_cli(_parser(), run)))
