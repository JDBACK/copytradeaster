import asyncio
import sqlite3
import time
from decimal import Decimal
from pathlib import Path

import pytest

from copytradeaster.domain.models import RiskPolicy
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    BuilderOnboardingAttempt,
    BuilderOnboardingAttemptsRepo,
    CommandRepo,
    CopyTradeRepo,
    CredentialRepo,
    MasterEventRepo,
    NonceStore,
    OrderLinkRepo,
    SettingsRepo,
    SyncBasisRepo,
)


async def test_migrations_idempotent(db):
    assert await db.migrate() == 0
    rows = await db.fetchall("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    need = {
        "accounts",
        "credentials",
        "copy_settings",
        "master_events",
        "copy_trades",
        "order_links",
        "execution_commands",
        "nonce_store",
        "app_state",
        "schema_migrations",
    }
    assert need <= {r["name"] for r in rows}


async def test_external_close_episode_state_and_rearm_roundtrip(db):
    basis, trades, leg = SyncBasisRepo(db), CopyTradeRepo(db), ("copyc1", "BTCUSDT", "BOTH")
    t1 = await trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
    await basis.observe_episode_qty(*leg, t1, Decimal("0.019"), "close-before")
    await basis.mark_external_close(*leg, t1)
    await basis.observe_episode_qty(*leg, t1, Decimal(0), "close-before")
    assert await basis.is_external_close_blocked(*leg, t1)
    assert await basis.rearm_external_close(*leg, t1)
    assert not await basis.is_external_close_blocked(*leg, t1)
    assert not await basis.rearm_external_close(*leg, t1)
    await basis.mark_external_close(*leg, t1)
    await trades.close_trade(t1)
    t2 = await trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
    row = await basis.get(*leg)
    assert row is not None and int(row["episode_trade_id"]) == t2
    assert row["last_observed_qty"] is None and int(row["external_close_blocked"]) == 0


async def test_confirmed_market_close_cursor_is_episode_and_leg_scoped(db):
    cmds, trade = (
        CommandRepo(db),
        await CopyTradeRepo(db).open_trade("BTCUSDT", "LONG", None, direction=1),
    )
    for k, pl, cid in (
        ("close-partial", '{"positionSide":"LONG","symbol":"BTCUSDT","quantity":"0.001"}', "ct-p"),
        ("close-long", '{"positionSide":"LONG","symbol":"BTCUSDT","quantity":"0.019"}', "ct-l"),
        ("close-other-leg", '{"positionSide":"SHORT","symbol":"BTCUSDT"}', "ct-s"),
    ):
        await cmds.insert(k, "copyc1", trade, "MARKET_CLOSE", pl, 1, cid)
        await cmds.set_status(k, "CONFIRMED")
    row = await cmds.latest_confirmed_market_close_for_leg("copyc1", trade, "BTCUSDT", "LONG")
    assert row is not None and row["command_key"] == "close-long"
    assert (
        await cmds.latest_confirmed_market_close_for_leg("copyc1", trade, "BTCUSDT", "BOTH") is None
    )


async def test_account_and_credential_roundtrip(db):
    accts, creds = AccountRepo(db), CredentialRepo(db)
    await accts.upsert("copyc1", "follower", "copyc1", "0xabc")
    await accts.upsert("main", "master", "main", "0xdef")
    assert len(await accts.get_all()) == 2
    assert [r["id"] for r in await accts.get_all(role="master")] == ["main"]
    assert (await accts.get("copyc1"))["label"] == "copyc1" and await accts.get("missing") is None
    await creds.put_encrypted("copyc1", b"\x01\x02encrypted")
    assert await creds.get("copyc1") == b"\x01\x02encrypted"
    with pytest.raises(KeyError):
        await creds.get("missing")


async def test_settings_policy_roundtrip(db):
    await AccountRepo(db).upsert("copyc1", "follower", "copyc1", "0xabc")
    st, pol = (
        SettingsRepo(db),
        RiskPolicy("0.02", 10, "0.005", enabled=True, allow_new_entries=False),
    )
    await st.upsert_policy(pol, "copyc1")
    assert await st.get_policy("copyc1") == pol
    await st.upsert_policy(RiskPolicy("0.01", 20, "0.01"), "copyc1")
    assert (await st.get_policy("copyc1")).risk_percent == Decimal("0.01")
    assert await st.get_policy("ghost") is None
    await st.set_flag("degraded", "margin")
    assert await st.get_flag("degraded") == "margin"
    await st.set_flag("degraded", "")
    assert await st.get_flag("degraded") == "" and await st.get_flag("absent") is None


async def test_bug04_settings_set_flags_and_degraded_atomic_commit_and_rollback(db):
    st = SettingsRepo(db)
    await st.set_flags({"k1": "v1", "k2": "v2"})
    assert await st.get_flags(("k1", "k2")) == {"k1": "v1", "k2": "v2"}
    await db.execute_write(
        "CREATE TRIGGER abort_boom BEFORE INSERT ON app_state "
        "WHEN NEW.key = 'boom' BEGIN SELECT RAISE(ABORT, 'injected'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        await st.set_flags({"k_partial": "should-rollback", "boom": "x"})
    assert await st.get_flags(("k_partial", "boom")) == {"k_partial": None, "boom": None}

    await st.set_flag("degraded", "reason-1")
    dkeys = ("degraded", "degraded_active", "degraded_reason", "degraded_since")
    first = await st.get_flags(dkeys)
    assert first["degraded"] == first["degraded_reason"] == "reason-1"
    assert first["degraded_active"] == "true" and first["degraded_since"]
    await st.set_flag("degraded", "reason-2")
    assert await st.get_flag("degraded_since") == first["degraded_since"]
    assert await st.get_flag("degraded_reason") == "reason-2"
    await st.clear_degraded()
    cleared = {"degraded_active": "false", "degraded_reason": "", "degraded_since": ""}
    assert await st.get_flags(dkeys[1:]) == cleared

    await db.execute_write(
        "CREATE TRIGGER abort_deg BEFORE INSERT ON app_state "
        "WHEN NEW.key = 'degraded_reason' BEGIN SELECT RAISE(ABORT, 'degraded-fail'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="degraded-fail"):
        await st.set_flag("degraded", "reason-3")
    assert await st.get_flags(dkeys[1:]) == cleared


async def test_master_events_dedup(db):
    repo = MasterEventRepo(db)
    eid = await repo.append("ORDER_TRADE_UPDATE", 1000, "{}", "ORDER_TRADE_UPDATE:1000:1:TRADE")
    assert eid is not None
    assert (
        await repo.append("ORDER_TRADE_UPDATE", 1000, "{}", "ORDER_TRADE_UPDATE:1000:1:TRADE")
        is None
    )
    await repo.mark_processed(eid)
    assert (await db.fetchone("SELECT processed_at FROM master_events WHERE id=?", (eid,)))[
        "processed_at"
    ]


async def test_copy_trades_lifecycle(db):
    repo = CopyTradeRepo(db)
    tid = await repo.open_trade("BTCUSDT", "BOTH", 42)
    assert (await repo.active_trade("BTCUSDT", "BOTH"))["trade_id"] == tid
    await repo.close_trade(tid)
    assert await repo.active_trade("BTCUSDT", "BOTH") is None
    assert await repo.open_trade("BTCUSDT", "BOTH", 43) != tid


async def test_order_links(db):
    repo, tid = OrderLinkRepo(db), await CopyTradeRepo(db).open_trade("BTCUSDT", "BOTH", None)
    await repo.add(tid, "copyc1", "MARKET_OPEN", "ctabc", master_coid="m1")
    await repo.add(tid, "copyc1", "PLACE_STOP", "ctdef")
    row = await repo.by_follower_coid("copyc1", "ctabc")
    assert row["kind"] == "MARKET_OPEN" and row["master_client_order_id"] == "m1"
    assert (
        await repo.by_follower_coid("copyc1", "missing") is None
        and len(await repo.by_trade(tid)) == 2
    )


async def test_command_repo_status_transitions(db):
    repo = CommandRepo(db)
    await repo.insert("k1", "copyc1", 5, "MARKET_OPEN", "{}", 1, "ctk1")
    r = await repo.get("k1")
    assert r["status"] == "PENDING" and r["attempts"] == 0
    await repo.set_status("k1", "SENDING", bump_attempts=True)
    await repo.set_status("k1", "SUBMITTED")
    r = await repo.get("k1")
    assert r["status"] == "SUBMITTED" and r["attempts"] == 1
    await repo.set_status("k1", "UNKNOWN", last_error="503")
    assert len(await repo.in_flight()) == 1
    await repo.set_status("k1", "CONFIRMED")
    assert await repo.in_flight() == []
    await repo.insert("k2", "copyc2", None, "PLACE_STOP", "{}", 2, "ctk2")
    assert [x["command_key"] for x in await repo.recent(10)] == ["k2", "k1"]
    await repo.insert("k3", "copyc2", None, "MARKET_OPEN", "{}", 1, "ctk3")
    await repo.set_status("k3", "SENDING")
    assert [x["command_key"] for x in await repo.in_flight()] == ["k3"]


async def test_nonce_store_monotonic_and_persistent(db):
    nonces = NonceStore(db)
    n1, n2 = await nonces.next_nonce("0xsigner"), await nonces.next_nonce("0xsigner")
    assert n2 == n1 + 1
    async with Database(db.path) as db2:
        n = NonceStore(db2)
        assert await n.next_nonce("0xsigner") > n2 and await n.next_nonce("0xother") >= 0


async def test_nonce_store_floor_is_wall_clock_seconds(db):
    assert await NonceStore(db).next_nonce("0xnew") >= int(time.time()) * 1_000_000


async def test_nonce_store_concurrent_allocations_are_unique(db):
    nonces = NonceStore(db)
    got = await asyncio.gather(*(nonces.next_nonce("0xconcurrent") for _ in range(32)))
    assert len(set(got)) == len(got) and sorted(got) == list(range(min(got), max(got) + 1))


async def test_builder_onboarding_attempts_repo_lifecycle(db):
    repo = BuilderOnboardingAttemptsRepo(db, b"\x01" * 32)
    att = BuilderOnboardingAttempt(
        "p1234567890abcdef",
        101,
        "tg-101",
        "0x" + "1" * 40,
        "0x" + "2" * 40,
        "0xdeadbeef1234567890",
        {"agentName": "test", "nonce": 42},
        "PREPARED",
        2_000_000_000_000,
        2_500_000_000_000,
    )
    await repo.save(att)
    raw = await db.fetchone(
        "SELECT encrypted_payload FROM builder_onboarding_attempts WHERE telegram_user_id=101"
    )
    assert raw is not None and b"0xdeadbeef1234567890" not in bytes(raw["encrypted_payload"])
    loaded = await repo.get_by_user_id(101)
    assert loaded is not None and loaded.pending_id == att.pending_id and loaded.state == "PREPARED"
    assert loaded.signer_private_key == att.signer_private_key and loaded.params == att.params
    by_pid = await repo.get_by_pending_id(att.pending_id)
    assert by_pid is not None and by_pid.telegram_user_id == 101
    assert await repo.update_state(att.pending_id, "APPROVAL_SENT") is True
    assert (await repo.get_by_user_id(101)).state == "APPROVAL_SENT"
    assert await repo.cleanup_expired_prepared(1_000_000_000_000) == 0
    assert await repo.delete(101) is True and await repo.get_by_user_id(101) is None


async def test_database_read_caches_stay_coherent_across_writes_and_transactions(db):
    for aid, ch in (("f1", "1"), ("f2", "2")):
        await AccountRepo(db).upsert(aid, "follower", aid, "0x" + ch * 40)
    s1, s2 = SettingsRepo(db), SettingsRepo(db)
    await s1.upsert_policy(RiskPolicy(Decimal("0.01"), 10, Decimal("0.01")), "f1")
    assert (await s2.get_policy("f1")).max_leverage == 10
    await s1.patch_policy("f1", max_leverage=15)
    assert (await s2.get_policy("f1")).max_leverage == 15
    await s1.set_flag("allow_new_entries", "true")
    assert await s2.get_flag("allow_new_entries") == "true"
    await db.execute("UPDATE app_state SET value='false' WHERE key='allow_new_entries'")
    assert await s2.get_flag("allow_new_entries") == "false"

    trades, b1, b2 = CopyTradeRepo(db), SyncBasisRepo(db), SyncBasisRepo(db)
    t1 = await trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
    assert (await trades.active_trade("BTCUSDT", "BOTH"))["trade_id"] == t1
    await b1.observe_episode_qty("f1", "BTCUSDT", "BOTH", t1, Decimal("0.5"), None)
    await b1.mark_external_close("f1", "BTCUSDT", "BOTH", t1, reason="MANUAL")
    assert await b2.external_close_block_reason("f1", "BTCUSDT", "BOTH", t1) == "MANUAL"
    assert await b1.bump_revision("f1", "BTCUSDT", "BOTH", '{"qty":"0"}') == 1
    assert (await b2.get("f1", "BTCUSDT", "BOTH"))["revision"] == 1

    await trades.close_trade(t1)
    assert await trades.active_trade("BTCUSDT", "BOTH") is None
    assert (await trades.latest_trade("BTCUSDT", "BOTH"))["trade_id"] == t1
    t2 = await trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
    assert await b2.external_close_block_reason("f1", "BTCUSDT", "BOTH", t2) is None
    assert (await b2.get("f1", "BTCUSDT", "BOTH"))["episode_trade_id"] == t2

    cmds = CommandRepo(db)
    assert await cmds.latest_confirmed_market_close_for_leg("f1", t2, "BTCUSDT", "BOTH") is None
    assert await cmds.latest_confirmed_market_close_for_leg("f2", t2, "BTCUSDT", "BOTH") is None
    pl = '{"symbol":"BTCUSDT","positionSide":"BOTH"}'
    await cmds.insert("k-close-f1", "f1", t2, "MARKET_CLOSE", pl, 10, "ct-close-f1")
    await cmds.set_status("k-close-f1", "CONFIRMED", executed_qty=Decimal("0.5"))
    row = await cmds.latest_confirmed_market_close_for_leg("f1", t2, "BTCUSDT", "BOTH")
    assert row is not None and row["command_key"] == "k-close-f1"
    assert await cmds.latest_confirmed_market_close_for_leg("f2", t2, "BTCUSDT", "BOTH") is None

    links = OrderLinkRepo(db)
    first = await links.by_trade(t2)
    assert first == []
    first.append("mutated-by-caller")
    assert await links.by_trade(t2) == []
    await links.add(t2, "f1", "PLACE_STOP", "ct-stop-1")
    assert len(await links.by_trade(t2)) == 1


async def test_cross_process_lease_fencing_flags_policy_and_cache_invalidation(tmp_path: Path):
    db_path = tmp_path / "shared.sqlite3"
    async with Database(db_path) as da:
        await da.migrate()
        async with Database(db_path) as db_b:
            await AccountRepo(da).upsert("f1", "follower", "f1", "0x" + "1" * 40)
            sa, sb = SettingsRepo(da), SettingsRepo(db_b)
            await sa.upsert_policy(RiskPolicy(Decimal("0.01"), 10, Decimal("0.01")), "f1")
            await sa.start_runtime("proc-A", 1_000)
            assert await sa.heartbeat("proc-A", 2_000) is True
            await sb.start_runtime("proc-B", 3_000)
            assert await sa.heartbeat("proc-A", 4_000) is False

            await sa.set_flag("allow_new_entries", "true")
            assert await sa.get_flag("allow_new_entries") == "true"
            await sb.set_flag("allow_new_entries", "false")
            await sb.set_flag("emergency_active", "true")
            await sb.patch_policy("f1", allow_new_entries=False, max_leverage=7)
            assert await sa.get_flag("allow_new_entries") == "false"
            assert await sa.get_flag("emergency_active") == "true"
            got_f = await sa.get_flags(("allow_new_entries", "emergency_active", "missing"))
            assert got_f == {
                "allow_new_entries": "false",
                "emergency_active": "true",
                "missing": None,
            }
            pa = await sa.get_policy("f1")
            assert pa is not None and not pa.allow_new_entries and pa.max_leverage == 7

            ta, tb = CopyTradeRepo(da), CopyTradeRepo(db_b)
            ba, bb = SyncBasisRepo(da), SyncBasisRepo(db_b)
            la, lb = OrderLinkRepo(da), OrderLinkRepo(db_b)
            tid = await ta.open_trade("BTCUSDT", "BOTH", None, direction=1)
            await ba.observe_episode_qty("f1", "BTCUSDT", "BOTH", tid, Decimal("0.5"), None)
            assert await ba.external_close_block_reason("f1", "BTCUSDT", "BOTH", tid) is None
            assert await la.by_trade(tid) == []
            await bb.mark_external_close("f1", "BTCUSDT", "BOTH", tid, reason="CLI_RECONCILE")
            await lb.add(tid, "f1", "PLACE_STOP", "ct-ext-stop")
            await tb.close_trade(tid)
            assert await da.sync_external_writes() is True
            assert (
                await ba.external_close_block_reason("f1", "BTCUSDT", "BOTH", tid)
                == "CLI_RECONCILE"
            )
            assert (
                len(await la.by_trade(tid)) == 1
                and await ta.active_trade("BTCUSDT", "BOTH") is None
            )


async def test_single_hop_write_rolls_back_on_commit_failure(tmp_path: Path, monkeypatch):
    class _Cur:
        rowcount = lastrowid = 1
        fetchone = staticmethod(lambda: {"revision": 1})
        close = staticmethod(lambda: None)

    class _Raw:
        def __init__(self) -> None:
            self.in_transaction, self.rollbacks = False, 0

        def execute(self, sql: str, _params: tuple = ()):
            if sql != "PRAGMA data_version":
                self.in_transaction = True
            return _Cur()

        def commit(self) -> None:
            raise OSError("disk full")

        def rollback(self) -> None:
            self.rollbacks += 1
            self.in_transaction = False

    class _Aio:
        def __init__(self, raw: _Raw) -> None:
            self._conn = raw

        async def _execute(self, fn, *args):
            return fn(*args)

    raw, db = _Raw(), Database(tmp_path / "fail-commit.sqlite3")
    monkeypatch.setattr(db, "conn", _Aio(raw))
    with pytest.raises(OSError, match="disk full"):
        await db.execute_write("INSERT INTO app_state(key, value) VALUES (?, ?)", ("k", "v"))
    assert raw.rollbacks == 1 and not raw.in_transaction
    with pytest.raises(OSError, match="disk full"):
        await db.execute_write_returning(
            "INSERT INTO sync_basis(account_id, symbol, pos_side, master_ref_abs, revision,"
            " updated_at) VALUES (?, ?, ?, 0, 1, ?) RETURNING *",
            ("f1", "BTCUSDT", "BOTH", "2026-01-01T00:00:00+00:00"),
        )
    assert raw.rollbacks == 2 and not raw.in_transaction
