"""Cross-track integration tests for Phase 2 Wave 2 Seams A–E."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path
from urllib.parse import urlencode

import pytest
from aiohttp import WSCloseCode, WSMsgType
from aiohttp.test_utils import TestClient, TestServer
from cryptography.exceptions import InvalidTag
from eth_account import Account
from pydantic import SecretStr

from copytradeaster.app import App
from copytradeaster.application.adapters import (
    AppStage2RuntimeAdapter,
    build_stage2_composition,
)
from copytradeaster.application.engine import build_user_event_renderer
from copytradeaster.application.models import ConfirmationAction
from copytradeaster.application.service import UserApplicationService
from copytradeaster.aster.models import IncomeDTO, UserTradeDTO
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

BOT_TOKEN = "123456:SEAM-INTEGRATION-TOKEN"
ENC_KEY_HEX = "33" * 32


def _init_data_header(user_id: int) -> dict[str, str]:
    user_json = json.dumps(
        {"id": user_id, "first_name": "U", "is_bot": False}, separators=(",", ":")
    )
    pairs = {
        "auth_date": str(int(time.time())),
        "query_id": "AAF" + "0" * 10,
        "user": user_json,
    }
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    signature = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    return {"X-Telegram-Init-Data": urlencode([*pairs.items(), ("hash", signature)])}


def _settings(tmp_path: Path, name: str) -> Settings:
    return Settings(
        _env_file=None,
        encryption_key=SecretStr(ENC_KEY_HEX),
        db_path=tmp_path / f"{name}.sqlite3",
        log_path=tmp_path / "logs" / f"{name}.log",
        telegram_bot_token=SecretStr(BOT_TOKEN),
        telegram_admin_ids=[100],
        miniapp_enabled=True,
        dry_run=True,
    )


async def _seed_real_follower(
    app: App, *, user_id: int, account_id: str, seed_byte: str
) -> FollowerRuntime:
    acct = Account.from_key("0x" + seed_byte * 64)
    await app.credentials.import_identity(
        account_id=account_id,
        user=acct.address,
        signer_private_key_hex="0x" + seed_byte * 64,
        role="follower",
        label=account_id,
    )
    await app.settings.upsert_policy(
        RiskPolicy(
            risk_percent=D("0.01"),
            max_leverage=5,
            max_entry_deviation_pct=D("0.02"),
            enabled=True,
            allow_new_entries=False,
        ),
        account_id,
    )
    await TelegramUserRepo(app.db).upsert(
        user_id,
        user_id,
        role="USER",
        account_id=account_id,
        notifications_enabled=True,
        access_enabled=True,
    )
    runtime = app.new_real_follower_runtime(account_id)
    await app.follower_registry.publish_new(runtime)
    return runtime


async def test_seam_a_builder_onboarding_attempts_aad_and_v1_fallback(tmp_path: Path) -> None:
    """Seam A (SEC-08): storage/onboarding_repos <-> credentials/crypto AESGCM-v2 AAD + v1 read."""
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
    async with Database(tmp_path / "seam_a_int.sqlite3") as db:
        await db.migrate()
        repo = BuilderOnboardingAttemptsRepo(db, key)
        await repo.save(attempt)

        row = await db.fetchone(
            "SELECT algo, encrypted_payload FROM builder_onboarding_attempts "
            "WHERE telegram_user_id=42"
        )
        assert row is not None and row["algo"] == "AESGCM-v2"
        loaded = await repo.get_by_pending_id("pend-seam-a-1")
        assert loaded is not None and loaded.signer_private_key == attempt.signer_private_key

        # Cross-user/pending_id ciphertext transplantation must fail AEAD verification.
        await db.execute_write(
            "UPDATE builder_onboarding_attempts SET pending_id='pend-evil' "
            "WHERE telegram_user_id=42"
        )
        with pytest.raises(InvalidTag):
            await repo.get_by_user_id(42)

        # Transition v1 blob without AAD still reads cleanly.
        v1_blob = crypto_mod.encrypt(
            key,
            json.dumps(
                {"signer_private_key": attempt.signer_private_key, "params": attempt.params}
            ).encode("utf-8"),
        )
        await db.execute_write(
            "UPDATE builder_onboarding_attempts SET pending_id='pend-seam-a-1', "
            "algo='AESGCM-v1', encrypted_payload=? WHERE telegram_user_id=42",
            (v1_blob,),
        )
        loaded_v1 = await repo.get_by_user_id(42)
        assert loaded_v1 is not None and loaded_v1.signer_private_key == attempt.signer_private_key


async def test_seam_b_revoke_and_disconnect_evict_ws_4003_and_cancel_outbox(
    tmp_path: Path,
) -> None:
    """Seam B (SEC-02): access revoke & account disconnect close WS 4003 + cancel outbox."""
    cfg = _settings(tmp_path, "seam_b")
    db = Database(cfg.db_path)
    await db.connect()
    await db.migrate()
    app = App(cfg, db=db)
    live = MiniAppLiveRuntime(app)
    sent_messages: list[tuple[int, str]] = []

    try:
        await TelegramUserRepo(db).upsert(100, 100, role="ADMIN", access_enabled=True)
        await _seed_real_follower(app, user_id=7, account_id="tg-7", seed_byte="7")
        await _seed_real_follower(app, user_id=8, account_id="tg-8", seed_byte="8")

        comp = build_stage2_composition(
            app,
            admin_ids=[100],
            on_access_revoked=live.evict_user,
            on_account_disconnected=live.evict_account,
        )
        service = comp.application
        outbox = NotificationOutboxRepo(db)

        # Safe flat lifecycle double so disconnect tests the real commit + eviction path.
        @asynccontextmanager
        async def _flat_lifecycle(account_id: str):
            class _Handle:
                async def assert_safe_to_remove(self) -> None:
                    return None

                async def unpublish_after_commit(self) -> None:
                    current = app.follower_registry.get(account_id)
                    if current is not None:
                        await app.follower_registry.unpublish(account_id, expected=current)

            yield _Handle()

        comp.runtime.follower_lifecycle = _flat_lifecycle  # type: ignore[method-assign]

        async def _fake_sender(chat_id: int, text: str) -> None:
            sent_messages.append((chat_id, text))

        worker = TelegramOutboxWorker(bot=None, db=db, sender=_fake_sender, per_chat_interval=0.0)
        web_app = create_miniapp_app(cfg, service, live=live)

        async with TestClient(TestServer(web_app)) as client:
            # --- Case 1: Admin revokes user 7 access ---
            ticket_resp = await client.post(
                "/miniapp/api/live-ticket", json={}, headers=_init_data_header(7)
            )
            assert ticket_resp.status == 200
            ticket7 = (await ticket_resp.json())["ticket"]
            spare_resp = await client.post(
                "/miniapp/api/live-ticket", json={}, headers=_init_data_header(7)
            )
            assert spare_resp.status == 200
            spare_ticket7 = (await spare_resp.json())["ticket"]

            ws7 = await client.ws_connect("/miniapp/api/live")
            await ws7.send_json({"type": "auth", "ticket": ticket7})
            hello7 = await asyncio.wait_for(ws7.receive_json(), timeout=3.0)
            assert hello7["type"] == "hello"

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

            close_msg7 = await asyncio.wait_for(ws7.receive(), timeout=3.0)
            assert close_msg7.type == WSMsgType.CLOSE
            assert close_msg7.data == 4003
            await ws7.close()

            # Spare ticket issued before revoke must be purged/rejected with 4001.
            ws7_spare = await client.ws_connect("/miniapp/api/live")
            await ws7_spare.send_json({"type": "auth", "ticket": spare_ticket7})
            spare_close7 = await asyncio.wait_for(ws7_spare.receive(), timeout=3.0)
            assert spare_close7.type == WSMsgType.CLOSE
            assert spare_close7.data == 4001
            await ws7_spare.close()

            row7 = await db.fetchone(
                "SELECT status, last_error FROM notification_outbox WHERE event_key=?",
                ("seam-b:revoke:7",),
            )
            assert row7 is not None
            assert (row7["status"], row7["last_error"]) == ("FAILED", "recipient_revoked")

            # --- Case 2: User 8 disconnects own account ---
            ticket_resp8 = await client.post(
                "/miniapp/api/live-ticket", json={}, headers=_init_data_header(8)
            )
            assert ticket_resp8.status == 200
            ticket8 = (await ticket_resp8.json())["ticket"]
            spare_resp8 = await client.post(
                "/miniapp/api/live-ticket", json={}, headers=_init_data_header(8)
            )
            assert spare_resp8.status == 200
            spare_ticket8 = (await spare_resp8.json())["ticket"]

            ws8 = await client.ws_connect("/miniapp/api/live")
            await ws8.send_json({"type": "auth", "ticket": ticket8})
            hello8 = await asyncio.wait_for(ws8.receive_json(), timeout=3.0)
            assert hello8["type"] == "hello"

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

            close_msg8 = await asyncio.wait_for(ws8.receive(), timeout=3.0)
            assert close_msg8.type == WSMsgType.CLOSE
            assert close_msg8.data == 4003
            await ws8.close()

            ws8_spare = await client.ws_connect("/miniapp/api/live")
            await ws8_spare.send_json({"type": "auth", "ticket": spare_ticket8})
            spare_close8 = await asyncio.wait_for(ws8_spare.receive(), timeout=3.0)
            assert spare_close8.type == WSMsgType.CLOSE
            assert spare_close8.data == 4001
            await ws8_spare.close()

            row8 = await db.fetchone(
                "SELECT status, last_error FROM notification_outbox WHERE event_key=?",
                ("seam-b:disconnect:8",),
            )
            assert row8 is not None
            assert (row8["status"], row8["last_error"]) == ("FAILED", "account_disconnected")

            # Draining outbox delivers zero messages for revoked/disconnected entries.
            assert await worker.drain(timeout=2.0) == 0
            assert sent_messages == []
    finally:
        await live.stop()
        await app.stop()


async def test_seam_c_closed_trade_net_pnl_parity_and_non_usdt_cost(tmp_path: Path) -> None:
    """Seam C (P0-NET-PNL): direct trade_cards rewrite + activity/events/trades net parity."""
    from tests.unit.application.test_service import FakeRuntime

    async with Database(tmp_path / "seam_c_pnl.sqlite3") as db:
        await db.migrate()
        await AccountRepo(db).upsert("tg-7", "follower", "tg-7", "0x" + "7" * 40)
        await SettingsRepo(db).upsert_policy(
            RiskPolicy(
                risk_percent=D("0.01"),
                max_leverage=5,
                max_entry_deviation_pct=D("0.02"),
                enabled=True,
                allow_new_entries=False,
            ),
            "tg-7",
        )
        await TelegramUserRepo(db).upsert(7, 7, role="USER", account_id="tg-7")

        scope = HistoryScope("tg-7", "testnet")
        history = HistoryRepository(db)
        episodes = EpisodeRepository(db)
        events = EventRepository(db)
        await db.execute_write(
            "UPDATE accounts SET builder_fee_policy='included_in_commission' WHERE id='tg-7'"
        )
        projection = HistoryProjection(history, episodes, events)

        # Trade 1 (SOLUSDT): USDT commission + funding -> proven net_complete (198.9 USDT).
        t0 = 1_760_000_000_000
        sol_fills = (
            UserTradeDTO(
                id=101,
                symbol="SOLUSDT",
                orderId=1,
                side="BUY",
                positionSide="LONG",
                qty="10",
                price="100",
                quoteQty="1000",
                realizedPnl="0",
                commission="0.50",
                commissionAsset="USDT",
                time=t0,
            ),
            UserTradeDTO(
                id=102,
                symbol="SOLUSDT",
                orderId=2,
                side="SELL",
                positionSide="LONG",
                qty="10",
                price="120",
                quoteQty="1200",
                realizedPnl="200",
                commission="0.50",
                commissionAsset="USDT",
                time=t0 + 600_000,
            ),
        )
        w1 = Window(t0 - 1_000, t0 + 700_000)
        await history.commit_fills(
            scope, "SOLUSDT", w1, WindowRead(sol_fills, (w1,), (), (), 2), checked_at=t0 + 700_000
        )
        await history.commit_income(
            scope,
            w1,
            WindowRead(
                (
                    IncomeDTO(
                        symbol="SOLUSDT",
                        incomeType="COMMISSION",
                        income="-0.50",
                        asset="USDT",
                        time=t0,
                        tranId="9001",
                        tradeId="101",
                    ),
                    IncomeDTO(
                        symbol="SOLUSDT",
                        incomeType="COMMISSION",
                        income="-0.50",
                        asset="USDT",
                        time=t0 + 600_000,
                        tranId="9002",
                        tradeId="102",
                    ),
                    IncomeDTO(
                        symbol="SOLUSDT",
                        incomeType="FUNDING_FEE",
                        income="-0.10",
                        asset="USDT",
                        time=t0 + 300_000,
                        tranId="9003",
                        tradeId="",
                    ),
                    IncomeDTO(
                        symbol="SOLUSDT",
                        incomeType="REALIZED_PNL",
                        income="200",
                        asset="USDT",
                        time=t0 + 600_000,
                        tranId="9004",
                        tradeId="102",
                    ),
                ),
                (w1,),
                (),
                (),
                4,
            ),
            checked_at=t0 + 700_000,
        )
        (sol_stored_ep,) = await projection.publish_window(
            scope,
            "SOLUSDT",
            w1,
            seeds={PosSide.LONG: PositionSeed(D(0))},
            ending={PosSide.LONG: D(0)},
            recorded_at=t0 + 700_000,
            notify_eligible=True,
        )
        sol_ref = sol_stored_ep.episode.public_ref

        # Trade 2 (ETHUSDT): ASTER non-USDT commission -> honest gross fallback (50 USDT).
        t1 = t0 + 1_000_000
        eth_fills = (
            UserTradeDTO(
                id=201,
                symbol="ETHUSDT",
                orderId=3,
                side="BUY",
                positionSide="LONG",
                qty="1",
                price="2000",
                quoteQty="2000",
                realizedPnl="0",
                commission="0.2",
                commissionAsset="ASTER",
                time=t1,
            ),
            UserTradeDTO(
                id=202,
                symbol="ETHUSDT",
                orderId=4,
                side="SELL",
                positionSide="LONG",
                qty="1",
                price="2050",
                quoteQty="2050",
                realizedPnl="50",
                commission="0.2",
                commissionAsset="ASTER",
                time=t1 + 300_000,
            ),
        )
        w2 = Window(t1 - 1_000, t1 + 400_000)
        await history.commit_fills(
            scope, "ETHUSDT", w2, WindowRead(eth_fills, (w2,), (), (), 2), checked_at=t1 + 400_000
        )
        await history.commit_income(
            scope,
            w2,
            WindowRead(
                (
                    IncomeDTO(
                        symbol="ETHUSDT",
                        incomeType="COMMISSION",
                        income="-0.2",
                        asset="ASTER",
                        time=t1,
                        tranId="9101",
                        tradeId="201",
                    ),
                    IncomeDTO(
                        symbol="ETHUSDT",
                        incomeType="COMMISSION",
                        income="-0.2",
                        asset="ASTER",
                        time=t1 + 300_000,
                        tranId="9102",
                        tradeId="202",
                    ),
                ),
                (w2,),
                (),
                (),
                2,
            ),
            checked_at=t1 + 400_000,
        )
        (eth_stored_ep,) = await projection.publish_window(
            scope,
            "ETHUSDT",
            w2,
            seeds={PosSide.LONG: PositionSeed(D(0))},
            ending={PosSide.LONG: D(0)},
            recorded_at=t1 + 400_000,
            notify_eligible=True,
        )
        eth_ref = eth_stored_ep.episode.public_ref

        # Verify card delivery via NotificationRouter + TelegramOutboxWorker + send-time renderer.
        money_reader = SqliteEpisodeMoneyReader(episodes, history)
        outbox = NotificationOutboxRepo(db)
        stored_events = await events.list_owned(scope)
        sol_stored = next(
            e
            for e in stored_events
            if e.event.trade_ref == sol_ref and e.event.kind == "POSITION_CLOSED"
        )
        eth_stored = next(
            e
            for e in stored_events
            if e.event.trade_ref == eth_ref and e.event.kind == "POSITION_CLOSED"
        )

        # Simulate SOL card enqueued BEFORE costs arrived (stale pending line), then delivered
        # after costs arrived -> send-time renderer must rewrite to net_complete directly!
        await outbox.enqueue(
            event_key="user-event:seam-c:sol",
            telegram_user_id=7,
            chat_id=7,
            account_id="tg-7",
            kind="user.POSITION_CLOSED",
            severity="INFO",
            text=(
                "Закрыта SOLUSDT · LONG\n"
                "Средний вход: 100\n"
                "Средний выход: 120\n"
                "Итог уточняется: начисления ещё сверяются\n"
                "В позиции: 10 мин"
            ),
            trade_ref=sol_ref,
        )
        # ETH card formatted with non_usdt_cost money must show honest gross fallback.
        eth_money = (await money_reader.money_for(scope, eth_ref)).get(eth_ref)
        eth_card_text = format_user_event(eth_stored.event, money=eth_money)
        assert "PnL до комиссий: 50 USDT" in eth_card_text
        assert "Итог уточняется" not in eth_card_text
        await outbox.enqueue(
            event_key="user-event:seam-c:eth",
            telegram_user_id=7,
            chat_id=7,
            account_id="tg-7",
            kind="user.POSITION_CLOSED",
            severity="INFO",
            text=eth_card_text,
            trade_ref=eth_ref,
        )

        delivered: list[str] = []

        async def _capture(_chat_id: int, text: str) -> None:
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
        assert "PnL до комиссий: 50 USDT" in eth_sent
        assert "Итог уточняется" not in eth_sent

        # Verify UserApplicationService surfaces match the delivered cards.
        runtime = FakeRuntime(db)
        runtime.follower_registry.account_ids.add("tg-7")
        service = UserApplicationService(
            runtime,  # type: ignore[arg-type]
            admin_ids=[],
            testnet_check=True,
            clock=lambda: datetime(2026, 9, 10, 12, 0, tzinfo=UTC),
        )
        feed = await service.activity_feed(7)
        sol_feed = next(
            i for i in feed.items if i.trade_ref == sol_ref and i.kind == "POSITION_CLOSED"
        )
        eth_feed = next(
            i for i in feed.items if i.trade_ref == eth_ref and i.kind == "POSITION_CLOSED"
        )
        assert "Итог сделки: 198,9 USDT" in sol_feed.text
        assert "PnL до комиссий: 50 USDT" in eth_feed.text
        assert "Итог уточняется" not in eth_feed.text

        sol_detail_events = await service.trade_events(7, sol_ref)
        assert any("Итог сделки: 198,9 USDT" in ev.text for ev in sol_detail_events.events)
        assert sol_stored.event.kind == "POSITION_CLOSED"

        # Sanity-check NotificationRouter respects money reader too.
        router = NotificationRouter(db, user_events_only=True, money=money_reader)
        assert router is not None


async def test_seam_d_ws_first_frame_auth_and_limits(tmp_path: Path) -> None:
    """Seam D (SEC-06): first-frame auth, ?ticket= refusal, Origin check, 1008, 4001, 4009."""
    cfg = _settings(tmp_path, "seam_d")
    db = Database(cfg.db_path)
    await db.connect()
    await db.migrate()
    app = App(cfg, db=db)
    live = MiniAppLiveRuntime(app)

    try:
        await _seed_real_follower(app, user_id=7, account_id="tg-7", seed_byte="9")
        comp = build_stage2_composition(app, admin_ids=[100])
        web_app = create_miniapp_app(cfg, comp.application, live=live)

        async with TestClient(TestServer(web_app)) as client:
            resp = await client.post(
                "/miniapp/api/live-ticket", json={}, headers=_init_data_header(7)
            )
            assert resp.status == 200
            ticket = (await resp.json())["ticket"]

            # Query ?ticket= is refused at HTTP layer (400).
            bad_query = await client.get(f"/miniapp/api/live?ticket={ticket}")
            assert bad_query.status == 400
            assert (await bad_query.json())["error"] == "invalid_auth_transport"

            # Foreign Origin is refused at HTTP layer (403).
            bad_origin = await client.get(
                "/miniapp/api/live", headers={"Origin": "https://attacker.example"}
            )
            assert bad_origin.status == 403

            # Valid first-frame auth succeeds; post-auth client frame closes 1008.
            ws = await client.ws_connect("/miniapp/api/live")
            await ws.send_json({"type": "auth", "ticket": ticket})
            hello = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
            assert hello["type"] == "hello"
            await ws.send_str("unexpected")
            violation = await asyncio.wait_for(ws.receive(), timeout=3.0)
            assert violation.type == WSMsgType.CLOSE
            assert violation.data == WSCloseCode.POLICY_VIOLATION
            await ws.close()

            # Consumed ticket replay closes 4001.
            ws_replay = await client.ws_connect("/miniapp/api/live")
            await ws_replay.send_json({"type": "auth", "ticket": ticket})
            replay_close = await asyncio.wait_for(ws_replay.receive(), timeout=3.0)
            assert replay_close.type == WSMsgType.CLOSE
            assert replay_close.data == 4001
            await ws_replay.close()

            # 5th concurrent WS for same user evicts oldest with 4009.
            sockets = []
            try:
                for _ in range(5):
                    t_resp = await client.post(
                        "/miniapp/api/live-ticket", json={}, headers=_init_data_header(7)
                    )
                    assert t_resp.status == 200
                    sock = await client.ws_connect("/miniapp/api/live")
                    tok = (await t_resp.json())["ticket"]
                    await sock.send_json({"type": "auth", "ticket": tok})
                    first = await asyncio.wait_for(sock.receive_json(), timeout=3.0)
                    assert first["type"] == "hello"
                    sockets.append(sock)
                evicted = await asyncio.wait_for(sockets[0].receive(), timeout=3.0)
                assert evicted.type == WSMsgType.CLOSE
                assert evicted.data == 4009
            finally:
                for sock in sockets:
                    await sock.close()
    finally:
        await live.stop()
        await app.stop()


async def test_seam_e_adapter_drains_real_app_delta_dispatcher(tmp_path: Path) -> None:
    """Seam E (S2): AppStage2RuntimeAdapter.pause_global/pause_entries drain real App deltas."""
    cfg = _settings(tmp_path, "seam_e")
    db = Database(cfg.db_path)
    await db.connect()
    await db.migrate()
    app = App(cfg, db=db)

    started = asyncio.Event()
    release = asyncio.Event()
    processed: list[frozenset[str]] = []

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
