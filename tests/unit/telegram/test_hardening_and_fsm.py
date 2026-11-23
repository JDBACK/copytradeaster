"""Regression tests for Telegram FSM cleanup (P0), SEC-07/13/14, presets, layouts, and menu sync."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from aiogram import Bot
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import MenuButtonCommands, MenuButtonWebApp

from copytradeaster.application.models import (
    AccessRequestDTO,
    AccessRequestStatus,
    AdminAccessRequestPage,
    AdminDashboardDTO,
    AdminFollowerItem,
    AdminFollowerPage,
    Confirmation,
    ConfirmationAction,
    CopyState,
    DashboardDTO,
    RiskDTO,
)
from copytradeaster.config import Settings
from copytradeaster.telegram.access import (
    AdminAlertThrottler,
    CaptchaChallengeStore,
    GuestAccessAction,
    GuestAccessCallback,
)
from copytradeaster.telegram.confirmations import SingleUseConfirmationStore
from copytradeaster.telegram.flow import AdminUserFlow, OnboardingFlow, RiskFlow
from copytradeaster.telegram.menu import (
    MenuAction,
    MenuCallback,
    MenuSession,
    MenuSessionStore,
    Screen,
    render_account,
    render_admin,
    render_admin_access_requests,
    render_admin_followers,
    render_dashboard,
    render_risk,
)
from copytradeaster.telegram.runtime import (
    TelegramRuntime,
    create_dispatcher,
    install_admin_webapp_buttons,
)
from tests.unit.telegram.test_runtime import (
    AdminApplication,
    FakeApplication,
    StubSession,
    callback_update,
    make_runtime,
    message_update,
    packed_callback,
)


def _mainnet_settings(**overrides: Any) -> Settings:
    return Settings(
        _env_file=None,
        encryption_key="ab" * 32,
        telegram_bot_token="123456:dummy",
        rest_base_url="https://fapi.asterdex.com",
        ws_user_base="wss://fstream.asterdex.com/ws",
        trading_chain_id=1666,
        allow_mainnet=True,
        **overrides,
    )


# --- P0-TG-FSM: FSM state cleared on Cancel/HOME/BACK/menu/help/navigation ---


@pytest.mark.asyncio
async def test_p0_fsm_cleared_on_home_cancel_menu_help_and_navigation() -> None:
    app = FakeApplication()
    bot, dispatcher, api = await make_runtime(application=app)
    key = StorageKey(bot_id=bot.id, chat_id=42, user_id=7)

    # 1. Start onboarding -> click inline Отмена (HOME) -> FSM must be cleared
    await dispatcher.feed_raw_update(bot, message_update(1, 1, "/start"))
    await dispatcher.feed_raw_update(
        bot, callback_update(2, 101, packed_callback(MenuAction.CONNECT, revision=0))
    )
    await dispatcher.feed_raw_update(
        bot, callback_update(3, 101, packed_callback(MenuAction.CONSENT, revision=1))
    )
    assert await dispatcher.storage.get_state(key) == OnboardingFlow.user_address.state

    anchor_id = api.next_message_id
    await dispatcher.feed_raw_update(
        bot, callback_update(4, anchor_id, packed_callback(MenuAction.HOME, revision=2))
    )
    assert await dispatcher.storage.get_state(key) is None
    assert await dispatcher.storage.get_data(key) == {}

    # Subsequent chat text must NOT be intercepted by OnboardingFlow
    await dispatcher.feed_raw_update(bot, message_update(5, 50, "ordinary text"))
    assert app.connected == []
    assert any("Используйте /menu" in (getattr(c, "text", None) or "") for c in api.calls)

    # 2. /menu and /help clear RiskFlow and AdminUserFlow
    for idx, (st, cmd) in enumerate(
        [(RiskFlow.value, "/menu"), (AdminUserFlow.telegram_user_id, "/help")], start=10
    ):
        await dispatcher.storage.set_state(key, st)
        await dispatcher.storage.set_data(key, {"risk_field": "risk"})
        await dispatcher.feed_raw_update(bot, message_update(idx, idx, cmd))
        assert await dispatcher.storage.get_state(key) is None
        assert await dispatcher.storage.get_data(key) == {}


@pytest.mark.asyncio
async def test_p0_fsm_deletes_early_secret_and_handles_expired_consent() -> None:
    app = FakeApplication()
    bot, dispatcher, api = await make_runtime(application=app)
    key = StorageKey(bot_id=bot.id, chat_id=42, user_id=7)

    await dispatcher.feed_raw_update(bot, message_update(1, 1, "/start"))
    await dispatcher.feed_raw_update(
        bot, callback_update(2, 101, packed_callback(MenuAction.CONNECT, revision=0))
    )
    assert await dispatcher.storage.get_state(key) == OnboardingFlow.consent.state

    # Accidental secret paste during consent is deleted best-effort
    await dispatcher.feed_raw_update(bot, message_update(3, 77, "0xaccidental-secret"))
    assert any(type(c).__name__ == "DeleteMessage" and c.message_id == 77 for c in api.calls)

    # Accidental message during checking is also deleted best-effort
    await dispatcher.storage.set_state(key, OnboardingFlow.checking)
    await dispatcher.feed_raw_update(bot, message_update(4, 78, "0xanother-secret"))
    assert any(type(c).__name__ == "DeleteMessage" and c.message_id == 78 for c in api.calls)

    # Expired CONSENT shows render_onboarding_expired instead of silent dashboard
    await dispatcher.storage.set_state(key, OnboardingFlow.consent)
    await dispatcher.storage.set_data(
        key,
        {"started_at": time.time() - 3600, "onboarding_mode": "replace"},
    )
    menu = dispatcher.workflow_data["menu"]
    session = await menu.sessions.get(7, 42, 101)
    assert session is not None
    await dispatcher.feed_raw_update(
        bot,
        callback_update(5, 101, packed_callback(MenuAction.CONSENT, revision=session.revision)),
    )
    assert await dispatcher.storage.get_state(key) is None
    last_edit = [c for c in api.calls if type(c).__name__ == "EditMessageText"][-1]
    assert "Сессия подключения истекла" in last_edit.text


@pytest.mark.asyncio
async def test_p0_unexpected_exception_in_private_key_updates_card_instead_of_hanging() -> None:
    class CrashingApp(FakeApplication):
        async def connect_direct(self, user_id, credentials):
            del user_id, credentials
            raise RuntimeError("unexpected transport crash")

    bot, dispatcher, api = await make_runtime(application=CrashingApp())
    key = StorageKey(bot_id=bot.id, chat_id=42, user_id=7)
    await dispatcher.feed_raw_update(bot, message_update(1, 1, "/start"))
    await dispatcher.feed_raw_update(
        bot, callback_update(2, 101, packed_callback(MenuAction.CONNECT, revision=0))
    )
    await dispatcher.feed_raw_update(
        bot, callback_update(3, 101, packed_callback(MenuAction.CONSENT, revision=1))
    )
    await dispatcher.feed_raw_update(bot, message_update(4, 10, "0xuser"))
    await dispatcher.feed_raw_update(bot, message_update(5, 11, "0xsigner"))
    await dispatcher.feed_raw_update(bot, message_update(6, 12, "0xprivkey"))

    assert await dispatcher.storage.get_state(key) is None
    last_text = api.messages[api.next_message_id]
    assert "Подключение не выполнено" in last_text
    assert "unexpected transport crash" not in last_text


# --- SEC-13: hide & block direct onboarding on mainnet -----------------------


@pytest.mark.asyncio
async def test_sec13_direct_onboarding_hidden_and_blocked_on_mainnet() -> None:
    dash = render_dashboard(
        DashboardDTO(copy_state=CopyState.EMPTY), direct_onboarding_enabled=False
    )
    actions = {
        MenuCallback.unpack(btn.callback_data).action
        for row in dash.markup.inline_keyboard
        for btn in row
        if btn.callback_data
    }
    assert MenuAction.CONNECT not in actions
    assert "Mini App" in dash.text

    acct = render_account(
        DashboardDTO(copy_state=CopyState.ACTIVE, account_id="tg-7"),
        direct_onboarding_enabled=False,
    )
    acct_actions = {
        MenuCallback.unpack(btn.callback_data).action
        for row in acct.markup.inline_keyboard
        for btn in row
        if btn.callback_data
    }
    assert MenuAction.REPLACE not in acct_actions
    assert MenuAction.DISCONNECT in acct_actions

    # Forged CONNECT callback on mainnet is rejected without entering OnboardingFlow
    app = FakeApplication()
    bot, dispatcher, api = await make_runtime(application=app, settings_obj=_mainnet_settings())
    key = StorageKey(bot_id=bot.id, chat_id=42, user_id=7)
    await dispatcher.feed_raw_update(bot, message_update(1, 1, "/start"))
    await dispatcher.feed_raw_update(
        bot, callback_update(2, 101, packed_callback(MenuAction.CONNECT, revision=0))
    )
    assert await dispatcher.storage.get_state(key) is None
    last_edit = [c for c in api.calls if type(c).__name__ == "EditMessageText"][-1]
    assert "Mini App" in last_edit.text


# --- SEC-07: bounded MenuSessionStore, ConfirmationStore, CaptchaStore -------


@pytest.mark.asyncio
async def test_sec07_bounded_stores_prune_and_clean_locks() -> None:
    # MenuSessionStore LRU + lock cleanup
    now = [datetime(2026, 10, 1, 12, 0, tzinfo=UTC)]
    sessions = MenuSessionStore(max_entries=2, ttl_seconds=60.0, clock=lambda: now[0])
    for msg_id in (1, 2, 3):
        await sessions.remember(MenuSession(1, 1, msg_id, Screen.HOME, msg_id, now[0]))
    assert len(sessions._sessions) == 2
    assert await sessions.get(1, 1, 1) is None
    await sessions.invalidate(1, 1, 2)
    assert (1, 1, 2) not in sessions._locks
    now[0] += timedelta(seconds=120)
    assert await sessions.get(1, 1, 3) is None
    assert sessions._locks == {}

    # SingleUseConfirmationStore auto-purge + per-user & global caps
    conf_store = SingleUseConfirmationStore(ttl_seconds=60.0, max_per_user=2, max_total=3)
    expired = Confirmation(
        token="exp",
        action=ConfirmationAction.RESUME,
        account_id="acct-1",
        expires_at=datetime.now(UTC) - timedelta(seconds=5),
    )
    await conf_store.put(expired, user_id=1)
    await conf_store.put(
        Confirmation(token="u1-a", action=ConfirmationAction.RESUME, account_id="acct-1"),
        user_id=1,
    )
    assert "exp" not in conf_store._items
    await conf_store.put(
        Confirmation(token="u1-b", action=ConfirmationAction.RESUME, account_id="acct-1"),
        user_id=1,
    )
    await conf_store.put(
        Confirmation(token="u1-c", action=ConfirmationAction.RESUME, account_id="acct-1"),
        user_id=1,
    )
    assert "u1-a" not in conf_store._items
    assert len(conf_store._items) == 2

    # CaptchaChallengeStore prunes & caps
    clock = [100.0]
    captcha = CaptchaChallengeStore(ttl_seconds=10.0, max_entries=2, monotonic=lambda: clock[0])
    await captcha.begin(1, 1)
    await captcha.begin(2, 2)
    await captcha.begin(3, 3)
    assert len(captcha._records) == 2
    assert 1 not in captcha._records
    clock[0] += 20.0
    await captcha.begin(4, 4)
    assert list(captcha._records) == [4]


# --- SEC-14: admin DM burst throttling ---------------------------------------


def test_sec14_admin_alert_throttler_caps_direct_dms_to_digest_then_suppress() -> None:
    clock = [100.0]
    throttler = AdminAlertThrottler(window_seconds=300.0, max_direct=3, monotonic=lambda: clock[0])
    assert throttler.decide() == "direct"
    assert throttler.decide() == "direct"
    assert throttler.decide() == "direct"
    assert throttler.decide() == "digest"
    assert throttler.decide() == "suppress"
    assert throttler.decide() == "suppress"
    clock[0] += 301.0
    assert throttler.decide() == "direct"


@pytest.mark.asyncio
async def test_sec14_access_router_throttles_admin_dm_burst() -> None:
    class BurstAccessApp(FakeApplication):
        def __init__(self) -> None:
            super().__init__(allowed=False)
            self.seq = 0

        async def access_request(self, user_id: int) -> AccessRequestDTO | None:
            return None

        async def submit_access_request(
            self, user_id: int, chat_id: int, *, username: str | None, display_name: str | None
        ) -> AccessRequestDTO:
            self.seq += 1
            return AccessRequestDTO(
                request_id=self.seq,
                user_id=user_id,
                chat_id=chat_id,
                status=AccessRequestStatus.PENDING,
                username=username,
                display_name=display_name,
                requested_at=datetime.now(UTC),
                created=True,
            )

    app = BurstAccessApp()
    cfg = Settings(
        _env_file=None,
        encryption_key="ab" * 32,
        telegram_bot_token="123456:dummy",
        telegram_admin_ids=[999],
    )
    bot, dispatcher, api = await make_runtime(application=app, settings_obj=cfg)
    captcha: CaptchaChallengeStore = dispatcher.workflow_data["access_captcha"]

    for uid in range(1, 6):
        challenge = await captcha.begin(uid, uid)
        left, right = (int(x.strip()) for x in challenge.prompt.removesuffix("= ?").split("+"))
        cb = GuestAccessCallback(
            action=GuestAccessAction.ANSWER, token=challenge.token, choice=left + right
        ).pack()
        update = {
            "update_id": 100 + uid,
            "callback_query": {
                "id": f"q-{uid}",
                "from": {"id": uid, "is_bot": False, "first_name": f"U{uid}"},
                "message": {
                    "message_id": 50 + uid,
                    "date": 0,
                    "chat": {"id": uid, "type": "private"},
                    "from": {"id": 1, "is_bot": True, "first_name": "Bot"},
                    "text": "captcha",
                },
                "chat_instance": "ci",
                "data": cb,
            },
        }
        await dispatcher.feed_raw_update(bot, update)

    admin_dms = [c for c in api.calls if type(c).__name__ == "SendMessage" and c.chat_id == 999]
    # 3 direct cards + 1 digest = 4 DMs (5th suppressed)
    assert len(admin_dms) == 4
    assert sum("Новая заявка на доступ" in dm.text for dm in admin_dms) == 3
    assert sum("несколько новых заявок" in dm.text for dm in admin_dms) == 1


# --- P1-NOTIF-DB & P2 menu/runtime fixes -------------------------------------


@pytest.mark.asyncio
async def test_runtime_respects_miniapp_enabled_false_for_default_and_admin_menu_buttons() -> None:
    cfg_disabled = Settings(
        _env_file=None,
        encryption_key="ab" * 32,
        telegram_bot_token="123456:dummy",
        telegram_admin_ids=[555],
        miniapp_enabled=False,
        miniapp_public_url="https://mini.example.com",
    )
    api = StubSession()
    bot = Bot("123456:dummy", session=api)
    dispatcher = create_dispatcher(cfg_disabled, FakeApplication())
    runtime = TelegramRuntime(
        settings=cfg_disabled,
        bot=bot,
        dispatcher=dispatcher,
        tracker=dispatcher.workflow_data["task_tracker"],
    )
    await runtime.startup()

    menu_calls = [c for c in api.calls if type(c).__name__ == "SetChatMenuButton"]
    assert len(menu_calls) == 2
    assert all(isinstance(c.menu_button, MenuButtonCommands) for c in menu_calls)

    # When enabled=True, admin override receives MenuButtonWebApp
    cfg_enabled = cfg_disabled.model_copy(update={"miniapp_enabled": True})
    api2 = StubSession()
    bot2 = Bot("123456:dummy", session=api2)
    await install_admin_webapp_buttons(bot2, cfg_enabled)
    admin_calls = [c for c in api2.calls if type(c).__name__ == "SetChatMenuButton"]
    assert len(admin_calls) == 1
    assert isinstance(admin_calls[0].menu_button, MenuButtonWebApp)


def test_menu_layouts_dynamic_risk_presets_emergency_isolation_and_utc_labels() -> None:
    # 1. render_risk uses dto.presets (all 4 default presets: 1%, 2%, 3%, 5%)
    risk_view = render_risk(RiskDTO(risk_percent=Decimal("0.01")))
    preset_texts = [
        btn.text
        for row in risk_view.markup.inline_keyboard
        for btn in row
        if btn.text.startswith("Быстрый риск:")
    ]
    assert preset_texts == [
        "Быстрый риск: 1%",
        "Быстрый риск: 2%",
        "Быстрый риск: 3%",
        "Быстрый риск: 5%",
    ]

    # 2. render_admin isolates 🚨 Глобально закрыть позиции on its own 1-button row
    admin_view = render_admin(AdminDashboardDTO())
    emergency_rows = [
        row
        for row in admin_view.markup.inline_keyboard
        if any("Глобально закрыть" in btn.text for btn in row)
    ]
    assert len(emergency_rows) == 1
    assert len(emergency_rows[0]) == 1

    # 3. render_admin_followers puts every follower on its own row + pagination on one row
    followers_view = render_admin_followers(
        AdminFollowerPage(
            items=(
                AdminFollowerItem("a1", 1, "0x1…1", CopyState.ACTIVE, Decimal("0.01")),
                AdminFollowerItem("a2", 2, "0x2…2", CopyState.PAUSED, Decimal("0.02")),
                AdminFollowerItem("a3", 3, "0x3…3", CopyState.ACTIVE, Decimal("0.03")),
            ),
            page=1,
            has_previous=True,
            has_next=True,
        )
    )
    row_lengths = [len(row) for row in followers_view.markup.inline_keyboard]
    assert row_lengths == [1, 1, 1, 2, 2]

    # 4. render_admin_access_requests keeps both Prev & Next on one row
    reqs_view = render_admin_access_requests(
        AdminAccessRequestPage(
            items=(
                AccessRequestDTO(
                    1,
                    10,
                    10,
                    AccessRequestStatus.PENDING,
                    "u1",
                    "U1",
                    datetime(2026, 9, 1, 9, 30, tzinfo=UTC),
                ),
            ),
            page=1,
            has_previous=True,
            has_next=True,
        )
    )
    assert [len(row) for row in reqs_view.markup.inline_keyboard] == [2, 2, 2]
    assert "09:30 UTC" in reqs_view.text

    # 5. UTC label on dashboard
    dash_view = render_dashboard(
        DashboardDTO(
            copy_state=CopyState.ACTIVE,
            updated_at=datetime(2026, 9, 1, 14, 5, tzinfo=UTC),
        )
    )
    assert "14:05 UTC" in dash_view.text


@pytest.mark.asyncio
async def test_admin_router_wired_independently_and_clears_fsm() -> None:
    app = AdminApplication()
    cfg = Settings(
        _env_file=None,
        encryption_key="ab" * 32,
        telegram_bot_token="123456:dummy",
        telegram_admin_ids=[7],
    )
    bot, dispatcher, api = await make_runtime(application=app, settings_obj=cfg)
    key = StorageKey(bot_id=bot.id, chat_id=42, user_id=7)
    await dispatcher.feed_raw_update(bot, message_update(1, 1, "/start"))
    await dispatcher.storage.set_state(key, RiskFlow.value)
    await dispatcher.feed_raw_update(
        bot, callback_update(2, 101, packed_callback(MenuAction.ADMIN, revision=0))
    )
    assert await dispatcher.storage.get_state(key) is None
    assert any("Администрирование" in (getattr(c, "text", None) or "") for c in api.calls)
