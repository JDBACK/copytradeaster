"""Integration regression: resume & dashboard unpack (snapshot, captured_at) tuples."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from copytradeaster.application.adapters import AppStage2RuntimeAdapter
from copytradeaster.application.models import (
    ConfirmationAction,
    CopyState,
    ServiceUnavailableError,
    StaleOperationError,
)
from copytradeaster.application.service import UserApplicationService
from copytradeaster.config import Settings
from copytradeaster.credentials.service import SqliteCredentials
from copytradeaster.domain.models import (
    AccountState,
    PositionKey,
    PositionState,
    PosSide,
    RiskPolicy,
)
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    AgentValidationRepo,
    SettingsRepo,
    TelegramUserRepo,
)
from copytradeaster.trading.leverage import PrepareReport
from tests.conftest import FakeClock, make_settings
from tests.support.factories import TEST_KEY, TEST_SIGNER_ADDR, TEST_USER_ADDR


class _Registry:
    def __init__(self, runtimes: dict[str, object] | None = None) -> None:
        self.runtimes = runtimes or {}

    def get(self, account_id: str) -> object | None:
        return self.runtimes.get(account_id)


class _Coordinator:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.admission_open = True

    async def close_generation_admission(self) -> None:
        self.events.append("close")
        self.admission_open = False

    async def open_generation_admission(self) -> None:
        self.events.append("open")
        self.admission_open = True


class _FakeLeverageManager:
    async def prepare_account(self, account_id: str, symbols: list[str]) -> PrepareReport:
        del account_id
        return PrepareReport(confirmed=dict.fromkeys(symbols, 200), failed={})


class _App:
    def __init__(self, db: Database, cfg: Settings) -> None:
        self.db = db
        self.cfg = cfg
        self.credentials = SimpleNamespace(
            identity=lambda _aid: SimpleNamespace(user=TEST_USER_ADDR, signer=TEST_SIGNER_ADDR)
        )
        self.follower_registry = _Registry({})
        self.coordinator = _Coordinator()
        self.settings = SettingsRepo(db)
        self.leverage = _FakeLeverageManager()
        self.ready = True
        self.reconcile_calls: list[str] = []
        self.projector = SimpleNamespace(state=SimpleNamespace(positions={}))
        self.snapshot_value = AccountState("tg-7", Decimal(0), {}, [])

    async def snapshot_follower(self, account_id: str) -> AccountState:
        del account_id
        return self.snapshot_value

    async def reconcile_follower(self, account_id: str, *, reason: str) -> None:
        del reason
        self.reconcile_calls.append(account_id)

    async def drain_master_deltas(self) -> None:
        return None

    def follower_lifecycle(self, account_id: str):
        del account_id

        @asynccontextmanager
        async def lifecycle():
            yield object()

        return lifecycle()


async def _seed(db: Database) -> None:
    await AccountRepo(db).upsert("tg-7", "follower", "tg-7", TEST_USER_ADDR)
    await TelegramUserRepo(db).upsert(7, 700, account_id="tg-7")
    await AgentValidationRepo(db).upsert(
        "tg-7",
        signer_address=TEST_SIGNER_ADDR,
        can_read=True,
        can_perp_trade=True,
        can_withdraw=False,
        expired_ms=2_000_000_000_000,
        ip_whitelist="127.0.0.1/32",
        status="VALID",
        checked_at=datetime(2026, 9, 2, 12, 0, tzinfo=UTC).isoformat(),
    )
    settings = SettingsRepo(db)
    await settings.upsert_policy(
        RiskPolicy(
            risk_percent=Decimal("0.01"),
            max_leverage=3,
            max_entry_deviation_pct=Decimal("0.02"),
            enabled=True,
            allow_new_entries=True,
        ),
        "tg-7",
    )
    creds = SqliteCredentials(db, bytes.fromhex("11" * 32))
    await creds.import_identity("tg-7", TEST_USER_ADDR, TEST_KEY, role="follower", label="tg-7")
    await settings.set_flag("ready", "true")
    await settings.set_flag("allow_new_entries", "true")


@pytest.fixture
async def composition(db: Database):
    await _seed(db)
    cfg = make_settings(encryption_key="11" * 32, aster_egress_ips=["127.0.0.1/32"], dry_run=True)
    app = _App(db, cfg)
    app.follower_registry.runtimes["tg-7"] = SimpleNamespace(
        account_id="tg-7", execution_mode="REAL"
    )
    clock = FakeClock(datetime(2026, 9, 2, 12, 0, 30, tzinfo=UTC))
    adapter = AppStage2RuntimeAdapter(app, clock=clock)
    service = UserApplicationService(adapter, admin_ids=[100], clock=clock)
    return db, app, adapter, clock, service


async def test_resume_passes_pure_account_state_to_real_adapter(composition) -> None:
    db, app, adapter, _clock, service = composition
    refreshed = await adapter.refresh_snapshot("tg-7")
    assert isinstance(refreshed, tuple) and len(refreshed) == 2
    assert isinstance(refreshed[0], AccountState)
    assert isinstance(refreshed[1], datetime)

    await service.pause(7)
    assert (await SettingsRepo(db).get_policy("tg-7")).allow_new_entries is False

    confirmation = await service.begin_confirmation(7, ConfirmationAction.RESUME)
    resumed = await service.confirm_action(7, confirmation)
    assert resumed.copy_state is CopyState.ACTIVE
    assert "open" in app.coordinator.events
    assert "tg-7" in app.reconcile_calls


async def test_dashboard_cache_fallback_passes_pure_snapshot(composition) -> None:
    _, _app, adapter, _, service = composition
    await adapter.refresh_snapshot("tg-7")
    dashboard = await service.dashboard(7)
    assert dashboard.open_positions == 0
    assert dashboard.system_state.value == "ready"


async def test_positions_use_real_adapter_snapshot_tuple(composition) -> None:
    _, _app, adapter, _clock, service = composition
    _snapshot, captured_at = await adapter.refresh_snapshot("tg-7")
    page = await service.positions(7, refresh=False)
    assert page.count == 0
    assert page.is_stale is False
    assert page.snapshot_captured_at == captured_at


async def test_resume_rejects_manual_position_via_real_adapter_validation(composition) -> None:
    _db, app, adapter, _clock, service = composition
    key = PositionKey("BTCUSDT", PosSide.BOTH)
    pos = PositionState(
        key=key,
        qty=Decimal("1"),
        entry_price=100,
        leverage=3,
        mark_price=100,
        liquidation_price=0,
    )
    app.snapshot_value = AccountState("tg-7", Decimal(0), {key: pos}, [])
    await adapter.refresh_snapshot("tg-7")

    await service.pause(7)
    confirmation = await service.begin_confirmation(7, ConfirmationAction.RESUME)
    with pytest.raises((StaleOperationError, ServiceUnavailableError)):
        await service.confirm_action(7, confirmation)


async def test_positions_stale_after_ttl_expiry(composition) -> None:
    _, app, adapter, clock, service = composition
    key = PositionKey("BTCUSDT", PosSide.BOTH)
    pos = PositionState(
        key=key,
        qty=Decimal("0.002"),
        entry_price=Decimal("60000"),
        leverage=200,
        mark_price=Decimal("61000"),
        liquidation_price=Decimal("50000"),
        unrealized_profit=Decimal("2"),
    )
    app.snapshot_value = AccountState("tg-7", Decimal(0), {key: pos}, [])
    await adapter.refresh_snapshot("tg-7")

    fresh_page = await service.positions(7, refresh=False)
    assert fresh_page.is_stale is False
    assert fresh_page.snapshot_captured_at is not None
    assert fresh_page.positions[0].risk_to_stop_usdt is None

    clock.advance(seconds=45)
    expired_page = await service.positions(7, refresh=False)
    assert expired_page.is_stale is True
    assert expired_page.positions[0].risk_to_stop_usdt is None
