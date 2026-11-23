"""Phase 2 Track 2 regression tests for application security, Seam B/C, and P0-NET-PNL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest

from copytradeaster.application import service as service_module
from copytradeaster.application.audit import (
    CONTROL_AUDIT_SPECS,
    MAX_CONFIRMATIONS_GLOBAL,
    MAX_CONFIRMATIONS_PER_USER,
    MAX_PENDING_ACCESS_REQUESTS,
)
from copytradeaster.application.engine import Stage2Process, build_user_event_renderer
from copytradeaster.application.models import (
    AuthorizationError,
    Confirmation,
    ConfirmationAction,
    ConfirmationExpiredError,
    DirectCredentialsInput,
    EpisodeMoneyView,
    MoneyComponent,
    MoneyState,
    PermissionsState,
    ServiceUnavailableError,
)
from copytradeaster.application.service import UserApplicationService
from copytradeaster.application.status import STATUS_RULES
from copytradeaster.aster.models import IncomeDTO, UserTradeDTO
from copytradeaster.aster.network_profile import AsterNetworkProfile
from copytradeaster.domain.models import PosSide, RiskPolicy
from copytradeaster.history.models import PositionSeed
from copytradeaster.history.projection import HistoryProjection
from copytradeaster.history.reader import Window, WindowRead
from copytradeaster.notifications import trade_cards
from copytradeaster.storage.database import Database
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.repositories import (
    AccountRepo,
    SettingsRepo,
    TelegramAccessRequestRepo,
    TelegramUserRepo,
)
from tests.unit.application.test_service import FakeRuntime


class _Clock:
    def __init__(self, initial: datetime | None = None) -> None:
        self.value = initial or datetime(2026, 9, 10, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value


def _make_runtime(db: Database) -> FakeRuntime:
    return FakeRuntime(db)


async def _seed_user_and_follower(
    db: Database, *, user_id: int, account_id: str, addr_byte: str = "1"
) -> None:
    await AccountRepo(db).upsert(account_id, "follower", account_id, "0x" + addr_byte * 40)
    await SettingsRepo(db).upsert_policy(
        RiskPolicy(
            risk_percent=D("0.01"),
            max_leverage=5,
            max_entry_deviation_pct=D("0.02"),
            enabled=True,
            allow_new_entries=False,
        ),
        account_id,
    )
    await TelegramUserRepo(db).upsert(user_id, user_id * 10, role="USER", account_id=account_id)


async def test_sec02_revocation_and_disconnect_hooks_and_stage2_binding(
    tmp_path: Path, monkeypatch
) -> None:
    """SEC-02 (Seam B): admin revoke & disconnect invoke eviction hooks; errors stay isolated."""
    async with Database(tmp_path / "sec02_hooks.sqlite3") as db:
        await db.migrate()
        await _seed_user_and_follower(db, user_id=7, account_id="tg-7")
        await TelegramUserRepo(db).upsert(100, 1000, role="ADMIN")
        runtime = _make_runtime(db)
        runtime.follower_registry.account_ids.add("tg-7")

        revoked_users: list[int] = []
        disconnected_accounts: list[str] = []

        async def on_revoked(uid: int) -> None:
            revoked_users.append(uid)

        async def on_disconnected(aid: str) -> None:
            disconnected_accounts.append(aid)

        service = UserApplicationService(
            runtime,  # type: ignore[arg-type]
            admin_ids=[100],
            clock=_Clock(),
            on_access_revoked=on_revoked,
            on_account_disconnected=on_disconnected,
        )

        # Disconnect fires on_account_disconnected after durable commit + unpublish.
        conf = await service.begin_confirmation(7, ConfirmationAction.DISCONNECT)
        await service.confirm_action(7, conf)
        assert disconnected_accounts == ["tg-7"]

        # Re-enabling access does NOT trigger eviction; revoking DOES.
        await service.admin_set_user_access(100, 7, True)
        assert revoked_users == []
        await service.admin_set_user_access(100, 7, False)
        assert revoked_users == [7]

        # A failing hook must NOT fail the committed revocation.
        async def failing_hook(_uid: int) -> None:
            raise RuntimeError("eviction failed")

        service.set_revocation_hooks(on_access_revoked=failing_hook)
        await service.admin_set_user_access(100, 7, True)
        await service.admin_set_user_access(100, 7, False)

    # Verify Stage2Process wires evict_user & evict_account when miniapp_enabled=True.
    from pydantic import SecretStr

    from copytradeaster.config import Settings

    bound_calls: list[tuple[object, object]] = []

    class _FakeAppObj:
        def __init__(self, settings, db, notifier) -> None:
            self.cfg = settings
            self.db = db
            self.notifier = notifier
            self.stop_event = __import__("asyncio").Event()
            self.history_live_publish = None

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    class _FakeApplication:
        def set_revocation_hooks(self, *, on_access_revoked=None, on_account_disconnected=None):
            bound_calls.append((on_access_revoked, on_account_disconnected))

    class _FakeLiveRuntime:
        def __init__(self, _app) -> None:
            self.started = False

        async def start(self) -> None:
            self.started = True

        async def stop(self) -> None:
            self.started = False

        async def publish_history(self, *_args, **_kwargs) -> None:
            return None

        async def evict_user(self, user_id: int, close_code: int = 4003) -> int:
            return user_id

        async def evict_account(self, account_id: str, close_code: int = 4003) -> int:
            return 1

    class _FakeMiniAppServer:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    class _FakeTelegram:
        bot = object()

        async def run(self, *_args, **_kwargs) -> None:
            return None

        async def shutdown(self, *_args, **_kwargs) -> None:
            return None

        async def close_session(self) -> None:
            return None

    class _FakeHistoryWorker:
        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    import copytradeaster.miniapp.live as live_mod
    import copytradeaster.miniapp.server as server_mod

    monkeypatch.setattr(live_mod, "MiniAppLiveRuntime", _FakeLiveRuntime)
    monkeypatch.setattr(server_mod, "MiniAppServer", _FakeMiniAppServer)

    settings = Settings(
        db_path=tmp_path / "stage2_seam_b.sqlite3",
        encryption_key=SecretStr("11" * 32),
        telegram_notifications_enabled=False,
        miniapp_enabled=True,
        dry_run=True,
    )
    proc = Stage2Process(
        settings,
        app_factory=lambda s, d, n: _FakeAppObj(s, d, n),  # type: ignore[arg-type,return-value]
        application_factory=lambda _app: _FakeApplication(),  # type: ignore[arg-type,return-value]
        telegram_factory=lambda _s, _a: _FakeTelegram(),  # type: ignore[arg-type,return-value]
        history_factory=lambda _app: _FakeHistoryWorker(),  # type: ignore[arg-type,return-value]
    )
    await proc.start()
    try:
        assert len(bound_calls) == 1
        on_rev, on_disc = bound_calls[0]
        assert on_rev == proc.miniapp_live.evict_user
        assert on_disc == proc.miniapp_live.evict_account
    finally:
        await proc.shutdown()
    assert bound_calls[-1] == (None, None)


async def test_sec03_and_sec13_mainnet_environment_and_permanent_direct_onboarding_lockout(
    tmp_path: Path,
) -> None:
    """SEC-03 + SEC-13: profile drives env; direct onboarding blocked on mainnet."""
    async with Database(tmp_path / "sec03_13.sqlite3") as db:
        await db.migrate()
        await _seed_user_and_follower(db, user_id=7, account_id="tg-7")
        runtime = _make_runtime(db)
        runtime.follower_registry.account_ids.add("tg-7")
        mainnet_profile = AsterNetworkProfile.mainnet()
        runtime.cfg = SimpleNamespace(
            allow_mainnet=True,
            is_testnet=False,
            network_profile=mainnet_profile,
            rest_base_url=mainnet_profile.rest_base_url,
            ws_user_base=mainnet_profile.ws_user_base,
            reconcile_interval_s=15,
            fee_buffer_pct=D("0.001"),
        )
        service = UserApplicationService(runtime, admin_ids=[100], clock=_Clock())  # type: ignore[arg-type]

        # Approved and denied Mini App sessions reflect 'mainnet' from profile.
        session = await service.miniapp_session(7)
        assert session.environment == "mainnet"
        denied = await service.miniapp_session(999)
        assert denied.environment == "mainnet"

        # Control-plane pause is permitted on explicitly enabled mainnet profile.
        dash = await service.pause(7)
        assert dash.account_id == "tg-7"

        # SEC-13: Direct onboarding stays blocked on mainnet even with allow_mainnet=True.
        creds = DirectCredentialsInput("0x" + "1" * 40, "0x" + "2" * 40, "0x" + "3" * 64)
        with pytest.raises(ServiceUnavailableError, match="testnet-only"):
            await service.connect_direct(7, creds)
        with pytest.raises(ServiceUnavailableError, match="testnet-only"):
            await service.replace_direct(7, creds)

        # With allow_mainnet=False, mainnet control plane fails closed.
        runtime.cfg.allow_mainnet = False
        with pytest.raises(ServiceUnavailableError, match="testnet"):
            await service.pause(7)


async def test_sec07_confirmation_pruning_and_per_user_and_global_caps(tmp_path: Path) -> None:
    """SEC-07: expired tokens pruned on insert; per-user cap (5) and global cap (256) enforced."""
    async with Database(tmp_path / "sec07.sqlite3") as db:
        await db.migrate()
        await _seed_user_and_follower(db, user_id=7, account_id="tg-7")
        await TelegramUserRepo(db).upsert(100, 1000, role="ADMIN")
        runtime = _make_runtime(db)
        runtime.follower_registry.account_ids.add("tg-7")
        clock = _Clock()
        service = UserApplicationService(runtime, admin_ids=[100], clock=clock)  # type: ignore[arg-type]

        # Per-user cap (5): inserting 7 keeps only latest 5 for user 7.
        issued = [
            await service.begin_confirmation(7, ConfirmationAction.RESUME)
            for _ in range(MAX_CONFIRMATIONS_PER_USER + 2)
        ]
        assert len(service._confirmations) == MAX_CONFIRMATIONS_PER_USER
        assert issued[0].token not in service._confirmations
        assert issued[1].token not in service._confirmations
        assert issued[-1].token in service._confirmations

        # Expired tokens are pruned automatically on next insert.
        clock.value += timedelta(seconds=61)
        fresh = await service.begin_confirmation(7, ConfirmationAction.RESUME)
        assert list(service._confirmations.keys()) == [fresh.token]

        # Global cap (256) refuses overflow with ServiceUnavailableError instead of evicting others.
        now = clock()
        for idx in range(MAX_CONFIRMATIONS_GLOBAL - 1):
            service._confirmations[f"other-{idx}"] = service_module._ConfirmationRecord(
                user_id=5000 + idx,
                action=ConfirmationAction.RESUME,
                account_id=f"tg-{5000 + idx}",
                account_version="v1",
                expires_at=now + timedelta(seconds=60),
            )
        assert len(service._confirmations) == MAX_CONFIRMATIONS_GLOBAL
        with pytest.raises(ServiceUnavailableError, match="temporarily full"):
            await service.begin_confirmation(100, ConfirmationAction.GLOBAL_PAUSE)


async def test_sec14_revoked_user_cannot_rerequest_blocked_at_never_gates_auth_and_queue_capped(
    tmp_path: Path,
) -> None:
    """SEC-14 + SEC-02: revoked blocked, blocked_at decoupled, max 50 pending."""
    async with Database(tmp_path / "sec14_app.sqlite3") as db:
        await db.migrate()
        users = TelegramUserRepo(db)
        await users.upsert(7, 70, role="USER")
        await users.set_access_enabled(7, False)
        # User 8 has access_enabled=1 but blocked_at set (TG 403 / muted notifications):
        # MUST still pass authorize() and _context()!
        await users.upsert(8, 80, role="USER")
        await db.execute_write(
            "UPDATE telegram_users SET blocked_at='2026-09-01T00:00:00+00:00' "
            "WHERE telegram_user_id=8"
        )

        runtime = _make_runtime(db)
        service = UserApplicationService(runtime, admin_ids=[100], clock=_Clock())  # type: ignore[arg-type]

        # Revoked user (access_enabled=0) cannot file a new access request.
        with pytest.raises(AuthorizationError, match="revoked"):
            await service.submit_access_request(7, 70, username=None, display_name="Revoked")

        # User 8 with blocked_at != None and access_enabled=1 keeps full interactive auth!
        auth8 = await service.authorize(8, 80, "private")
        assert auth8.allowed is True
        ctx8 = await service._context(8)
        assert ctx8.allowed is True

        # Fill queue to MAX_PENDING_ACCESS_REQUESTS (50) -> 51st rejected; existing user idempotent.
        requests_repo = TelegramAccessRequestRepo(db)
        for uid in range(1000, 1000 + MAX_PENDING_ACCESS_REQUESTS):
            await requests_repo.create_pending(uid, uid, username=None, display_name=None)
        dup = await service.submit_access_request(1000, 1000, username=None, display_name="Dup")
        assert dup.created is False
        with pytest.raises(ServiceUnavailableError, match="temporarily full"):
            await service.submit_access_request(9999, 9999, username=None, display_name="Overflow")


async def test_sec16_foreign_confirmation_token_returns_uniform_409_without_consuming(
    tmp_path: Path,
) -> None:
    """SEC-16: missing, expired, and foreign tokens all raise uniform ConfirmationExpiredError."""
    async with Database(tmp_path / "sec16.sqlite3") as db:
        await db.migrate()
        await _seed_user_and_follower(db, user_id=7, account_id="tg-7", addr_byte="1")
        await _seed_user_and_follower(db, user_id=8, account_id="tg-8", addr_byte="2")
        runtime = _make_runtime(db)
        runtime.follower_registry.account_ids.update({"tg-7", "tg-8"})
        clock = _Clock()
        service = UserApplicationService(runtime, admin_ids=[100], clock=clock)  # type: ignore[arg-type]

        user7_conf = await service.begin_confirmation(7, ConfirmationAction.DISCONNECT)
        # User 8 (authorized!) tries to probe user 7's token bound to user 8's own account.
        foreign_probe = Confirmation(
            token=user7_conf.token,
            action=ConfirmationAction.DISCONNECT,
            account_id="tg-8",
            expires_at=user7_conf.expires_at,
        )
        with pytest.raises(ConfirmationExpiredError, match="invalid or expired"):
            await service.confirm_action(8, foreign_probe)

        # User 7's token was NOT invalidated by user 8's failed probe and still works for user 7.
        assert user7_conf.token in service._confirmations
        await service.confirm_action(7, user7_conf)
        assert user7_conf.token not in service._confirmations


async def test_p0_net_pnl_renderer_and_activity_trade_events_parity_and_coverage(
    tmp_path: Path, monkeypatch
) -> None:
    """P0-NET-PNL: net card rewrite, activity/events parity, and real coverage_complete."""
    # Name DB 'mainnet-copy.sqlite3' deliberately to prove filename heuristic is GONE!
    db_path = tmp_path / "mainnet-copy.sqlite3"
    async with Database(db_path) as db:
        await db.migrate()
        await _seed_user_and_follower(db, user_id=7, account_id="tg-7")
        history = HistoryRepository(db)
        episodes = EpisodeRepository(db)
        events = EventRepository(db)
        scope = HistoryScope("tg-7", "testnet")
        t0 = 1_700_000_000_000
        fills = (
            UserTradeDTO(
                id=1,
                orderId=1,
                symbol="SOLUSDT",
                side="BUY",
                positionSide="BOTH",
                qty="10",
                price="100",
                quoteQty="1000",
                realizedPnl="0",
                commission="0.50",
                commissionAsset="USDT",
                time=t0,
            ),
            UserTradeDTO(
                id=2,
                orderId=2,
                symbol="SOLUSDT",
                side="SELL",
                positionSide="BOTH",
                qty="10",
                price="120",
                quoteQty="1200",
                realizedPnl="200",
                commission="0.60",
                commissionAsset="USDT",
                time=t0 + 600_000,
            ),
        )
        win = Window(t0 - 1_000, t0 + 700_000)
        await history.commit_fills(
            scope, "SOLUSDT", win, WindowRead(fills, (win,), (), (), 2), checked_at=t0 + 700_000
        )
        flows = (
            IncomeDTO(
                symbol="SOLUSDT",
                incomeType="COMMISSION",
                income="-0.50",
                asset="USDT",
                time=t0,
                tranId="101",
                tradeId="1",
            ),
            IncomeDTO(
                symbol="SOLUSDT",
                incomeType="COMMISSION",
                income="-0.60",
                asset="USDT",
                time=t0 + 600_000,
                tranId="102",
                tradeId="2",
            ),
            IncomeDTO(
                symbol="SOLUSDT",
                incomeType="REALIZED_PNL",
                income="200",
                asset="USDT",
                time=t0 + 600_000,
                tranId="103",
                tradeId="2",
            ),
        )
        await history.commit_income(
            scope, win, WindowRead(flows, (win,), (), (), 3), checked_at=t0 + 700_000
        )
        await db.execute_write(
            "UPDATE accounts SET builder_fee_policy='included_in_commission' WHERE id='tg-7'"
        )
        projection = HistoryProjection(history, episodes, events)
        (stored,) = await projection.publish_window(
            scope,
            "SOLUSDT",
            win,
            seeds={PosSide.BOTH: PositionSeed(D(0))},
            ending={PosSide.BOTH: D(0)},
            recorded_at=t0 + 700_000,
            notify_eligible=True,
        )
        ref = stored.episode.public_ref

        # 1. activity_feed and trade_events render proven net ("Итог сделки: 198,9 USDT").
        runtime = _make_runtime(db)
        service = UserApplicationService(
            runtime,  # type: ignore[arg-type]
            admin_ids=[100],
            clock=lambda: datetime(2026, 9, 10, tzinfo=UTC),
            testnet_check=True,
        )
        trades_page = await service.trades(7, period="all")
        assert trades_page.coverage_complete is True
        assert trades_page.items[0].net_pnl_usdt == "198.9"

        feed_closed = next(
            i for i in (await service.activity_feed(7)).items if i.kind == "POSITION_CLOSED"
        )
        ev_closed = next(
            i for i in (await service.trade_events(7, ref)).events if i.kind == "POSITION_CLOSED"
        )
        assert "Итог сделки: 198,9 USDT" in feed_closed.text
        assert "Итог сделки: 198,9 USDT" in ev_closed.text
        assert "PnL до комиссий" not in feed_closed.text
        assert "PnL до комиссий" not in ev_closed.text

        # 2. build_user_event_renderer uses explicit env (ignoring db filename),
        #    strips all 4 result-line prefixes, uses _num, keeps order before 'В позиции:'.
        renderer = build_user_event_renderer(db, environment="testnet")
        row = {"account_id": "tg-7", "kind": "user.POSITION_CLOSED", "trade_ref": ref}
        for old_line in (
            "PnL до комиссий: 200 USDT",
            "Итог сделки: 199 USDT",
            "Итог уточняется: начисления ещё сверяются",
            "Результат уточняется",
        ):
            stored_card = (
                "Закрыта SOLUSDT · LONG\n"
                "Средний вход: 100\n"
                "Средний выход: 120\n"
                f"{old_line}\n"
                "В позиции: 10 мин"
            )
            rewritten = await renderer(row, stored_card)
            assert rewritten is not None
            lines = rewritten.splitlines()
            assert lines == [
                "Закрыта SOLUSDT · LONG",
                "Средний вход: 100",
                "Средний выход: 120",
                "Итог сделки: 198,9 USDT",
                "В позиции: 10 мин",
            ]

        # 3. Seam C: delegates to trade_cards.rewrite_closed_card_with_net when present.
        delegated: list[tuple[str, object]] = []

        def fake_rewrite(text: str, money: object) -> str:
            delegated.append((text, money))
            return "DELEGATED_NET_CARD"

        monkeypatch.setattr(
            trade_cards, "rewrite_closed_card_with_net", fake_rewrite, raising=False
        )
        assert await renderer(row, "Закрыта SOLUSDT") == "DELEGATED_NET_CARD"
        assert len(delegated) == 1
        assert isinstance(delegated[0][1], EpisodeMoneyView)


def test_dead_code_deleted_and_dispatch_tables_present() -> None:
    """Cleanup verification: dead helpers gone; dispatch tables replace elif chains."""
    assert not hasattr(service_module, "_safe_code")
    assert not hasattr(UserApplicationService, "_perform_account_emergency")
    assert "pause" in CONTROL_AUDIT_SPECS and "confirm_disconnect" in CONTROL_AUDIT_SPECS
    assert len(STATUS_RULES) == 13
    # Verify unreachable PermissionsState.BLOCKED branch is absent from STATUS_RULES.
    from copytradeaster.application.status import _StatusFacts

    probe = _StatusFacts(
        usable=True,
        rejected=False,
        copy_state=service_module.UserApplicationService.__mro__[0]
        and __import__(
            "copytradeaster.application.models", fromlist=["CopyState"]
        ).CopyState.ACTIVE,
        system_state=__import__(
            "copytradeaster.application.models", fromlist=["SystemState"]
        ).SystemState.READY,
        snapshot_present=True,
        refresh_failed=False,
        cache_expired=False,
        captured_at_present=True,
        permissions_state=PermissionsState.BLOCKED,
        signed_refresh_failed=False,
    )
    assert not any(rule.predicate(probe) for rule in STATUS_RULES)
    # Keep MoneyComponent/MoneyState imported cleanly for coverage.
    assert MoneyComponent("0", MoneyState.COMPLETE).state is MoneyState.COMPLETE
