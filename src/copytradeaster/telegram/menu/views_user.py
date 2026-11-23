"""Follower-facing Telegram menu view renderers and shared formatting helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from aiogram.utils.keyboard import InlineKeyboardBuilder

from copytradeaster.application.models import (
    ActivityFeedPage,
    AsterState,
    Confirmation,
    ConfirmationAction,
    CopyState,
    DashboardDTO,
    NotificationSettingsDTO,
    PermissionsState,
    RiskDTO,
    StatusDTO,
    StatusReason,
    StatusRemediation,
    StatusState,
    SystemState,
)
from copytradeaster.notifications.worker import trade_keyboard
from copytradeaster.telegram.menu.callbacks import MenuAction, Screen, _cb
from copytradeaster.telegram.menu.sessions import MenuView

_SYSTEM_ICONS: dict[SystemState, str] = {
    SystemState.READY: "🟢",
    SystemState.STALE: "🟠",
    SystemState.DEGRADED: "🟠",
    SystemState.UNKNOWN: "⚪",
}
_SYSTEM_LABELS: dict[SystemState, str] = {
    SystemState.READY: "работает",
    SystemState.STALE: "данные устарели",
    SystemState.DEGRADED: "нужна проверка",
    SystemState.UNKNOWN: "неизвестно",
}
_COPY_LABELS: dict[CopyState, str] = {
    CopyState.EMPTY: "счёт не подключён",
    CopyState.ACTIVE: "включено",
    CopyState.PAUSED: "новые входы на паузе",
    CopyState.DEGRADED: "нужна проверка",
    CopyState.BLOCKED: "недоступно",
}
_STATUS_LABELS: dict[StatusState, str] = {
    StatusState.READY: "всё в порядке",
    StatusState.STALE: "данные устарели",
    StatusState.DEGRADED: "нужна проверка",
    StatusState.BLOCKED: "требуется действие",
}
_ASTER_LABELS: dict[AsterState, str] = {
    AsterState.OK: "подключён",
    AsterState.STALE: "данные устарели",
    AsterState.BLOCKED: "недоступен",
    AsterState.UNKNOWN: "неизвестно",
}
_PERMISSIONS_LABELS: dict[PermissionsState, str] = {
    PermissionsState.VALID: "подтверждены",
    PermissionsState.STALE: "устарели",
    PermissionsState.BLOCKED: "отклонены",
    PermissionsState.UNAVAILABLE: "не проверены",
}
_STATUS_REASON_NOTICES: dict[StatusReason, str | None] = {
    StatusReason.NONE: None,
    StatusReason.ACCOUNT_NOT_CONNECTED: "Счёт подписчика не подключён.",
    StatusReason.ACCOUNT_DISCONNECTED: ("Счёт отключён. Подключите его заново, чтобы продолжить."),
    StatusReason.SYSTEM_NOT_READY: "Система пока не готова.",
    StatusReason.SYSTEM_STALE: "Данные системы устарели.",
    StatusReason.SYSTEM_DEGRADED: "Система требует проверки.",
    StatusReason.ASTER_UNAVAILABLE: "Aster временно не отвечает.",
    StatusReason.SNAPSHOT_MISSING: "Снимок позиций пока не получен.",
    StatusReason.SNAPSHOT_STALE: "Снимок позиций устарел.",
    StatusReason.PERMISSION_UNAVAILABLE: "Права подключения пока не проверены.",
    StatusReason.PERMISSION_STALE: "Проверка прав устарела.",
    StatusReason.PERMISSION_INVALID: "Права подключения отклонены. Продолжите в чате с ботом.",
    StatusReason.COPY_BLOCKED: "Копирование заблокировано. Продолжите в чате с ботом.",
    StatusReason.COPY_DEGRADED: "Копирование требует проверки.",
}
_NOTICE_TRANSLATIONS: dict[str, str] = {
    "account is not connected": "Счёт подписчика не подключён.",
    "account is disconnected; connect credentials to continue": (
        "Счёт отключён. Подключите его заново, чтобы продолжить."
    ),
    "account policy is unavailable": "Настройки риска временно недоступны.",
    "runtime requires attention": "Система требует проверки.",
    "global emergency is active": "Включён общий аварийный режим.",
    "global pause is active": "Включена общая пауза новых входов.",
    "new entries are paused": "Новые входы поставлены на паузу.",
    "Aster status is temporarily unavailable": "Aster временно не отвечает.",
    "permission_check_unavailable": "Права подключения пока не проверены.",
    "permission_check_pending": "Проверка прав подключения ещё не завершена.",
    "permission_check_override": (
        "Проверка ограничения по IP временно пропущена только для тестовой биржи."
    ),
}
_CONFIRMATION_PROMPTS: dict[str, tuple[str, str]] = {
    "resume": (
        "Возобновить копирование?\n\n"
        "Новые входы снова станут доступны с текущими настройками риска. "
        "Закрытия и защитные действия продолжают работать.",
        "▶️ Подтвердить возобновление",
    ),
    "global_resume": (
        "Снять глобальную паузу?\n\n"
        "Новые входы снова станут доступны на счетах подписчиков с их настройками риска.",
        "Подтвердить снятие паузы",
    ),
    "disconnect": (
        "Отключить счёт Aster?\n\n"
        "Сначала проверим паузу, открытые позиции, наши заявки и незавершённые операции. "
        "Зашифрованные учётные данные будут удалены; журнал без секретов сохранится.",
        "Подтвердить отключение",
    ),
    "global_pause": (
        "Поставить глобальную паузу?\n\n"
        "Новые входы будут остановлены на всех счетах подписчиков. "
        "Закрытия, сокращения и защитные действия продолжат работать.",
        "Подтвердить глобальную паузу",
    ),
    "global_emergency": (
        "Глобально закрыть позиции?\n\n"
        "Новые входы будут остановлены. Позиции на всех счетах подписчиков будут "
        "закрыты, выставленные ботом защитные заявки отменены. Копирование останется на паузе.",
        "🚨 Подтвердить глобальное закрытие",
    ),
}


def _builder() -> InlineKeyboardBuilder:
    return InlineKeyboardBuilder()


def _percent(value: Decimal | None) -> str:
    if value is None:
        return "—"
    return f"{(value * 100):.1f}%".replace(".", ",")


def _when(value: datetime | None) -> str:
    if value is None:
        return "—"
    ts = value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return ts.strftime("%H:%M UTC")


def _system_icon(state: SystemState) -> str:
    return _SYSTEM_ICONS.get(state, "⚪")


def _system_label(state: SystemState) -> str:
    return _SYSTEM_LABELS.get(state, "неизвестно")


def _copy_label(state: CopyState) -> str:
    return _COPY_LABELS.get(state, "неизвестно")


def _status_label(state: StatusState) -> str:
    return _STATUS_LABELS.get(state, "неизвестно")


def _aster_label(state: AsterState) -> str:
    return _ASTER_LABELS.get(state, "неизвестно")


def _permissions_label(state: PermissionsState) -> str:
    return _PERMISSIONS_LABELS.get(state, "не проверены")


def _status_reason_notice(reason: StatusReason) -> str | None:
    return _STATUS_REASON_NOTICES.get(reason)


def _status_remediation_notice(remediation: StatusRemediation | None) -> str | None:
    if remediation is StatusRemediation.REFRESH:
        return "Нажмите «Обновить» для повторной проверки."
    if remediation is StatusRemediation.OPEN_BOT:
        return "Продолжите в чате с ботом."
    return None


def _notice(value: str | None) -> str | None:
    if value is None:
        return None
    return _NOTICE_TRANSLATIONS.get(value, value)


def _unique_notices(*raw: str | None) -> list[str]:
    return list(dict.fromkeys(notice for notice in raw if notice))


def _tri_state(value: bool | None) -> str:
    if value is True:
        return "да"
    if value is False:
        return "нет"
    return "неизвестно"


def render_dashboard(
    dto: DashboardDTO,
    revision: int = 0,
    *,
    direct_onboarding_enabled: bool = True,
) -> MenuView:
    builder = _builder()
    account = dto.account_masked or "—"
    positions = "—" if dto.open_positions is None else str(dto.open_positions)
    risk = _percent(dto.risk_percent)

    if dto.copy_state is CopyState.EMPTY:
        if dto.is_admin:
            if direct_onboarding_enabled:
                text = (
                    "Aster Copy\n\n"
                    "Админский доступ активен.\n"
                    "Вы управляете счётом-источником и всей системой через админку.\n"
                    "Личный тестовый счёт подписчика не подключён — он нужен "
                    "только если вы хотите отдельно проверить копирование на себе."
                )
            else:
                text = (
                    "Aster Copy\n\n"
                    "Админский доступ активен.\n"
                    "Вы управляете счётом-источником и всей системой через админку.\n"
                    "Подключение счёта подписчика в основной сети выполняется только "
                    "через Mini App."
                )
            builder.button(
                text="🛠 Администрирование", callback_data=_cb(MenuAction.ADMIN, revision)
            )
            if direct_onboarding_enabled:
                builder.button(
                    text="🔐 Подключить личный тестовый счёт",
                    callback_data=_cb(MenuAction.CONNECT, revision),
                )
            builder.button(text="Как это работает", callback_data=_cb(MenuAction.HOW, revision))
            builder.button(text="Безопасность", callback_data=_cb(MenuAction.SECURITY, revision))
            builder.adjust(1, 1, 2) if direct_onboarding_enabled else builder.adjust(1, 2)
        else:
            if direct_onboarding_enabled:
                text = (
                    "Aster Copy\n\n"
                    "Аккаунт пока не подключён.\n"
                    "Подключите отдельный счёт на тестовой бирже Aster, затем проверьте риск "
                    "и включите копирование."
                )
                builder.button(
                    text="🔐 Подключить Aster", callback_data=_cb(MenuAction.CONNECT, revision)
                )
                builder.button(text="Как это работает", callback_data=_cb(MenuAction.HOW, revision))
                builder.button(
                    text="Безопасность", callback_data=_cb(MenuAction.SECURITY, revision)
                )
                builder.adjust(1, 2)
            else:
                text = (
                    "Aster Copy\n\n"
                    "Аккаунт пока не подключён.\n"
                    "Подключите счёт через Mini App (кнопка «ASTER COPY» в меню чата): "
                    "приватный ключ агента создаётся безопасно и никогда не передаётся в чат."
                )
                builder.button(text="Как это работает", callback_data=_cb(MenuAction.HOW, revision))
                builder.button(
                    text="Безопасность", callback_data=_cb(MenuAction.SECURITY, revision)
                )
                builder.adjust(2)
    else:
        if dto.copy_state is CopyState.ACTIVE:
            heading = "🟢 Всё работает\nКопирование: включено"
            builder.button(
                text="⏸ Поставить на паузу", callback_data=_cb(MenuAction.PAUSE, revision)
            )
        elif dto.copy_state is CopyState.PAUSED:
            heading = "⏸ Новые входы на паузе\nЗакрытия, сокращения и защита продолжают работать."
            builder.button(
                text="▶️ Возобновить копирование", callback_data=_cb(MenuAction.RESUME, revision)
            )
        else:
            heading = (
                f"{_system_icon(dto.system_state)} Нужна проверка\n"
                "Показаны последние сохранённые данные."
            )
            builder.button(
                text="↻ Проверить снова", callback_data=_cb(MenuAction.STATUS_REFRESH, revision)
            )

        text = (
            "Aster Copy\n\n"
            f"{heading}\n"
            f"Счёт: {account}\n"
            f"Риск на стоп: {risk}\n"
            "Плечо: автоматически по активу\n"
            f"Открытые позиции: {positions}\n\n"
            f"Обновлено в {_when(dto.updated_at)}"
        )
        builder.button(text="⚙️ Риск", callback_data=_cb(MenuAction.RISK, revision))
        builder.button(text="📊 Статус", callback_data=_cb(MenuAction.STATUS, revision))
        builder.button(text="🕘 Активность", callback_data=_cb(MenuAction.ACTIVITY, revision))
        builder.button(text="🔔 Уведомления", callback_data=_cb(MenuAction.NOTIFICATIONS, revision))
        builder.button(text="👤 Счёт", callback_data=_cb(MenuAction.ACCOUNT, revision))
        builder.button(text="❓ Помощь", callback_data=_cb(MenuAction.HELP, revision))
        if dto.is_admin:
            builder.button(text="🛠 Админ", callback_data=_cb(MenuAction.ADMIN, revision))
            builder.adjust(1, 2, 2, 2, 1)
        else:
            builder.adjust(1, 2, 2, 2)

    notices = _unique_notices(_notice(dto.message), _notice(dto.permission.warning))
    if notices:
        text += "\n\n" + "\n".join(notices)

    return MenuView(Screen.HOME, text, builder.as_markup(), revision)


def render_status(dto: StatusDTO, revision: int = 0) -> MenuView:
    builder = _builder()
    permission = dto.permissions
    text = (
        "Статус\n\n"
        f"Состояние: {_status_label(dto.state)}\n"
        f"Система: {_system_label(dto.system_state)}\n"
        f"Копирование: {_copy_label(dto.copy_state)}\n"
        f"Aster: {_aster_label(dto.aster_state)}\n"
        f"Разрешения: {_permissions_label(dto.permissions_state)} "
        f"(чтение {_tri_state(permission.can_read)} · "
        f"торговля {_tri_state(permission.can_perp_trade)} · "
        f"вывод средств {_tri_state(permission.can_withdraw)} · "
        f"ограничение по IP {_tri_state(permission.whitelist_ok)})\n"
        f"Счёт: {dto.account_masked or '—'}\n"
        f"Позиции: {dto.positions_count if dto.positions_count is not None else '—'}\n"
        f"Последняя проверка: {_when(dto.last_check_at)}"
    )
    notices = _unique_notices(
        _status_reason_notice(dto.reason),
        _status_remediation_notice(dto.remediation),
        _notice(permission.warning),
    )
    if notices:
        text += "\n\n" + "\n".join(notices)
    builder.button(text="↻ Обновить", callback_data=_cb(MenuAction.STATUS_REFRESH, revision))
    builder.button(text="‹ Назад", callback_data=_cb(MenuAction.BACK, revision))
    builder.button(text="⌂ На главную", callback_data=_cb(MenuAction.HOME, revision))
    builder.adjust(1, 2)
    return MenuView(Screen.STATUS, text, builder.as_markup(), revision)


def _preset_button_spec(preset: Decimal) -> tuple[str, str, int] | None:
    if not preset.is_finite() or preset <= 0 or preset >= 1:
        return None
    pct = preset * Decimal(100)
    if pct == pct.to_integral_value():
        whole = int(pct)
        return (f"Быстрый риск: {whole}%", "risk", whole)
    label_pct = format(pct.normalize(), "f").rstrip("0").rstrip(".").replace(".", ",")
    encoded = format(preset.normalize(), "f")
    return (f"Быстрый риск: {label_pct}%", f"risk_{encoded}", 0)


def render_risk(dto: RiskDTO, revision: int = 0) -> MenuView:
    builder = _builder()
    text = (
        "Риск\n\n"
        f"Риск на стоп: {_percent(dto.risk_percent)}\n"
        "Плечо: автоматически, максимум для актива\n"
        "Размер позиции рассчитывается по фактическому балансу и цене защитной стоп-заявки."
    )
    builder.button(
        text="Изменить риск", callback_data=_cb(MenuAction.RISK_EDIT, revision, key="risk")
    )
    presets = dto.presets or (Decimal("0.01"), Decimal("0.02"), Decimal("0.03"), Decimal("0.05"))
    preset_count = 0
    for preset in presets:
        spec = _preset_button_spec(preset)
        if spec is None:
            continue
        label, key, page_value = spec
        builder.button(
            text=label,
            callback_data=_cb(MenuAction.RISK_PRESET, revision, key=key, page=page_value),
        )
        preset_count += 1
    builder.button(text="‹ Назад", callback_data=_cb(MenuAction.BACK, revision))
    builder.button(text="⌂ На главную", callback_data=_cb(MenuAction.HOME, revision))
    preset_rows: list[int] = []
    if preset_count <= 3 and preset_count > 0:
        preset_rows.append(preset_count)
    else:
        remaining = preset_count
        while remaining > 0:
            row_len = 2 if remaining >= 2 else 1
            preset_rows.append(row_len)
            remaining -= row_len
    builder.adjust(1, *preset_rows, 2)
    return MenuView(Screen.RISK, text, builder.as_markup(), revision)


def render_activity(
    dto: ActivityFeedPage,
    revision: int = 0,
    *,
    page: int = 0,
    miniapp_public_url: str | None = None,
) -> MenuView:
    builder = _builder()
    lines = ["Активность", ""]
    if dto.pending:
        lines.append("Операции уточняются; результат пока не подтверждён.")
        for item in dto.pending[:3]:
            state = "Проверяем результат" if item.state == "UNKNOWN" else "Выполняется"
            lines.append(f"{item.symbol or 'Инструмент уточняется'} · {state}")
        lines.append("")
    if not dto.items:
        lines.append("Подтверждённых событий пока нет.")
    linked: set[str] = set()
    for item in dto.items:
        lines.append(f"{_when(item.occurred_at)}\n{item.text}\n")
        if item.trade_ref and item.trade_ref not in linked:
            markup = trade_keyboard(item.trade_ref, "open_trade", miniapp_public_url)
            if markup is not None:
                button = markup.inline_keyboard[0][0]
                builder.button(
                    text=f"Сделка · {item.facts.get('symbol') or len(linked) + 1}",
                    web_app=button.web_app,
                )
                linked.add(item.trade_ref)
    if page > 0:
        builder.button(text="◀", callback_data=_cb(MenuAction.PAGE, revision, page=page - 1))
    if dto.next_cursor is not None and page < 99:
        builder.button(text="▶", callback_data=_cb(MenuAction.PAGE, revision, page=page + 1))
    builder.button(text="Обновить", callback_data=_cb(MenuAction.PAGE, revision, page=0))
    builder.button(text="‹ Назад", callback_data=_cb(MenuAction.BACK, revision))
    builder.button(text="⌂ На главную", callback_data=_cb(MenuAction.HOME, revision))
    builder.adjust(2)
    return MenuView(Screen.ACTIVITY, "\n".join(lines), builder.as_markup(), revision)


def render_notifications(dto: NotificationSettingsDTO, revision: int = 0) -> MenuView:
    builder = _builder()
    text = (
        "Уведомления\n\n"
        f"Состояние: {'включены' if dto.enabled else 'выключены'}\n"
        f"Последняя доставка: {_when(dto.last_delivery_at)}\n"
        f"Ожидают доставки: {dto.pending}\n"
        f"Неразрешённых ошибок: {dto.failed}"
    )
    label = "Выключить уведомления" if dto.enabled else "Включить уведомления"
    builder.button(text=label, callback_data=_cb(MenuAction.NOTIFICATIONS_TOGGLE, revision))
    builder.button(text="‹ Назад", callback_data=_cb(MenuAction.BACK, revision))
    builder.button(text="⌂ На главную", callback_data=_cb(MenuAction.HOME, revision))
    builder.adjust(1, 2)
    return MenuView(Screen.NOTIFICATIONS, text, builder.as_markup(), revision)


def render_help(revision: int = 0, security: bool = False) -> MenuView:
    builder = _builder()
    if security:
        text = (
            "Безопасность\n\n"
            "Подключение работает только с тестовой биржей Aster. Главный ключ "
            "кошелька не нужен. private key, показанный под API wallet address, "
            "вводится последним сообщением, не сохраняется в форме и удаляется после проверки. "
            "Telegram не гарантирует "
            "удаление из уведомлений, скриншотов и кэша."
        )
    else:
        text = (
            "Помощь\n\n"
            "Копирование повторяет состояние счёта-источника. Пауза "
            "останавливает новые входы, но закрытия и защитные действия "
            "продолжаются. Аварийное закрытие доступно только администратору."
        )
    builder.button(text="‹ Назад", callback_data=_cb(MenuAction.BACK, revision))
    builder.button(text="⌂ На главную", callback_data=_cb(MenuAction.HOME, revision))
    builder.adjust(2)
    return MenuView(
        Screen.SECURITY if security else Screen.HELP, text, builder.as_markup(), revision
    )


def render_account(
    dto: DashboardDTO,
    revision: int = 0,
    *,
    direct_onboarding_enabled: bool = True,
) -> MenuView:
    builder = _builder()
    text = (
        "Учётная запись\n\n"
        f"Счёт Aster: {dto.account_masked or '—'}\n"
        f"Ключ подключения: {dto.signer_masked or '—'}\n"
        "Изменения учётных данных требуют отдельного подтверждения."
    )
    if direct_onboarding_enabled:
        builder.button(
            text="🔐 Заменить учётные данные", callback_data=_cb(MenuAction.REPLACE, revision)
        )
    builder.button(text="Отключить аккаунт", callback_data=_cb(MenuAction.DISCONNECT, revision))
    builder.button(text="‹ Назад", callback_data=_cb(MenuAction.BACK, revision))
    builder.button(text="⌂ На главную", callback_data=_cb(MenuAction.HOME, revision))
    builder.adjust(1, 1, 2) if direct_onboarding_enabled else builder.adjust(1, 2)
    return MenuView(Screen.ACCOUNT, text, builder.as_markup(), revision)


def render_error(message: str, revision: int = 0) -> MenuView:
    builder = _builder()
    builder.button(text="⌂ На главную", callback_data=_cb(MenuAction.HOME, revision))
    return MenuView(Screen.HOME, f"Aster Copy\n\n{message}", builder.as_markup(), revision)


def render_confirmation(confirmation: Confirmation, revision: int = 0) -> MenuView:
    """Render a generic, non-secret, single-use confirmation prompt."""
    try:
        confirmation_action = ConfirmationAction(confirmation.action)
    except (TypeError, ValueError):
        confirmation_action = None
    if confirmation_action is ConfirmationAction.EMERGENCY:
        return render_error("Аварийное закрытие доступно только администратору.", revision)
    builder = _builder()
    prompt, button_label = _CONFIRMATION_PROMPTS.get(
        confirmation.action.value,
        ("Подтвердить операцию?", "Подтвердить"),
    )
    builder.button(
        text=button_label,
        callback_data=_cb(
            MenuAction.CONFIRM,
            revision,
            key=confirmation.action.value,
            token=confirmation.token,
        ),
    )
    builder.button(text="Отмена", callback_data=_cb(MenuAction.HOME, revision))
    builder.adjust(1, 1)
    return MenuView(
        Screen.CONFIRM,
        f"Подтверждение\n\n{prompt}\n\nПодтверждение одноразовое и имеет короткий срок действия.",
        builder.as_markup(),
        revision,
    )


def render_prompt(text: str, revision: int = 0, *, screen: Screen = Screen.PROMPT) -> MenuView:
    """Render a short FSM prompt with only a safe cancel/home action."""
    builder = _builder()
    builder.button(text="Отмена", callback_data=_cb(MenuAction.HOME, revision))
    return MenuView(screen, text, builder.as_markup(), revision)


__all__ = [
    "_aster_label",
    "_builder",
    "_copy_label",
    "_notice",
    "_percent",
    "_permissions_label",
    "_status_label",
    "_status_reason_notice",
    "_status_remediation_notice",
    "_system_icon",
    "_system_label",
    "_tri_state",
    "_when",
    "render_account",
    "render_activity",
    "render_confirmation",
    "render_dashboard",
    "render_error",
    "render_help",
    "render_notifications",
    "render_prompt",
    "render_risk",
    "render_status",
]
