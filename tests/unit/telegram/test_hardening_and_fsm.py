"""Regression tests for Telegram FSM cleanup (P0), SEC-07/13/14, presets, layouts, and menu sync."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from aiogram import Bot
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
from tests.conftest import FakeClock, make_settings
from tests.support import StubSession
from tests.unit.telegram.test_runtime import AdminApplication, FakeApplication, TgHarness


def _mainnet_settings(**overrides: Any) -> Settings:
    return make_settings(
        telegram_bot_token="123456:dummy",
        rest_base_url="https://fapi.asterdex.com",
        ws_user_base="wss://fstream.asterdex.com/ws",
        trading_chain_id=1666,
        allow_mainnet=True,
        **overrides,
    )


def _actions(view) -> set[MenuAction]:
    return {
        MenuCallback.unpack(b.callback_data).action
        for row in view.markup.inline_keyboard
        for b in row
        if b.callback_data
    }


@pytest.mark.asyncio
async def test_p0_fsm_cleared_on_home_cancel_menu_help_and_navigation() -> None:
    app = FakeApplication()
    h = TgHarness(app)
    await h.start_connect()
    assert await h.state() == OnboardingFlow.user_address.state

    await h.cb(MenuAction.HOME, mid=h.api.next_message_id, revision=2)
    assert await h.state() is None and await h.data() == {}

    await h.msg("ordinary text", mid=50)
    assert app.connected == []
    assert any("Используйте /menu" in (getattr(c, "text", None) or "") for c in h.api.calls)

    for st, cmd in ((RiskFlow.value, "/menu"), (AdminUserFlow.telegram_user_id, "/help")):
        await h.dp.storage.set_state(h.key, st)
        await h.dp.storage.set_data(h.key, {"risk_field": "risk"})
        await h.msg(cmd)
        assert await h.state() is None and await h.data() == {}


@pytest.mark.asyncio
async def test_p0_fsm_deletes_early_secret_and_handles_expired_consent() -> None:
    h = TgHarness(FakeApplication())
    await h.msg("/start")
    await h.cb(MenuAction.CONNECT)
    assert await h.state() == OnboardingFlow.consent.state

    await h.msg("0xaccidental-secret", mid=77)
    assert any(c.message_id == 77 for c in h.calls("DeleteMessage"))

    await h.dp.storage.set_state(h.key, OnboardingFlow.checking)
    await h.msg("0xanother-secret", mid=78)
    assert any(c.message_id == 78 for c in h.calls("DeleteMessage"))

    await h.dp.storage.set_state(h.key, OnboardingFlow.consent)
    await h.dp.storage.set_data(
        h.key, {"started_at": time.time() - 3600, "onboarding_mode": "replace"}
    )
    sess = await h.dp.workflow_data["menu"].sessions.get(7, 42, 101)
    assert sess is not None
    await h.cb(MenuAction.CONSENT, revision=sess.revision)
    assert await h.state() is None
    assert "Сессия подключения истекла" in h.calls("EditMessageText")[-1].text


@pytest.mark.asyncio
async def test_p0_unexpected_exception_in_private_key_updates_card_instead_of_hanging() -> None:
    class CrashingApp(FakeApplication):
        async def connect_direct(self, _u, _c):
            raise RuntimeError("unexpected transport crash")

    h = TgHarness(CrashingApp())
    await h.start_connect()
    await h.submit_creds("0xuser", "0xsigner", "0xprivkey")
    assert await h.state() is None
    last = h.api.messages[h.api.next_message_id]
    assert "Подключение не выполнено" in last and "unexpected transport crash" not in last


@pytest.mark.asyncio
async def test_sec13_direct_onboarding_hidden_and_blocked_on_mainnet() -> None:
    dash = render_dashboard(
        DashboardDTO(copy_state=CopyState.EMPTY), direct_onboarding_enabled=False
    )
    assert MenuAction.CONNECT not in _actions(dash) and "Mini App" in dash.text

    acct = render_account(
        DashboardDTO(copy_state=CopyState.ACTIVE, account_id="tg-7"),
        direct_onboarding_enabled=False,
    )
    assert MenuAction.REPLACE not in _actions(acct) and MenuAction.DISCONNECT in _actions(acct)

    h = TgHarness(FakeApplication(), settings_obj=_mainnet_settings())
    await h.msg("/start")
    await h.cb(MenuAction.CONNECT)
    assert await h.state() is None
    assert "Mini App" in h.calls("EditMessageText")[-1].text


@pytest.mark.asyncio
async def test_sec07_bounded_stores_prune_and_clean_locks() -> None:
    clock = FakeClock(datetime(2026, 10, 1, 12, 0, tzinfo=UTC), mono=100.0)
    sessions = MenuSessionStore(max_entries=2, ttl_seconds=60.0, clock=clock)
    for mid in (1, 2, 3):
        await sessions.remember(MenuSession(1, 1, mid, Screen.HOME, mid, clock()))
    assert len(sessions._sessions) == 2 and await sessions.get(1, 1, 1) is None
    await sessions.invalidate(1, 1, 2)
    assert (1, 1, 2) not in sessions._locks
    clock.advance(120)
    assert await sessions.get(1, 1, 3) is None and sessions._locks == {}

    conf = SingleUseConfirmationStore(ttl_seconds=60.0, max_per_user=2, max_total=3)
    await conf.put(
        Confirmation(
            "exp", ConfirmationAction.RESUME, "acct-1", datetime.now(UTC) - timedelta(seconds=5)
        ),
        user_id=1,
    )
    await conf.put(Confirmation("u1-a", ConfirmationAction.RESUME, "acct-1"), user_id=1)
    assert "exp" not in conf._items
    await conf.put(Confirmation("u1-b", ConfirmationAction.RESUME, "acct-1"), user_id=1)
    await conf.put(Confirmation("u1-c", ConfirmationAction.RESUME, "acct-1"), user_id=1)
    assert "u1-a" not in conf._items and len(conf._items) == 2

    captcha = CaptchaChallengeStore(ttl_seconds=10.0, max_entries=2, monotonic=clock.monotonic)
    for i in (1, 2, 3):
        await captcha.begin(i, i)
    assert len(captcha._records) == 2 and 1 not in captcha._records
    clock.advance(20)
    await captcha.begin(4, 4)
    assert list(captcha._records) == [4]


def test_sec14_admin_alert_throttler_caps_direct_dms_to_digest_then_suppress() -> None:
    clock = FakeClock(mono=100.0)
    throttler = AdminAlertThrottler(window_seconds=300.0, max_direct=3, monotonic=clock.monotonic)
    assert [throttler.decide() for _ in range(6)] == [
        "direct",
        "direct",
        "direct",
        "digest",
        "suppress",
        "suppress",
    ]
    clock.advance(301)
    assert throttler.decide() == "direct"


@pytest.mark.asyncio
async def test_sec14_access_router_throttles_admin_dm_burst() -> None:
    class BurstAccessApp(FakeApplication):
        def __init__(self) -> None:
            super().__init__(allowed=False)
            self.seq = 0

        async def access_request(self, _u: int) -> AccessRequestDTO | None:
            return None

        async def submit_access_request(
            self, uid: int, cid: int, *, username: str | None, display_name: str | None
        ) -> AccessRequestDTO:
            self.seq += 1
            return AccessRequestDTO(
                self.seq,
                uid,
                cid,
                AccessRequestStatus.PENDING,
                username,
                display_name,
                datetime.now(UTC),
                created=True,
            )

    cfg = make_settings(telegram_bot_token="123456:dummy", telegram_admin_ids=[999])
    h = TgHarness(BurstAccessApp(), settings_obj=cfg)
    captcha: CaptchaChallengeStore = h.dp.workflow_data["access_captcha"]
    for uid in range(1, 6):
        ch = await captcha.begin(uid, uid)
        left, right = (int(x.strip()) for x in ch.prompt.removesuffix("= ?").split("+"))
        cb = GuestAccessCallback(
            action=GuestAccessAction.ANSWER, token=ch.token, choice=left + right
        ).pack()
        await h.dp.feed_raw_update(
            h.bot,
            {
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
            },
        )
    dms = [c for c in h.calls("SendMessage") if c.chat_id == 999]
    assert len(dms) == 4
    assert sum("Новая заявка на доступ" in dm.text for dm in dms) == 3
    assert sum("несколько новых заявок" in dm.text for dm in dms) == 1


@pytest.mark.asyncio
async def test_runtime_respects_miniapp_enabled_false_for_default_and_admin_menu_buttons() -> None:
    cfg_off = make_settings(
        telegram_bot_token="123456:dummy",
        telegram_admin_ids=[555],
        miniapp_enabled=False,
        miniapp_public_url="https://mini.example.com",
    )
    api = StubSession()
    bot = Bot("123456:dummy", session=api)
    dp = create_dispatcher(cfg_off, FakeApplication())
    rt = TelegramRuntime(cfg_off, bot, dp, dp.workflow_data["task_tracker"])
    await rt.startup()
    calls = [c for c in api.calls if type(c).__name__ == "SetChatMenuButton"]
    assert len(calls) == 2 and all(isinstance(c.menu_button, MenuButtonCommands) for c in calls)

    api2 = StubSession()
    await install_admin_webapp_buttons(
        Bot("123456:dummy", session=api2), cfg_off.model_copy(update={"miniapp_enabled": True})
    )
    calls2 = [c for c in api2.calls if type(c).__name__ == "SetChatMenuButton"]
    assert len(calls2) == 1 and isinstance(calls2[0].menu_button, MenuButtonWebApp)


def test_menu_layouts_dynamic_risk_presets_emergency_isolation_and_utc_labels() -> None:
    risk_view = render_risk(RiskDTO(risk_percent=Decimal("0.01")))
    presets = [
        b.text
        for row in risk_view.markup.inline_keyboard
        for b in row
        if b.text.startswith("Быстрый риск:")
    ]
    assert presets == [
        "Быстрый риск: 1%",
        "Быстрый риск: 2%",
        "Быстрый риск: 3%",
        "Быстрый риск: 5%",
    ]

    admin_rows = [
        row
        for row in render_admin(AdminDashboardDTO()).markup.inline_keyboard
        if any("Глобально закрыть" in b.text for b in row)
    ]
    assert len(admin_rows) == 1 and len(admin_rows[0]) == 1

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
    assert [len(r) for r in followers_view.markup.inline_keyboard] == [1, 1, 1, 2, 2]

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
    assert [len(r) for r in reqs_view.markup.inline_keyboard] == [2, 2, 2]
    assert "09:30 UTC" in reqs_view.text

    dash_view = render_dashboard(
        DashboardDTO(
            copy_state=CopyState.ACTIVE, updated_at=datetime(2026, 9, 1, 14, 5, tzinfo=UTC)
        )
    )
    assert "14:05 UTC" in dash_view.text


@pytest.mark.asyncio
async def test_admin_router_wired_independently_and_clears_fsm() -> None:
    cfg = make_settings(telegram_bot_token="123456:dummy", telegram_admin_ids=[7])
    h = TgHarness(AdminApplication(), settings_obj=cfg)
    await h.msg("/start")
    await h.dp.storage.set_state(h.key, RiskFlow.value)
    await h.cb(MenuAction.ADMIN)
    assert await h.state() is None
    assert any("Администрирование" in (getattr(c, "text", None) or "") for c in h.api.calls)
