"""Cross-track integration tests for Phase 2 Wave 2 Seams A–E."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import pytest
from aiohttp import WSCloseCode, WSMsgType
from aiohttp.test_utils import TestClient, TestServer
from cryptography.exceptions import InvalidTag
from eth_account import Account

from copytradeaster.app import App
from copytradeaster.application.adapters import (
    AppStage2RuntimeAdapter,
    build_stage2_composition,
)
from copytradeaster.application.engine import build_user_event_renderer
from copytradeaster.application.models import ConfirmationAction
from copytradeaster.application.service import UserApplicationService
from copytradeaster.config import Settings
from copytradeaster.credentials import crypto as crypto_mod
from copytradeaster.domain.models import PosSide, RiskPolicy
from copytradeaster.history.models import PositionSeed
from copytradeaster.history.projection import HistoryProjection
from copytradeaster.history.reader import Window, WindowRead
from copytradeaster.master.projector import MasterDelta, MasterState
from copytradeaster.miniapp.live import MiniAppLiveRuntime
from copytradeaster.miniapp.server import create_miniapp_app
from copytradeaster.notifications.money import SqliteEpisodeMoneyReader
from copytradeaster.notifications.router import NotificationRouter
from copytradeaster.notifications.trade_cards import format_user_event
from copytradeaster.notifications.worker import TelegramOutboxWorker
from copytradeaster.storage.database import Database
from copytradeaster.storage.episodes import EpisodeRepository
from copytradeaster.storage.events import EventRepository
from copytradeaster.storage.history import HistoryRepository, HistoryScope
from copytradeaster.storage.onboarding_repos import (
    BuilderOnboardingAttempt,
    BuilderOnboardingAttemptsRepo,
)
from copytradeaster.storage.repositories import (
    AccountRepo,
    NotificationOutboxRepo,
    SettingsRepo,
    TelegramUserRepo,
)
from copytradeaster.trading.coordinator import FollowerRuntime
from copytradeaster.trading.master_boundary import DeltaDispatcher
from tests.conftest import auth_headers, make_settings
from tests.support import FakeRuntime, make_fill, make_income_flow

ENC_KEY_HEX = "33" * 32


def _cfg(tmp_path: Path) -> Settings:
    return make_settings(
        tmp_path, name="test", encryption_key=ENC_KEY_HEX, telegram_admin_ids=[100], dry_run=True
    )


async def _seed_real_follower(app: App, uid: int, aid: str, seed_byte: str) -> FollowerRuntime:
    acct = Account.from_key("0x" + seed_byte * 64)
    await app.credentials.import_identity(
        aid, acct.address, "0x" + seed_byte * 64, role="follower", label=aid
    )
    await app.settings.upsert_policy(
        RiskPolicy(D("0.01"), 5, D("0.02"), enabled=True, allow_new_entries=False), aid
    )
    await TelegramUserRepo(app.db).upsert(
        uid, uid, role="USER", account_id=aid, notifications_enabled=True, access_enabled=True
    )
    runtime = app.new_real_follower_runtime(aid)
    await app.follower_registry.publish_new(runtime)
    return runtime


async def _ticket(client: TestClient, uid: int) -> str:
    resp = await client.post("/miniapp/api/live-ticket", json={}, headers=auth_headers(uid))
    assert resp.status == 200
    return str((await resp.json())["ticket"])


async def _authed_ws(client: TestClient, ticket: str):
    ws = await client.ws_connect("/miniapp/api/live")
    await ws.send_json({"type": "auth", "ticket": ticket})
    assert (await asyncio.wait_for(ws.receive_json(), timeout=3.0))["type"] == "hello"
    return ws


async def _expect_ws_close(ws, code: int) -> None:
    msg = await asyncio.wait_for(ws.receive(), timeout=3.0)
    assert msg.type == WSMsgType.CLOSE and msg.data == code
    await ws.close()


async def _assert_ticket_rejected(client: TestClient, ticket: str, code: int = 4001) -> None:
    ws = await client.ws_connect("/miniapp/api/live")
    await ws.send_json({"type": "auth", "ticket": ticket})
    await _expect_ws_close(ws, code)


async def _commit_window(
    history: HistoryRepository,
    projection: HistoryProjection,
    scope: HistoryScope,
    sym: str,
    start: int,
    end: int,
    fills: tuple,
    income: tuple,
) -> str:
    win = Window(start, end)
    await history.commit_fills(
        scope, sym, win, WindowRead(fills, (win,), (), (), len(fills)), checked_at=end
    )
    await history.commit_income(
        scope, win, WindowRead(income, (win,), (), (), len(income)), checked_at=end
    )
    (ep,) = await projection.publish_window(
        scope,
        sym,
        win,
        seeds={PosSide.LONG: PositionSeed(D(0))},
        ending={PosSide.LONG: D(0)},
        recorded_at=end,
        notify_eligible=True,
    )
    return ep.episode.public_ref


async def test_seam_a_builder_onboarding_attempts_aad_and_v1_fallback(db: Database) -> None:
    key = bytes.fromhex(ENC_KEY_HEX)
    attempt = BuilderOnboardingAttempt(
        pending_id="pend-seam-a-1",
        telegram_user_id=42,
        account_id="tg-42",
        user_address="0x" + "1" * 40,
        signer_address="0x" + "2" * 40,
        signer_private_key="0x" + "3" * 64,
        params={"builder": "0x" + "4" * 40, "maxFeeRate": "0.0001"},
        state="PREPARED",
        approval_deadline_ms=2_000_000_000_000,
        agent_expires_at_ms=2_500_000_000_000,
    )
    repo = BuilderOnboardingAttemptsRepo(db, key)
    await repo.save(attempt)

    row = await db.fetchone(
        "SELECT algo, encrypted_payload FROM builder_onboarding_attempts WHERE telegram_user_id=42"
    )
    assert row is not None and row["algo"] == "AESGCM-v2"
    loaded = await repo.get_by_pending_id("pend-seam-a-1")
    assert loaded is not None and loaded.signer_private_key == attempt.signer_private_key

    await db.execute_write(
        "UPDATE builder_onboarding_attempts SET pending_id='pend-evil' WHERE telegram_user_id=42"
    )
    with pytest.raises(InvalidTag):
        await repo.get_by_user_id(42)

    v1_blob = crypto_mod.encrypt(
        key,
        json.dumps(
            {"signer_private_key": attempt.signer_private_key, "params": attempt.params}
        ).encode(),
    )
    await db.execute_write(
        "UPDATE builder_onboarding_attempts SET pending_id='pend-seam-a-1', "
        "algo='AESGCM-v1', encrypted_payload=? WHERE telegram_user_id=42",
        (v1_blob,),
    )
    loaded_v1 = await repo.get_by_user_id(42)
    assert loaded_v1 is not None and loaded_v1.signer_private_key == attempt.signer_private_key


async def test_seam_b_revoke_and_disconnect_evict_ws_4003_and_cancel_outbox(
    db: Database, tmp_path: Path
) -> None:
    cfg = _cfg(tmp_path)
    app = App(cfg, db=db)
    live, sent = MiniAppLiveRuntime(app), []
    try:
        await TelegramUserRepo(db).upsert(100, 100, role="ADMIN", access_enabled=True)
        await _seed_real_follower(app, 7, "tg-7", "7")
        await _seed_real_follower(app, 8, "tg-8", "8")
        comp = build_stage2_composition(
            app,
            admin_ids=[100],
            on_access_revoked=live.evict_user,
            on_account_disconnected=live.evict_account,
        )
        service, outbox = comp.application, NotificationOutboxRepo(db)

        @asynccontextmanager
        async def _flat_lifecycle(aid: str):
            class _Handle:
                async def assert_safe_to_remove(self) -> None:
                    return None

                async def unpublish_after_commit(self) -> None:
                    if (cur := app.follower_registry.get(aid)) is not None:
                        await app.follower_registry.unpublish(aid, expected=cur)

            yield _Handle()

        comp.runtime.follower_lifecycle = _flat_lifecycle

        async def _sender(chat_id: int, text: str) -> None:
            sent.append((chat_id, text))

        worker = TelegramOutboxWorker(bot=None, db=db, sender=_sender, per_chat_interval=0.0)
        web_app = create_miniapp_app(cfg, service, live=live)

        async with TestClient(TestServer(web_app)) as client:
            t7, spare7 = await _ticket(client, 7), await _ticket(client, 7)
            ws7 = await _authed_ws(client, t7)
            await outbox.enqueue(
                event_key="seam-b:revoke:7",
                telegram_user_id=7,
                chat_id=7,
                account_id="tg-7",
                kind="user.POSITION_OPENED",
                severity="INFO",
                text="Открыта SOLUSDT",
            )
            await service.admin_set_user_access(100, 7, False)
            await _expect_ws_close(ws7, 4003)
            await _assert_ticket_rejected(client, spare7)
            row7 = await db.fetchone(
                "SELECT status, last_error FROM notification_outbox WHERE event_key=?",
                ("seam-b:revoke:7",),
            )
            assert row7 and (row7["status"], row7["last_error"]) == ("FAILED", "recipient_revoked")

            t8, spare8 = await _ticket(client, 8), await _ticket(client, 8)
            ws8 = await _authed_ws(client, t8)
            await outbox.enqueue(
                event_key="seam-b:disconnect:8",
                telegram_user_id=8,
                chat_id=8,
                account_id="tg-8",
                kind="user.POSITION_OPENED",
                severity="INFO",
                text="Открыта ETHUSDT",
            )
            conf = await service.begin_confirmation(8, ConfirmationAction.DISCONNECT)
            await service.confirm_action(8, conf)
            await _expect_ws_close(ws8, 4003)
            await _assert_ticket_rejected(client, spare8)
            row8 = await db.fetchone(
                "SELECT status, last_error FROM notification_outbox WHERE event_key=?",
                ("seam-b:disconnect:8",),
            )
            assert row8 and (row8["status"], row8["last_error"]) == (
                "FAILED",
                "account_disconnected",
            )

            assert await worker.drain(timeout=2.0) == 0 and sent == []
    finally:
        await live.stop()
        await app.stop()


async def test_seam_c_closed_trade_net_pnl_parity_and_non_usdt_cost(db: Database) -> None:
    await AccountRepo(db).upsert("tg-7", "follower", "tg-7", "0x" + "7" * 40)
    await SettingsRepo(db).upsert_policy(
        RiskPolicy(D("0.01"), 5, D("0.02"), enabled=True, allow_new_entries=False), "tg-7"
    )
    await TelegramUserRepo(db).upsert(7, 7, role="USER", account_id="tg-7")
    await db.execute_write(
        "UPDATE accounts SET builder_fee_policy='included_in_commission' WHERE id='tg-7'"
    )

    scope = HistoryScope("tg-7", "testnet")
    history, episodes, events = HistoryRepository(db), EpisodeRepository(db), EventRepository(db)
    projection = HistoryProjection(history, episodes, events)

    t0 = 1_760_000_000_000
    skw = {"symbol": "SOLUSDT", "position_side": "LONG", "commission": "0.50"}
    sol_ref = await _commit_window(
        history,
        projection,
        scope,
        "SOLUSDT",
        t0 - 1_000,
        t0 + 700_000,
        (
            make_fill(101, "BUY", "10", "100", "0", order_id=1, time=t0, **skw),
            make_fill(102, "SELL", "10", "120", "200", order_id=2, time=t0 + 600_000, **skw),
        ),
        (
            make_income_flow(9001, "101", "-0.50", t0, symbol="SOLUSDT"),
            make_income_flow(9002, "102", "-0.50", t0 + 600_000, symbol="SOLUSDT"),
            make_income_flow(
                9003, "", "-0.10", t0 + 300_000, symbol="SOLUSDT", income_type="FUNDING_FEE"
            ),
            make_income_flow(
                9004, "102", "200", t0 + 600_000, symbol="SOLUSDT", income_type="REALIZED_PNL"
            ),
        ),
    )

    t1 = t0 + 1_000_000
    ekw = {
        "symbol": "ETHUSDT",
        "position_side": "LONG",
        "commission": "0.2",
        "commission_asset": "ASTER",
    }
    eth_ref = await _commit_window(
        history,
        projection,
        scope,
        "ETHUSDT",
        t1 - 1_000,
        t1 + 400_000,
        (
            make_fill(201, "BUY", "1", "2000", "0", order_id=3, time=t1, **ekw),
            make_fill(202, "SELL", "1", "2050", "50", order_id=4, time=t1 + 300_000, **ekw),
        ),
        (
            make_income_flow(9101, "201", "-0.2", t1, symbol="ETHUSDT", asset="ASTER"),
            make_income_flow(9102, "202", "-0.2", t1 + 300_000, symbol="ETHUSDT", asset="ASTER"),
        ),
    )

    money_reader, outbox = SqliteEpisodeMoneyReader(episodes, history), NotificationOutboxRepo(db)
    stored = await events.list_owned(scope)
    sol_ev = next(
        e for e in stored if e.event.trade_ref == sol_ref and e.event.kind == "POSITION_CLOSED"
    )
    eth_ev = next(
        e for e in stored if e.event.trade_ref == eth_ref and e.event.kind == "POSITION_CLOSED"
    )

    await outbox.enqueue(
        event_key="user-event:seam-c:sol",
        telegram_user_id=7,
        chat_id=7,
        account_id="tg-7",
        kind="user.POSITION_CLOSED",
        severity="INFO",
        text=(
            "Закрыта SOLUSDT · LONG\nСредний вход: 100\nСредний выход: 120\n"
            "Итог уточняется: начисления ещё сверяются\nВ позиции: 10 мин"
        ),
        trade_ref=sol_ref,
    )
    eth_money = (await money_reader.money_for(scope, eth_ref)).get(eth_ref)
    eth_card = format_user_event(eth_ev.event, money=eth_money)
    assert "PnL до комиссий: 50 USDT" in eth_card and "Итог уточняется" not in eth_card
    await outbox.enqueue(
        event_key="user-event:seam-c:eth",
        telegram_user_id=7,
        chat_id=7,
        account_id="tg-7",
        kind="user.POSITION_CLOSED",
        severity="INFO",
        text=eth_card,
        trade_ref=eth_ref,
    )

    delivered: list[str] = []

    async def _capture(_cid: int, text: str) -> None:
        delivered.append(text)

    worker = TelegramOutboxWorker(
        bot=None,
        db=db,
        sender=_capture,
        per_chat_interval=0.0,
        user_events_only=True,
        user_event_renderer=build_user_event_renderer(db, environment="testnet"),
    )
    assert await worker.drain(timeout=2.0) == 2
    sol_sent = next(t for t in delivered if "SOLUSDT" in t)
    eth_sent = next(t for t in delivered if "ETHUSDT" in t)
    assert sol_sent.splitlines() == [
        "Закрыта SOLUSDT · LONG",
        "Средний вход: 100",
        "Средний выход: 120",
        "Итог сделки: 198,9 USDT",
        "В позиции: 10 мин",
    ]
    assert "PnL до комиссий: 50 USDT" in eth_sent and "Итог уточняется" not in eth_sent

    runtime = FakeRuntime(db)
    runtime.follower_registry.account_ids.add("tg-7")
    service = UserApplicationService(
        runtime,
        admin_ids=[],
        testnet_check=True,
        clock=lambda: datetime(2026, 9, 10, 12, 0, tzinfo=UTC),
    )
    feed = await service.activity_feed(7)
    sol_feed = next(i for i in feed.items if i.trade_ref == sol_ref and i.kind == "POSITION_CLOSED")
    eth_feed = next(i for i in feed.items if i.trade_ref == eth_ref and i.kind == "POSITION_CLOSED")
    assert "Итог сделки: 198,9 USDT" in sol_feed.text
    assert "PnL до комиссий: 50 USDT" in eth_feed.text and "Итог уточняется" not in eth_feed.text
    assert any(
        "Итог сделки: 198,9 USDT" in ev.text
        for ev in (await service.trade_events(7, sol_ref)).events
    )
    assert sol_ev.event.kind == "POSITION_CLOSED"
    assert NotificationRouter(db, user_events_only=True, money=money_reader) is not None


async def test_seam_d_ws_first_frame_auth_and_limits(db: Database, tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    app = App(cfg, db=db)
    live = MiniAppLiveRuntime(app)
    try:
        await _seed_real_follower(app, 7, "tg-7", "9")
        comp = build_stage2_composition(app, admin_ids=[100])
        web_app = create_miniapp_app(cfg, comp.application, live=live)

        async with TestClient(TestServer(web_app)) as client:
            ticket = await _ticket(client, 7)

            bad_query = await client.get(f"/miniapp/api/live?ticket={ticket}")
            assert bad_query.status == 400
            assert (await bad_query.json())["error"] == "invalid_auth_transport"

            bad_origin = await client.get(
                "/miniapp/api/live", headers={"Origin": "https://attacker.example"}
            )
            assert bad_origin.status == 403

            ws = await _authed_ws(client, ticket)
            await ws.send_str("unexpected")
            await _expect_ws_close(ws, WSCloseCode.POLICY_VIOLATION)
            await _assert_ticket_rejected(client, ticket)

            sockets = []
            try:
                for _ in range(5):
                    sockets.append(await _authed_ws(client, await _ticket(client, 7)))
                evicted = await asyncio.wait_for(sockets[0].receive(), timeout=3.0)
                assert evicted.type == WSMsgType.CLOSE and evicted.data == 4009
            finally:
                for sock in sockets:
                    await sock.close()
    finally:
        await live.stop()
        await app.stop()


async def test_seam_e_adapter_drains_real_app_delta_dispatcher(
    db: Database, tmp_path: Path
) -> None:
    app = App(_cfg(tmp_path), db=db)
    started, release, processed = asyncio.Event(), asyncio.Event(), []

    async def _slow_dispatch(delta: MasterDelta) -> None:
        started.set()
        await release.wait()
        processed.append(delta.changed_symbols)

    app._delta_dispatcher = DeltaDispatcher(_slow_dispatch)
    adapter = AppStage2RuntimeAdapter(app)
    try:
        app._delta_dispatcher.enqueue(
            MasterDelta(frozenset({"SOLUSDT"}), MasterState(generation=1))
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)

        pause_task = asyncio.create_task(adapter.pause_global(timeout_s=2.0))
        await asyncio.sleep(0.05)
        assert not pause_task.done()

        release.set()
        await asyncio.wait_for(pause_task, timeout=2.0)
        assert processed == [frozenset({"SOLUSDT"})]
    finally:
        await app.stop()
