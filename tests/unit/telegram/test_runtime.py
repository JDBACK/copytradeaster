from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import AiogramError
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import ReplyKeyboardMarkup, WebhookInfo

from copytradeaster.application.models import (
    AccessRequestDTO,
    AccessRequestStatus,
    AdminFollowerItem,
    ApplicationError,
    Confirmation,
    ConfirmationAction,
    CopyState,
    DashboardDTO,
    DirectCredentialsInput,
    NotificationSettingsDTO,
    OnboardingApplicationError,
    OnboardingResult,
    RiskDTO,
    RiskUpdateInput,
    ServiceUnavailableError,
    StatusDTO,
    UserContext,
    UserRole,
)
from copytradeaster.config import Settings
from copytradeaster.onboarding.errors import OnboardingErrorCode
from copytradeaster.telegram.access import (
    AccessDecisionAction,
    AccessDecisionCallback,
    GuestAccessAction,
    GuestAccessCallback,
)
from copytradeaster.telegram.flow import OnboardingFlow, RiskFlow, SingleUseConfirmationStore
from copytradeaster.telegram.menu import (
    MenuAction,
    MenuCallback,
    callback_bytes,
    follower_selection_key,
)
from copytradeaster.telegram.routers.settings import _parse_risk_value
from copytradeaster.telegram.runtime import (
    BoundedTaskTracker,
    TelegramRuntime,
    create_dispatcher,
    ensure_webhook_clean,
    register_commands,
)
from tests.conftest import make_settings
from tests.support import FakeApplication as _BaseFakeApp
from tests.support import StubSession


class FakeApplication(_BaseFakeApp):
    def __init__(self, *, allowed: bool = True, **ov: Any) -> None:
        super().__init__(allowed=allowed, dynamic_dashboard=True, **ov)


class AdminApplication(FakeApplication):
    async def authorize(self, uid: int, cid: int, chat_type: str) -> UserContext:
        self.authorized.append((uid, cid, chat_type))
        return UserContext(uid, cid, UserRole.ADMIN, allowed=True)

    async def dashboard(self, uid: int) -> DashboardDTO:
        d = await self._run_op("dashboard", uid)
        return DashboardDTO(
            d.copy_state,
            d.system_state,
            d.account_id,
            d.account_masked,
            d.signer_masked,
            d.risk_percent,
            d.max_leverage,
            d.open_positions,
            is_admin=True,
        )


class BlockingPauseApplication(FakeApplication):
    def __init__(self) -> None:
        super().__init__(copy_state=CopyState.ACTIVE)
        self.pause_started, self.release_pause = asyncio.Event(), asyncio.Event()

    async def pause(self, uid: int) -> DashboardDTO:
        self.pauses.append(uid)
        self.pause_started.set()
        await self.release_pause.wait()
        self.copy_state = CopyState.PAUSED
        return await self.dashboard(uid)


def _settings(*, admin_ids: str = "[]", **ov: Any) -> Settings:
    return make_settings(telegram_bot_token="123456:dummy", telegram_admin_ids=admin_ids, **ov)


def _user() -> dict[str, Any]:
    return {"id": 7, "is_bot": False, "first_name": "Test"}


def _chat() -> dict[str, Any]:
    return {"id": 42, "type": "private"}


def message_update(
    uid: int, mid: int, text: str, *, chat: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "update_id": uid,
        "message": {
            "message_id": mid,
            "date": 0,
            "chat": chat or _chat(),
            "from": _user(),
            "text": text,
        },
    }


def callback_update(
    uid: int, mid: int, data: str, *, chat: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "update_id": uid,
        "callback_query": {
            "id": f"query-{uid}",
            "from": _user(),
            "message": {
                "message_id": mid,
                "date": 0,
                "chat": chat or _chat(),
                "from": {"id": 999, "is_bot": True, "first_name": "Bot"},
                "text": "old",
            },
            "chat_instance": "test-chat-instance",
            "data": data,
        },
    }


def packed_callback(
    action: MenuAction, *, revision: int = 0, key: str = "", page: int = 0, token: str = ""
) -> str:
    return MenuCallback(action=action, key=key, page=page, revision=revision, token=token).pack()


class TgHarness:
    def __init__(
        self,
        application: FakeApplication | None = None,
        *,
        settings_obj: Settings | None = None,
        api: StubSession | None = None,
    ) -> None:
        self.app = application
        self.api = api or StubSession()
        self.bot = Bot("123456:dummy", session=self.api)
        self.dp = create_dispatcher(
            settings_obj or _settings(),
            application,
            allow_test_only_application=application is None,
        )
        self.key = StorageKey(bot_id=self.bot.id, chat_id=42, user_id=7)
        self._seq = 0

    def _next(self, uid: int | None) -> int:
        if uid is not None:
            self._seq = max(self._seq, uid)
            return uid
        self._seq += 1
        return self._seq

    async def msg(
        self,
        text: str,
        *,
        mid: int | None = None,
        uid: int | None = None,
        chat: dict[str, Any] | None = None,
    ) -> None:
        seq = self._next(uid)
        await self.dp.feed_raw_update(
            self.bot, message_update(seq, mid if mid is not None else seq, text, chat=chat)
        )

    async def cb(
        self,
        action_or_data: MenuAction | str,
        *,
        mid: int = 101,
        uid: int | None = None,
        chat: dict[str, Any] | None = None,
        **kw: Any,
    ) -> None:
        data = (
            packed_callback(action_or_data, **kw)
            if isinstance(action_or_data, MenuAction)
            else action_or_data
        )
        await self.dp.feed_raw_update(
            self.bot, callback_update(self._next(uid), mid, data, chat=chat)
        )

    def calls(self, kind: str) -> list[Any]:
        return [c for c in self.api.calls if type(c).__name__ == kind]

    async def state(self) -> str | None:
        return await self.dp.storage.get_state(self.key)

    async def data(self) -> dict[str, Any]:
        return await self.dp.storage.get_data(self.key)

    async def start_connect(self, *, replace: bool = False) -> None:
        await self.msg("/start", mid=1)
        if replace:
            await self.cb(MenuAction.ACCOUNT)
            await self.cb(MenuAction.REPLACE, revision=1)
            await self.cb(MenuAction.CONSENT, revision=2)
        else:
            await self.cb(MenuAction.CONNECT)
            await self.cb(MenuAction.CONSENT, revision=1)

    async def submit_creds(
        self, user: str = "0xuser", signer: str = "0xsigner", key: str = "private-key-value"
    ) -> None:
        await self.msg(user, mid=10)
        await self.msg(signer, mid=11)
        await self.msg(key, mid=12)

    def solve_captcha(self) -> tuple[int, str]:
        msg = self.calls("SendMessage")[-1]
        eq = msg.text.rsplit("Сколько будет ", 1)[1].removesuffix("= ?").strip()
        left, right = (int(v.strip()) for v in eq.split("+"))
        ans = left + right
        data = next(
            b.callback_data
            for row in msg.reply_markup.inline_keyboard
            for b in row
            if int(b.text) == ans
        )
        return ans, data


def _lifecycle(
    app: FakeApplication | None = None, *, api: StubSession | None = None
) -> tuple[StubSession, Bot, Any, TelegramRuntime]:
    sess = api or StubSession()
    bot = Bot("123456:dummy", session=sess)
    dp = create_dispatcher(_settings(), app or FakeApplication(), allow_test_only_application=False)
    rt = TelegramRuntime(
        settings=_settings(), bot=bot, dispatcher=dp, tracker=BoundedTaskTracker(2)
    )
    return sess, bot, dp, rt


def _pending_req(req_id: int, uid: int, cid: int, **ov: Any) -> AccessRequestDTO:
    return AccessRequestDTO(
        request_id=req_id,
        user_id=uid,
        chat_id=cid,
        status=AccessRequestStatus.PENDING,
        requested_at=datetime.now(UTC),
        **ov,
    )


@pytest.mark.asyncio
async def test_feed_raw_update_start_and_only_commands() -> None:
    h = TgHarness()
    for cmd in ("/start", "/help", "/menu", "/cancel"):
        await h.msg(cmd)
    sends = h.calls("SendMessage")
    assert len(sends) == 4
    assert all(c.reply_markup.inline_keyboard for c in sends)
    assert not any(isinstance(c.reply_markup, ReplyKeyboardMarkup) for c in sends)


@pytest.mark.asyncio
async def test_callback_fresh_render_answer_and_stale_revision() -> None:
    h = TgHarness(FakeApplication())
    await h.msg("/start")
    await h.cb("m:s::0:0:")
    assert h.calls("AnswerCallbackQuery")
    assert any(c.text.startswith("Статус") for c in h.calls("EditMessageText"))

    n = len(h.calls("AnswerCallbackQuery"))
    await h.cb("m:s::0:0:")
    assert len(h.calls("AnswerCallbackQuery")) == n + 1
    assert h.calls("EditMessageReplyMarkup")
    assert any(c.text.startswith("Aster Copy") for c in h.calls("EditMessageText"))


@pytest.mark.asyncio
async def test_duplicate_pause_callback_has_one_application_effect() -> None:
    app = FakeApplication(copy_state=CopyState.ACTIVE)
    h = TgHarness(app)
    await h.msg("/start")
    await h.cb("m:pa::0:0:")
    await h.cb("m:pa::0:0:")
    assert app.pauses == [7] and len(h.calls("AnswerCallbackQuery")) == 2


@pytest.mark.asyncio
async def test_callback_answers_before_anchor_lock_and_mutates_once() -> None:
    app = BlockingPauseApplication()
    h = TgHarness(app)
    await h.msg("/start")
    first = asyncio.create_task(h.cb("m:pa::0:0:"))
    await asyncio.wait_for(app.pause_started.wait(), timeout=1)
    second = asyncio.create_task(h.cb("m:pa::0:0:"))
    try:
        for _ in range(100):
            if len(h.calls("AnswerCallbackQuery")) == 2:
                break
            await asyncio.sleep(0)
        assert len(h.calls("AnswerCallbackQuery")) == 2
    finally:
        app.release_pause.set()
        await asyncio.gather(first, second)
    assert app.pauses == [7] and len(h.calls("AnswerCallbackQuery")) == 2


@pytest.mark.asyncio
async def test_deleted_anchor_falls_back_and_noop_edit_does_not_duplicate_message() -> None:
    h_del = TgHarness(
        FakeApplication(copy_state=CopyState.ACTIVE),
        api=StubSession(edit_failure="message to edit not found"),
    )
    await h_del.msg("/start")
    before = len(h_del.calls("SendMessage"))
    await h_del.cb("m:s::0:0:")
    assert len(h_del.calls("SendMessage")) == before + 1

    h_noop = TgHarness(FakeApplication(), api=StubSession(edit_failure="message is not modified"))
    await h_noop.msg("/start")
    before = len(h_noop.calls("SendMessage"))
    await h_noop.cb("m:s::0:0:")
    assert len(h_noop.calls("SendMessage")) == before


@pytest.mark.asyncio
async def test_fsm_prompt_fallback_remembers_new_anchor_for_next_step() -> None:
    h = TgHarness(FakeApplication())
    await h.start_connect()
    h.api.edit_failure = "message to edit not found"
    await h.msg("0xuser", mid=10)
    assert (await h.data())["anchor_message_id"] == 103
    sess = await h.dp.workflow_data["menu"].sessions.get(7, 42, 103)
    assert sess is not None and sess.message_id == 103


@pytest.mark.asyncio
async def test_stale_account_callback_on_empty_scope_returns_safe_dashboard() -> None:
    h = TgHarness(FakeApplication())
    await h.msg("/start")
    await h.cb("m:ac::0:0:")
    edit = h.calls("EditMessageText")[-1]
    actions = {
        MenuCallback.unpack(b.callback_data).action
        for row in edit.reply_markup.inline_keyboard
        for b in row
        if b.callback_data is not None
    }
    assert MenuAction.CONNECT in actions
    assert "em" not in {a.value for a in actions}


@pytest.mark.asyncio
async def test_inline_callback_is_denied_and_answered_without_chat_facts() -> None:
    app = FakeApplication()
    h = TgHarness(app)
    await h.dp.feed_raw_update(
        h.bot,
        {
            "update_id": 1,
            "callback_query": {
                "id": "inline-query",
                "from": _user(),
                "chat_instance": "test-chat-instance",
                "inline_message_id": "inline-message",
                "data": "m:h::0:0:",
            },
        },
    )
    assert app.authorized == [] and len(h.calls("AnswerCallbackQuery")) == 1


@pytest.mark.asyncio
async def test_cancel_clears_every_production_fsm_state() -> None:
    h = TgHarness(FakeApplication())
    states = (
        OnboardingFlow.consent,
        OnboardingFlow.user_address,
        OnboardingFlow.signer_address,
        OnboardingFlow.private_key,
        OnboardingFlow.checking,
        RiskFlow.value,
    )
    for st in states:
        await h.dp.storage.set_state(h.key, st)
        await h.dp.storage.set_data(h.key, {"started_at": 1, "secret": "must-not-survive"})
        await h.msg("/cancel")
        assert await h.state() is None and await h.data() == {}
    assert not any("must-not-survive" in str(c) for c in h.api.calls)


@pytest.mark.asyncio
async def test_new_dispatcher_does_not_resume_old_onboarding_state() -> None:
    await TgHarness(FakeApplication()).start_connect()
    app2 = FakeApplication()
    h2 = TgHarness(app2)
    await h2.msg("0xshould-not-be-treated-as-user-address", mid=10)
    assert app2.connected == []
    assert any("Используйте /menu" in c.text for c in h2.calls("SendMessage"))


@pytest.mark.asyncio
async def test_group_and_denied_callbacks_are_answered_without_handler_access() -> None:
    h = TgHarness(FakeApplication(allowed=False))
    group = {"id": -100, "type": "supergroup"}
    await h.msg("/start", chat=group)
    await h.cb("m:h::0:0:", chat=group)
    assert not h.calls("SendMessage") and len(h.calls("AnswerCallbackQuery")) == 1

    app_p = FakeApplication(allowed=False)
    hp = TgHarness(app_p)
    await hp.msg("/start")
    assert any("короткая проверка" in c.text for c in hp.calls("SendMessage"))
    assert app_p.authorized == [(7, 42, "private")]


@pytest.mark.asyncio
async def test_authorization_backend_failure_blocks_guest_start_before_captcha() -> None:
    class AuthDown(FakeApplication):
        async def authorize(self, _u: int, _c: int, _t: str) -> UserContext:
            raise ServiceUnavailableError("authorization backend unavailable")

    app = AuthDown(allowed=False)
    h = TgHarness(app)
    await h.msg("/start")
    assert app.access_request_value is None
    assert any("Доступ пока не открыт" in c.text for c in h.calls("SendMessage"))
    assert not any("короткая проверка" in c.text for c in h.calls("SendMessage"))


@pytest.mark.asyncio
async def test_unknown_user_captcha_creates_request_and_notifies_admin() -> None:
    app = FakeApplication(allowed=False)
    h = TgHarness(app, settings_obj=_settings(admin_ids="[100]"))
    await h.msg("/start")
    ans, data = h.solve_captcha()
    assert GuestAccessCallback.unpack(data).choice == ans
    await h.cb(data)
    assert (
        app.access_request_value and app.access_request_value.status is AccessRequestStatus.PENDING
    )
    assert any(
        c.chat_id == 100 and "Новая заявка на доступ" in c.text for c in h.calls("SendMessage")
    )
    assert any(
        "Заявка отправлена" in c.text and "видна администратору" in c.text
        for c in h.calls("EditMessageText")
    )


@pytest.mark.asyncio
async def test_access_request_survives_direct_admin_delivery_failure() -> None:
    app = FakeApplication(allowed=False)
    h = TgHarness(
        app, settings_obj=_settings(admin_ids="[100]"), api=StubSession(send_failure_chat_ids={100})
    )
    await h.msg("/start")
    _, data = h.solve_captcha()
    await h.cb(data)
    assert (
        app.access_request_value and app.access_request_value.status is AccessRequestStatus.PENDING
    )
    assert any(
        "Заявка отправлена" in c.text and "видна администратору" in c.text
        for c in h.calls("EditMessageText")
    )


@pytest.mark.asyncio
async def test_duplicate_admin_decision_does_not_send_dashboard_twice() -> None:
    app = AdminApplication(access_request_value=_pending_req(7, 8, 800))
    h = TgHarness(app, settings_obj=_settings(admin_ids="[7]"))
    data = AccessDecisionCallback(action=AccessDecisionAction.APPROVE, request_id=7).pack()
    await h.cb(data, mid=500)
    await h.cb(data, mid=500)
    assert len([c for c in h.calls("SendMessage") if c.chat_id == 800]) == 1
    retired = [c for c in h.calls("EditMessageText") if c.message_id == 500]
    assert len(retired) == 2 and all(c.reply_markup is None for c in retired)


@pytest.mark.asyncio
async def test_unknown_user_forged_menu_callback_never_reaches_dashboard() -> None:
    app = FakeApplication(allowed=False)
    h = TgHarness(app)
    await h.msg("/start")
    await h.cb("m:s::0:0:")
    assert app.dashboard_calls == []
    assert not any("Статус" in c.text for c in h.calls("EditMessageText"))


@pytest.mark.asyncio
async def test_guest_status_reuses_captcha_and_retry_cooldown_is_visible() -> None:
    app = FakeApplication(allowed=False)
    h = TgHarness(app)
    await h.msg("/start")
    await h.cb(GuestAccessCallback(action=GuestAccessAction.STATUS).pack())
    assert any("короткая проверка" in c.text for c in h.calls("EditMessageText"))

    app.access_request_value = AccessRequestDTO(
        request_id=3,
        user_id=7,
        chat_id=42,
        status=AccessRequestStatus.REJECTED,
        decided_at=datetime.now(UTC),
    )
    await h.cb(GuestAccessCallback(action=GuestAccessAction.RETRY).pack())
    assert any("через минуту" in c.text for c in h.calls("EditMessageText"))


@pytest.mark.asyncio
async def test_admin_rejection_notifies_user_and_delivery_failure_is_safe() -> None:
    h_rej = TgHarness(
        AdminApplication(access_request_value=_pending_req(8, 8, 800)),
        settings_obj=_settings(admin_ids="[7]"),
    )
    await h_rej.cb(
        AccessDecisionCallback(action=AccessDecisionAction.REJECT, request_id=8).pack(), mid=500
    )
    assert any(c.chat_id == 800 and "не подтверждён" in c.text for c in h_rej.calls("SendMessage"))

    app_ok = AdminApplication(access_request_value=_pending_req(9, 9, 900))
    h_fail = TgHarness(
        app_ok,
        settings_obj=_settings(admin_ids="[7]"),
        api=StubSession(send_failure_chat_ids={900}),
    )
    await h_fail.cb(
        AccessDecisionCallback(action=AccessDecisionAction.APPROVE, request_id=9).pack(), mid=501
    )
    assert (
        app_ok.access_request_value
        and app_ok.access_request_value.status is AccessRequestStatus.APPROVED
    )
    assert any("командой /start" in c.text for c in h_fail.calls("EditMessageText"))


@pytest.mark.asyncio
async def test_admin_approval_sends_first_dashboard_and_retires_card() -> None:
    app = AdminApplication(
        access_request_value=_pending_req(
            7, 8, 800, username="second_account", display_name="Second Account"
        )
    )
    h = TgHarness(app, settings_obj=_settings(admin_ids="[7]"))
    await h.cb(
        AccessDecisionCallback(action=AccessDecisionAction.APPROVE, request_id=7).pack(), mid=500
    )
    assert (
        app.access_request_value and app.access_request_value.status is AccessRequestStatus.APPROVED
    )
    assert any(c.chat_id == 800 and c.text.startswith("Aster Copy") for c in h.calls("SendMessage"))
    assert any(
        c.text.startswith("✅ Доступ открыт") and c.reply_markup is None
        for c in h.calls("EditMessageText")
    )


@pytest.mark.asyncio
async def test_inaccessible_callback_is_denied_before_application_facts() -> None:
    app = FakeApplication()
    h = TgHarness(app)
    await h.dp.feed_raw_update(
        h.bot,
        {
            "update_id": 1,
            "callback_query": {
                "id": "query-inaccessible",
                "from": _user(),
                "message": {"message_id": 101, "date": 0, "chat": _chat()},
                "chat_instance": "test-chat-instance",
                "data": "m:h::0:0:",
            },
        },
    )
    assert app.authorized == [] and len(h.calls("AnswerCallbackQuery")) == 1


@pytest.mark.asyncio
async def test_root_error_handler_is_neutral_and_does_not_echo_exception() -> None:
    class BrokenStatus(FakeApplication):
        async def status(self, _u: int, refresh: bool = False) -> StatusDTO:
            raise RuntimeError("opaque internal failure")

    h = TgHarness(BrokenStatus())
    await h.msg("/start")
    await h.cb("m:s::0:0:")
    assert h.calls("AnswerCallbackQuery")
    assert all("opaque internal failure" not in str(c) for c in h.api.calls)


@pytest.mark.asyncio
async def test_onboarding_private_key_is_deleted_and_never_in_fsm_data() -> None:
    app = FakeApplication()
    h = TgHarness(app)
    await h.start_connect()
    await h.submit_creds()
    assert app.connected and app.connected[0].signer_private_key == "private-key-value"
    assert h.calls("DeleteMessage")
    assert "signer_private_key" not in await h.data() and await h.state() is None


@pytest.mark.asyncio
async def test_onboarding_deletes_all_inputs_and_uses_fresh_step_cards() -> None:
    h = TgHarness(FakeApplication())
    await h.start_connect()
    await h.submit_creds("0xordinary-wallet", "0xapi-wallet", "private-key-value")

    assert {10, 11, 12, 101, 102, 103} <= {c.message_id for c in h.calls("DeleteMessage")}
    steps = [c for c in h.calls("SendMessage") if c.chat_id == 42 and c.text.startswith("Шаг ")]
    assert [c.text.splitlines()[0] for c in steps] == ["Шаг 1 из 3", "Шаг 2 из 3", "Шаг 3 из 3"]
    step3 = next(c.text for c in steps if c.text.startswith("Шаг 3 из 3"))
    assert "Бот удалит его сразу после получения, до обращения к Aster." in step3
    assert "После проверки" not in step3
    assert any("Проверяем подключение…" in c.text for c in h.calls("EditMessageText"))
    joined = "\n".join(
        getattr(c, "text", "") or "" for c in h.calls("SendMessage") + h.calls("EditMessageText")
    )
    for secret in ("0xordinary-wallet", "0xapi-wallet", "private-key-value"):
        assert secret not in joined
    assert await h.state() is None and await h.data() == {}


@pytest.mark.asyncio
async def test_onboarding_prompt_delete_failure_edits_without_duplicate_cards() -> None:
    h = TgHarness(FakeApplication(), api=StubSession(delete_fails=True))
    await h.start_connect()
    await h.msg("0xordinary-wallet", mid=10)
    assert len(h.calls("SendMessage")) == 1
    edits = [c for c in h.calls("EditMessageText") if c.message_id == 101]
    assert any("Шаг 1 из 3" in c.text for c in edits)
    assert any("Шаг 2 из 3" in c.text for c in edits)
    assert (await h.data())["anchor_message_id"] == 101


@pytest.mark.asyncio
async def test_onboarding_prompt_delete_clears_retired_anchor_before_send_failure() -> None:
    h = TgHarness(FakeApplication())
    await h.msg("/start", mid=1)
    await h.cb(MenuAction.CONNECT)
    h.api.send_failure_chat_ids.add(42)
    await h.cb(MenuAction.CONSENT, revision=1)
    data = await h.data()
    assert "anchor_message_id" not in data and "anchor_chat_id" not in data
    assert await h.dp.workflow_data["menu"].sessions.get(7, 42, 101) is None


@pytest.mark.asyncio
async def test_onboarding_non_text_and_expired_inputs_are_deleted(caplog) -> None:
    h = TgHarness(FakeApplication())
    await h.start_connect()
    non_text = message_update(4, 20, "")
    non_text["message"].pop("text")
    await h.dp.feed_raw_update(h.bot, non_text)
    assert any(c.message_id == 20 for c in h.calls("DeleteMessage"))

    cur = await h.data()
    await h.dp.storage.update_data(h.key, {**cur, "started_at": time.time() - 3600})
    n_before = len(h.api.calls)
    await h.msg("expired-input", mid=21)
    assert any(c.message_id == 21 for c in h.calls("DeleteMessage"))
    tail = h.api.calls[n_before:]
    assert not any(type(c).__name__ == "SendMessage" for c in tail)
    assert any(
        type(c).__name__ == "EditMessageText" and "Сессия подключения истекла" in c.text
        for c in tail
    )
    assert await h.state() is None and await h.data() == {}
    assert all("expired-input" not in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_onboarding_failure_clears_state_and_requires_new_start(caplog) -> None:
    class FailingConnect(FakeApplication):
        async def connect_direct(self, _u: int, _c: DirectCredentialsInput) -> OnboardingResult:
            raise ApplicationError("private-key-value must never be exposed")

    h = TgHarness(FailingConnect())
    await h.start_connect()
    await h.submit_creds()
    assert await h.state() is None
    assert all("private-key-value" not in str(c) for c in h.api.calls)
    assert all("private-key-value" not in r.getMessage() for r in caplog.records)
    assert any(
        "🔄 Попробовать снова" in str(c.reply_markup) and "⌂ На главную" in str(c.reply_markup)
        for c in h.calls("EditMessageText")
    )


@pytest.mark.parametrize(
    "code",
    [
        OnboardingErrorCode.INVALID_INPUT,
        OnboardingErrorCode.AGENT_NOT_FOUND,
        OnboardingErrorCode.AGENT_READ_PERMISSION,
        OnboardingErrorCode.COMMIT_FAILED,
        OnboardingErrorCode.ACTIVATION_FAILED,
    ],
)
@pytest.mark.asyncio
async def test_typed_onboarding_failure_renders_safe_recovery_without_secret(
    code: OnboardingErrorCode,
) -> None:
    class TypedFailConnect(FakeApplication):
        async def connect_direct(self, _u: int, _c: DirectCredentialsInput) -> OnboardingResult:
            raise OnboardingApplicationError(code)

    h = TgHarness(TypedFailConnect())
    await h.start_connect()
    await h.submit_creds()
    err = next(
        c
        for c in reversed(h.calls("EditMessageText"))
        if "🔄 Попробовать снова" in str(c.reply_markup)
    )
    assert "⌂ На главную" in str(err.reply_markup)
    for forbidden in (code.value, "private-key-value", "0xuser", "0xsigner"):
        assert forbidden not in err.text
    assert h.calls("DeleteMessage") and await h.state() is None


@pytest.mark.asyncio
async def test_typed_replacement_failure_keeps_replacement_retry_mode() -> None:
    class TypedFailReplace(FakeApplication):
        async def replace_direct(self, _u: int, _c: DirectCredentialsInput) -> OnboardingResult:
            raise OnboardingApplicationError(OnboardingErrorCode.AGENT_READ_PERMISSION)

    h = TgHarness(TypedFailReplace(copy_state=CopyState.PAUSED))
    await h.start_connect(replace=True)
    await h.submit_creds("0xreplacement-user", "0xreplacement-signer", "replacement-private-key")
    err = next(
        c
        for c in reversed(h.calls("EditMessageText"))
        if "🔄 Попробовать снова" in str(c.reply_markup)
    )
    retry = next(
        MenuCallback.unpack(b.callback_data)
        for row in err.reply_markup.inline_keyboard
        for b in row
        if b.callback_data
        and MenuCallback.unpack(b.callback_data).action is MenuAction.ONBOARDING_RETRY
    )
    assert retry.key == "replace" and "Замена подключения не выполнена" in err.text
    await h.cb(retry.pack(), mid=err.message_id)
    assert any("Замена подключения к Aster" in c.text for c in h.calls("SendMessage"))
    assert await h.state() == "OnboardingFlow:consent"


@pytest.mark.asyncio
async def test_secret_delete_failure_is_logged_without_secret_or_fsm_data(caplog) -> None:
    h = TgHarness(FakeApplication(), api=StubSession(delete_fails=True))
    await h.start_connect()
    await h.submit_creds()
    assert any("deletion failed" in r.getMessage() for r in caplog.records)
    assert all("private-key-value" not in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_account_replace_uses_same_secret_safe_fsm_path() -> None:
    app = FakeApplication(copy_state=CopyState.PAUSED)
    h = TgHarness(app)
    await h.start_connect(replace=True)
    await h.submit_creds("0xreplacement-user", "0xreplacement-signer", "replacement-private-key")
    assert app.replaced and app.replaced[0].signer_private_key == "replacement-private-key"
    assert h.calls("DeleteMessage")


@pytest.mark.asyncio
async def test_risk_inline_preset_calls_application_with_decimal_fraction() -> None:
    app = FakeApplication(copy_state=CopyState.PAUSED)
    h = TgHarness(app)
    await h.msg("/start")
    await h.cb("m:r::0:0:")
    await h.cb("m:rx:risk:1:1:")
    assert app.updated_risk and app.updated_risk[-1].risk_percent == Decimal("0.01")
    assert h.calls("AnswerCallbackQuery")


@pytest.mark.asyncio
async def test_admin_actions_have_env_id_gate_and_confirmation_protocol_calls() -> None:
    app = AdminApplication()
    h = TgHarness(app, settings_obj=_settings(admin_ids="[7]"))
    await h.msg("/start")
    await h.cb("m:ad::0:0:")
    await h.cb("m:ap::0:1:")
    await h.cb(
        MenuAction.CONFIRM,
        key=ConfirmationAction.GLOBAL_PAUSE.value,
        revision=2,
        token="token-global_pause",
    )
    await h.cb("m:ar::0:3:")
    assert app.admin_calls == ["pause", "reconcile:all"]
    assert len(h.calls("AnswerCallbackQuery")) >= 4

    denied = FakeApplication()
    hd = TgHarness(denied)
    await hd.msg("/start")
    await hd.cb("m:ad::0:0:")
    assert denied.admin_calls == [] and hd.calls("AnswerCallbackQuery")


@pytest.mark.asyncio
async def test_admin_inline_allowlist_and_targeted_follower_reconcile() -> None:
    app = AdminApplication()
    h = TgHarness(app, settings_obj=_settings(admin_ids="[7]"))
    await h.msg("/start")
    await h.cb(MenuAction.ADMIN)
    await h.cb(MenuAction.ADMIN_USERS, revision=1)
    await h.cb(MenuAction.ADMIN_USER_ADD, revision=2)
    await h.msg("not-an-id", mid=10)
    assert app.allowed_users == []
    await h.msg("123456789", mid=11)
    await h.cb(MenuAction.ADMIN_USER_ALLOW, mid=103, key="123456789")
    assert app.allowed_users == [123456789]
    await h.cb(MenuAction.ADMIN_USER_TOGGLE, mid=103, revision=1, key="123456789")
    assert app.disabled_users == {123456789}
    await h.cb(MenuAction.ADMIN, mid=103, revision=2)
    await h.cb(MenuAction.ADMIN_FOLLOWERS, mid=103, revision=3)
    app.admin_follower_items.insert(
        0, AdminFollowerItem("tg-10", 10, "0xabcd…1234", CopyState.PAUSED)
    )
    await h.cb(
        MenuAction.ADMIN_FOLLOWER_RECONCILE,
        mid=103,
        revision=4,
        key=follower_selection_key("tg-11"),
    )
    assert app.admin_calls == ["reconcile:tg-11"]
    await h.cb(MenuAction.ADMIN_FOLLOWER_RECONCILE, mid=103, revision=5, key="99")
    assert app.admin_calls == ["reconcile:tg-11"]
    assert any("Нужен только положительный" in (getattr(c, "text", "") or "") for c in h.api.calls)


@pytest.mark.asyncio
async def test_malformed_callback_is_answered_and_buttons_retired() -> None:
    h = TgHarness()
    await h.msg("/start")
    await h.cb("not-a-valid-callback")
    assert h.calls("AnswerCallbackQuery") and h.calls("EditMessageText")


def test_callback_data_budget_and_no_scene_registration() -> None:
    assert callback_bytes(MenuCallback(action=MenuAction.CONFIRM, token="x" * 40, revision=1)) <= 64
    with pytest.raises(ValueError):
        MenuCallback(action=MenuAction.CONFIRM, token="x" * 200).pack()

    src_root = Path(__file__).parents[3] / "src" / "copytradeaster" / "telegram"
    source = "\n".join(p.read_text(encoding="utf-8") for p in src_root.rglob("*.py"))
    for forbidden in ("SceneRegistry", "aiogram.fsm.scene", "Scene("):
        assert forbidden not in source

    rem = 64 - len(MenuCallback(action=MenuAction.CONFIRM, revision=1, token="").pack().encode())
    tok = "é" * (rem // 2) + ("x" if rem % 2 else "")
    assert len(MenuCallback(action=MenuAction.CONFIRM, revision=1, token=tok).pack().encode()) == 64
    with pytest.raises(ValueError):
        MenuCallback(action=MenuAction.CONFIRM, revision=1, token=f"{tok}é").pack()


def test_risk_input_is_percent_decimal_and_presets_are_not_float() -> None:
    assert _parse_risk_value("risk", "1").risk_percent == Decimal("0.01")
    assert _parse_risk_value("risk", "0.5").risk_percent == Decimal("0.005")
    assert _parse_risk_value("risk", "1%").risk_percent == Decimal("0.01")
    for field, raw in (("deviation", "2,5"), ("leverage", "3"), ("risk", "100"), ("risk", "NaN")):
        with pytest.raises(ValueError):
            _parse_risk_value(field, raw)


@pytest.mark.asyncio
async def test_confirmation_store_is_ttl_and_single_use() -> None:
    store = SingleUseConfirmationStore(ttl_seconds=0.01)
    conf = Confirmation("once", ConfirmationAction.EMERGENCY, "tg-7")
    await store.put(conf)
    assert await store.consume("once") == conf and await store.consume("once") is None

    exp = Confirmation(
        "expired", ConfirmationAction.DISCONNECT, "tg-7", datetime.now(UTC) - timedelta(seconds=1)
    )
    await store.put(exp)
    assert await store.consume("expired") is None

    bound = Confirmation("bound", ConfirmationAction.EMERGENCY, "tg-7")
    await store.put(bound, user_id=7, chat_id=42, message_id=101)
    assert await store.consume("bound", user_id=8, chat_id=42, message_id=101) is None
    assert await store.consume("bound", user_id=7, chat_id=42, message_id=101) == bound
    assert await store.consume("bound", user_id=7, chat_id=42, message_id=101) is None


@pytest.mark.asyncio
async def test_webhook_cleanup_rechecks_and_commands_set_menu_button() -> None:
    api = StubSession(webhook_url="https://example.invalid/hook")
    bot = Bot("123456:dummy", session=api)
    before, after = await ensure_webhook_clean(bot)
    await register_commands(bot)
    assert before.endswith("hook") and after == ""
    names = [type(c).__name__ for c in api.calls]
    assert names[0] == "GetWebhookInfo"
    assert {"DeleteWebhook", "SetMyCommands", "SetChatMenuButton"} <= set(names)


@pytest.mark.asyncio
async def test_register_commands_installs_webapp_menu_button_when_configured() -> None:
    api = StubSession()
    await register_commands(
        Bot("123456:dummy", session=api), web_app_url="https://mini.example.org/miniapp/"
    )
    menu_calls = [c for c in api.calls if type(c).__name__ == "SetChatMenuButton"]
    assert len(menu_calls) == 1
    btn = menu_calls[0].menu_button
    assert type(btn).__name__ == "MenuButtonWebApp"
    assert btn.text == "ASTER COPY" and btn.web_app.url == "https://mini.example.org/miniapp/"
    assert len([c for c in api.calls if type(c).__name__ == "SetMyCommands"]) == 1


def test_production_runtime_and_dispatcher_fail_closed_without_application() -> None:
    with pytest.raises(ValueError, match="application protocol"):
        create_dispatcher(_settings())
    none_app: Any = None
    with pytest.raises(ValueError, match="application protocol"):
        TelegramRuntime.build(_settings(), none_app)


@pytest.mark.asyncio
async def test_runtime_stop_event_awaits_async_stop_and_closes_session_once(monkeypatch) -> None:
    api, _, dp, rt = _lifecycle()
    started, release, stop_ev = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def polling(*_a: Any, **_kw: Any) -> None:
        started.set()
        await release.wait()

    stop_mock = AsyncMock(side_effect=lambda: release.set())
    monkeypatch.setattr(dp, "start_polling", polling)
    monkeypatch.setattr(dp, "stop_polling", stop_mock)
    task = asyncio.create_task(rt.run(stop_ev))
    await started.wait()
    stop_ev.set()
    await task
    assert stop_mock.await_count == 1 and api.close_count == 1
    assert rt._transport_closed and rt._session_closed


@pytest.mark.asyncio
async def test_runtime_polling_failure_sets_engine_stop_event_and_closes_once(monkeypatch) -> None:
    api, _, dp, rt = _lifecycle()
    stop_ev = asyncio.Event()

    async def polling(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("polling conflict")

    monkeypatch.setattr(dp, "start_polling", polling)
    with pytest.raises(RuntimeError, match="polling conflict"):
        await rt.run(stop_ev)
    assert stop_ev.is_set() and api.close_count == 1 and rt._transport_closed and rt._session_closed


@pytest.mark.asyncio
async def test_runtime_cancellation_cancels_and_awaits_polling_before_close(monkeypatch) -> None:
    api, _, dp, rt = _lifecycle()
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def polling(*_a: Any, **_kw: Any) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(dp, "start_polling", polling)
    task = asyncio.create_task(rt.run())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (
        cancelled.is_set() and api.close_count == 1 and rt._transport_closed and rt._session_closed
    )


@pytest.mark.asyncio
async def test_runtime_shared_session_stays_open_until_worker_drain_then_closes_once(
    monkeypatch,
) -> None:
    api, _, dp, rt = _lifecycle()
    started, release, stop_ev = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def polling(*_a: Any, **_kw: Any) -> None:
        started.set()
        await release.wait()

    monkeypatch.setattr(dp, "start_polling", polling)
    monkeypatch.setattr(dp, "stop_polling", AsyncMock(side_effect=lambda: release.set()))
    task = asyncio.create_task(rt.run(stop_ev, close_session=False))
    await started.wait()
    stop_ev.set()
    await task
    assert rt._transport_closed and not rt._session_closed and api.close_count == 0
    await asyncio.sleep(0)
    assert api.close_count == 0
    await rt.close_session()
    await rt.close_session()
    assert rt._session_closed and api.close_count == 1


@pytest.mark.asyncio
async def test_runtime_shutdown_is_concurrent_and_idempotent() -> None:
    api, _, _, rt = _lifecycle()
    await asyncio.gather(*(rt.shutdown() for _ in range(8)))
    await asyncio.gather(rt.shutdown(close_session=False), rt.close_session(), rt.close_session())
    assert (
        not rt.tracker.accepting
        and rt._transport_closed
        and rt._session_closed
        and api.close_count == 1
    )


@pytest.mark.asyncio
async def test_settings_status_refresh_risk_text_and_notification_toggle() -> None:
    app = FakeApplication(copy_state=CopyState.PAUSED)
    h = TgHarness(app)
    await h.msg("/start")
    await h.cb(MenuAction.STATUS_REFRESH)
    assert app.status_refreshes == [True]
    await h.cb(MenuAction.RISK, revision=1)
    await h.cb(MenuAction.RISK_EDIT, revision=2, key="risk")
    await h.msg("1,5", mid=10)
    assert app.updated_risk[-1].risk_percent == Decimal("0.015")
    await h.cb(MenuAction.NOTIFICATIONS, mid=102)
    await h.cb(MenuAction.NOTIFICATIONS_TOGGLE, mid=102, revision=1)
    assert app.notifications is False and h.calls("AnswerCallbackQuery")


@pytest.mark.asyncio
async def test_settings_invalid_risk_text_preset_and_status_application_errors() -> None:
    class BrokenSettings(FakeApplication):
        async def update_risk(self, _u: int, _v: RiskUpdateInput) -> RiskDTO:
            raise ApplicationError("risk unavailable")

        async def set_notifications(self, _u: int, _e: bool) -> NotificationSettingsDTO:
            raise ApplicationError("notifications unavailable")

        async def pause(self, _u: int) -> DashboardDTO:
            raise ApplicationError("pause unavailable")

    app = BrokenSettings(copy_state=CopyState.ACTIVE)
    h = TgHarness(app)
    await h.msg("/start")
    await h.cb(MenuAction.RISK)
    await h.cb(MenuAction.RISK_EDIT, revision=1, key="leverage")
    assert app.updated_risk == []
    assert any("Доступно только изменение риска" in (c.text or "") for c in h.api.calls)

    await h.cb(MenuAction.RISK, revision=2)
    await h.cb(MenuAction.RISK_PRESET, revision=3, key="wrong", page=1)
    assert any(
        "Это значение риска недоступно." in (getattr(c, "text", "") or "") for c in h.api.calls
    )

    await h.cb(MenuAction.NOTIFICATIONS, revision=4)
    await h.cb(MenuAction.NOTIFICATIONS_TOGGLE, revision=5)
    await h.cb(MenuAction.HOME, revision=6)
    await h.cb(MenuAction.PAUSE, revision=7)
    assert any(
        "Уведомления временно недоступны." in (getattr(c, "text", "") or "") for c in h.api.calls
    )
    assert any("Не удалось поставить копирование на паузу." in (c.text or "") for c in h.api.calls)


@pytest.mark.asyncio
async def test_user_confirmation_success_and_admin_authorization_failures() -> None:
    app = FakeApplication(copy_state=CopyState.PAUSED)
    h = TgHarness(app)
    await h.msg("/start")
    await h.cb(MenuAction.RESUME)
    await h.cb(
        MenuAction.CONFIRM, revision=1, key=ConfirmationAction.RESUME.value, token="token-resume"
    )
    assert app.confirmed and app.confirmed[-1].action is ConfirmationAction.RESUME

    denied = FakeApplication()
    hd = TgHarness(denied, settings_obj=_settings(admin_ids="[7]"))
    await hd.msg("/start")
    await hd.cb(MenuAction.ADMIN_PAUSE)
    await hd.dp.workflow_data["confirmations"].put(
        Confirmation("admin-denied", ConfirmationAction.GLOBAL_PAUSE, None),
        user_id=7,
        chat_id=42,
        message_id=101,
    )
    await hd.cb(
        MenuAction.CONFIRM,
        revision=1,
        key=ConfirmationAction.GLOBAL_PAUSE.value,
        token="admin-denied",
    )
    assert denied.admin_calls == []
    assert any("Операция не выполнена" in (getattr(c, "text", "") or "") for c in hd.api.calls)
    assert h.calls("AnswerCallbackQuery")


@pytest.mark.asyncio
async def test_onboarding_expiry_invalid_inputs_and_missing_application() -> None:
    h = TgHarness(FakeApplication())
    await h.start_connect()
    await h.msg("   ", mid=10)
    assert any(
        "Адрес обычного тестового кошелька не распознан" in (getattr(c, "text", "") or "")
        for c in h.api.calls
    )
    await h.msg("0xuser", mid=11)
    await h.msg("   ", mid=12)
    assert any(
        "API wallet address не распознан" in (getattr(c, "text", "") or "") for c in h.api.calls
    )
    await h.msg("0xsigner", mid=13)
    await h.msg("   ", mid=14)
    assert any("private key не распознан" in (getattr(c, "text", "") or "") for c in h.api.calls)

    he = TgHarness(FakeApplication())
    await he.msg("/start")
    await he.cb(MenuAction.CONNECT)
    await he.dp.storage.update_data(
        he.key, {"started_at": time.time() - 3600, "onboarding_mode": "connect"}
    )
    await he.cb(MenuAction.CONSENT, revision=1)
    assert await he.state() is None and he.calls("EditMessageText")

    hm = TgHarness()
    await hm.start_connect()
    await hm.submit_creds()
    assert all("private-key-value" not in str(c) for c in hm.api.calls)


@pytest.mark.asyncio
async def test_runtime_startup_metadata_error_and_private_message_error_boundary(
    monkeypatch,
) -> None:
    from copytradeaster.telegram import runtime as runtime_module

    api, _, _, rt = _lifecycle()
    monkeypatch.setattr(
        runtime_module,
        "register_commands",
        AsyncMock(side_effect=AiogramError("metadata rejected")),
    )
    await rt.startup()
    assert api.close_count == 0
    await rt.close_session()

    class BrokenDash(FakeApplication):
        async def dashboard(self, _u: int) -> DashboardDTO:
            raise ApplicationError("dashboard failed")

    he = TgHarness(BrokenDash())
    await he.msg("/start")
    assert any(
        "Временная ошибка. Попробуйте /menu ещё раз." in (getattr(c, "text", "") or "")
        for c in he.api.calls
    )


@pytest.mark.asyncio
async def test_runtime_webhook_recheck_and_stop_polling_startup_race(monkeypatch) -> None:
    from copytradeaster.telegram import runtime as runtime_module

    bot = Bot("123456:dummy", session=StubSession(webhook_url="https://example.invalid/hook"))

    async def sticky() -> WebhookInfo:
        return WebhookInfo(
            url="https://example.invalid/still-present",
            has_custom_certificate=False,
            pending_update_count=0,
        )

    monkeypatch.setattr(bot, "get_webhook_info", sticky)
    monkeypatch.setattr(bot, "delete_webhook", AsyncMock())
    with pytest.raises(RuntimeError, match="webhook remains"):
        await runtime_module.ensure_webhook_clean(bot)
    await bot.session.close()

    api, _, dp, rt = _lifecycle()
    started, stop_ev = asyncio.Event(), asyncio.Event()

    async def polling(*_a: Any, **_kw: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(dp, "start_polling", polling)
    monkeypatch.setattr(dp, "stop_polling", AsyncMock(side_effect=RuntimeError("startup race")))
    task = asyncio.create_task(rt.run(stop_ev, close_session=False))
    await started.wait()
    stop_ev.set()
    await task
    assert api.close_count == 0
    await rt.close_session()
    assert api.close_count == 1


@pytest.mark.asyncio
async def test_runtime_build_override_and_startup_failure_cleanup(monkeypatch) -> None:
    cfg = _settings(testnet_ip_whitelist_override=True)
    assert create_dispatcher(cfg, FakeApplication()) is not None
    built = TelegramRuntime.build(cfg, FakeApplication())
    await built.close_session()

    api, _, _, rt = _lifecycle()
    monkeypatch.setattr(
        TelegramRuntime, "startup", AsyncMock(side_effect=RuntimeError("startup failed"))
    )
    with pytest.raises(RuntimeError, match="startup failed"):
        await rt.run()
    assert api.close_count == 1
