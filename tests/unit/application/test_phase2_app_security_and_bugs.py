"""Phase 2 Track 2 regression tests for application security, Seam B/C, and P0-NET-PNL."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import copytradeaster.miniapp.live as live_mod
import copytradeaster.miniapp.server as server_mod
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
    CopyState,
    DirectCredentialsInput,
    EpisodeMoneyView,
    MoneyComponent,
    MoneyState,
    PermissionsState,
    ServiceUnavailableError,
    SystemState,
)
from copytradeaster.application.service import UserApplicationService
from copytradeaster.application.status import STATUS_RULES, _StatusFacts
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
from tests.conftest import FakeClock, make_settings
from tests.support import FakeRuntime, make_fill, make_income_flow


async def _seed_follower(db: Database, user_id: int, account_id: str, addr_byte: str = "1") -> None:
    await AccountRepo(db).upsert(account_id, "follower", account_id, "0x" + addr_byte * 40)
    await SettingsRepo(db).upsert_policy(
        RiskPolicy(D("0.01"), 5, D("0.02"), enabled=True, allow_new_entries=False), account_id
    )
    await TelegramUserRepo(db).upsert(user_id, user_id * 10, role="USER", account_id=account_id)


def _svc(rt: Any, *, clock: Any = None, **kw: Any) -> UserApplicationService:
    return UserApplicationService(
        rt,
        admin_ids=[100],
        clock=clock or FakeClock(datetime(2026, 9, 10, 12, 0, tzinfo=UTC)),
        **kw,
    )


async def test_sec02_revocation_and_disconnect_hooks_and_stage2_binding(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_follower(db, 7, "tg-7")
    await TelegramUserRepo(db).upsert(100, 1000, role="ADMIN")
    rt = FakeRuntime(db)
    rt.follower_registry.account_ids.add("tg-7")
    revoked: list[int] = []
    disconnected: list[str] = []

    async def on_rev(uid: int) -> None:
        revoked.append(uid)

    async def on_disc(aid: str) -> None:
        disconnected.append(aid)

    svc = _svc(rt, on_access_revoked=on_rev, on_account_disconnected=on_disc)
    conf = await svc.begin_confirmation(7, ConfirmationAction.DISCONNECT)
    await svc.confirm_action(7, conf)
    assert disconnected == ["tg-7"]

    await svc.admin_set_user_access(100, 7, True)
    assert revoked == []
    await svc.admin_set_user_access(100, 7, False)
    assert revoked == [7]

    async def fail_hook(_uid: int) -> None:
        raise RuntimeError("eviction failed")

    svc.set_revocation_hooks(on_access_revoked=fail_hook)
    await svc.admin_set_user_access(100, 7, True)
    await svc.admin_set_user_access(100, 7, False)

    bound: list[tuple[object, object]] = []

    class _NoopLifecycle:
        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    class _FakeApp(_NoopLifecycle):
        def __init__(self, s: Any, d: Any, n: Any) -> None:
            self.cfg, self.db, self.notifier = s, d, n
            self.stop_event, self.history_live_publish = asyncio.Event(), None

    class _FakeApplication:
        def set_revocation_hooks(self, *, on_access_revoked=None, on_account_disconnected=None):
            bound.append((on_access_revoked, on_account_disconnected))

    class _FakeLive(_NoopLifecycle):
        def __init__(self, _app: Any) -> None:
            pass

        async def publish_history(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def evict_user(self, uid: int, close_code: int = 4003) -> int:
            return uid

        async def evict_account(self, _aid: str, close_code: int = 4003) -> int:
            return 1

    class _FakeServer(_NoopLifecycle):
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

    class _FakeTg:
        bot = object()

        async def run(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def shutdown(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def close_session(self) -> None:
            return None

    monkeypatch.setattr(live_mod, "MiniAppLiveRuntime", _FakeLive)
    monkeypatch.setattr(server_mod, "MiniAppServer", _FakeServer)
    cfg = make_settings(
        tmp_path,
        name="stage2_seam_b",
        encryption_key="11" * 32,
        telegram_notifications_enabled=False,
        miniapp_enabled=True,
        dry_run=True,
    )
    app_f: Any = _FakeApp
    proc = Stage2Process(
        cfg,
        app_factory=app_f,
        application_factory=lambda _app: _FakeApplication(),
        telegram_factory=lambda _s, _a: _FakeTg(),
        history_factory=lambda _app: _NoopLifecycle(),
    )
    await proc.start()
    try:
        assert len(bound) == 1
        assert bound[0] == (proc.miniapp_live.evict_user, proc.miniapp_live.evict_account)
    finally:
        await proc.shutdown()
    assert bound[-1] == (None, None)


async def test_sec03_and_sec13_mainnet_environment_and_permanent_direct_onboarding_lockout(
    db: Database,
) -> None:
    await _seed_follower(db, 7, "tg-7")
    rt = FakeRuntime(db)
    rt.follower_registry.account_ids.add("tg-7")
    prof = AsterNetworkProfile.mainnet()
    rt.cfg = SimpleNamespace(
        allow_mainnet=True,
        is_testnet=False,
        network_profile=prof,
        rest_base_url=prof.rest_base_url,
        ws_user_base=prof.ws_user_base,
        reconcile_interval_s=15,
        fee_buffer_pct=D("0.001"),
    )
    svc = _svc(rt)
    assert (await svc.miniapp_session(7)).environment == "mainnet"
    assert (await svc.miniapp_session(999)).environment == "mainnet"
    assert (await svc.pause(7)).account_id == "tg-7"

    creds = DirectCredentialsInput("0x" + "1" * 40, "0x" + "2" * 40, "0x" + "3" * 64)
    with pytest.raises(ServiceUnavailableError, match="testnet-only"):
        await svc.connect_direct(7, creds)
    with pytest.raises(ServiceUnavailableError, match="testnet-only"):
        await svc.replace_direct(7, creds)

    rt.cfg.allow_mainnet = False
    with pytest.raises(ServiceUnavailableError, match="testnet"):
        await svc.pause(7)


async def test_sec07_confirmation_pruning_and_per_user_and_global_caps(db: Database) -> None:
    await _seed_follower(db, 7, "tg-7")
    await TelegramUserRepo(db).upsert(100, 1000, role="ADMIN")
    rt = FakeRuntime(db)
    rt.follower_registry.account_ids.add("tg-7")
    clock = FakeClock(datetime(2026, 9, 10, 12, 0, tzinfo=UTC))
    svc = _svc(rt, clock=clock)

    issued = [
        await svc.begin_confirmation(7, ConfirmationAction.RESUME)
        for _ in range(MAX_CONFIRMATIONS_PER_USER + 2)
    ]
    assert len(svc._confirmations) == MAX_CONFIRMATIONS_PER_USER
    assert issued[0].token not in svc._confirmations and issued[1].token not in svc._confirmations
    assert issued[-1].token in svc._confirmations

    clock.advance(61)
    fresh = await svc.begin_confirmation(7, ConfirmationAction.RESUME)
    assert list(svc._confirmations) == [fresh.token]

    now = clock()
    for i in range(MAX_CONFIRMATIONS_GLOBAL - 1):
        svc._confirmations[f"other-{i}"] = service_module._ConfirmationRecord(
            5000 + i, ConfirmationAction.RESUME, f"tg-{5000 + i}", "v1", now + timedelta(seconds=60)
        )
    assert len(svc._confirmations) == MAX_CONFIRMATIONS_GLOBAL
    with pytest.raises(ServiceUnavailableError, match="temporarily full"):
        await svc.begin_confirmation(100, ConfirmationAction.GLOBAL_PAUSE)


async def test_sec14_revoked_user_cannot_rerequest_blocked_at_never_gates_auth_and_queue_capped(
    db: Database,
) -> None:
    users = TelegramUserRepo(db)
    await users.upsert(7, 70, role="USER")
    await users.set_access_enabled(7, False)
    await users.upsert(8, 80, role="USER")
    await db.execute_write(
        "UPDATE telegram_users SET blocked_at='2026-09-01T00:00:00+00:00' WHERE telegram_user_id=8"
    )
    svc = _svc(FakeRuntime(db))
    with pytest.raises(AuthorizationError, match="revoked"):
        await svc.submit_access_request(7, 70, username=None, display_name="Revoked")
    assert (await svc.authorize(8, 80, "private")).allowed is True
    assert (await svc._context(8)).allowed is True

    reqs = TelegramAccessRequestRepo(db)
    for uid in range(1000, 1000 + MAX_PENDING_ACCESS_REQUESTS):
        await reqs.create_pending(uid, uid, username=None, display_name=None)
    assert (
        await svc.submit_access_request(1000, 1000, username=None, display_name="Dup")
    ).created is False
    with pytest.raises(ServiceUnavailableError, match="temporarily full"):
        await svc.submit_access_request(9999, 9999, username=None, display_name="Overflow")


async def test_sec16_foreign_confirmation_token_returns_uniform_409_without_consuming(
    db: Database,
) -> None:
    await _seed_follower(db, 7, "tg-7", "1")
    await _seed_follower(db, 8, "tg-8", "2")
    rt = FakeRuntime(db)
    rt.follower_registry.account_ids.update({"tg-7", "tg-8"})
    svc = _svc(rt)

    c7 = await svc.begin_confirmation(7, ConfirmationAction.DISCONNECT)
    probe = Confirmation(c7.token, ConfirmationAction.DISCONNECT, "tg-8", c7.expires_at)
    with pytest.raises(ConfirmationExpiredError, match="invalid or expired"):
        await svc.confirm_action(8, probe)
    assert c7.token in svc._confirmations
    await svc.confirm_action(7, c7)
    assert c7.token not in svc._confirmations


async def test_p0_net_pnl_renderer_and_activity_trade_events_parity_and_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Name DB 'mainnet-copy.sqlite3' deliberately to verify filename heuristic is absent.
    async with Database(tmp_path / "mainnet-copy.sqlite3") as db:
        await db.migrate()
        await _seed_follower(db, 7, "tg-7")
        history, episodes, events = (
            HistoryRepository(db),
            EpisodeRepository(db),
            EventRepository(db),
        )
        scope, t0 = HistoryScope("tg-7", "testnet"), 1_700_000_000_000
        fills = (
            make_fill(1, "BUY", "10", "100", "0", symbol="SOLUSDT", commission="0.50", time=t0),
            make_fill(
                2,
                "SELL",
                "10",
                "120",
                "200",
                symbol="SOLUSDT",
                commission="0.60",
                time=t0 + 600_000,
            ),
        )
        win = Window(t0 - 1_000, t0 + 700_000)
        await history.commit_fills(
            scope, "SOLUSDT", win, WindowRead(fills, (win,), (), (), 2), checked_at=t0 + 700_000
        )
        flows = (
            make_income_flow(101, "1", "-0.50", t0, symbol="SOLUSDT"),
            make_income_flow(102, "2", "-0.60", t0 + 600_000, symbol="SOLUSDT"),
            make_income_flow(
                103, "2", "200", t0 + 600_000, symbol="SOLUSDT", income_type="REALIZED_PNL"
            ),
        )
        await history.commit_income(
            scope, win, WindowRead(flows, (win,), (), (), 3), checked_at=t0 + 700_000
        )
        await db.execute_write(
            "UPDATE accounts SET builder_fee_policy='included_in_commission' WHERE id='tg-7'"
        )
        (stored,) = await HistoryProjection(history, episodes, events).publish_window(
            scope,
            "SOLUSDT",
            win,
            seeds={PosSide.BOTH: PositionSeed(D(0))},
            ending={PosSide.BOTH: D(0)},
            recorded_at=t0 + 700_000,
            notify_eligible=True,
        )
        ref = stored.episode.public_ref

        svc = _svc(
            FakeRuntime(db), clock=lambda: datetime(2026, 9, 10, tzinfo=UTC), testnet_check=True
        )
        trades_page = await svc.trades(7, period="all")
        assert (
            trades_page.coverage_complete is True and trades_page.items[0].net_pnl_usdt == "198.9"
        )

        feed_closed = next(
            i for i in (await svc.activity_feed(7)).items if i.kind == "POSITION_CLOSED"
        )
        ev_closed = next(
            i for i in (await svc.trade_events(7, ref)).events if i.kind == "POSITION_CLOSED"
        )
        assert (
            "Итог сделки: 198,9 USDT" in feed_closed.text
            and "Итог сделки: 198,9 USDT" in ev_closed.text
        )
        assert "PnL до комиссий" not in feed_closed.text and "PnL до комиссий" not in ev_closed.text

        renderer = build_user_event_renderer(db, environment="testnet")
        row = {"account_id": "tg-7", "kind": "user.POSITION_CLOSED", "trade_ref": ref}
        for old_line in (
            "PnL до комиссий: 200 USDT",
            "Итог сделки: 199 USDT",
            "Итог уточняется: начисления ещё сверяются",
            "Результат уточняется",
        ):
            card = (
                "Закрыта SOLUSDT · LONG\nСредний вход: 100\n"
                f"Средний выход: 120\n{old_line}\nВ позиции: 10 мин"
            )
            rewritten = await renderer(row, card)
            assert rewritten is not None and rewritten.splitlines() == [
                "Закрыта SOLUSDT · LONG",
                "Средний вход: 100",
                "Средний выход: 120",
                "Итог сделки: 198,9 USDT",
                "В позиции: 10 мин",
            ]

        delegated: list[tuple[str, object]] = []

        def fake_rewrite(text: str, money: object) -> str:
            delegated.append((text, money))
            return "DELEGATED_NET_CARD"

        monkeypatch.setattr(
            trade_cards, "rewrite_closed_card_with_net", fake_rewrite, raising=False
        )
        assert await renderer(row, "Закрыта SOLUSDT") == "DELEGATED_NET_CARD"
        assert len(delegated) == 1 and isinstance(delegated[0][1], EpisodeMoneyView)


def test_dead_code_deleted_and_dispatch_tables_present() -> None:
    assert not hasattr(service_module, "_safe_code")
    assert not hasattr(UserApplicationService, "_perform_account_emergency")
    assert "pause" in CONTROL_AUDIT_SPECS and "confirm_disconnect" in CONTROL_AUDIT_SPECS
    assert len(STATUS_RULES) == 13
    probe = _StatusFacts(
        usable=True,
        rejected=False,
        copy_state=CopyState.ACTIVE,
        system_state=SystemState.READY,
        snapshot_present=True,
        refresh_failed=False,
        cache_expired=False,
        captured_at_present=True,
        permissions_state=PermissionsState.BLOCKED,
        signed_refresh_failed=False,
    )
    assert not any(rule.predicate(probe) for rule in STATUS_RULES)
    assert MoneyComponent("0", MoneyState.COMPLETE).state is MoneyState.COMPLETE
