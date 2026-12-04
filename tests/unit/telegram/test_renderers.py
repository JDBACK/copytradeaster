from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from copytradeaster.application.models import (
    ActivityFeedPage,
    AdminDashboardDTO,
    AdminFollowerItem,
    AdminFollowerPage,
    AdminUserItem,
    AdminUserPage,
    AsterState,
    Confirmation,
    ConfirmationAction,
    CopyState,
    DashboardDTO,
    NotificationSettingsDTO,
    PendingOperation,
    PermissionsState,
    PermissionSummary,
    RiskDTO,
    StatusDTO,
    StatusReason,
    StatusRemediation,
    StatusState,
    SystemState,
    TradeEventItem,
)
from copytradeaster.onboarding.errors import OnboardingErrorCode
from copytradeaster.telegram.menu import (
    MenuAction,
    MenuCallback,
    MenuEngine,
    MenuSession,
    MenuSessionStore,
    MenuView,
    Screen,
    callback_bytes,
    render_account,
    render_activity,
    render_admin,
    render_admin_followers,
    render_admin_user_confirmation,
    render_admin_users,
    render_confirmation,
    render_dashboard,
    render_error,
    render_help,
    render_notifications,
    render_onboarding_error,
    render_onboarding_expired,
    render_onboarding_intro,
    render_risk,
    render_status,
)


def _buttons(view) -> list:
    return [b for row in view.markup.inline_keyboard for b in row]


def _callbacks(view) -> list[MenuCallback]:
    return [MenuCallback.unpack(b.callback_data) for b in _buttons(view) if b.callback_data]


def _actions(view) -> set[MenuAction]:
    return {cb.action for cb in _callbacks(view)}


def _texts(view) -> set[str]:
    return {b.text for b in _buttons(view)}


def _retry_cb(view) -> MenuCallback:
    return next(cb for cb in _callbacks(view) if cb.action is MenuAction.ONBOARDING_RETRY)


def test_empty_dashboard_exposes_admin_only_for_admin() -> None:
    regular = render_dashboard(DashboardDTO(copy_state=CopyState.EMPTY))
    admin = render_dashboard(DashboardDTO(copy_state=CopyState.EMPTY, is_admin=True))
    assert MenuAction.ADMIN not in _actions(regular)
    assert MenuAction.ADMIN in _actions(admin)
    assert _actions(admin) >= {MenuAction.CONNECT, MenuAction.HOW, MenuAction.SECURITY}
    assert "Вы управляете счётом-источником" in admin.text


def test_status_renders_permissions_as_tri_state_and_surfaces_safe_notices() -> None:
    view = render_status(
        StatusDTO(
            state=StatusState.DEGRADED,
            system_state=SystemState.DEGRADED,
            copy_state=CopyState.BLOCKED,
            aster_state=AsterState.OK,
            permissions_state=PermissionsState.STALE,
            permissions=PermissionSummary(
                can_read=None,
                can_perp_trade=True,
                can_withdraw=False,
                whitelist_ok=None,
                warning="Проверка прав устарела.",
            ),
            reason=StatusReason.PERMISSION_STALE,
            remediation=StatusRemediation.REFRESH,
        )
    )
    for snippet in (
        "чтение неизвестно",
        "торговля да",
        "вывод средств нет",
        "ограничение по IP неизвестно",
        "Проверка прав устарела.",
        "Нажмите «Обновить» для повторной проверки.",
    ):
        assert snippet in view.text
    assert view.text.count("Проверка прав устарела.") == 1


def test_status_and_dashboard_deduplicate_permission_unavailable_notice() -> None:
    status_view = render_status(
        StatusDTO(
            state=StatusState.STALE,
            system_state=SystemState.READY,
            copy_state=CopyState.ACTIVE,
            aster_state=AsterState.OK,
            permissions_state=PermissionsState.UNAVAILABLE,
            permissions=PermissionSummary(warning="permission_check_unavailable"),
            reason=StatusReason.PERMISSION_UNAVAILABLE,
            remediation=StatusRemediation.REFRESH,
        )
    )
    assert status_view.text.count("Права подключения пока не проверены.") == 1
    assert "Нажмите «Обновить» для повторной проверки." in status_view.text

    dash_view = render_dashboard(
        DashboardDTO(
            copy_state=CopyState.ACTIVE,
            message="permission_check_unavailable",
            permission=PermissionSummary(warning="permission_check_unavailable"),
        )
    )
    assert dash_view.text.count("Права подключения пока не проверены.") == 1


def test_status_blocked_for_invalid_permissions_points_back_to_bot() -> None:
    view = render_status(
        StatusDTO(
            state=StatusState.BLOCKED,
            permissions_state=PermissionsState.BLOCKED,
            reason=StatusReason.PERMISSION_INVALID,
            remediation=StatusRemediation.OPEN_BOT,
        )
    )
    assert "требуется действие" in view.text
    assert "отклонены" in view.text
    assert "Права подключения отклонены. Продолжите в чате с ботом." in view.text


def test_empty_dashboard_surfaces_notice_as_plain_bounded_text() -> None:
    view = render_dashboard(
        DashboardDTO(
            copy_state=CopyState.EMPTY,
            message="<b>Связь временно недоступна</b>.",
            permission=PermissionSummary(warning="Проверьте статус позже."),
            risk_percent=Decimal("0.01"),
        )
    )
    assert "<b>Связь временно недоступна</b>." in view.text
    assert "Проверьте статус позже." in view.text
    assert len(view.text) <= 4096

    translated = render_dashboard(
        DashboardDTO(
            copy_state=CopyState.PAUSED,
            message="global pause is active",
            permission=PermissionSummary(warning="permission_check_pending"),
        )
    )
    assert "Включена общая пауза новых входов." in translated.text
    assert "Проверка прав подключения ещё не завершена." in translated.text
    assert "permission_check" not in translated.text


def test_follower_ui_exposes_only_risk_and_exchange_managed_leverage() -> None:
    risk = render_risk(RiskDTO(risk_percent=Decimal("0.01")))
    account = render_account(
        DashboardDTO(
            copy_state=CopyState.ACTIVE,
            account_id="copyc1",
            account_masked="0x1234…abcd",
            signer_masked="0xabcd…1234",
        )
    )
    assert "Плечо: автоматически, максимум для актива" in risk.text
    for forbidden in ("Маржа", "Изменить плечо", "Изменить отклонение"):
        assert forbidden not in risk.text
    assert {cb.key for cb in _callbacks(risk)}.isdisjoint({"leverage", "deviation"})
    assert "Аварийно" not in account.text


def test_confirmation_renderer_keeps_documented_token_within_callback_budget() -> None:
    token = "t" * 16
    view = render_confirmation(
        Confirmation(token=token, action=ConfirmationAction.GLOBAL_EMERGENCY, account_id=None),
        revision=999,
    )
    cb = next(c for c in _callbacks(view) if c.action is MenuAction.CONFIRM)
    assert len(token) == 16
    assert cb.token == token
    assert callback_bytes(cb) <= 64


def test_admin_confirmation_copy_states_scope_and_consequence() -> None:
    view = render_confirmation(
        Confirmation(token="t" * 16, action=ConfirmationAction.GLOBAL_EMERGENCY, account_id=None)
    )
    assert "всех счетах подписчиков" in view.text
    assert "Копирование останется на паузе" in view.text
    confirm_text = next(
        b.text
        for b in _buttons(view)
        if b.callback_data and MenuCallback.unpack(b.callback_data).action is MenuAction.CONFIRM
    )
    assert "глобальное закрытие" in confirm_text.lower()


def test_renderers_cover_degraded_activity_notifications_help_and_admin_resume() -> None:
    degraded = render_dashboard(
        DashboardDTO(
            copy_state=CopyState.DEGRADED,
            system_state=SystemState.STALE,
            account_masked="0x1234…abcd",
            signer_masked="0xabcd…1234",
            risk_percent=Decimal("0.015"),
            max_leverage=7,
            open_positions=2,
            updated_at=datetime(2026, 8, 24, 9, 30, tzinfo=UTC),
            is_admin=True,
        )
    )
    assert "Нужна проверка" in degraded.text
    assert {MenuAction.STATUS_REFRESH, MenuAction.ADMIN} <= _actions(degraded)

    activity = render_activity(
        ActivityFeedPage(
            items=(
                TradeEventItem(
                    event_ref="evt-1",
                    kind="POSITION_CLOSED",
                    trade_ref="ref-1",
                    occurred_at=datetime(2026, 8, 24, 9, 0, tzinfo=UTC),
                    facts={"symbol": "BTCUSDT"},
                    text="Закрыта BTCUSDT · LONG",
                ),
            ),
            next_cursor="v1:cursor",
            high_water=7,
            latest_seq=7,
            pending=(PendingOperation("BTCUSDT", "MARKET_OPEN", "UNKNOWN", 12),),
        ),
        revision=2,
        page=2,
        miniapp_public_url="https://example.com",
    )
    assert "Закрыта BTCUSDT · LONG" in activity.text
    assert "Проверяем результат" in activity.text
    assert MenuAction.PAGE in _actions(activity)
    (link,) = [b for b in _buttons(activity) if b.web_app is not None]
    assert link.web_app is not None and "trade=ref-1" in link.web_app.url

    assert "Подтверждённых событий пока нет." in render_activity(ActivityFeedPage()).text

    notif = render_notifications(NotificationSettingsDTO(enabled=False, pending=3, failed=1))
    assert "выключены" in notif.text
    assert "Включить уведомления" in _texts(notif)

    sec = render_help(security=True)
    assert sec.screen.value == "security"
    assert "private key, показанный под API wallet address" in sec.text

    admin = render_admin(AdminDashboardDTO(global_pause=True, global_emergency=False))
    assert "▶️ Снять глобальную паузу" in _texts(admin)
    assert {
        MenuAction.ADMIN_RESUME,
        MenuAction.ADMIN_USERS,
        MenuAction.ADMIN_FOLLOWERS,
    } <= _actions(admin)


def test_admin_user_and_follower_screens_are_plain_bounded_and_actionable() -> None:
    users = render_admin_users(
        AdminUserPage(
            items=(AdminUserItem(123456789, account_connected=True),),
            page=1,
            has_previous=True,
            has_next=True,
        )
    )
    assert "123456789 · вход в меню открыт" in users.text
    assert "счёт подключён" in users.text
    assert {
        MenuAction.ADMIN_USER_ADD,
        MenuAction.ADMIN_USER_TOGGLE,
        MenuAction.ADMIN_USERS,
        MenuAction.ADMIN,
    } <= _actions(users)

    followers = render_admin_followers(
        AdminFollowerPage(
            items=(AdminFollowerItem("tg-7", 7, "0x1234…abcd", CopyState.ACTIVE, Decimal("0.01")),)
        )
    )
    assert "0x1234…abcd" in followers.text
    assert "tg-7" not in followers.text
    assert MenuAction.ADMIN_FOLLOWER_RECONCILE in _actions(followers)

    conf = render_admin_user_confirmation(123456789)
    assert "Админские права ему не выдаются" in conf.text
    assert MenuAction.ADMIN_USER_ALLOW in _actions(conf)


def test_onboarding_intro_uses_a_user_visible_aster_vocabulary() -> None:
    view = render_onboarding_intro()
    for required in (
        "Перед подключением",
        "Aster testnet → Settings → Position mode → Hedge Mode",
        "Perps",
        "адрес обычного тестового кошелька",
        "API wallet address",
        "private key",
        "авторизуйте API wallet подписью обычного кошелька",
        "Perps (canPerpTrade) и чтение",
        "вывод средств выключите",
        "нет открытых позиций и ордеров",
    ):
        assert required in view.text
    assert (
        "каждое из трёх сообщений с данными бот удаляет сразу после чтения, до проверки"
        in view.text.casefold()
    )
    for forbidden in ("Маржа", "□", "User", "Signer"):
        assert forbidden not in view.text
    for forbidden_ci in ("margin", "flat"):
        assert forbidden_ci not in view.text.casefold()


@pytest.mark.parametrize("code", list(OnboardingErrorCode))
def test_onboarding_error_renderer_is_typed_actionable_and_secret_safe(
    code: OnboardingErrorCode,
) -> None:
    view = render_onboarding_error(code, revision=7)
    assert view.screen.value == "onboarding_error"
    assert _actions(view) >= {MenuAction.ONBOARDING_RETRY, MenuAction.HOME}
    assert {"🔄 Попробовать снова", "⌂ На главную"} <= _texts(view)
    for forbidden in ("User", "Signer", "private-key-value", "0x" + "11" * 20):
        assert forbidden not in view.text
    for forbidden_ci in ("flat", "exchange"):
        assert forbidden_ci not in view.text.casefold()


def test_typed_onboarding_errors_use_exact_aster_labels() -> None:
    perps = render_onboarding_error(OnboardingErrorCode.AGENT_PERP_PERMISSION)
    assert "Perps" in perps.text
    assert "настройки создаваемого API wallet" in perps.text
    assert "perpetual trading" not in perps.text
    hedge = render_onboarding_error(OnboardingErrorCode.POSITION_MODE_MISMATCH)
    assert "Settings → Position mode → Hedge Mode" in hedge.text


def test_onboarding_expired_renderer_is_a_clean_recovery_card() -> None:
    view = render_onboarding_expired(revision=4, replacement=True)
    assert view.screen.value == "onboarding_error"
    assert "Сессия подключения истекла" in view.text
    assert "Введённые значения не сохранены" in view.text
    assert "🔄 Попробовать снова" in _texts(view)
    retry = _retry_cb(view)
    assert (retry.key, retry.revision) == ("replace", 4)


def test_onboarding_error_renderer_keeps_replacement_mode_in_retry_callback() -> None:
    view = render_onboarding_error(
        OnboardingErrorCode.AGENT_NOT_FOUND, revision=11, replacement=True
    )
    retry = _retry_cb(view)
    assert "Замена подключения не выполнена" in view.text
    assert (retry.key, retry.revision) == ("replace", 11)


def test_menu_engine_defaults_and_text_limits_are_deterministic() -> None:
    assert (
        len(MenuView(Screen.HOME, "x" * 5000, render_error("ok").markup, revision=1).text) == 4094
    )

    engine = MenuEngine()

    async def _render_all():
        return (
            await engine.dashboard(1),
            await engine.status(1),
            await engine.risk(1),
            await engine.activity(1),
            await engine.notifications(1),
            await engine.admin(1),
        )

    screens = [v.screen for v in asyncio.run(_render_all())]
    assert screens == [
        Screen.HOME,
        Screen.STATUS,
        Screen.RISK,
        Screen.ACTIVITY,
        Screen.NOTIFICATIONS,
        Screen.ADMIN,
    ]

    store = MenuSessionStore()
    asyncio.run(store.remember(MenuSession(1, 2, 3, Screen.HOME, 4, datetime.now(UTC))))
    assert asyncio.run(store.accept_revision(1, 2, 3, 4))
    assert not asyncio.run(store.accept_revision(1, 2, 3, 5))
