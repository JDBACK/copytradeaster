"""Unit tests for Stage 2 runtime, onboarding, and emergency adapters."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from eth_account import Account
from pydantic import SecretStr

from copytradeaster.application.adapters import (
    AppEmergencyStateAdapter,
    AppStage2RuntimeAdapter,
    DirectOnboardingAdapter,
    SqliteOnboardingStore,
    Stage2Composition,
    build_stage2_composition,
)
from copytradeaster.application.control import EmergencyReport, EmergencyScope
from copytradeaster.aster.models import AgentDTO
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import AccountState, PositionKey, PosSide, RiskPolicy
from copytradeaster.onboarding.errors import OnboardingError, OnboardingErrorCode
from copytradeaster.onboarding.models import (
    AgentValidationSnapshot,
    DirectOnboardingRequest,
    DirectPreflightResult,
    OnboardingCommit,
    SignedReadBundle,
    stable_account_id,
)
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import AccountRepo, SettingsRepo, TelegramUserRepo
from copytradeaster.trading.leverage import LeverageError, PrepareReport
from tests.conftest import make_settings
from tests.support import make_agent_dto, make_position, make_position_state
from tests.unit.aster.conftest import KEY, SIGNER, USER

NEW_KEY = "0x" + "55" * 32


class _Registry:
    def __init__(self, runtimes: dict[str, Any] | None = None) -> None:
        self.runtimes = runtimes or {}

    def get(self, aid: str) -> Any | None:
        return self.runtimes.get(aid)


class _Coordinator:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.fail_reconcile, self.admission_open, self.entry_skipped_hook = False, True, None

    def set_entry_skipped_hook(self, hook: Any) -> None:
        self.entry_skipped_hook = hook

    async def close_generation_admission(self) -> None:
        self.events.append("close")
        self.admission_open = False

    async def open_generation_admission(self) -> None:
        self.events.append("open")
        self.admission_open = True


class _PermissionClient:
    def __init__(self, agent: AgentDTO) -> None:
        self.agent_record = agent

    async def agent(self, aid: str) -> AgentDTO:
        assert aid == "tg-7"
        return self.agent_record


class _App:
    def __init__(
        self, db: Database, cfg: Settings, creds: SqliteCredentials, *, runtime: Any = None
    ) -> None:
        self.db, self.cfg, self.credentials = db, cfg, creds
        self.follower_registry = _Registry({"tg-7": runtime} if runtime is not None else {})
        self.coordinator = _Coordinator()

        async def _rec(state: Any, *, reason: str) -> Any:
            return SimpleNamespace(state=state, reason=reason)

        self.reconciler = SimpleNamespace(reconcile=_rec)
        self.projector = SimpleNamespace(state=SimpleNamespace(positions={}))
        self.settings = SettingsRepo(db)
        self.executor = self.http = self.limiter = self.nonces = object()
        self.ready, self.snapshot_calls = True, 0
        self.snapshot_value = AccountState("tg-7", 100, {}, [])
        self.reconcile_calls: list[tuple[str, str]] = []
        self.new_runtime_calls: list[str] = []
        self.leverage: Any = None

    async def register_follower(self, aid: str) -> Any:
        rt = SimpleNamespace(account_id=aid)
        self.follower_registry.runtimes[aid] = rt
        return rt

    async def snapshot_follower(self, aid: str) -> AccountState:
        self.snapshot_calls += 1
        assert aid == "tg-7"
        return self.snapshot_value

    async def reconcile_follower(self, aid: str, *, reason: str) -> None:
        assert self.coordinator.admission_open is True
        self.coordinator.events.append("reconcile")
        self.reconcile_calls.append((aid, reason))
        if self.coordinator.fail_reconcile:
            raise RuntimeError("reconcile failed")

    async def pause_entries(self, *, timeout_s: float) -> None:
        self.coordinator.events.append(f"pause_entries:{timeout_s}")

    async def drain_master_deltas(self) -> None:
        self.drain_calls = getattr(self, "drain_calls", 0) + 1

    async def resume_entries(self) -> None:
        self.coordinator.events.append("resume_entries")

    async def reopen_entries_while_paused(self) -> None:
        self.coordinator.events.append("reopen_entries_while_paused")

    def follower_lifecycle(self, _aid: str):
        @asynccontextmanager
        async def lifecycle():
            yield object()

        return lifecycle()

    def new_real_follower_runtime(self, aid: str) -> Any:
        self.new_runtime_calls.append(aid)
        return SimpleNamespace(account_id=aid)


class _FakeLeverageManager:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail, self.calls = fail, []

    async def prepare_account(self, aid: str, symbols: Any) -> PrepareReport:
        self.calls.append((aid, tuple(symbols)))
        if self.fail:
            return PrepareReport(confirmed={}, failed={"BTCUSDT": "aster:-4028"})
        return PrepareReport(confirmed={s: 200 for s in symbols}, failed={})


def _cfg(**changes: Any) -> Settings:
    return make_settings(
        encryption_key=SecretStr("11" * 32),
        aster_egress_ips=["127.0.0.1/32"],
        dry_run=True,
        **changes,
    )


def _creds(db: Database) -> SqliteCredentials:
    return SqliteCredentials(db, bytes.fromhex("11" * 32))


def _state(
    qty: str = "1",
    *,
    symbol: str = "BTCUSDT",
    pos_side: PosSide = PosSide.BOTH,
    coid: str = "ct-managed",
) -> AccountState:
    pos = make_position_state(
        symbol,
        qty,
        pos_side=pos_side,
        entry_price="100",
        mark_price="100",
        liquidation_price="0",
        leverage=3,
    )
    return AccountState("tg-7", 100, {pos.key: pos}, [{"client_order_id": coid}])


def _preflight(signer: str = SIGNER, *, nonflat: bool = False) -> DirectPreflightResult:
    val = AgentValidationSnapshot(
        signer, True, True, False, 2_000_000_000_000, "127.0.0.1/32", 1_700_000_000_000
    )
    pos = (make_position("BTCUSDT", "1", entry_price="100", mark_price="100"),) if nonflat else ()
    return DirectPreflightResult(
        "0xaaaa…aaaa", "0xbbbb…bbbb", val, SignedReadBundle((), pos, (), False)
    )


async def _insert_basis(db: Database, symbol: str, pos_side: str, qty: str) -> None:
    await db.execute_write(
        "INSERT INTO sync_basis(account_id, symbol, pos_side, master_ref_abs, revision, "
        "issued_target, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "tg-7",
            symbol,
            pos_side,
            "1",
            1,
            json.dumps({"qty": qty, "stop_price": None}),
            "2026-08-24T00:00:00+00:00",
        ),
    )


async def test_runtime_cache_and_pause_reopens_admission_on_failure(db: Database) -> None:
    app = _App(db, _cfg(), _creds(db))
    adapter = AppStage2RuntimeAdapter(app)
    assert await adapter.cached_snapshot("tg-7") is None and app.snapshot_calls == 0
    refreshed = await adapter.refresh_snapshot("tg-7")
    assert await adapter.cached_snapshot("tg-7") == refreshed and app.snapshot_calls == 1

    await adapter.pause_account("tg-7")
    assert app.coordinator.events == ["close", "open", "reconcile"]
    assert app.reconcile_calls == [("tg-7", "account_pause")]

    app.coordinator.fail_reconcile = True
    with pytest.raises(RuntimeError, match="reconcile failed"):
        await adapter.pause_account("tg-7")
    assert (
        app.coordinator.events[-3:] == ["close", "open", "reconcile"]
        and app.coordinator.admission_open is True
    )

    await adapter.reopen_entries_while_paused()
    assert app.coordinator.events[-1] == "reopen_entries_while_paused"


async def test_runtime_reconcile_and_master_state(db: Database) -> None:
    app = _App(db, _cfg(), _creds(db))
    adapter = AppStage2RuntimeAdapter(app)
    await adapter.reconcile_account("tg-7")
    await adapter.reconcile_all()
    await adapter.resume_account("tg-7")
    assert app.reconcile_calls == [("tg-7", "application")] and app.coordinator.events[-1] == "open"

    pos = make_position_state(
        "BTCUSDT", "0.1", entry_price="100", mark_price="100", liquidation_price="0", leverage=3
    )
    app.projector.state.positions = {PositionKey("BTCUSDT"): pos}
    assert await adapter.master_has_open_positions() is True
    app.projector.state.positions.clear()
    assert await adapter.master_has_open_positions() is False


async def test_runtime_account_version_and_recovery_require_paused_matching_identity(
    db: Database,
) -> None:
    creds = _creds(db)
    await creds.import_identity("tg-7", USER, KEY, "follower", "tg-7")
    await SettingsRepo(db).upsert_policy(
        RiskPolicy(Decimal("0.01"), 3, Decimal("0.01"), allow_new_entries=False), "tg-7"
    )
    app = _App(db, _cfg(), creds)
    adapter = AppStage2RuntimeAdapter(app)
    ver = await adapter.account_version("tg-7")
    assert (
        ver is not None and SIGNER not in ver and await adapter.account_version("missing") is None
    )
    assert await adapter.recover_account_runtime("tg-7", USER, SIGNER) is True
    assert await adapter.is_account_registered("tg-7") is True

    app.follower_registry = _Registry()
    assert await adapter.recover_account_runtime("tg-7", "wrong", SIGNER) is False
    creds.install_cache("missing", USER, KEY, "follower")
    assert await adapter.recover_account_runtime("missing", USER, SIGNER) is False


async def test_runtime_rejects_invalid_resume_snapshot_and_permission_errors(db: Database) -> None:
    creds = _creds(db)
    creds.install_cache("tg-7", USER, KEY, "follower")
    app = _App(db, _cfg(), creds)
    adapter = AppStage2RuntimeAdapter(app)
    with pytest.raises(ValueError, match="snapshot is invalid"):
        await adapter.validate_resume_safety("tg-7", object())
    app.follower_registry = _Registry({"tg-7": SimpleNamespace(client=object())})
    with pytest.raises(AttributeError):
        await adapter.refresh_agent_permission("tg-7")


async def test_direct_adapter_replace_rejects_bad_preflight_and_wraps_commit_failure(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    creds = _creds(db)
    await creds.import_identity("tg-7", USER, KEY, "follower", "tg-7")
    users = TelegramUserRepo(db)
    await users.upsert(7, 700, account_id="tg-7")
    store = SqliteOnboardingStore(db, creds, users)
    adapter = DirectOnboardingAdapter(_App(db, _cfg(), creds), store)
    req = DirectOnboardingRequest(7, USER, SIGNER, KEY)

    for pf, code in (
        (object(), OnboardingErrorCode.INVALID_INPUT),
        (_preflight(nonflat=True), OnboardingErrorCode.ACCOUNT_NOT_FLAT),
    ):
        with pytest.raises(OnboardingError) as exc:
            await adapter.replace(req, preflight=pf)
        assert exc.value.code is code

    async def broken_replace(**_kw: Any) -> None:
        raise RuntimeError("storage failure")

    monkeypatch.setattr(store, "replace_identity", broken_replace)
    with pytest.raises(OnboardingError) as exc:
        await adapter.replace(req, preflight=_preflight())
    assert exc.value.code is OnboardingErrorCode.COMMIT_FAILED


async def test_resume_safety_uses_current_issued_target_not_historical_commands(
    db: Database,
) -> None:
    adapter = AppStage2RuntimeAdapter(_App(db, _cfg(), _creds(db)))
    await _insert_basis(db, "BTCUSDT", "BOTH", "2")
    await db.execute_write(
        "INSERT INTO execution_commands(command_key, account_id, kind, payload, priority, "
        "status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "old-open",
            "tg-7",
            "MARKET_OPEN",
            '{"symbol":"BTCUSDT","quantity":"1"}',
            1,
            "CONFIRMED",
            "2026-08-23T00:00:00+00:00",
            "2026-08-23T00:00:00+00:00",
        ),
    )

    await adapter.validate_resume_safety("tg-7", _state())
    for bad_state, match in (
        (_state("3"), "exceeds issued target"),
        (_state("-1"), "exceeds issued target"),
        (_state(coid="manual-order"), "manual open order"),
    ):
        with pytest.raises(RuntimeError, match=match):
            await adapter.validate_resume_safety("tg-7", bad_state)

    await db.execute_write("UPDATE sync_basis SET issued_target='not-json' WHERE account_id='tg-7'")
    with pytest.raises(RuntimeError, match="issued target is invalid"):
        await adapter.validate_resume_safety("tg-7", _state())


async def test_permission_refresh_has_explicit_testnet_override(db: Database) -> None:
    creds = _creds(db)
    creds.install_cache("tg-7", USER, KEY, "follower")
    agent = make_agent_dto(
        agentAddress=SIGNER, expired=2_000_000_000_000, ipWhitelist="198.51.100.7/32"
    )
    app = _App(
        db,
        _cfg(testnet_ip_whitelist_override=True),
        creds,
        runtime=SimpleNamespace(client=_PermissionClient(agent)),
    )
    adapter = AppStage2RuntimeAdapter(app)
    assert (await adapter.refresh_agent_permission("tg-7")).status == "VALID_OVERRIDE"
    assert await adapter.permission_override_allowed("tg-7") is True
    app.follower_registry = _Registry()
    assert await adapter.permission_override_allowed("tg-7") is False


async def test_store_requires_allowlisted_user_and_preserves_chat(db: Database) -> None:
    creds, users = _creds(db), TelegramUserRepo(db)
    store = SqliteOnboardingStore(db, creds, users)
    payload = OnboardingCommit(
        stable_account_id(7),
        7,
        USER,
        SIGNER,
        KEY,
        _preflight().validation,
        SignedReadBundle((), (), (), False),
    )
    with pytest.raises(ValueError, match="pre-allowlisted"):
        await store.commit_onboarding(payload)

    await users.upsert(7, 700, role="USER")
    await store.commit_onboarding(payload)
    row = await users.get(7)
    assert row["chat_id"] == 700 and row["account_id"] == "tg-7"

    rt = AppStage2RuntimeAdapter(_App(db, _cfg(), creds))
    assert (
        await rt.account_version("tg-7")
        and await rt.recover_account_runtime("tg-7", USER, SIGNER) is True
    )
    assert await rt.is_account_registered("tg-7") is True
    assert await rt.recover_account_runtime("tg-7", USER, SIGNER) is False

    await users.upsert(8, 800, role="ADMIN")
    await store.commit_onboarding(
        OnboardingCommit(
            stable_account_id(8),
            8,
            "0x" + "bb" * 20,
            SIGNER,
            KEY,
            _preflight().validation,
            SignedReadBundle((), (), (), False),
        )
    )
    arow = await users.get(8)
    assert arow["role"] == "ADMIN" and arow["account_id"] == "tg-8"


async def test_store_only_allows_disabled_address_for_same_stable_owner(db: Database) -> None:
    users, store = TelegramUserRepo(db), SqliteOnboardingStore(db, _creds(db), TelegramUserRepo(db))
    old_addr, stable_addr = "0x" + "cc" * 20, "0x" + "dd" * 20
    await AccountRepo(db).upsert("other", "follower", "other", old_addr)
    await db.execute_write("UPDATE accounts SET enabled=0 WHERE id='other'")
    await users.upsert(9, 900, role="USER")
    assert await store.find_identity_conflict(9, old_addr) == "address"

    await AccountRepo(db).upsert("tg-10", "follower", "tg-10", stable_addr)
    await db.execute_write("UPDATE accounts SET enabled=0 WHERE id='tg-10'")
    await users.upsert(10, 1000, account_id="tg-10")
    assert await store.find_identity_conflict(10, stable_addr) is None


async def test_replace_uses_atomic_credentials_and_public_runtime_seam(db: Database) -> None:
    creds, users = _creds(db), TelegramUserRepo(db)
    await creds.import_identity("tg-7", USER, KEY, "follower", "tg-7")
    await users.upsert(7, 700, account_id="tg-7")
    app = _App(db, _cfg(), creds)
    adapter = DirectOnboardingAdapter(app, SqliteOnboardingStore(db, creds, users))
    new_signer = Account.from_key(NEW_KEY).address
    req = DirectOnboardingRequest(7, USER, new_signer, NEW_KEY)

    res = await adapter.replace(req, preflight=_preflight(new_signer))
    assert res.account_id == "tg-7" and res.paused is True and creds.private_key("tg-7") == NEW_KEY
    cand = await AppStage2RuntimeAdapter(app).build_replacement_runtime("tg-7", req, res)
    assert cand.account_id == "tg-7" and app.new_runtime_calls == ["tg-7"]


async def test_emergency_state_and_composition_are_concrete(db: Database) -> None:
    app = _App(db, _cfg(telegram_admin_ids=[99]), _creds(db))
    await AccountRepo(db).upsert("tg-7", "follower", "tg-7", USER)
    await SettingsRepo(db).upsert_policy(RiskPolicy(Decimal("0.01"), 3, Decimal("0.01")), "tg-7")
    state = AppEmergencyStateAdapter(app)
    await state.pause_account("tg-7")
    assert (await app.settings.get_policy("tg-7")).allow_new_entries is False
    await state.begin_global("op-1")
    assert await app.settings.get_flag("emergency_active") == "true"
    await state.record_result(
        EmergencyReport("op-1", EmergencyScope.GLOBAL, ("tg-7",), True, 1, 1, True, True, ())
    )
    assert await app.settings.get_flag("emergency_last_result") == "CONFIRMED:op-1"

    comp = build_stage2_composition(app)
    assert (
        isinstance(comp, Stage2Composition)
        and comp.application is not None
        and comp.runtime.ready is True
    )


async def test_resume_prepares_leverage_and_opens_admission_only_on_success(db: Database) -> None:
    app = _App(db, _cfg(), _creds(db))
    app.follower_registry.runtimes["tg-7"] = SimpleNamespace(
        account_id="tg-7", execution_mode="REAL"
    )
    mgr = _FakeLeverageManager()
    app.leverage = mgr
    await AppStage2RuntimeAdapter(app).resume_account("tg-7")
    assert mgr.calls == [("tg-7", tuple(app.cfg.symbol_whitelist))] and app.coordinator.events == [
        "open"
    ]


async def test_resume_failure_keeps_admission_closed_for_paused_rollback(db: Database) -> None:
    app = _App(db, _cfg(), _creds(db))
    app.follower_registry.runtimes["tg-7"] = SimpleNamespace(
        account_id="tg-7", execution_mode="REAL"
    )
    app.leverage = _FakeLeverageManager(fail=True)
    with pytest.raises(LeverageError, match="aster:-4028"):
        await AppStage2RuntimeAdapter(app).resume_account("tg-7")
    assert app.coordinator.events == []


async def test_shadow_runtime_resume_skips_leverage_preparation(db: Database) -> None:
    app = _App(db, _cfg(), _creds(db))
    app.follower_registry.runtimes["tg-shadow"] = SimpleNamespace(
        account_id="tg-shadow", execution_mode="SHADOW"
    )
    mgr = _FakeLeverageManager()
    app.leverage = mgr
    await AppStage2RuntimeAdapter(app).resume_account("tg-shadow")
    assert mgr.calls == [] and app.coordinator.events == ["open"]


async def test_onboarding_activation_failure_surfaces_as_typed_error(db: Database) -> None:
    creds, users = _creds(db), TelegramUserRepo(db)
    await users.upsert(7, 700, role="USER")
    app = _App(db, _cfg(), creds)
    adapter = DirectOnboardingAdapter(app, SqliteOnboardingStore(db, creds, users))
    mgr = _FakeLeverageManager(fail=True)
    app.leverage = mgr
    with pytest.raises(LeverageError, match="BTCUSDT"):
        await adapter._activate("tg-7")
    assert mgr.calls == [("tg-7", tuple(app.cfg.symbol_whitelist))]
    with pytest.raises(LeverageError):
        await adapter._activate("tg-7")
    assert len(mgr.calls) == 2


async def test_resume_safety_accepts_and_bounds_hedge_long_and_short(db: Database) -> None:
    adapter = AppStage2RuntimeAdapter(_App(db, _cfg(), _creds(db)))
    for pos_side, qty in (("LONG", "2"), ("SHORT", "-2")):
        await _insert_basis(db, "SOLUSDT", pos_side, qty)

    for side, qty in (
        (PosSide.LONG, "2"),
        (PosSide.LONG, "1"),
        (PosSide.SHORT, "-2"),
        (PosSide.SHORT, "-1"),
    ):
        await adapter.validate_resume_safety("tg-7", _state(qty, symbol="SOLUSDT", pos_side=side))
    for side, qty in (
        (PosSide.LONG, "2.5"),
        (PosSide.LONG, "-1"),
        (PosSide.SHORT, "-2.5"),
        (PosSide.SHORT, "1"),
    ):
        with pytest.raises(RuntimeError, match="exceeds issued target"):
            await adapter.validate_resume_safety(
                "tg-7", _state(qty, symbol="SOLUSDT", pos_side=side)
            )

    await db.execute_write(
        "UPDATE sync_basis SET issued_target=? WHERE account_id='tg-7' AND pos_side='SHORT'",
        (json.dumps({"qty": "0", "stop_price": None}),),
    )
    with pytest.raises(RuntimeError, match="exceeds issued target"):
        await adapter.validate_resume_safety(
            "tg-7", _state("-1", symbol="SOLUSDT", pos_side=PosSide.SHORT)
        )


async def test_pause_global_and_entries_drain_master_deltas_when_present(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _App(db, _cfg(), _creds(db))
    drained: list[str] = []

    async def drain() -> None:
        drained.append("drained")

    monkeypatch.setattr(app, "drain_master_deltas", drain)
    adapter = AppStage2RuntimeAdapter(app)
    await adapter.pause_global()
    await adapter.pause_entries()
    await adapter.pause_account("tg-7")
    assert drained == ["drained", "drained", "drained"] and "close" in app.coordinator.events


async def test_runtime_signal_bridge_pre_initial_reconcile_guard_and_master_queries(
    db: Database,
) -> None:
    """In signal_bridge mode, reconcile_all and master queries fail closed before initial state."""
    from copytradeaster.master.projector import MasterState

    app = _App(db, _cfg(), _creds(db))
    reconcile_calls: list[tuple[object, str]] = []

    async def _record_reconcile(state, *, reason: str):
        reconcile_calls.append((state, reason))
        return SimpleNamespace(state=state, reason=reason)

    app.reconciler.reconcile = _record_reconcile
    bridge_state = MasterState()
    bridge_source = SimpleNamespace(has_initial_state=False, state=bridge_state)
    app._is_signal_bridge_mode = lambda: True
    app.bridge_source = bridge_source
    app._master_state = lambda: bridge_source.state

    adapter = AppStage2RuntimeAdapter(app)

    await adapter.reconcile_all()
    assert reconcile_calls == []
    assert await adapter.master_has_open_positions() is False
    assert await adapter.is_master_position_open("BTCUSDT", "LONG") is False

    key = PositionKey("BTCUSDT", PosSide.LONG)
    bridge_source.state.positions[key] = make_position_state(
        "BTCUSDT",
        "0.1",
        pos_side=PosSide.LONG,
        entry_price="60000",
        mark_price="60000",
        liquidation_price="0",
        leverage=20,
    )
    bridge_source.has_initial_state = True

    assert await adapter.master_has_open_positions() is True
    assert await adapter.is_master_position_open("BTCUSDT", "LONG") is True
    assert await adapter.is_master_position_open("BTCUSDT", "SHORT") is False
    assert await adapter.is_master_position_open("BTCUSDT", "INVALID") is False

    await adapter.reconcile_all()
    assert len(reconcile_calls) == 1
    assert reconcile_calls[0][1] == "application"
    assert key in reconcile_calls[0][0].positions
    assert reconcile_calls[0][0] is not bridge_source.state
