"""S1.6 and historical migration lineage upgrade regressions."""

from __future__ import annotations

from pathlib import Path

from copytradeaster.storage.database import (
    EXTERNAL_CLOSE_INDEX_VERSION,
    MIGRATIONS,
    RECOVERY_CONTEXT_INDEX_VERSION,
    Database,
)
from tests.unit.storage.conftest import apply_through, schema_names

_FILL_SQL = (
    "INSERT INTO follower_fills(account_id,environment,symbol,exchange_trade_id,"
    "order_id,side,position_side,qty,price,quote_qty,realized_pnl,commission,"
    "commission_asset,executed_at) VALUES (?,'testnet','BTCUSDT',?,?,'BUY','BOTH',"
    "'1','100','100','0','0.1','USDT',?)"
)


async def _ghost_v33(path: Path) -> Database:
    db = Database(path)
    await db.connect()
    await apply_through(db, 32)
    await db.conn.execute("INSERT INTO schema_migrations(version) VALUES (33)")
    await db.conn.commit()
    return db


async def test_ghost_v33_upgrades_to_fresh_schema(tmp_path: Path):
    db = await _ghost_v33(tmp_path / "ghost.sqlite3")
    try:
        assert await db.migrate() == len(MIGRATIONS) - 34
        tables, indexes = await schema_names(db)
        assert {"follower_fills", "user_activity_events", "history_capture_state"} <= tables
        assert {"idx_follower_fills_time", "idx_follower_fills_order"} <= indexes
        await db.execute_write(
            "INSERT INTO accounts(id,role,label,user_address) VALUES ('a','follower','a','0x"
            + "1" * 40
            + "')"
        )
        await db.execute_write(_FILL_SQL, ("a", "1", "1", 1))
        assert await db.migrate() == 0
    finally:
        await db.close()


async def test_fresh_and_upgraded_schemas_converge(tmp_path: Path):
    ghost = await _ghost_v33(tmp_path / "ghost.sqlite3")
    try:
        await ghost.migrate()
        ghost_schema = await schema_names(ghost)
    finally:
        await ghost.close()
    async with Database(tmp_path / "fresh.sqlite3") as fresh:
        await fresh.migrate()
        assert ghost_schema == await schema_names(fresh)


async def test_corrective_g1_upgrade_marks_retained_history_dirty(tmp_path: Path):
    dirty_v = next(
        i
        for i, e in enumerate(MIGRATIONS)
        if isinstance(e, tuple) and any("dirty_from_ms" in s for s in e)
    )
    async with Database(tmp_path / "v57.sqlite3") as db:
        await apply_through(db, dirty_v - 1)
        for a in ("a", "b"):
            await db.conn.execute(
                "INSERT INTO accounts(id,role,label,user_address) VALUES (?,'follower',?,?)",
                (a, a, a),
            )
            await db.conn.execute(_FILL_SQL, (a, f"t-{a}", f"o-{a}", 40))
            for s, e in ((10, 50), (70, 100)):
                await db.conn.execute(
                    "INSERT INTO history_sync_state VALUES "
                    "(?,'testnet','fills','BTCUSDT',?,?,'complete',100)",
                    (a, s, e),
                )
        await db.conn.execute(
            "INSERT INTO history_scope_state VALUES ('a','testnet','BTCUSDT',7,100)"
        )
        await db.conn.execute(
            "INSERT INTO follower_episode_refs(public_ref,account_id,environment,symbol,"
            "position_side,anchor) VALUES ('stable-ref','a','testnet','BTCUSDT','BOTH','legacy')"
        )
        await db.conn.commit()
        assert await db.migrate() == len(MIGRATIONS) - 58
        for a, exp in (("a", (7, 10)), ("b", (1, 10))):
            row = await db.fetchone(
                "SELECT facts_revision,dirty_from_ms FROM history_scope_state "
                "WHERE account_id=? AND environment='testnet' AND symbol='BTCUSDT'",
                (a,),
            )
            assert (row["facts_revision"], row["dirty_from_ms"]) == exp
        assert await db.fetchone(
            "SELECT public_ref FROM follower_episode_refs WHERE public_ref='stable-ref'"
        )
        assert len(await db.fetchall("SELECT * FROM follower_fills")) == 2
        cov = await db.fetchall(
            "SELECT start_ms,end_ms,state FROM history_sync_state "
            "WHERE account_id='a' AND stream='fills' ORDER BY start_ms"
        )
        assert [(r["start_ms"], r["end_ms"], r["state"]) for r in cov] == [
            (10, 50, "complete"),
            (70, 100, "complete"),
        ]


async def test_hardening_v33_lineage_keeps_recovery_context_and_adds_history(tmp_path: Path):
    async with Database(tmp_path / "hardening-v33.sqlite3") as db:
        await apply_through(db, 32)
        await db.conn.execute("ALTER TABLE execution_commands ADD COLUMN recovery_context TEXT")
        await db.conn.execute("INSERT INTO schema_migrations(version) VALUES (33)")
        await db.conn.execute(
            "INSERT INTO execution_commands(command_key,account_id,trade_id,kind,payload,"
            "priority,status,attempts,last_error,client_order_id,created_at,updated_at,"
            "operation_id,recovery_context) VALUES "
            "('legacy-hardening','copy1',NULL,'MARKET_OPEN','{}',1,'UNKNOWN',1,NULL,"
            "'ctlegacy','2026-09-01','2026-09-01',NULL,'{\"symbol\":\"BTCUSDT\"}')"
        )
        await db.conn.commit()
        assert await db.migrate() == len(MIGRATIONS) - 34
        tables, _ = await schema_names(db)
        assert {"follower_fills", "user_activity_events"} <= tables
        row = await db.fetchone(
            "SELECT recovery_context FROM execution_commands WHERE command_key='legacy-hardening'"
        )
        assert row is not None and row["recovery_context"] == '{"symbol":"BTCUSDT"}'
        assert await db.migrate() == 0


async def test_frontend_v58_lineage_adds_recovery_and_close_proof_state(tmp_path: Path):
    async with Database(tmp_path / "frontend-v58.sqlite3") as db:
        await apply_through(db, RECOVERY_CONTEXT_INDEX_VERSION - 1)
        assert not await db._column_exists("execution_commands", "recovery_context")
        assert await db.migrate() == len(MIGRATIONS) - 59
        assert await db._column_exists("execution_commands", "recovery_context")
        assert await db._column_exists("execution_commands", "executed_qty")
        applied = await db.fetchone("SELECT MAX(version) AS version FROM schema_migrations")
        assert RECOVERY_CONTEXT_INDEX_VERSION == 59 and EXTERNAL_CLOSE_INDEX_VERSION == 60
        assert applied is not None and applied["version"] == len(MIGRATIONS) - 1 == 65
        cols = {r["name"] for r in await db.fetchall("PRAGMA table_info(sync_basis)")}
        need = {
            "episode_trade_id",
            "last_observed_qty",
            "last_engine_close_key",
            "external_close_blocked",
            "external_close_reason",
            "own_protective_filled",
            "own_protective_cause",
            "own_protective_evidence",
            "reentry_prompted_trade_id",
            "reentry_link_floor_id",
            "reentry_ack_evidence",
            "reentry_generation",
        }
        assert need <= cols
        tables, _ = await schema_names(db)
        assert "reentry_prompts" in tables


async def test_legacy_flat_protective_episode_is_quarantined_from_v60_and_v61(tmp_path: Path):
    cases = (
        (1, "BTCUSDT", "OPEN", "0", 0, True),
        (2, "ETHUSDT", "OPEN", "0", 0, False),
        (3, "SOLUSDT", "CLOSED", "0", 0, True),
        (4, "XRPUSDT", "OPEN", "0", 1, True),
        (5, "ADAUSDT", "OPEN", "0.005", 0, True),
    )
    for old_v in (60, 61):
        async with Database(tmp_path / f"legacy-v{old_v}.sqlite3") as db:
            await apply_through(db, old_v)
            for tid, sym, st, qty, dust, linked in cases:
                await db.execute_write(
                    "INSERT INTO copy_trades(trade_id,symbol,pos_side,opened_at,status) "
                    "VALUES (?,?,'BOTH','2026-09-12',?)",
                    (tid, sym, st),
                )
                await db.execute_write(
                    "INSERT INTO sync_basis(account_id,symbol,pos_side,master_ref_abs,revision,"
                    "updated_at,zero_target,episode_trade_id,last_observed_qty) "
                    "VALUES ('copyc1',?,'BOTH','1',1,'2026-09-12',?,?,?)",
                    (sym, dust, tid, qty),
                )
                if linked:
                    await db.execute_write(
                        "INSERT INTO order_links(trade_id,account_id,kind,"
                        "follower_client_order_id) VALUES (?,'copyc1','PLACE_STOP',?)",
                        (tid, f"ct-stop-{tid}"),
                    )
            assert await db.migrate() == len(MIGRATIONS) - 1 - old_v
            rows = {
                r["symbol"]: r
                for r in await db.fetchall("SELECT * FROM sync_basis ORDER BY symbol")
            }
            assert rows["BTCUSDT"]["external_close_blocked"] == 1
            assert rows["BTCUSDT"]["external_close_reason"] == "UPGRADE_FLAT_CAUSE_UNKNOWN"
            assert all(
                rows[s]["external_close_blocked"] == 0
                for s in ("ETHUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT")
            )
            assert await db.migrate() == 0
