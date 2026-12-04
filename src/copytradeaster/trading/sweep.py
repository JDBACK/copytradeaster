"""Periodic reconciliation sweep, failure recording, and degraded-state convergence gate."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from copytradeaster.logging_utils import error_category, get_logger, safe_fragment
from copytradeaster.trading.reconciler import build_snapshot_scope
from copytradeaster.trading.snapshots import ACCOUNT_RESOURCES

log = get_logger(__name__)


def _h(app: Any, name: str, fn: Callable):
    f = getattr(app, name, None)
    return f if callable(f) else (lambda *a, **kw: fn(app, *a, **kw))


def sync_shadow_marks(app: Any) -> None:
    ex = getattr(app, "shadow_exchange", None)
    st = getattr(getattr(app, "projector", None), "state", None)
    if ex is not None and st is not None:
        for pos in (getattr(st, "positions", None) or {}).values():
            if (mark := getattr(pos, "mark_price", None)) is not None:
                ex.set_market_price(mark)


def publish_system_state_change(app: Any) -> None:
    snaps, reg = getattr(app, "follower_snapshots", None), getattr(app, "follower_registry", None)
    if snaps is not None and reg is not None:
        for rt in reg.snapshot():
            if rt.execution_mode == "REAL":
                snaps.republish(rt.account_id, resources=ACCOUNT_RESOURCES, source="system-state")


async def sweep_snapshot_scope(app: Any) -> set[str] | None:
    try:
        rows = await app.trades.all_open()
    except Exception as exc:
        log.warning("sweep scope unreadable (%s); using all-symbol snapshot", error_category(exc))
        return None
    ms = [str(k.symbol) for k in app.projector.state.positions]
    es = [str(r["symbol"]) for r in rows]
    wl = app.cfg.symbol_whitelist
    return build_snapshot_scope(whitelist=wl, master_symbols=ms, episode_symbols=es) or None


def _report_failures(report: Any) -> dict[str, str]:
    per = getattr(report, "per_account", None) or {}
    return (getattr(report, "failures", None) or {}) or {
        a: "error" for a, n in per.items() if n < 0
    }


async def record_sweep_failures(app: Any, report: Any) -> list[str]:
    out = []
    for aid, code in sorted(_report_failures(report).items()):
        reason = f"follower:{safe_fragment(aid)}:sweep-failed:{safe_fragment(code)}"
        await app.settings.set_flag("degraded", reason)
        out.append(reason)
    return out


async def sweep_hold_reason(app: Any, report: Any) -> str | None:
    """Authoritative convergence proof required before clearing degraded."""
    try:
        if fails := _report_failures(report):
            parts = [f"{safe_fragment(a)}:{safe_fragment(c)}" for a, c in sorted(fails.items())[:5]]
            return "sweep-failed:" + ",".join(parts)
        if not app._ready:
            return "not-ready"
        if not getattr(report, "authoritative", False):
            return "scoped-snapshot"
        per = getattr(report, "per_account", None) or {}
        if div := {a: n for a, n in per.items() if n != 0}:
            parts = [f"{safe_fragment(a)}={n}" for a, n in sorted(div.items())[:5]]
            return "unconverged:" + ",".join(parts)
        if {fr.account_id for fr in app.followers} - set(per):
            return "incomplete-follower-report"
        if dirty := app.projector.dirty_symbols:
            return "master-dirty:" + ",".join(sorted(safe_fragment(s) for s in dirty)[:5])
        if infl := await app.commands.in_flight():
            return f"in-flight:{','.join(sorted({str(r['status']) for r in infl}))}:{len(infl)}"
        if len(reals := app._real_follower_ids()) > app.cfg.max_followers:
            return "real-follower-cap-exceeded"
        if any(not app.leverage.is_ready(a, s) for a in reals for s in app.cfg.symbol_whitelist):
            return "leverage-not-ready"
        return f"leverage-pending:{p}" if (p := app.leverage.pending_count()) else None
    except Exception as exc:
        return f"gate-error:{error_category(exc)}"


async def periodic_sweep(app: Any, default_resnapshot_every: int) -> None:
    count = 0
    while not app.stop_event.is_set():
        try:
            await asyncio.wait_for(app.stop_event.wait(), timeout=app.cfg.reconcile_interval_s)
            return
        except TimeoutError:
            pass
        try:
            count += 1
            raw_ev = getattr(
                getattr(app, "cfg", None),
                "master_resnapshot_every_sweeps",
                default_resnapshot_every,
            )
            if (
                not app._stream_connected
                or app.projector.dirty_symbols
                or count % max(1, int(raw_ev)) == 0
            ):
                await app._establish_master_boundary("periodic-snapshot")
                continue
            sync_shadow_marks(app)
            scope = await _h(app, "_sweep_snapshot_scope", sweep_snapshot_scope)()
            rep = await app.reconciler.reconcile(
                app.projector.state, reason="sweep", snapshot_scope=scope
            )
            await app._record_sweep_failures(rep)
            if (hold := await app._sweep_hold_reason(rep)) is None:
                await app.settings.clear_degraded()
                _h(app, "_publish_system_state_change", publish_system_state_change)()
            else:
                log.info("sweep holds degraded (%s)", hold)
        except Exception as exc:
            log.error("periodic sweep failed: %s", error_category(exc))
