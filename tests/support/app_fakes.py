"""ApplicationProtocol and aiogram BaseSession doubles for Telegram and Mini App tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message, WebhookInfo

from copytradeaster.application import models as _m

_AT = datetime(2026, 8, 31, 12, 41, tzinfo=UTC)
_ADM_CONF = frozenset(
    getattr(_m.ConfirmationAction, k)
    for k in ("EMERGENCY", "GLOBAL_PAUSE", "GLOBAL_RESUME", "GLOBAL_EMERGENCY")
)
_APP_LISTS = (
    "authorize_calls dashboard_calls positions_calls activity_calls notifications_calls"
    " set_notifications_calls prepare_calls submit_calls resume_attempt_calls builder_calls"
    " history_calls status_refreshes pause_calls resume_calls begin_calls confirm_calls"
    " confirmed connected replaced updated_risk admin_calls"
)
_ADM_OPS = {
    "admin_dashboard": (None, _m.SystemState.READY, False, False),
    "admin_pause": ("pause", _m.SystemState.READY, True, False),
    "admin_resume": ("resume", _m.SystemState.READY, False, False),
    "admin_emergency": ("emergency", _m.SystemState.DEGRADED, False, True),
}
_READ_ATTRS = {"miniapp_session": "session_dto", "notification_settings": "notifications_dto"}
_READ_OPS = frozenset((*_READ_ATTRS, "positions", "risk", "risk_preview", "dashboard"))
_N1 = ("user_id_seen", "fail_with", "submit_fail_with", "resume_fail_with")
_NONES = (*_N1, "set_notifications_fail_with", "status_dto", "builder_dto", "access_request_value")
_D1 = (*_ADM_OPS, *_READ_OPS, "admin_reconcile", "connect_direct", "replace_direct", "update_risk")
_D2 = ("trades", "trade", "trade_events", "activity_feed", "access_request", "admin_followers")
_D3 = ("admin_access_requests", "builder_prepare", "builder_submit", "builder_resume_attempt")
_D4 = ("account_builder", "builder_reauthorize_prepare", "builder_reauthorize_submit")
_DYN_OPS = frozenset((*_D1, *_D2, *_D3, *_D4, "miniapp_recover_runtime"))


class StubSession(BaseSession):
    """Real-BaseSession aiogram double for dispatcher update tests."""

    def __init__(self, **kw: Any) -> None:
        super().__init__()
        self.calls: list[Any] = []
        self.messages: dict[int, str] = {}
        self.next_message_id, self.close_count = 100, 0
        self.webhook_url = kw.get("webhook_url", "")
        self.delete_fails, self.edit_failure = kw.get("delete_fails", False), kw.get("edit_failure")
        self.send_failure_chat_ids = set(kw.get("send_failure_chat_ids") or ())

    async def make_request(self, bot: Bot, method: Any, timeout: int | None = None) -> Any:
        self.calls.append(method)
        name = type(method).__name__
        if name in {"SendMessage", "EditMessageText"}:
            if name == "SendMessage" and method.chat_id in self.send_failure_chat_ids:
                raise RuntimeError("simulated send failure")
            if name == "EditMessageText" and self.edit_failure is not None:
                raise TelegramBadRequest(method=method, message=self.edit_failure)
            if name == "SendMessage":
                self.next_message_id += 1
                mid, cid = self.next_message_id, method.chat_id
            else:
                mid, cid = method.message_id or self.next_message_id, method.chat_id or 42
            self.messages[mid] = method.text
            chat = {"id": cid, "type": "private"}
            body = {"message_id": mid, "date": 0, "chat": chat, "text": method.text}
            return Message.model_validate(
                {**body, "reply_markup": method.reply_markup}, context={"bot": bot}
            )
        if name == "GetWebhookInfo":
            return WebhookInfo(
                url=self.webhook_url, has_custom_certificate=False, pending_update_count=0
            )
        if name == "DeleteWebhook":
            self.webhook_url = ""
        if name == "DeleteMessage" and self.delete_fails:
            raise TelegramBadRequest(method=method, message="delete failed")
        return True

    async def close(self) -> None:
        self.close_count += 1

    async def stream_content(self, *args: Any, **kwargs: Any) -> AsyncIterator[bytes]:
        yield b""


def _trade_item() -> _m.TradeListItem:
    a = ("ref-1", "BTCUSDT", "BTC", _m.PositionSide.LONG, _m.TradeState.CLOSED)
    b = (_m.EpisodeSource.COPY, _AT, _AT, "2", "40", None, _m.HistoryQuality.COMPLETE)
    return _m.TradeListItem(*a, *b)


class FakeApplication:
    """Unified ApplicationProtocol double serving both Telegram and Mini App unit tests."""

    _DYN = _DYN_OPS

    def __init__(self, **ov: Any) -> None:
        dh = (_m.CopyState.PAUSED, _m.SystemState.READY, "tg-777", "0xABC…DEF", "0x111…222")
        ah = (_m.ActivityCategory.TRADE, "Открыта позиция BTCUSDT", _m.ActivityStatus.COMPLETED)
        ai = _m.ActivityItem(*ah, "BTCUSDT", _AT, None, None)
        af = _m.AdminFollowerItem("tg-11", 11, "0x1234…abcd", _m.CopyState.ACTIVE, Decimal("0.01"))
        s0 = _m.MiniAppSessionDTO(
            777, _m.MiniAppAccessState.APPROVED, "testnet", account_connected=False
        )
        flags = {"allowed": True, "copy_state": _m.CopyState.EMPTY, "notifications": True}
        flags |= {"dynamic_dashboard": False, "reject_admin_confirmations": False}
        d1 = {
            "session_dto": s0,
            "dashboard_dto": _m.DashboardDTO(*dh, Decimal("1.5"), 75, 2, _AT, is_admin=False),
        }
        d2 = {
            "positions_dto": _m.PositionPageDTO(),
            "notifications_dto": _m.NotificationSettingsDTO(),
        }
        d3 = {
            "activity_dto": _m.ActivityPage((ai,), 0, False, True, _m.ActivityFilter.ALL),
            "risk_dto": _m.RiskDTO(Decimal("0.01")),
            "risk_preview_dto": _m.RiskPreviewDTO(
                Decimal("1000"), (), _AT, _m.SnapshotFreshness.FRESH
            ),
        }
        lists = {
            **{k: [] for k in _APP_LISTS.split()},
            "allowed_users": [],
            "disabled_users": set(),
            "admin_follower_items": [af],
        }
        self.__dict__.update({**dict.fromkeys(_NONES), **flags, **d1, **d2, **d3, **lists})
        self.authorized, self.pauses = self.authorize_calls, self.pause_calls
        self.__dict__.update(ov)

    def _check(self, err: Exception | None = None) -> None:
        if (exc := err or self.fail_with) is not None:
            raise exc

    def _dash(self) -> _m.DashboardDTO:
        if not self.dynamic_dashboard:
            return self.dashboard_dto
        on = self.copy_state is not _m.CopyState.EMPTY
        ids = ("tg-7", "0x1234…abcd", "0xabcd…1234") if on else (None, None, None)
        return _m.DashboardDTO(self.copy_state, _m.SystemState.READY, *ids, Decimal("0.01"), 3, 0)

    def __getattr__(self, name: str) -> Any:
        if name in self._DYN:

            async def _fn(uid: int, *args: Any, **kw: Any) -> Any:
                return await self._run_op(name, uid, *args, **kw)

            return _fn
        raise AttributeError(name)

    async def _run_op(self, name: str, uid: int, *args: Any, **kw: Any) -> Any:
        if name in _ADM_OPS:
            tag, st, gp, ge = _ADM_OPS[name]
            if tag is not None:
                self.admin_calls.append(tag)
            return _m.AdminDashboardDTO(system_state=st, global_pause=gp, global_emergency=ge)
        if name == "admin_reconcile":
            aid = (args[0] if args else kw.get("account_id")) or "all"
            self.admin_calls.append(f"reconcile:{aid}")
            return _m.AdminDashboardDTO(system_state=_m.SystemState.READY)
        if name in {"connect_direct", "replace_direct"}:
            (self.connected if name == "connect_direct" else self.replaced).append(args[0])
            self.copy_state = _m.CopyState.PAUSED
            return _m.OnboardingResult("tg-7", "0x1234…abcd", "0xabcd…1234", paused=True)
        if name in {"trades", "trade", "trade_events", "activity_feed"}:
            rec = (name, uid, *args, kw) if kw or not args else (name, uid, *args)
            self.history_calls.append(rec)
            self._check()
            if name == "trades":
                return _m.TradeListPage((_trade_item(),), None, _AT)
            if name == "trade":
                nums = ("2", "2", "0", "100", "140")
                return _m.TradeDetailDTO(_trade_item(), *nums, 3600000, 1, "BOTH")
            if name == "trade_events":
                ev = _m.TradeEventItem("e1", "POSITION_CLOSED", "ref-1", _AT, {"symbol": "BTCUSDT"})
                return _m.TradeEventsPage((), (ev,), None)
            return _m.ActivityFeedPage((), None, 0, 0, ())
        if name in _READ_OPS:
            self.user_id_seen = uid
            if name in {"dashboard", "positions"}:
                getattr(self, f"{name}_calls").append(uid)
            elif name == "notification_settings":
                self.notifications_calls.append(uid)
            self._check()
            if name == "dashboard":
                return self._dash()
            if name == "notification_settings" and self.dynamic_dashboard:
                return _m.NotificationSettingsDTO(enabled=self.notifications)
            return getattr(self, _READ_ATTRS.get(name, f"{name}_dto"))
        if name == "builder_prepare":
            self.prepare_calls.append((uid, args[0]))
            self._check()
            return _m.BuilderPrepareDTO(pending_id="pid-1", user_masked="0xABC…DEF", eip712={})
        if name == "builder_reauthorize_prepare":
            self.prepare_calls.append(uid)
            self._check()
            return _m.BuilderPrepareDTO(pending_id="reauth-test-1", builder_name="copytradeaster")
        if name == "account_builder":
            self.builder_calls.append((uid, kw.get("refresh", args[0] if args else False)))
            self._check()
            if self.builder_dto is None:
                raise RuntimeError("builder_dto not configured")
            return self.builder_dto
        if name in {"builder_submit", "builder_resume_attempt", "builder_reauthorize_submit"}:
            if name == "builder_resume_attempt":
                self.resume_attempt_calls.append(uid)
                self._check(self.submit_fail_with)
                self.submit_calls.append((uid, "server-owned", ""))
            else:
                self.submit_calls.append((uid, args[0], args[1]))
                self._check(self.submit_fail_with)
            if name == "builder_reauthorize_submit":
                h = ("tg-777", "0x1111…1111", "0x2222…2222", "copytradeaster", "0.0001")
                return _m.BuilderReauthorizedDTO(*h, 2_000_000_000_000, True)
            h = ("tg-777", "0xABC…DEF", "0x111…222", "copytradeaster", "0.0001")
            return _m.BuilderOnboardedDTO(*h, "ONE_WAY", Decimal("1000"), 0, True)
        if name == "miniapp_recover_runtime":
            self.user_id_seen = uid
            self._check()
            h = (
                uid,
                _m.MiniAppAccessState.APPROVED,
                "testnet",
                _m.MiniAppConnectionState.CONNECTED,
            )
            return _m.MiniAppSessionDTO(*h, True)
        if name == "access_request":
            return self.access_request_value
        if name == "admin_followers":
            pg = kw.get("page", args[0] if args else 0)
            return _m.AdminFollowerPage(items=tuple(self.admin_follower_items), page=pg)
        if name == "admin_access_requests":
            v, pg = self.access_request_value, kw.get("page", args[0] if args else 0)
            ok = v is not None and v.status is _m.AccessRequestStatus.PENDING
            return _m.AdminAccessRequestPage(items=(v,) if ok else (), page=pg)
        if name == "update_risk":
            self.updated_risk.append(args[0])
            return await self.risk(uid)
        raise AttributeError(name)

    async def authorize(self, uid: int, cid: int, chat_type: str) -> _m.UserContext:
        self.authorize_calls.append((uid, cid, chat_type))
        self._check()
        return _m.UserContext(uid, cid, _m.UserRole.USER, None, self.allowed)

    async def submit_access_request(
        self, uid: int, cid: int, *, username: str | None, display_name: str | None
    ) -> _m.AccessRequestDTO:
        if self.access_request_value is None:
            h = (1, uid, cid, _m.AccessRequestStatus.PENDING, username, display_name)
            self.access_request_value = _m.AccessRequestDTO(*h, datetime.now(UTC), created=True)
        return self.access_request_value

    async def status(self, uid: int, refresh: bool = False) -> _m.StatusDTO:
        self.user_id_seen = uid
        self.status_refreshes.append(refresh)
        self._check()
        if self.status_dto is not None:
            return self.status_dto
        p = _m.PermissionSummary(can_perp_trade=True, whitelist_ok=True)
        s = (_m.StatusState.READY, _m.SystemState.READY, self.copy_state, _m.AsterState.OK)
        v = _m.PermissionsState.VALID
        return _m.StatusDTO(
            *s, v, "0x1234…abcd", "0xabcd…1234", 0, p, reason=_m.StatusReason.NONE, remediation=None
        )

    async def activity(
        self, uid: int, page: int = 0, filter: _m.ActivityFilter = _m.ActivityFilter.ALL
    ) -> _m.ActivityPage:
        self.user_id_seen = uid
        self.activity_calls.append((uid, page, filter))
        self._check()
        return self.activity_dto

    async def set_notifications(self, uid: int, enabled: bool) -> _m.NotificationSettingsDTO:
        self.user_id_seen, self.notifications = uid, enabled
        self.set_notifications_calls.append((uid, enabled))
        self._check(self.set_notifications_fail_with)
        n = self.notifications_dto
        return _m.NotificationSettingsDTO(enabled, n.last_delivery_at, n.pending, n.failed)

    async def pause(self, uid: int) -> _m.DashboardDTO:
        self.pause_calls.append(uid)
        self.copy_state = _m.CopyState.PAUSED
        return self._dash()

    async def resume(self, uid: int, confirmation: Any = None) -> _m.DashboardDTO:
        self.resume_calls.append((uid, confirmation))
        if self.resume_fail_with and confirmation is None:
            raise self.resume_fail_with
        self.copy_state = _m.CopyState.ACTIVE
        return self._dash()

    async def begin_confirmation(
        self, uid: int, action: _m.ConfirmationAction, account_id: str | None = None
    ) -> _m.Confirmation:
        if self.reject_admin_confirmations and action in _ADM_CONF:
            raise _m.AuthorizationError("action is not allowed for this role")
        self.begin_calls.append((uid, action))
        dyn = self.dynamic_dashboard
        exp = (
            datetime.now(UTC) + timedelta(seconds=60)
            if dyn
            else datetime(2026, 8, 31, 13, 0, tzinfo=UTC)
        )
        return _m.Confirmation(f"token-{action.value}" if dyn else "tok-1", action, account_id, exp)

    async def confirm_action(self, uid: int, conf: _m.Confirmation) -> _m.DashboardDTO:
        self.confirm_calls.append((uid, conf))
        self.confirmed.append(conf)
        if conf.action is _m.ConfirmationAction.RESUME:
            self.copy_state = _m.CopyState.ACTIVE
        return self._dash()

    async def admin_users(self, uid: int, page: int = 0) -> _m.AdminUserPage:
        items = tuple(
            _m.AdminUserItem(t, False, access_enabled=t not in self.disabled_users)
            for t in self.allowed_users
        )
        return _m.AdminUserPage(items=items, page=page)

    async def admin_allow_user(self, uid: int, target: int) -> _m.AdminUserPage:
        if target not in self.allowed_users:
            self.allowed_users.append(target)
        return await self.admin_users(uid)

    async def admin_set_user_access(self, uid: int, target: int, enabled: bool) -> _m.AdminUserPage:
        (self.disabled_users.discard if enabled else self.disabled_users.add)(target)
        return await self.admin_users(uid)

    async def admin_decide_access(
        self, uid: int, req_id: int, *, approve: bool
    ) -> _m.AccessRequestDTO:
        assert self.access_request_value is not None
        c = self.access_request_value
        chg = c.status is _m.AccessRequestStatus.PENDING
        st = (
            (_m.AccessRequestStatus.APPROVED if approve else _m.AccessRequestStatus.REJECTED)
            if chg
            else c.status
        )
        h = (c.request_id, c.user_id, c.chat_id, st, c.username, c.display_name, c.requested_at)
        dec = datetime.now(UTC) if chg else c.decided_at
        self.access_request_value = _m.AccessRequestDTO(*h, dec, decision_changed=chg)
        return self.access_request_value
