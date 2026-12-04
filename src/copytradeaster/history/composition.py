"""Production history wiring, separate from trading and transport handlers."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from copytradeaster.history.capture import HistoryCapture
from copytradeaster.history.reader import HistoryReader
from copytradeaster.history.sync import HistorySynchronizer
from copytradeaster.history.worker import HistoryJob, HistoryWorker
from copytradeaster.storage.history import HistoryScope

if TYPE_CHECKING:
    from copytradeaster.app import App

_SYMBOLS_SQL = (
    "SELECT symbol FROM follower_order_observations WHERE account_id=? AND environment=? "
    "UNION SELECT symbol FROM follower_cash_flows WHERE account_id=? AND environment=? "
    "UNION SELECT json_extract(payload,'$.symbol') AS symbol FROM execution_commands "
    "WHERE account_id=? AND json_valid(payload)"
)


def build_history_worker(app: App) -> HistoryWorker:
    async def discover() -> list[HistoryJob]:
        if app.cfg.dry_run:
            return []
        jobs, env = [], app.cfg.network_profile.name.lower()
        for f in app.follower_registry.snapshot():
            if f.execution_mode != "REAL":
                continue
            aid, sc = f.account_id, HistoryScope(f.account_id, env)
            jobs.extend((HistoryJob(sc, None), HistoryJob(sc, None, repair=True)))
            rows = await app.db.fetchall(_SYMBOLS_SQL, (aid, env, aid, env, aid))
            wl = {s for s in app.cfg.symbol_whitelist if s and s != "*"}
            syms = sorted(wl | {r["symbol"] for r in rows if r["symbol"]})
            for sym in syms:
                jobs.extend((HistoryJob(sc, sym), HistoryJob(sc, sym, capture=True)))
        return jobs

    def sync_for(s: HistoryScope) -> HistorySynchronizer:
        return HistorySynchronizer(HistoryReader(app._client_for(s.account_id)), app.history)

    cap = build_history_capture(app)

    async def cap_job(s: HistoryScope, sym: str) -> bool:
        cli, now = app._client_for(s.account_id), int(time.time() * 1000)
        return await cap.run_scheduled(s, sym, snapshots=cli, synchronizer=sync_for(s), now_ms=now)

    def notify(s: HistoryScope) -> None:
        if app.history_live_publish is not None:
            app.history_live_publish(s.account_id)

    worker = HistoryWorker(discover, sync_for, cap_job, on_change=notify)
    cap.set_on_request(worker.note_snapshot_request)
    app.history_mark_dirty = lambda aid, env, sym: worker.mark_dirty(HistoryScope(aid, env), sym)
    return worker


def build_history_capture(app: App) -> HistoryCapture:
    """Share one capture instance per process so its locks serialize per key."""
    return HistoryCapture(app.history, app.episodes, events=app.user_events, commands=app.commands)
