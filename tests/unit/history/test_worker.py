from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from copytradeaster.history.composition import build_history_worker
from copytradeaster.history.reconcile import HistoryReconciliationError
from copytradeaster.history.worker import HistoryJob as J
from copytradeaster.history.worker import HistoryWorker
from copytradeaster.storage.history import HistoryScope
from tests.unit.history.conftest import make_delta

A, B = HistoryScope("a", "testnet"), HistoryScope("b", "testnet")
CHANGED = make_delta(10, 10, revision=2, requests=1)


def _worker(jobs, sync=None, capture=None, *, sync_factory=None, **kw):
    factory = sync_factory or Mock(return_value=sync or AsyncMock())
    return HistoryWorker(
        AsyncMock(return_value=jobs), factory, capture, clock_ms=lambda: 1000, **kw
    )


class TestHistoryWorker:
    async def test_round_robin_one_request_per_tick_and_removed_scope_pruned(self):
        sync = AsyncMock()
        w = _worker([J(A, "BTCUSDT"), J(B, None)], sync)
        await w.run_once()
        sync.sync_fills.assert_awaited_once()
        sync.sync_income.assert_not_awaited()
        await w.run_once()
        sync.sync_income.assert_awaited_once()
        assert sync.sync_income.await_args.kwargs["request_budget"] == 1

    async def test_production_discovery_uses_network_profile_scope(self):
        app = NS(
            cfg=NS(dry_run=False, network_profile=NS(name="MAINNET"), symbol_whitelist=()),
            follower_registry=NS(snapshot=lambda: [NS(account_id="a", execution_mode="REAL")]),
            db=NS(fetchall=AsyncMock(return_value=[])),
            history=object(),
            episodes=object(),
            user_events=object(),
            commands=object(),
        )
        jobs = await build_history_worker(app)._discover()
        assert jobs and {j.scope.environment for j in jobs} == {"mainnet"}

    async def test_failed_account_backoff_does_not_starve_other_account(self):
        sync = AsyncMock()
        sync.sync_fills.side_effect = RuntimeError("unavailable")
        w = _worker([J(A, "BTCUSDT"), J(B, None)], sync)
        for _ in range(3):
            await w.run_once()
        assert sync.sync_fills.await_count == 1 and sync.sync_income.await_count == 2

    async def test_stop_cancels_inflight_read_and_start_is_idempotent(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def discover():
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        w = HistoryWorker(discover, Mock())
        await w.start()
        task = w._task
        await w.start()
        assert w._task is task
        await entered.wait()
        await w.stop()
        assert cancelled.is_set() and task.done()
        await w.stop()

    async def test_capture_job_runs_capture_callback_with_scope_and_symbol(self):
        cap = AsyncMock(return_value=True)
        await _worker([J(A, "BTCUSDT", capture=True)], capture=cap).run_once()
        cap.assert_awaited_once_with(A, "BTCUSDT")

    async def test_capture_deferral_backs_off_without_starving_fills(self):
        cap, sync = AsyncMock(side_effect=HistoryReconciliationError("deferred")), AsyncMock()
        w = _worker([J(A, "BTCUSDT", capture=True), J(A, "BTCUSDT")], sync, cap)
        await w.run_once()
        assert cap.await_count == 1 and sync.sync_fills.await_count == 0
        await w.run_once()
        assert cap.await_count == 1 and sync.sync_fills.await_count == 1

    async def test_dirty_hint_prioritizes_symbol_and_clears_on_attempt(self):
        sync = AsyncMock()
        w = _worker([J(A, "AAA"), J(A, "BBB")], sync)
        w.mark_dirty(A, "BBB")
        w.mark_dirty(A, "")
        await w.run_once()
        assert sync.sync_fills.await_args.args[1] == "BBB" and w._dirty_import == set()
        assert w._dirty_capture == {(A.account_id, A.environment, "BBB")}
        await w.run_once()
        assert sync.sync_fills.await_args.args[1] == "AAA"

    async def test_fills_change_rearms_capture_in_fair_slot(self):
        sync, cap = AsyncMock(), AsyncMock(return_value=True)
        sync.sync_fills.return_value = CHANGED
        w = _worker([J(A, "BTCUSDT"), J(A, "BTCUSDT", capture=True)], sync, cap)
        await w.run_once()
        assert sync.sync_fills.await_count == 1 and cap.await_count == 0
        assert w.stats()["sync_requests"] == 1
        await w.run_once()
        assert cap.await_count == 1 and w.stats()["capture_runs"] == 1 and w._dirty_capture == set()

    async def test_skipped_capture_falls_through_to_next_job_same_tick(self):
        cap = AsyncMock(side_effect=[False, True])
        w = _worker([J(A, "AAA", capture=True), J(A, "BBB", capture=True)], capture=cap)
        await w.run_once()
        assert cap.await_count == 2 and w.stats()["capture_runs"] == 2

    async def test_capture_job_without_wiring_fails_closed(self):
        w = _worker([J(A, "BTCUSDT", capture=True)])
        await w.run_once()
        assert w._failures != {}

    async def test_dirty_hint_prioritizes_fills_then_income_before_capture(self):
        other, target = HistoryScope("other", "testnet"), HistoryScope("copyc2", "testnet")
        order, published = [], []

        class RecordingSync:
            async def sync_fills(self, scope, sym, _w, *, request_budget=1):
                order.append(f"fills:{scope.account_id}:{sym}")
                return CHANGED if scope == target else make_delta(revision=2, requests=1)

            async def sync_income(self, scope, _w, *, request_budget=1):
                order.append(f"income:{scope.account_id}")

        async def capture(scope, sym):
            order.append(f"capture:{scope.account_id}:{sym}")
            return True

        jobs = [
            J(target, "SOLUSDT", capture=True),
            J(other, "BTCUSDT"),
            J(target, None),
            J(target, "SOLUSDT"),
        ]
        w = _worker(
            jobs,
            capture=capture,
            sync_factory=lambda _s: RecordingSync(),
            on_change=lambda s: published.append(s.account_id),
        )
        w.mark_dirty(target, "SOLUSDT")
        for _ in range(4):
            await w.run_once()
        expected = [
            "fills:copyc2:SOLUSDT",
            "income:copyc2",
            "capture:copyc2:SOLUSDT",
            "fills:other:BTCUSDT",
        ]
        assert order == expected and published == ["copyc2"] * 3
        assert not (w._dirty_import or w._dirty_income or w._dirty_capture)

    async def test_fills_change_arms_income_before_capture_and_failure_falls_through(self):
        scope, order, sync = HistoryScope("copyc2", "testnet"), [], AsyncMock()

        async def sync_fills(_s, sym, _w, *, request_budget=1):
            order.append(f"fills:{sym}")
            return CHANGED

        async def sync_income(_s, _w, *, request_budget=1):
            order.append("income:fail")
            raise RuntimeError("income unavailable")

        async def capture(_s, sym):
            order.append(f"capture:{sym}")
            return True

        sync.sync_fills.side_effect, sync.sync_income.side_effect = sync_fills, sync_income
        jobs = [J(scope, "SOLUSDT"), J(scope, "SOLUSDT", capture=True), J(scope, None)]
        w = _worker(jobs, sync, capture)
        for _ in range(3):
            await w.run_once()
        assert order == ["fills:SOLUSDT", "income:fail", "capture:SOLUSDT"]
