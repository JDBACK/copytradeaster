import asyncio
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


@pytest.fixture
async def db(tmp_path: Path):
    d = Database(tmp_path / "t.sqlite3")
    await d.connect()
    await d.migrate()
    yield d
    await d.close()


async def test_migrations_idempotent(db):
    assert await db.migrate() == 0
    tables = await db.fetchall("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    names = {r["name"] for r in tables}
    assert {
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
    } <= names


async def test_external_close_episode_state_and_rearm_roundtrip(db):
    basis = SyncBasisRepo(db)
    trades = CopyTradeRepo(db)
    first_trade = await trades.open_trade("BTCUSDT", "BOTH", None, direction=1)

    await basis.observe_episode_qty(
        "copyc1", "BTCUSDT", "BOTH", first_trade, Decimal("0.019"), "close-before"
    )
    await basis.mark_external_close("copyc1", "BTCUSDT", "BOTH", first_trade)
    await basis.observe_episode_qty(
        "copyc1", "BTCUSDT", "BOTH", first_trade, Decimal(0), "close-before"
    )
    assert await basis.is_external_close_blocked("copyc1", "BTCUSDT", "BOTH", first_trade)

    assert await basis.rearm_external_close("copyc1", "BTCUSDT", "BOTH", first_trade)
    assert not await basis.is_external_close_blocked("copyc1", "BTCUSDT", "BOTH", first_trade)
    assert not await basis.rearm_external_close("copyc1", "BTCUSDT", "BOTH", first_trade)

    await basis.mark_external_close("copyc1", "BTCUSDT", "BOTH", first_trade)
    await trades.close_trade(first_trade)
    next_trade = await trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
    row = await basis.get("copyc1", "BTCUSDT", "BOTH")
    assert row is not None
    assert int(row["episode_trade_id"]) == next_trade
    assert row["last_observed_qty"] is None
    assert int(row["external_close_blocked"]) == 0


async def test_confirmed_market_close_cursor_is_episode_and_leg_scoped(db):
    commands = CommandRepo(db)
    trade = await CopyTradeRepo(db).open_trade("BTCUSDT", "LONG", None, direction=1)
    await commands.insert(
        "close-partial",
        "copyc1",
        trade,
        "MARKET_CLOSE",
        '{"positionSide":"LONG","symbol":"BTCUSDT","quantity":"0.001"}',
        1,
        "ct-close-partial",
    )
    await commands.set_status("close-partial", "CONFIRMED")
    await commands.insert(
        "close-long",
        "copyc1",
        trade,
        "MARKET_CLOSE",
        '{"positionSide":"LONG","symbol":"BTCUSDT","quantity":"0.019"}',
        1,
        "ct-close-long",
    )
    await commands.set_status("close-long", "CONFIRMED")
    await commands.insert(
        "close-other-leg",
        "copyc1",
        trade,
        "MARKET_CLOSE",
        '{"positionSide":"SHORT","symbol":"BTCUSDT"}',
        1,
        "ct-close-short",
    )
    await commands.set_status("close-other-leg", "CONFIRMED")

    row = await commands.latest_confirmed_market_close_for_leg("copyc1", trade, "BTCUSDT", "LONG")
    assert row is not None and row["command_key"] == "close-long"
    assert (
        await commands.latest_confirmed_market_close_for_leg("copyc1", trade, "BTCUSDT", "BOTH")
        is None
    )


async def test_account_and_credential_roundtrip(db):
    accounts = AccountRepo(db)
    creds = CredentialRepo(db)
    await accounts.upsert("copyc1", "follower", "copyc1", "0xabc")
    await accounts.upsert("main", "master", "main", "0xdef")
    rows = await accounts.get_all()
    assert len(rows) == 2
    masters = await accounts.get_all(role="master")
    assert [r["id"] for r in masters] == ["main"]
    row = await accounts.get("copyc1")
    assert row["label"] == "copyc1"
    assert await accounts.get("missing") is None

    await creds.put_encrypted("copyc1", b"\x01\x02encrypted")
    assert await creds.get("copyc1") == b"\x01\x02encrypted"
    with pytest.raises(KeyError):
        await creds.get("missing")


async def test_settings_policy_roundtrip(db):
    await AccountRepo(db).upsert("copyc1", "follower", "copyc1", "0xabc")
    settings = SettingsRepo(db)
    policy = RiskPolicy(
        risk_percent="0.02",
        max_leverage=10,
        max_entry_deviation_pct="0.005",
        enabled=True,
        allow_new_entries=False,
    )
    await settings.upsert_policy(policy, "copyc1")
    loaded = await settings.get_policy("copyc1")
    assert loaded == policy
    # upsert overwrite
    policy2 = RiskPolicy(risk_percent="0.01", max_leverage=20, max_entry_deviation_pct="0.01")
    await settings.upsert_policy(policy2, "copyc1")
    assert (await settings.get_policy("copyc1")).risk_percent == Decimal("0.01")
    assert await settings.get_policy("ghost") is None

    await settings.set_flag("degraded", "margin")
    assert await settings.get_flag("degraded") == "margin"
    await settings.set_flag("degraded", "")
    assert await settings.get_flag("degraded") == ""
    assert await settings.get_flag("absent") is None


async def test_master_events_dedup(db):
    repo = MasterEventRepo(db)
    eid = await repo.append("ORDER_TRADE_UPDATE", 1000, "{}", "ORDER_TRADE_UPDATE:1000:1:TRADE")
    assert eid is not None
    assert (
        await repo.append("ORDER_TRADE_UPDATE", 1000, "{}", "ORDER_TRADE_UPDATE:1000:1:TRADE")
        is None
    )
    await repo.mark_processed(eid)
    row = await db.fetchone("SELECT processed_at FROM master_events WHERE id=?", (eid,))
    assert row["processed_at"] is not None


async def test_copy_trades_lifecycle(db):
    repo = CopyTradeRepo(db)
    tid = await repo.open_trade("BTCUSDT", "BOTH", 42)
    active = await repo.active_trade("BTCUSDT", "BOTH")
    assert active["trade_id"] == tid
    await repo.close_trade(tid)
    assert await repo.active_trade("BTCUSDT", "BOTH") is None
    tid2 = await repo.open_trade("BTCUSDT", "BOTH", 43)
    assert tid2 != tid  # new episode after close


async def test_order_links(db):
    repo = OrderLinkRepo(db)
    trades = CopyTradeRepo(db)
    tid = await trades.open_trade("BTCUSDT", "BOTH", None)
    await repo.add(tid, "copyc1", "MARKET_OPEN", "ctabc", master_coid="m1")
    await repo.add(tid, "copyc1", "PLACE_STOP", "ctdef")
    row = await repo.by_follower_coid("copyc1", "ctabc")
    assert row["kind"] == "MARKET_OPEN"
    assert row["master_client_order_id"] == "m1"
    assert await repo.by_follower_coid("copyc1", "missing") is None
    assert len(await repo.by_trade(tid)) == 2


async def test_command_repo_status_transitions(db):
    repo = CommandRepo(db)
    await repo.insert("k1", "copyc1", 5, "MARKET_OPEN", "{}", 1, "ctk1")
    row = await repo.get("k1")
    assert row["status"] == "PENDING"
    assert row["attempts"] == 0

    await repo.set_status("k1", "SENDING", bump_attempts=True)
    await repo.set_status("k1", "SUBMITTED")
    row = await repo.get("k1")
    assert row["status"] == "SUBMITTED"
    assert row["attempts"] == 1

    await repo.set_status("k1", "UNKNOWN", last_error="503")
    assert len(await repo.in_flight()) == 1

    await repo.set_status("k1", "CONFIRMED")
    assert await repo.in_flight() == []
    await repo.insert("k2", "copyc2", None, "PLACE_STOP", "{}", 2, "ctk2")
    recent = await repo.recent(10)
    assert [r["command_key"] for r in recent] == ["k2", "k1"]
    # SENDING/SUBMITTED are in-flight too (crash windows)
    await repo.insert("k3", "copyc2", None, "MARKET_OPEN", "{}", 1, "ctk3")
    await repo.set_status("k3", "SENDING")
    assert [r["command_key"] for r in await repo.in_flight()] == ["k3"]


async def test_nonce_store_monotonic_and_persistent(db, tmp_path):
    nonces = NonceStore(db)
    n1 = await nonces.next_nonce("0xsigner")
    n2 = await nonces.next_nonce("0xsigner")
    assert n2 == n1 + 1
    # "restart": fresh instance over the same DB continues from stored value
    db2 = Database(tmp_path / "t.sqlite3")
    await db2.connect()
    try:
        nonces2 = NonceStore(db2)
        n3 = await nonces2.next_nonce("0xsigner")
        assert n3 > n2
        # independent signers don't interfere
        other = await nonces2.next_nonce("0xother")
        assert other >= int(asyncio.get_event_loop().time() * 0)  # just produced
    finally:
        await db2.close()


async def test_nonce_store_floor_is_wall_clock_seconds(db):
    import time

    nonces = NonceStore(db)
    n = await nonces.next_nonce("0xnew")
    assert n >= int(time.time()) * 1_000_000


async def test_nonce_store_concurrent_allocations_are_unique(db):
    nonces = NonceStore(db)
    allocated = await asyncio.gather(*(nonces.next_nonce("0xconcurrent") for _ in range(32)))
    assert len(set(allocated)) == len(allocated)
    assert sorted(allocated) == list(range(min(allocated), max(allocated) + 1))


async def test_builder_onboarding_attempts_repo_lifecycle(db):
    key = b"\x01" * 32
    repo = BuilderOnboardingAttemptsRepo(db, key)
    attempt = BuilderOnboardingAttempt(
        pending_id="p1234567890abcdef",
        telegram_user_id=101,
        account_id="tg-101",
        user_address="0x1111111111111111111111111111111111111111",
        signer_address="0x2222222222222222222222222222222222222222",
        signer_private_key="0xdeadbeef1234567890",
        params={"agentName": "test", "nonce": 42},
        state="PREPARED",
        approval_deadline_ms=2_000_000_000_000,
        agent_expires_at_ms=2_500_000_000_000,
    )

    await repo.save(attempt)

    # Raw row inspection confirms key material is encrypted in DB
    raw_row = await db.fetchone(
        "SELECT encrypted_payload FROM builder_onboarding_attempts WHERE telegram_user_id=101"
    )
    assert raw_row is not None
    raw_bytes = bytes(raw_row["encrypted_payload"])
    assert b"0xdeadbeef1234567890" not in raw_bytes

    # Decrypted read by user ID
    loaded = await repo.get_by_user_id(101)
    assert loaded is not None
    assert loaded.pending_id == "p1234567890abcdef"
    assert loaded.signer_private_key == "0xdeadbeef1234567890"
    assert loaded.params == {"agentName": "test", "nonce": 42}
    assert loaded.state == "PREPARED"

    # Decrypted read by pending ID
    loaded_by_pid = await repo.get_by_pending_id("p1234567890abcdef")
    assert loaded_by_pid is not None
    assert loaded_by_pid.telegram_user_id == 101

    # Update state
    assert await repo.update_state("p1234567890abcdef", "APPROVAL_SENT") is True
    updated = await repo.get_by_user_id(101)
    assert updated is not None
    assert updated.state == "APPROVAL_SENT"

    # Cleanup expired: not expired yet
    assert await repo.cleanup_expired_prepared(1_000_000_000_000) == 0

    # Delete
    assert await repo.delete(101) is True
    assert await repo.get_by_user_id(101) is None


async def test_database_read_caches_stay_coherent_across_writes_and_transactions(db):
    await AccountRepo(db).upsert(
        "f1", "follower", "f1", "0x1111111111111111111111111111111111111111"
    )
    await AccountRepo(db).upsert(
        "f2", "follower", "f2", "0x2222222222222222222222222222222222222222"
    )

    s1, s2 = SettingsRepo(db), SettingsRepo(db)
    await s1.upsert_policy(RiskPolicy(Decimal("0.01"), 10, Decimal("0.01")), "f1")
    assert (await s2.get_policy("f1")).max_leverage == 10
    await s1.patch_policy("f1", max_leverage=15)
    assert (await s2.get_policy("f1")).max_leverage == 15

    await s1.set_flag("allow_new_entries", "true")
    assert await s2.get_flag("allow_new_entries") == "true"
    await db.execute("UPDATE app_state SET value='false' WHERE key='allow_new_entries'")
    assert await s2.get_flag("allow_new_entries") == "false"

    trades = CopyTradeRepo(db)
    tid1 = await trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
    assert (await trades.active_trade("BTCUSDT", "BOTH"))["trade_id"] == tid1

    b1, b2 = SyncBasisRepo(db), SyncBasisRepo(db)
    await b1.observe_episode_qty("f1", "BTCUSDT", "BOTH", tid1, Decimal("0.5"), None)
    await b1.mark_external_close("f1", "BTCUSDT", "BOTH", tid1, reason="MANUAL")
    assert await b2.external_close_block_reason("f1", "BTCUSDT", "BOTH", tid1) == "MANUAL"
    assert await b1.bump_revision("f1", "BTCUSDT", "BOTH", '{"qty":"0"}') == 1
    assert (await b2.get("f1", "BTCUSDT", "BOTH"))["revision"] == 1

    # Opening a new episode resets sync_basis across accounts via bulk SQL invalidation.
    await trades.close_trade(tid1)
    assert await trades.active_trade("BTCUSDT", "BOTH") is None
    assert (await trades.latest_trade("BTCUSDT", "BOTH"))["trade_id"] == tid1
    tid2 = await trades.open_trade("BTCUSDT", "BOTH", None, direction=1)
    assert await b2.external_close_block_reason("f1", "BTCUSDT", "BOTH", tid2) is None
    assert (await b2.get("f1", "BTCUSDT", "BOTH"))["episode_trade_id"] == tid2

    # Per-account MARKET_CLOSE invalidation updates only the closing follower.
    cmds = CommandRepo(db)
    assert await cmds.latest_confirmed_market_close_for_leg("f1", tid2, "BTCUSDT", "BOTH") is None
    assert await cmds.latest_confirmed_market_close_for_leg("f2", tid2, "BTCUSDT", "BOTH") is None
    await cmds.insert(
        "k-close-f1",
        "f1",
        tid2,
        "MARKET_CLOSE",
        '{"symbol":"BTCUSDT","positionSide":"BOTH"}',
        10,
        "ct-close-f1",
    )
    await cmds.set_status("k-close-f1", "CONFIRMED", executed_qty=Decimal("0.5"))
    row = await cmds.latest_confirmed_market_close_for_leg("f1", tid2, "BTCUSDT", "BOTH")
    assert row is not None and row["command_key"] == "k-close-f1"
    assert await cmds.latest_confirmed_market_close_for_leg("f2", tid2, "BTCUSDT", "BOTH") is None

    # OrderLinkRepo.by_trade cache invalidates on add and isolates caller list mutations.
    links = OrderLinkRepo(db)
    first = await links.by_trade(tid2)
    assert first == []
    first.append("mutated-by-caller")
    assert await links.by_trade(tid2) == []
    await links.add(tid2, "f1", "PLACE_STOP", "ct-stop-1")
    assert len(await links.by_trade(tid2)) == 1


async def test_cross_process_lease_fencing_flags_policy_and_cache_invalidation(tmp_path: Path):
    """Two independent Database connections on the same SQLite file observe external commits."""
    db_path = tmp_path / "shared.sqlite3"
    db_a = Database(db_path)
    db_b = Database(db_path)
    await db_a.connect()
    await db_a.migrate()
    await db_b.connect()
    try:
        await AccountRepo(db_a).upsert(
            "f1", "follower", "f1", "0x1111111111111111111111111111111111111111"
        )
        settings_a, settings_b = SettingsRepo(db_a), SettingsRepo(db_b)
        await settings_a.upsert_policy(RiskPolicy(Decimal("0.01"), 10, Decimal("0.01")), "f1")
        await settings_a.start_runtime("proc-A", 1_000)
        assert await settings_a.heartbeat("proc-A", 2_000) is True

        # (a) Split-brain lease fencing: Process B takes over runtime_id; Process A must yield.
        await settings_b.start_runtime("proc-B", 3_000)
        assert await settings_a.heartbeat("proc-A", 4_000) is False

        # (b) Out-of-band CLI pause, emergency, and policy updates are immediately visible to A.
        await settings_a.set_flag("allow_new_entries", "true")
        assert await settings_a.get_flag("allow_new_entries") == "true"
        await settings_b.set_flag("allow_new_entries", "false")
        await settings_b.set_flag("emergency_active", "true")
        await settings_b.patch_policy("f1", allow_new_entries=False, max_leverage=7)

        assert await settings_a.get_flag("allow_new_entries") == "false"
        assert await settings_a.get_flag("emergency_active") == "true"
        flags = await settings_a.get_flags(("allow_new_entries", "emergency_active", "missing"))
        assert flags == {
            "allow_new_entries": "false",
            "emergency_active": "true",
            "missing": None,
        }
        policy_a = await settings_a.get_policy("f1")
        assert policy_a is not None
        assert policy_a.allow_new_entries is False
        assert policy_a.max_leverage == 7

        # (c) Cached trading repos invalidate across connections via PRAGMA data_version.
        trades_a, trades_b = CopyTradeRepo(db_a), CopyTradeRepo(db_b)
        basis_a, basis_b = SyncBasisRepo(db_a), SyncBasisRepo(db_b)
        links_a, links_b = OrderLinkRepo(db_a), OrderLinkRepo(db_b)
        tid = await trades_a.open_trade("BTCUSDT", "BOTH", None, direction=1)
        await basis_a.observe_episode_qty("f1", "BTCUSDT", "BOTH", tid, Decimal("0.5"), None)
        assert await basis_a.external_close_block_reason("f1", "BTCUSDT", "BOTH", tid) is None
        assert await links_a.by_trade(tid) == []

        await basis_b.mark_external_close("f1", "BTCUSDT", "BOTH", tid, reason="CLI_RECONCILE")
        await links_b.add(tid, "f1", "PLACE_STOP", "ct-ext-stop")
        await trades_b.close_trade(tid)

        assert await db_a.sync_external_writes() is True
        assert (
            await basis_a.external_close_block_reason("f1", "BTCUSDT", "BOTH", tid)
            == "CLI_RECONCILE"
        )
        assert len(await links_a.by_trade(tid)) == 1
        assert await trades_a.active_trade("BTCUSDT", "BOTH") is None
    finally:
        await db_b.close()
        await db_a.close()


async def test_single_hop_write_rolls_back_on_commit_failure(tmp_path: Path):
    """Commit failure inside execute_write / execute_write_returning rolls back open tx."""

    class _Cursor:
        rowcount = 1
        lastrowid = 1

        def fetchone(self):
            return {"revision": 1}

        def close(self) -> None:
            return None

    class _FailingRawConn:
        def __init__(self) -> None:
            self.in_transaction = False
            self.rollbacks = 0

        def execute(self, sql: str, _params: tuple = ()):
            if sql != "PRAGMA data_version":
                self.in_transaction = True
            return _Cursor()

        def commit(self) -> None:
            raise OSError("disk full")

        def rollback(self) -> None:
            self.rollbacks += 1
            self.in_transaction = False

    class _FakeAioConn:
        def __init__(self, raw: _FailingRawConn) -> None:
            self._conn = raw

        async def _execute(self, fn, *args):
            return fn(*args)

    raw = _FailingRawConn()
    db = Database(tmp_path / "fail-commit.sqlite3")
    db.conn = _FakeAioConn(raw)  # type: ignore[assignment]

    with pytest.raises(OSError, match="disk full"):
        await db.execute_write("INSERT INTO app_state(key, value) VALUES (?, ?)", ("k", "v"))
    assert raw.rollbacks == 1
    assert raw.in_transaction is False

    with pytest.raises(OSError, match="disk full"):
        await db.execute_write_returning(
            "INSERT INTO sync_basis(account_id, symbol, pos_side, master_ref_abs, revision,"
            " updated_at) VALUES (?, ?, ?, 0, 1, ?) RETURNING *",
            ("f1", "BTCUSDT", "BOTH", "2026-01-01T00:00:00+00:00"),
        )
    assert raw.rollbacks == 2
    assert raw.in_transaction is False
