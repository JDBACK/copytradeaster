"""Unit tests for Re-Entry Prompt Telegram inline keyboard, outbox delivery, and callbacks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from aiogram import Bot

from copytradeaster.application.service import UserApplicationService
from copytradeaster.config import Settings
from copytradeaster.domain.models import RiskPolicy
from copytradeaster.notifications.models import NotificationEvent, NotificationSeverity
from copytradeaster.notifications.router import NotificationRouter
from copytradeaster.notifications.trade_cards import format_reentry_prompt
from copytradeaster.notifications.worker import (
    REENTRY_CONFIRM_BUTTON_TEXT,
    REENTRY_SKIP_BUTTON_TEXT,
    TelegramOutboxWorker,
    reentry_keyboard,
)
from copytradeaster.storage.database import Database
from copytradeaster.storage.repositories import (
    AccountRepo,
    CopyTradeRepo,
    ReentryPromptRepo,
    SettingsRepo,
    SyncBasisRepo,
    TelegramUserRepo,
)
from copytradeaster.telegram.routers.reentry import (
    ReentryAction,
    ReentryCallback,
    reentry_callback_bytes,
)
from copytradeaster.telegram.runtime import create_dispatcher
from tests.unit.telegram.test_runtime import StubSession


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        encryption_key="ab" * 32,
        telegram_bot_token="123456:dummy",
        telegram_admin_ids="[]",
    )


def _reentry_callback_update(
    update_id: int,
    *,
    user_id: int,
    chat_id: int,
    message_id: int,
    data: str,
) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"reentry-query-{update_id}",
            "from": {"id": user_id, "is_bot": False, "first_name": f"User{user_id}"},
            "message": {
                "message_id": message_id,
                "date": 0,
                "chat": {"id": chat_id, "type": "private"},
                "from": {"id": 999, "is_bot": True, "first_name": "Bot"},
                "text": "Запрос перезахода · BTCUSDT",
            },
            "chat_instance": f"ci-{user_id}",
            "data": data,
        },
    }


class _RuntimeForCallbacks:
    testnet = True
    ready = True

    def __init__(self, db: Database, master_state: Any | None = None) -> None:
        self.db = db
        self.reconciled: list[str] = []
        self.master_state = master_state

    async def reconcile_account(self, account_id: str) -> None:
        self.reconciled.append(account_id)

    async def current_master_state(self) -> Any | None:
        return self.master_state


async def _setup_callback_env(tmp_path, *, clock_box: list[datetime] | None = None):
    db = Database(tmp_path / "reentry_cb.sqlite3")
    await db.connect()
    await db.migrate()

    await AccountRepo(db).upsert(
        "copyc1", "follower", "copyc1", "0x1111111111111111111111111111111111111111"
    )
    await AccountRepo(db).upsert(
        "copyc2", "follower", "copyc2", "0x2222222222222222222222222222222222222222"
    )
    await TelegramUserRepo(db).upsert(101, 101, account_id="copyc1")
    await TelegramUserRepo(db).upsert(202, 202, account_id="copyc2")
    settings_repo = SettingsRepo(db)
    await settings_repo.upsert_policy(RiskPolicy(D("0.01"), 50, D("0.05")), "copyc1")
    await settings_repo.upsert_policy(RiskPolicy(D("0.01"), 50, D("0.05")), "copyc2")

    trades = CopyTradeRepo(db)
    trade_id = await trades.open_trade("BTCUSDT", "LONG", None, direction=1)
    basis = SyncBasisRepo(db)
    await basis.observe_episode_qty("copyc1", "BTCUSDT", "LONG", trade_id, D("0.125"), None)
    await basis.mark_own_protective_filled(
        "copyc1", "BTCUSDT", "LONG", trade_id, cause="SL", evidence="ct-stop-1"
    )
    await basis.observe_episode_qty("copyc1", "BTCUSDT", "LONG", trade_id, D("0"), None)

    now_box = clock_box if clock_box is not None else [datetime(2026, 11, 27, 12, 0, tzinfo=UTC)]
    prompts = ReentryPromptRepo(db)
    prompt, created = await prompts.create_if_absent(
        account_id="copyc1",
        symbol="BTCUSDT",
        pos_side="LONG",
        trade_id=trade_id,
        generation=0,
        cause="SL",
        ttl_seconds=600,
        leader_entry="100000",
        leader_sl="98500",
        leader_tp="105000",
        deposit_share="0.25",
        now=now_box[0],
    )
    assert created is True

    runtime = _RuntimeForCallbacks(db)
    app_service = UserApplicationService(
        runtime,  # type: ignore[arg-type]
        clock=lambda: now_box[0],
    )
    api = StubSession()
    bot = Bot("123456:dummy", session=api)
    dispatcher = create_dispatcher(_settings(), app_service)
    return db, trades, basis, prompts, prompt, runtime, app_service, bot, dispatcher, api, now_box


def test_reentry_keyboard_rendering_and_callback_byte_budget():
    token = "AbCdEf012345_-Xy"  # 16 ASCII bytes (matching secrets.token_urlsafe(12))
    markup = reentry_keyboard(token)
    assert markup is not None
    assert len(markup.inline_keyboard) == 1
    confirm_btn, skip_btn = markup.inline_keyboard[0]
    assert confirm_btn.text == REENTRY_CONFIRM_BUTTON_TEXT == "🔄 Перезайти обратно"
    assert skip_btn.text == REENTRY_SKIP_BUTTON_TEXT == "⏭ Пропустить"
    assert confirm_btn.callback_data == f"reentry:confirm:{token}"
    assert skip_btn.callback_data == f"reentry:skip:{token}"
    assert len(confirm_btn.callback_data.encode("utf-8")) <= 64
    assert len(skip_btn.callback_data.encode("utf-8")) <= 64

    # Round-trip through aiogram CallbackData matches exact wire contract.
    parsed_confirm = ReentryCallback.unpack(confirm_btn.callback_data)
    assert parsed_confirm.action is ReentryAction.CONFIRM
    assert parsed_confirm.token == token
    assert reentry_callback_bytes(parsed_confirm) <= 64

    parsed_skip = ReentryCallback.unpack(skip_btn.callback_data)
    assert parsed_skip.action is ReentryAction.SKIP
    assert parsed_skip.token == token
    assert reentry_callback_bytes(parsed_skip) <= 64

    # Fail-closed on invalid/oversized/separator-bearing tokens.
    assert reentry_keyboard(None) is None
    assert reentry_keyboard("") is None
    assert reentry_keyboard("bad:colon") is None
    assert reentry_keyboard("has space") is None
    assert reentry_keyboard("кириллица") is None
    assert reentry_keyboard("x" * 50) is None


async def test_outbox_worker_sends_reentry_prompt_with_inline_keyboard(tmp_path):
    db = Database(tmp_path / "worker_reentry.sqlite3")
    await db.connect()
    await db.migrate()
    try:
        await AccountRepo(db).upsert(
            "copyc1", "follower", "copyc1", "0x1111111111111111111111111111111111111111"
        )
        await TelegramUserRepo(db).upsert(101, 101, account_id="copyc1")
        prompts = ReentryPromptRepo(db)
        prompt, _ = await prompts.create_if_absent(
            account_id="copyc1",
            symbol="BTCUSDT",
            pos_side="LONG",
            trade_id=42,
            generation=0,
            cause="SL",
            leader_entry="100000",
            leader_sl="98500",
            deposit_share="0.25",
        )

        text = format_reentry_prompt(
            symbol="BTCUSDT",
            pos_side="LONG",
            cause="SL",
            leader_entry="100000",
            leader_sl="98500",
            leader_tp="105000",
            deposit_share="0.25",
        )
        router = NotificationRouter(db, console=lambda _event: _noop())
        await router.emit(
            NotificationEvent(
                event_key="reentry:copyc1:BTCUSDT:LONG:42:g0",
                account_id="copyc1",
                kind="REENTRY_PROMPT",
                severity=NotificationSeverity.WARN,
                text=text,
                trade_ref=prompt.token,
                action="reentry_prompt",
            )
        )

        sent: list[dict[str, Any]] = []

        class _MarkupBot:
            async def send_message(self, *, chat_id, text, parse_mode=None, reply_markup=None):
                sent.append(
                    {
                        "chat_id": chat_id,
                        "text": text,
                        "parse_mode": parse_mode,
                        "reply_markup": reply_markup,
                    }
                )
                return {"chat_id": chat_id}

        # Works even when Mini App trade_links_enabled=False!
        worker = TelegramOutboxWorker(
            bot=_MarkupBot(),
            db=db,
            per_chat_interval=0,
            trade_links_enabled=False,
        )
        assert await worker.process_once() is True
        assert len(sent) == 1
        assert sent[0]["chat_id"] == 101
        assert sent[0]["parse_mode"] is None
        markup = sent[0]["reply_markup"]
        assert markup is not None
        buttons = markup.inline_keyboard[0]
        assert [b.text for b in buttons] == ["🔄 Перезайти обратно", "⏭ Пропустить"]
        assert buttons[0].callback_data == f"reentry:confirm:{prompt.token}"
        assert buttons[1].callback_data == f"reentry:skip:{prompt.token}"
    finally:
        await db.close()


async def _noop() -> None:
    return None


@pytest.mark.asyncio
async def test_callback_confirm_routes_reconciles_and_rejects_replay(tmp_path):
    (
        db,
        _trades,
        basis,
        prompts,
        prompt,
        runtime,
        _svc,
        bot,
        dispatcher,
        api,
        _now,
    ) = await _setup_callback_env(tmp_path)
    try:
        data = ReentryCallback(action=ReentryAction.CONFIRM, token=prompt.token).pack()
        await dispatcher.feed_raw_update(
            bot,
            _reentry_callback_update(1, user_id=101, chat_id=101, message_id=501, data=data),
        )

        assert runtime.reconciled == ["copyc1"]
        assert not await basis.is_own_protective_filled(
            "copyc1", "BTCUSDT", "LONG", prompt.trade_id
        )
        updated = await prompts.get(prompt.token)
        assert updated is not None and updated.status == "CONFIRMED"

        edits = [c for c in api.calls if type(c).__name__ == "EditMessageText"]
        assert len(edits) == 1
        assert "Перезаход подтверждён" in edits[0].text
        assert "BTCUSDT" in edits[0].text
        assert edits[0].reply_markup is None

        # Replay of the exact same callback must NOT reconcile again.
        await dispatcher.feed_raw_update(
            bot,
            _reentry_callback_update(2, user_id=101, chat_id=101, message_id=501, data=data),
        )
        assert runtime.reconciled == ["copyc1"]
        edits = [c for c in api.calls if type(c).__name__ == "EditMessageText"]
        assert len(edits) == 2
        assert "устарел или уже использован" in edits[-1].text
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_callback_skip_keeps_latch_intact_and_edits_message(tmp_path):
    (
        db,
        _trades,
        basis,
        prompts,
        prompt,
        runtime,
        _svc,
        bot,
        dispatcher,
        api,
        _now,
    ) = await _setup_callback_env(tmp_path)
    try:
        data = ReentryCallback(action=ReentryAction.SKIP, token=prompt.token).pack()
        await dispatcher.feed_raw_update(
            bot,
            _reentry_callback_update(1, user_id=101, chat_id=101, message_id=502, data=data),
        )

        assert runtime.reconciled == []
        assert await basis.is_own_protective_filled("copyc1", "BTCUSDT", "LONG", prompt.trade_id)
        updated = await prompts.get(prompt.token)
        assert updated is not None and updated.status == "SKIPPED"

        edits = [c for c in api.calls if type(c).__name__ == "EditMessageText"]
        assert len(edits) == 1
        assert "Перезаход пропущен" in edits[0].text
        assert edits[0].reply_markup is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_callback_rejects_wrong_user_without_burning_owners_token(tmp_path):
    (
        db,
        _trades,
        basis,
        prompts,
        prompt,
        runtime,
        _svc,
        bot,
        dispatcher,
        api,
        _now,
    ) = await _setup_callback_env(tmp_path)
    try:
        data = ReentryCallback(action=ReentryAction.CONFIRM, token=prompt.token).pack()
        # User 202 tries to confirm User 101's token!
        await dispatcher.feed_raw_update(
            bot,
            _reentry_callback_update(1, user_id=202, chat_id=202, message_id=601, data=data),
        )

        assert runtime.reconciled == []
        assert await basis.is_own_protective_filled("copyc1", "BTCUSDT", "LONG", prompt.trade_id)
        still_pending = await prompts.get(prompt.token)
        assert still_pending is not None and still_pending.status == "PENDING"
        edits = [c for c in api.calls if type(c).__name__ == "EditMessageText"]
        assert len(edits) == 1
        assert "Нет прав" in edits[0].text

        # Real owner (user 101) can still confirm cleanly afterward!
        await dispatcher.feed_raw_update(
            bot,
            _reentry_callback_update(2, user_id=101, chat_id=101, message_id=501, data=data),
        )
        assert runtime.reconciled == ["copyc1"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_callback_rejects_expired_token_and_stale_episode(tmp_path):
    now_box = [datetime(2026, 11, 27, 12, 0, tzinfo=UTC)]
    (
        db,
        trades,
        _basis,
        prompts,
        prompt,
        runtime,
        _svc,
        bot,
        dispatcher,
        api,
        _now,
    ) = await _setup_callback_env(tmp_path, clock_box=now_box)
    try:
        # Advance clock past 600s TTL.
        now_box[0] = now_box[0] + timedelta(seconds=601)
        data = ReentryCallback(action=ReentryAction.CONFIRM, token=prompt.token).pack()
        await dispatcher.feed_raw_update(
            bot,
            _reentry_callback_update(1, user_id=101, chat_id=101, message_id=503, data=data),
        )

        assert runtime.reconciled == []
        expired = await prompts.get(prompt.token)
        assert expired is not None and expired.status == "EXPIRED"
        edits = [c for c in api.calls if type(c).__name__ == "EditMessageText"]
        assert len(edits) == 1
        assert "устарел" in edits[0].text

        # Open a second episode with a fresh unexpired prompt, then close it -> stale rejection.
        await trades.close_trade(prompt.trade_id)
        trade_id_2 = await trades.open_trade("BTCUSDT", "LONG", None, direction=1)
        await _basis.observe_episode_qty("copyc1", "BTCUSDT", "LONG", trade_id_2, D("0.125"), None)
        await _basis.mark_own_protective_filled(
            "copyc1", "BTCUSDT", "LONG", trade_id_2, cause="LIQUIDATION", evidence="autoclose-9"
        )
        await _basis.observe_episode_qty("copyc1", "BTCUSDT", "LONG", trade_id_2, D("0"), None)

        now_box[0] = datetime(2026, 11, 27, 12, 15, tzinfo=UTC)
        prompt2, created = await prompts.create_if_absent(
            account_id="copyc1",
            symbol="BTCUSDT",
            pos_side="LONG",
            trade_id=trade_id_2,
            generation=0,
            cause="LIQUIDATION",
            ttl_seconds=600,
            now=now_box[0],
        )
        assert created is True
        await trades.close_trade(trade_id_2)

        data2 = ReentryCallback(action=ReentryAction.CONFIRM, token=prompt2.token).pack()
        await dispatcher.feed_raw_update(
            bot,
            _reentry_callback_update(2, user_id=101, chat_id=101, message_id=504, data=data2),
        )
        assert runtime.reconciled == []
        edits = [c for c in api.calls if type(c).__name__ == "EditMessageText"]
        assert len(edits) == 2
        assert "уже закрыта" in edits[-1].text
    finally:
        await db.close()


async def test_reentry_command_lists_blocked_episodes_mints_fresh_token_and_confirms(tmp_path):
    """On-demand `/reentry` shows empty notice or mints a fresh token and confirms via button."""
    from copytradeaster.domain.models import (
        PositionKey,
        PositionState,
        PosSide,
        ProtectiveOrder,
        Side,
    )
    from copytradeaster.master.projector import MasterState

    now_box = [datetime(2026, 11, 27, 12, 0, tzinfo=UTC)]
    (
        db,
        _trades,
        _basis,
        prompts,
        prompt,
        runtime,
        _app_service,
        bot,
        dispatcher,
        api,
        _now,
    ) = await _setup_callback_env(tmp_path, clock_box=now_box)
    try:
        # 1. With no live master positions -> clean empty notice.
        cmd_update_empty = {
            "update_id": 10,
            "message": {
                "message_id": 600,
                "date": 0,
                "chat": {"id": 101, "type": "private"},
                "from": {"id": 101, "is_bot": False, "first_name": "User101"},
                "text": "/reentry",
                "entities": [{"offset": 0, "length": 8, "type": "bot_command"}],
            },
        }
        await dispatcher.feed_raw_update(bot, cmd_update_empty)
        sent = [c for c in api.calls if type(c).__name__ == "SendMessage"]
        assert len(sent) == 1
        assert "Нет заблокированных позиций" in sent[0].text

        # 2. Expire initial prompt, attach active leader BTCUSDT LONG with updated SL 97,500.
        now_box[0] = now_box[0] + timedelta(minutes=20)
        key = PositionKey("BTCUSDT", PosSide.LONG)
        runtime.master_state = MasterState(
            available_usdt=D("7500"),
            equity_usdt=D("10000"),
            positions={
                key: PositionState(
                    key=key,
                    qty=D("1.0"),
                    entry_price=D("100000"),
                    leverage=50,
                    mark_price=D("99500"),
                    liquidation_price=D("0"),
                    stop=ProtectiveOrder(
                        order_id=1,
                        client_order_id="sl1",
                        type="STOP_MARKET",
                        side=Side.SELL,
                        stop_price=D("97500"),
                        reduce_only=True,
                        close_position=True,
                        working_type="MARK_PRICE",
                    ),
                    take_profit=ProtectiveOrder(
                        order_id=2,
                        client_order_id="tp1",
                        type="TAKE_PROFIT_MARKET",
                        side=Side.SELL,
                        stop_price=D("106000"),
                        reduce_only=True,
                        close_position=True,
                        working_type="MARK_PRICE",
                    ),
                    margin_type="ISOLATED",
                    deposit_share=D("0.30"),
                )
            },
        )

        cmd_update = {
            "update_id": 11,
            "message": {
                "message_id": 601,
                "date": 0,
                "chat": {"id": 101, "type": "private"},
                "from": {"id": 101, "is_bot": False, "first_name": "User101"},
                "text": "/reentry",
                "entities": [{"offset": 0, "length": 8, "type": "bot_command"}],
            },
        }
        await dispatcher.feed_raw_update(bot, cmd_update)
        sent = [c for c in api.calls if type(c).__name__ == "SendMessage"]
        assert len(sent) == 2
        card = sent[-1]
        assert "Запрос перезахода" in card.text
        assert "97 500" in card.text or "97500" in card.text
        markup = card.reply_markup
        assert markup is not None
        confirm_cb = markup.inline_keyboard[0][0].callback_data
        assert confirm_cb.startswith("reentry:confirm:")
        fresh_token = confirm_cb.split(":")[-1]
        assert fresh_token != prompt.token

        # 3. Clicking the freshly minted button confirms and triggers reconcile!
        await dispatcher.feed_raw_update(
            bot,
            _reentry_callback_update(12, user_id=101, chat_id=101, message_id=602, data=confirm_cb),
        )
        assert runtime.reconciled == ["copyc1"]
        fresh_rec = await prompts.get(fresh_token)
        assert fresh_rec is not None and fresh_rec.status == "CONFIRMED"
    finally:
        await db.close()
