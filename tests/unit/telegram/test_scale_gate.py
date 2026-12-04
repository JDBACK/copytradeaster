from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.base import StorageKey

from copytradeaster.application.models import (
    AsterState,
    Confirmation,
    ConfirmationAction,
    CopyState,
    DashboardDTO,
    PermissionsState,
    StatusDTO,
    StatusReason,
    StatusState,
    SystemState,
    UserContext,
    UserRole,
)
from copytradeaster.telegram.menu import MenuAction, MenuCallback
from copytradeaster.telegram.middleware import BoundedTaskTracker
from copytradeaster.telegram.runtime import create_dispatcher
from tests.conftest import make_settings
from tests.support import StubSession


class ScaleBotSession(StubSession):
    def __init__(self, *, expected_busy: int | None = None) -> None:
        super().__init__()
        self.sent_by_chat: dict[int, list[int]] = {}
        self.text_by_message: dict[int, str] = {}
        self.answers: list[str] = []
        self.busy_count, self._expected_busy, self.busy_reached = 0, expected_busy, asyncio.Event()

    async def make_request(self, bot: Bot, method: Any, timeout: int | None = None) -> Any:
        name = type(method).__name__
        if name == "EditMessageText" and method.message_id is None:
            raise TelegramBadRequest(method=method, message="message id is required")
        result = await super().make_request(bot, method, timeout)
        if name == "SendMessage":
            mid = result.message_id
            self.sent_by_chat.setdefault(method.chat_id, []).append(mid)
            self.text_by_message[mid] = method.text
            if method.text == "Сервис занят, повторите чуть позже.":
                self.busy_count += 1
                if self._expected_busy is not None and self.busy_count >= self._expected_busy:
                    self.busy_reached.set()
        elif name == "EditMessageText":
            self.text_by_message[method.message_id] = method.text
        elif name == "AnswerCallbackQuery":
            self.answers.append(method.callback_query_id)
        return result


class _Gate:
    def __init__(self, target: int | None) -> None:
        self.target, self.active, self.peak = target, 0, 0
        self.started, self.release = asyncio.Event(), asyncio.Event()

    async def enter(self) -> None:
        self.active += 1
        self.peak = max(self.peak, self.active)
        if self.target is not None and self.active >= self.target:
            self.started.set()
        await (asyncio.sleep(0) if self.target is None else self.release.wait())

    def leave(self) -> None:
        self.active -= 1


class ScaleApplication:
    def __init__(
        self,
        user_ids: set[int],
        *,
        dashboard_gate: int | None = None,
        status_gate: int | None = None,
    ) -> None:
        self.user_ids = user_ids
        self.copy_states = {uid: CopyState.ACTIVE for uid in user_ids}
        self.authorized: list[int] = []
        self.dashboard_calls: list[int] = []
        self.status_calls: list[int] = []
        self.confirmation_calls: list[int] = []
        self.confirmed: list[tuple[int, str | None]] = []
        self.wrong_confirmation_binding = False
        self._dash_gate, self._status_gate = _Gate(dashboard_gate), _Gate(status_gate)

    async def authorize(self, uid: int, cid: int, chat_type: str) -> UserContext:
        await asyncio.sleep(0)
        self.authorized.append(uid)
        return UserContext(
            uid, cid, UserRole.USER, allowed=uid in self.user_ids and chat_type == "private"
        )

    async def dashboard(self, uid: int) -> DashboardDTO:
        self.dashboard_calls.append(uid)
        try:
            await self._dash_gate.enter()
            return DashboardDTO(
                copy_state=self.copy_states[uid],
                system_state=SystemState.READY,
                account_id=f"acct-{uid}",
                account_masked=f"acct-{uid}",
                signer_masked=f"signer-{uid}",
                risk_percent=Decimal("0.01"),
                max_leverage=3,
                open_positions=0,
            )
        finally:
            self._dash_gate.leave()

    async def begin_confirmation(
        self, uid: int, action: ConfirmationAction, account_id: str | None = None
    ) -> Confirmation:
        await asyncio.sleep(0)
        self.confirmation_calls.append(uid)
        return Confirmation(
            f"confirm-{uid}",
            action,
            account_id or f"acct-{uid}",
            datetime.now(UTC) + timedelta(minutes=1),
        )

    async def status(self, uid: int, refresh: bool = False) -> StatusDTO:
        del refresh
        self.status_calls.append(uid)
        try:
            await self._status_gate.enter()
            return StatusDTO(
                state=StatusState.READY,
                system_state=SystemState.READY,
                copy_state=self.copy_states[uid],
                aster_state=AsterState.OK,
                permissions_state=PermissionsState.VALID,
                account_masked=f"acct-{uid}",
                reason=StatusReason.NONE,
                remediation=None,
            )
        finally:
            self._status_gate.leave()

    async def confirm_action(self, uid: int, confirmation: Confirmation) -> DashboardDTO:
        await asyncio.sleep(0)
        if confirmation.account_id != f"acct-{uid}":
            self.wrong_confirmation_binding = True
        self.confirmed.append((uid, confirmation.account_id))
        self.copy_states[uid] = CopyState.PAUSED
        return await self.dashboard(uid)


def _chat_id(uid: int) -> int:
    return 100_000 + uid


def _msg(update_id: int, uid: int, text: str) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 0,
            "chat": {"id": _chat_id(uid), "type": "private"},
            "from": {"id": uid, "is_bot": False, "first_name": f"User {uid}"},
            "text": text,
        },
    }


def _cb(update_id: int, uid: int, msg_id: int, data: str) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"query-{update_id}",
            "from": {"id": uid, "is_bot": False, "first_name": f"User {uid}"},
            "message": {
                "message_id": msg_id,
                "date": 0,
                "chat": {"id": _chat_id(uid), "type": "private"},
                "from": {"id": 999, "is_bot": True, "first_name": "Bot"},
                "text": "Aster Copy",
            },
            "chat_instance": f"chat-{uid}",
            "data": data,
        },
    }


def _skey(bot: Bot, uid: int) -> StorageKey:
    return StorageKey(bot_id=bot.id, chat_id=_chat_id(uid), user_id=uid)


def _make_scale(
    user_ids: set[int], *, limit: int = 64, expected_busy: int | None = None, **gates: int | None
):
    app = ScaleApplication(user_ids, **gates)
    sess = ScaleBotSession(expected_busy=expected_busy)
    bot, tracker = Bot("123456:dummy", session=sess), BoundedTaskTracker(limit=limit)
    cfg = make_settings(telegram_tasks_concurrency_limit=limit)
    return app, sess, bot, tracker, create_dispatcher(cfg, app, task_tracker=tracker)


@pytest.mark.asyncio
async def test_thirty_users_have_isolated_menu_fsm_confirmations_and_effects() -> None:
    user_ids = set(range(1_000, 1_030))
    app, sess, bot, tracker, dp = _make_scale(user_ids)

    await asyncio.gather(
        *(dp.feed_raw_update(bot, _msg(10_000 + u, u, "/start")) for u in user_ids)
    )
    assert app._dash_gate.peak > 1
    anchors = {u: sess.sent_by_chat[_chat_id(u)][0] for u in user_ids}

    disc_data = MenuCallback(action=MenuAction.DISCONNECT, revision=0).pack()
    await asyncio.gather(
        *(dp.feed_raw_update(bot, _cb(20_000 + u, u, anchors[u], disc_data)) for u in user_ids)
    )
    await asyncio.gather(
        *(
            dp.feed_raw_update(
                bot,
                _cb(
                    30_000 + u,
                    u,
                    anchors[u],
                    MenuCallback(
                        action=MenuAction.CONFIRM,
                        key=ConfirmationAction.DISCONNECT.value,
                        revision=1,
                        token=f"confirm-{u}",
                    ).pack(),
                ),
            )
            for u in user_ids
        )
    )

    expected_answers = {f"query-{20_000 + u}" for u in user_ids} | {
        f"query-{30_000 + u}" for u in user_ids
    }
    assert set(sess.answers) == expected_answers and len(sess.answers) == len(expected_answers)
    assert len(app.confirmed) == len(user_ids)
    assert set(app.confirmed) == {(u, f"acct-{u}") for u in user_ids}
    assert not app.wrong_confirmation_binding
    assert {u: app.dashboard_calls.count(u) for u in user_ids} == dict.fromkeys(user_ids, 3)
    assert set(app.confirmation_calls) == user_ids

    menu = dp.workflow_data["menu"]
    for u in user_ids:
        anchor = anchors[u]
        st = await menu.sessions.get(u, _chat_id(u), anchor)
        assert st is not None
        assert (st.user_id, st.chat_id, st.message_id, st.revision) == (u, _chat_id(u), anchor, 2)
        assert f"Счёт: acct-{u}" in sess.text_by_message[anchor]
        assert await dp.storage.get_state(_skey(bot, u)) is None
        assert await dp.storage.get_data(_skey(bot, u)) == {}

    confirmations = dp.workflow_data["confirmations"]
    await confirmations.purge()
    assert confirmations._items == {}
    assert tracker.active_count == 0


@pytest.mark.asyncio
async def test_thirty_users_route_fresh_inline_actions_while_handlers_are_in_flight() -> None:
    user_ids = set(range(1_100, 1_130))
    app, sess, bot, tracker, dp = _make_scale(
        user_ids, dashboard_gate=len(user_ids), status_gate=len(user_ids)
    )
    status_data = MenuCallback(action=MenuAction.STATUS, revision=0).pack()

    async def open_then_route(uid: int) -> None:
        await dp.feed_raw_update(bot, _msg(50_000 + uid, uid, "/start"))
        anchor = sess.sent_by_chat[_chat_id(uid)][0]
        await dp.feed_raw_update(bot, _cb(60_000 + uid, uid, anchor, status_data))

    tasks = [asyncio.create_task(open_then_route(u)) for u in user_ids]
    await asyncio.wait_for(app._dash_gate.started.wait(), timeout=1)
    assert app._dash_gate.peak == len(user_ids)
    app._dash_gate.release.set()
    await asyncio.wait_for(app._status_gate.started.wait(), timeout=1)
    assert app._status_gate.peak == len(user_ids)
    assert tracker.active_count == len(user_ids)
    expected_answers = {f"query-{60_000 + u}" for u in user_ids}
    assert set(sess.answers) == expected_answers and len(sess.answers) == len(expected_answers)

    app._status_gate.release.set()
    await asyncio.gather(*tasks)

    assert set(app.status_calls) == user_ids and len(app.status_calls) == len(user_ids)
    menu = dp.workflow_data["menu"]
    for u in user_ids:
        anchor = sess.sent_by_chat[_chat_id(u)][0]
        st = await menu.sessions.get(u, _chat_id(u), anchor)
        assert st is not None
        assert (st.user_id, st.chat_id, st.message_id, st.revision) == (u, _chat_id(u), anchor, 1)
        assert sess.text_by_message[anchor].startswith("Статус")
        assert await dp.storage.get_state(_skey(bot, u)) is None
        assert await dp.storage.get_data(_skey(bot, u)) == {}

    assert tracker.active_count == 0
    await dp.emit_shutdown()


@pytest.mark.asyncio
async def test_hundred_user_burst_has_deterministic_backpressure_and_drains() -> None:
    user_ids, limit = set(range(2_000, 2_100)), 8
    app, sess, bot, tracker, dp = _make_scale(
        user_ids, limit=limit, expected_busy=len(user_ids) - limit, dashboard_gate=limit
    )
    burst = [
        asyncio.create_task(dp.feed_raw_update(bot, _msg(40_000 + u, u, "/start")))
        for u in user_ids
    ]
    await asyncio.wait_for(app._dash_gate.started.wait(), timeout=1)
    await asyncio.wait_for(sess.busy_reached.wait(), timeout=1)
    assert tracker.active_count == limit

    app._dash_gate.release.set()
    await asyncio.gather(*burst)
    await tracker.drain(timeout=0.2)

    ok_users = set(app.dashboard_calls)
    assert len(ok_users) == limit
    assert sess.busy_count == len(user_ids) - limit
    assert tracker.active_count == 0
    assert all(u in user_ids for u in app.authorized)
    assert set(app.authorized) == ok_users

    for u in user_ids:
        sent = sess.sent_by_chat[_chat_id(u)]
        assert len(sent) == 1
        text = sess.text_by_message[sent[0]]
        if u in ok_users:
            assert text.startswith("Aster Copy") and f"Счёт: acct-{u}" in text
        else:
            assert text == "Сервис занят, повторите чуть позже."
        assert await dp.storage.get_state(_skey(bot, u)) is None
        assert await dp.storage.get_data(_skey(bot, u)) == {}

    confirmations = dp.workflow_data["confirmations"]
    await confirmations.purge()
    assert confirmations._items == {}
    tracker.close_admission()
    await tracker.drain(timeout=0.2)
    assert not tracker.accepting and tracker.active_count == 0
    await dp.emit_shutdown()

    r_app, r_sess, r_bot, r_tracker, r_dp = _make_scale({3_000}, limit=limit)
    await r_dp.feed_raw_update(r_bot, _msg(70_000, 3_000, "/start"))
    assert r_app.dashboard_calls == [3_000]
    assert r_sess.text_by_message and r_tracker.active_count == 0
    r_tracker.close_admission()
    await r_tracker.drain(timeout=0.2)
    await r_dp.emit_shutdown()
    await r_bot.session.close()
