from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from copytradeaster.aster.models import IncomeDTO, OrderDTO, UserTradeDTO
from copytradeaster.history.reader import Window, WindowRead
from copytradeaster.history.sync import HistorySynchronizer
from copytradeaster.storage.history import HistoryConflictError
from copytradeaster.storage.repositories import CommandRepo
from tests.unit.aster.test_history_api import FILL, FLOW
from tests.unit.aster.test_trading_api import ORDER_RESPONSE
from tests.unit.history import conftest as h

W0 = h.W0


async def _clear_dirty(db, scope):
    await db.execute_write(
        "UPDATE history_scope_state SET dirty_from_ms=NULL"
        " WHERE account_id=? AND environment=? AND symbol='BTCUSDT'",
        (scope.account_id, scope.environment),
    )


class TestHistoryStorage:
    async def test_repeated_fills_exact_and_scoped(self, storage):
        db, repo, scope = storage
        row = UserTradeDTO.model_validate(FILL)
        await h.commit_fills(repo, scope, [row], checked_at=101)
        eq = UserTradeDTO.model_validate({**FILL, "qty": "0.002000"})
        await h.commit_fills(repo, scope, [eq], checked_at=102)
        assert await repo.fills(scope, "BTCUSDT", W0) == [row]
        assert await repo.fills(replace(scope, account_id="b"), "BTCUSDT", W0) == []
        assert await repo.fills(replace(scope, environment="mainnet"), "BTCUSDT", W0) == []
        assert len(await db.fetchall("SELECT * FROM follower_fills")) == 1

    async def test_conflict_rolls_back_facts_and_checkpoint(self, storage):
        db, repo, scope = storage
        await h.commit_fills(repo, scope, [UserTradeDTO.model_validate(FILL)], checked_at=101)
        second = UserTradeDTO.model_validate({**FILL, "id": 100})
        conflict = UserTradeDTO.model_validate({**FILL, "qty": "1"})
        with pytest.raises(HistoryConflictError):
            await h.commit_fills(repo, scope, [second, conflict], checked_at=200)
        assert len(await db.fetchall("SELECT * FROM follower_fills")) == 1
        assert (await repo.windows(scope, "fills", "BTCUSDT"))[0]["checked_at"] == 101

    async def test_pending_split_survives_reconnect(self, storage):
        db, repo, scope = storage
        split = WindowRead((), (Window(0, 49),), (Window(50, 100),), (), 2)
        await repo.commit_fills(scope, "BTCUSDT", W0, split, checked_at=101)
        await db.close()
        await db.connect()
        wins = await repo.windows(scope, "fills", "BTCUSDT")
        assert [r["state"] for r in wins] == ["complete", "pending"]
        await h.commit_fills(repo, scope, [], Window(50, 100), checked_at=102)
        assert all(r["state"] == "complete" for r in await repo.windows(scope, "fills", "BTCUSDT"))

    async def test_income_identity_includes_type(self, storage):
        db, repo, scope = storage
        flows = [
            IncomeDTO.model_validate(FLOW),
            IncomeDTO.model_validate({**FLOW, "incomeType": "COMMISSION"}),
        ]
        for _ in range(2):
            await h.commit_income(repo, scope, flows, checked_at=101)
        assert len(await db.fetchall("SELECT * FROM follower_cash_flows")) == 2

    async def test_incomplete_partition_rejected_before_write(self, storage):
        db, repo, scope = storage
        bad = WindowRead((), (Window(0, 49),), (), (), 1)
        with pytest.raises(ValueError, match="partition"):
            await repo.commit_fills(scope, "BTCUSDT", W0, bad, checked_at=101)
        assert await db.fetchall("SELECT * FROM history_sync_state") == []

    async def test_order_observations_update_in_place_ignore_older(self, storage):
        db, repo, scope = storage
        order = OrderDTO.model_validate(ORDER_RESPONSE)
        for t in (100, 101, 99):
            await repo.observe_order(
                scope, order, kind="MARKET_OPEN", command_key="cmd", observed_at=t
            )
        rows = await db.fetchall("SELECT * FROM follower_order_observations")
        assert len(rows) == 1 and rows[0]["observed_at"] == 101
        assert await db.fetchall("SELECT * FROM follower_fills") == []

    async def test_synchronizer_resumes_pending_without_reimporting_completed_half(self, storage):
        _, repo, scope = storage
        split = WindowRead((), (Window(0, 49),), (Window(50, 100),), (), 2)
        await repo.commit_fills(scope, "BTCUSDT", W0, split, checked_at=101)
        reader = AsyncMock()
        reader.fills.return_value = WindowRead((), (Window(50, 100),), (), (), 1)
        await HistorySynchronizer(reader, repo, clock_ms=lambda: 200).sync_fills(
            scope, "BTCUSDT", W0
        )
        reader.fills.assert_awaited_once_with("a", "BTCUSDT", Window(50, 100), request_budget=8)
        assert all(r["state"] == "complete" for r in await repo.windows(scope, "fills", "BTCUSDT"))

    async def test_synchronizer_error_preserves_last_good_data(self, storage):
        _, repo, scope = storage
        reader = AsyncMock()
        reader.income.side_effect = TimeoutError
        with pytest.raises(TimeoutError):
            await HistorySynchronizer(reader, repo).sync_income(scope, W0)
        assert await repo.windows(scope, "income", "") == []

    async def test_overlap_coverage_compacts_without_filling_gap(self, storage):
        _, repo, scope = storage
        for s in (0, 5, 10, 30):
            await h.commit_fills(repo, scope, [], Window(s, s + 10), checked_at=100)
        wins = await repo.windows(scope, "fills", "BTCUSDT")
        assert [(r["start_ms"], r["end_ms"]) for r in wins] == [(0, 20), (30, 40)]

    async def test_corrective_g1_t5_coverage_gap_and_loss_mark_earliest_dirty(self, storage):
        db, repo, scope = storage
        for win in (Window(0, 49), Window(100, 150)):
            await h.commit_fills(repo, scope, [], win, checked_at=100)
        await _clear_dirty(db, scope)
        before_rev = await repo.facts_revision(scope, "BTCUSDT")

        filled = await h.commit_fills(repo, scope, [], Window(50, 99), checked_at=200)
        assert filled.coverage_changed is True and filled.facts_revision == before_rev + 1
        assert (filled.coverage_changed_from_ms, filled.dirty_from_ms) == (50, 50)
        wins = await repo.windows(scope, "fills", "BTCUSDT")
        assert [(r["start_ms"], r["end_ms"], r["state"]) for r in wins] == [(0, 150, "complete")]

        await _clear_dirty(db, scope)
        whole = Window(0, 150)
        pend = WindowRead((), (), (whole,), (), 1)
        lost = await repo.commit_fills(scope, "BTCUSDT", whole, pend, checked_at=300)
        assert lost.coverage_changed is True and lost.facts_revision == filled.facts_revision + 1
        assert (lost.coverage_changed_from_ms, lost.dirty_from_ms) == (0, 0)
        assert [r["state"] for r in await repo.windows(scope, "fills", "BTCUSDT")] == ["pending"]

    async def test_fill_import_dirty_revision_is_durable_and_exact_repeat_is_noop(self, storage):
        db, repo, scope = storage
        row = UserTradeDTO.model_validate(FILL)
        first = await h.commit_fills(repo, scope, [row], checked_at=101)
        assert first.dirty_from_ms == 0
        await _clear_dirty(db, scope)
        same = await h.commit_fills(repo, scope, [row], checked_at=102)
        assert same.inserted_count == 0 and same.coverage_changed is False
        assert same.facts_revision == first.facts_revision and same.dirty_from_ms is None
        assert await repo.projection_state(scope, "BTCUSDT") == (first.facts_revision, None)

    @pytest.mark.parametrize(
        ("key", "order_row", "obs_count"),
        [("repair", OrderDTO.model_validate(ORDER_RESPONSE), 1), ("missing", None, 0)],
        ids=["terminal_order_repaired", "not_found_backs_off"],
    )
    async def test_repair_order_observation_and_backoff(self, storage, key, order_row, obs_count):
        db, repo, scope = storage
        commands = CommandRepo(db)
        await commands.insert(key, "a", None, "MARKET_OPEN", '{"symbol":"BTCUSDT"}', 1, "ct-x")
        await commands.set_status(key, "CONFIRMED")
        reader = AsyncMock()
        reader.order.return_value = order_row
        sync = HistorySynchronizer(reader, repo, clock_ms=lambda: 1000)
        await sync.repair_order(scope)
        await sync.repair_order(scope)
        reader.order.assert_awaited_once_with("a", "BTCUSDT", "ct-x")
        assert len(await db.fetchall("SELECT * FROM follower_order_observations")) == obs_count
        assert (await commands.get(key))["status"] == "CONFIRMED"
        if order_row is None:
            assert await repo.repair_candidate(scope, 301001) is not None

    async def test_capture_checkpoint_missing_upsert_and_validation(self, storage):
        _, repo, scope = storage
        assert await repo.capture_state(scope, "BTCUSDT") is None
        await repo.record_capture(scope, "BTCUSDT", start_ms=0, end_ms=100, now_ms=200)
        s = await repo.capture_state(scope, "BTCUSDT")
        assert (s["cap_start_ms"], s["cap_end_ms"], s["last_error"]) == (0, 100, None)
        await repo.record_capture(
            scope, "BTCUSDT", start_ms=0, end_ms=100, now_ms=300, error="deferred"
        )
        s = await repo.capture_state(scope, "BTCUSDT")
        assert (s["cap_end_ms"], s["last_error"], s["updated_at"]) == (100, "deferred", 300)
        assert await repo.capture_state(replace(scope, account_id="b"), "BTCUSDT") is None
        for sm, em, nm in ((200, 100, 300), (-1, 100, 300), (0, 100, -5)):
            with pytest.raises(ValueError):
                await repo.record_capture(scope, "BTCUSDT", start_ms=sm, end_ms=em, now_ms=nm)

    async def test_proven_order_sources_require_command_link_and_trade(self, storage):
        db, repo, scope = storage
        await h.link_order(db, repo, scope, 11, "ct-1", key="cmd-1")
        assert await repo.proven_order_sources(scope, "BTCUSDT") == {11: "copy"}

    async def test_proven_order_sources_exclude_unproven_rows(self, storage):
        db, repo, scope = storage
        await h.link_order(db, repo, scope, 11, "ct-1", key="cmd-1")
        await h.link_order(
            db, repo, scope, 12, "ct-2", key="cmd-2", status="FAILED", trade_id=None, observed_at=51
        )
        await h.link_order(
            db, repo, scope, 13, "ct-3", key="cmd-3", kind="PLACE_STOP", observed_at=52
        )
        assert await repo.proven_order_sources(scope, "BTCUSDT") == {11: "copy"}
        assert await repo.proven_order_sources(scope, "ETHUSDT") == {}
        with pytest.raises(ValueError):
            await repo.proven_order_sources(scope, "")

    async def test_protection_observation_window_and_baseline(self, storage):
        _, repo, scope = storage
        for oid, coid, kind, key, at in (
            (21, "ct-s1", "PLACE_STOP", "k1", 10),
            (22, "ct-s2", "PLACE_STOP", "k2", 60),
            (23, "ct-t1", "PLACE_TP", "k3", 70),
        ):
            await repo.observe_order(
                scope, h.make_order(oid, coid), kind=kind, command_key=key, observed_at=at
            )
        rows = await repo.protection_observations(scope, "BTCUSDT", 50, 80)
        assert [(r["client_order_id"], r["kind"]) for r in rows] == [
            ("ct-s2", "PLACE_STOP"),
            ("ct-t1", "PLACE_TP"),
        ]
        base = await repo.latest_protection_places(scope, "BTCUSDT", 50)
        assert {(r["kind"], r["client_order_id"]) for r in base} == {("PLACE_STOP", "ct-s1")}
        assert await repo.protection_canceled_before(scope, "BTCUSDT", "ct-s1", 50) is False
        with pytest.raises(ValueError):
            await repo.protection_observations(scope, "BTCUSDT", 80, 50)

    async def test_unconfirmed_cancel_does_not_erase_baseline(self, storage):
        db, repo, scope = storage
        commands = CommandRepo(db)
        body = json.dumps({"symbol": "BTCUSDT", "origClientOrderId": "ct-s1"})
        await commands.insert("cmd-x", scope.account_id, None, "CANCEL_ORDER", body, 1, "ct-x")
        ord_ = h.make_order(29, "ct-x")
        await repo.observe_order(
            scope, ord_, kind="CANCEL_ORDER", command_key="cmd-x", observed_at=40
        )
        assert await repo.protection_canceled_before(scope, "BTCUSDT", "ct-s1", 50) is False
        await commands.set_status("cmd-x", "CONFIRMED")
        assert await repo.protection_canceled_before(scope, "BTCUSDT", "ct-s1", 50) is True

    async def test_command_lookup_by_client_order_id(self, storage):
        db, _, scope = storage
        commands = CommandRepo(db)
        assert await commands.by_client_order_id(scope.account_id, "ct-missing") is None
        await commands.insert(
            "cmd-a", scope.account_id, None, "PLACE_STOP", '{"stopPrice":"100"}', 1, "ct-a"
        )
        row = await commands.by_client_order_id(scope.account_id, "ct-a")
        assert row is not None and row["command_key"] == "cmd-a" and row["status"] == "PENDING"
        with pytest.raises(ValueError):
            await commands.by_client_order_id("", "ct-a")
