"""Follower-facing Telegram menu view renderers and shared formatting helpers."""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder

from copytradeaster.application import models as m
from copytradeaster.notifications.worker import trade_keyboard
from copytradeaster.telegram.menu.callbacks import MenuAction as A
from copytradeaster.telegram.menu.callbacks import Screen as S
from copytradeaster.telegram.menu.callbacks import _cb
from copytradeaster.telegram.menu.sessions import MenuView

_Btn = tuple[str, A | str | CallbackData]
_SYSTEM = {
    m.SystemState.READY: ("🟢", "работает"),
    m.SystemState.STALE: ("🟠", "данные устарели"),
    m.SystemState.DEGRADED: ("🟠", "нужна проверка"),
    m.SystemState.UNKNOWN: ("⚪", "неизвестно"),
}
_COPY_LABELS = {
    m.CopyState.EMPTY: "счёт не подключён",
    m.CopyState.ACTIVE: "включено",
    m.CopyState.PAUSED: "новые входы на паузе",
    m.CopyState.DEGRADED: "нужна проверка",
    m.CopyState.BLOCKED: "недоступно",
}
_STATUS_LABELS = {
    m.StatusState.READY: "всё в порядке",
    m.StatusState.STALE: "данные устарели",
    m.StatusState.DEGRADED: "нужна проверка",
    m.StatusState.BLOCKED: "требуется действие",
}
_ASTER_LABELS = {
    m.AsterState.OK: "подключён",
    m.AsterState.STALE: "данные устарели",
    m.AsterState.BLOCKED: "недоступен",
    m.AsterState.UNKNOWN: "неизвестно",
}
_PERMISSIONS_LABELS = {
    m.PermissionsState.VALID: "подтверждены",
    m.PermissionsState.STALE: "устарели",
    m.PermissionsState.BLOCKED: "отклонены",
    m.PermissionsState.UNAVAILABLE: "не проверены",
}
_STATUS_REASON_NOTICES = {
    m.StatusReason.NONE: None,
    m.StatusReason.ACCOUNT_NOT_CONNECTED: "Счёт подписчика не подключён.",
    m.StatusReason.ACCOUNT_DISCONNECTED: "Счёт отключён. Подключите его заново, чтобы продолжить.",
    m.StatusReason.SYSTEM_NOT_READY: "Система пока не готова.",
    m.StatusReason.SYSTEM_STALE: "Данные системы устарели.",
    m.StatusReason.SYSTEM_DEGRADED: "Система требует проверки.",
    m.StatusReason.ASTER_UNAVAILABLE: "Aster временно не отвечает.",
    m.StatusReason.SNAPSHOT_MISSING: "Снимок позиций пока не получен.",
    m.StatusReason.SNAPSHOT_STALE: "Снимок позиций устарел.",
    m.StatusReason.PERMISSION_UNAVAILABLE: "Права подключения пока не проверены.",
    m.StatusReason.PERMISSION_STALE: "Проверка прав устарела.",
    m.StatusReason.PERMISSION_INVALID: "Права подключения отклонены. Продолжите в чате с ботом.",
    m.StatusReason.COPY_BLOCKED: "Копирование заблокировано. Продолжите в чате с ботом.",
    m.StatusReason.COPY_DEGRADED: "Копирование требует проверки.",
}
_REMEDIATION_NOTICES = {
    m.StatusRemediation.REFRESH: "Нажмите «Обновить» для повторной проверки.",
    m.StatusRemediation.OPEN_BOT: "Продолжите в чате с ботом.",
}
_NOTICE_TRANSLATIONS = {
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
_CONFIRMATION_PROMPTS = {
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
_EMPTY_ADMIN_HEAD = (
    "Админский доступ активен.\nВы управляете счётом-источником и всей системой через админку.\n"
)
_EMPTY_TAILS = {
    (True, True): (
        "Личный тестовый счёт подписчика не подключён — он нужен "
        "только если вы хотите отдельно проверить копирование на себе."
    ),
    (
        True,
        False,
    ): "Подключение счёта подписчика в основной сети выполняется только через Mini App.",
    (False, True): (
        "Подключите отдельный счёт на тестовой бирже Aster, затем проверьте риск "
        "и включите копирование."
    ),
    (False, False): (
        "Подключите счёт через Mini App (кнопка «ASTER COPY» в меню чата): "
        "приватный ключ агента создаётся безопасно и никогда не передаётся в чат."
    ),
}
_CONNECTED = {
    m.CopyState.ACTIVE: (
        "🟢 Всё работает\nКопирование: включено",
        ("⏸ Поставить на паузу", A.PAUSE),
    ),
    m.CopyState.PAUSED: (
        "⏸ Новые входы на паузе\nЗакрытия, сокращения и защита продолжают работать.",
        ("▶️ Возобновить копирование", A.RESUME),
    ),
}
_NAV: tuple[_Btn, ...] = (("‹ Назад", A.BACK), ("⌂ На главную", A.HOME))
_ADMIN_NAV: tuple[_Btn, ...] = (("‹ Админка", A.ADMIN), ("⌂ На главную", A.HOME))
_INFO: tuple[_Btn, ...] = (("Как это работает", A.HOW), ("Безопасность", A.SECURITY))
_TILES: tuple[_Btn, ...] = (
    ("⚙️ Риск", A.RISK),
    ("📊 Статус", A.STATUS),
    ("🕘 Активность", A.ACTIVITY),
    ("🔔 Уведомления", A.NOTIFICATIONS),
    ("👤 Счёт", A.ACCOUNT),
    ("❓ Помощь", A.HELP),
)


def _kb(
    buttons: Sequence[_Btn],
    adjust: Sequence[int] = (),
    *,
    rev: int = 0,
    web_apps: Sequence[tuple[str, WebAppInfo]] = (),
) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for text, web_app in web_apps:
        b.button(text=text, web_app=web_app)
    for text, data in buttons:
        b.button(text=text, callback_data=_cb(data, rev) if isinstance(data, A) else data)
    if adjust:
        b.adjust(*adjust)
    return b.as_markup()


def _view(
    screen: S, text: str, rev: int, btns: Sequence[_Btn], adjust: Sequence[int] = ()
) -> MenuView:
    return MenuView(screen, text, _kb(btns, adjust, rev=rev), rev)


def _percent(value: Decimal | None) -> str:
    return "—" if value is None else f"{(value * 100):.1f}%".replace(".", ",")


def _when(value: datetime | None) -> str:
    if value is None:
        return "—"
    ts = value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return ts.strftime("%H:%M UTC")


def _with_notices(text: str, *raw: str | None) -> str:
    notices = list(dict.fromkeys(_NOTICE_TRANSLATIONS.get(x, x) for x in raw if x))
    return f"{text}\n\n" + "\n".join(notices) if notices else text


def _tri(value: bool | None) -> str:
    return "да" if value is True else "нет" if value is False else "неизвестно"


def render_dashboard(
    dto: m.DashboardDTO, revision: int = 0, *, direct_onboarding_enabled: bool = True
) -> MenuView:
    buttons: list[_Btn] = []
    if dto.copy_state is m.CopyState.EMPTY:
        head = _EMPTY_ADMIN_HEAD if dto.is_admin else "Аккаунт пока не подключён.\n"
        text = f"Aster Copy\n\n{head}{_EMPTY_TAILS[(dto.is_admin, direct_onboarding_enabled)]}"
        if dto.is_admin:
            buttons.append(("🛠 Администрирование", A.ADMIN))
        if direct_onboarding_enabled:
            lbl = "🔐 Подключить личный тестовый счёт" if dto.is_admin else "🔐 Подключить Aster"
            buttons.append((lbl, A.CONNECT))
        buttons.extend(_INFO)
        adjust: tuple[int, ...] = (*([1] * (len(buttons) - 2)), 2)
    else:
        icon = _SYSTEM.get(dto.system_state, ("⚪", "неизвестно"))[0]
        fallback = (
            f"{icon} Нужна проверка\nПоказаны последние сохранённые данные.",
            ("↻ Проверить снова", A.STATUS_REFRESH),
        )
        heading, primary = _CONNECTED.get(dto.copy_state, fallback)
        pos = "—" if dto.open_positions is None else str(dto.open_positions)
        text = (
            f"Aster Copy\n\n{heading}\nСчёт: {dto.account_masked or '—'}\n"
            f"Риск на стоп: {_percent(dto.risk_percent)}\n"
            f"Плечо: автоматически по активу\nОткрытые позиции: {pos}\n\n"
            f"Обновлено в {_when(dto.updated_at)}"
        )
        buttons = [primary, *_TILES, *([("🛠 Админ", A.ADMIN)] if dto.is_admin else [])]
        adjust = (1, 2, 2, 2, 1) if dto.is_admin else (1, 2, 2, 2)
    return _view(
        S.HOME, _with_notices(text, dto.message, dto.permission.warning), revision, buttons, adjust
    )


def render_status(dto: m.StatusDTO, revision: int = 0) -> MenuView:
    p = dto.permissions
    text = _with_notices(
        "Статус\n\n"
        f"Состояние: {_STATUS_LABELS.get(dto.state, 'неизвестно')}\n"
        f"Система: {_SYSTEM.get(dto.system_state, ('⚪', 'неизвестно'))[1]}\n"
        f"Копирование: {_COPY_LABELS.get(dto.copy_state, 'неизвестно')}\n"
        f"Aster: {_ASTER_LABELS.get(dto.aster_state, 'неизвестно')}\n"
        f"Разрешения: {_PERMISSIONS_LABELS.get(dto.permissions_state, 'не проверены')} "
        f"(чтение {_tri(p.can_read)} · торговля {_tri(p.can_perp_trade)} · "
        f"вывод средств {_tri(p.can_withdraw)} · ограничение по IP {_tri(p.whitelist_ok)})\n"
        f"Счёт: {dto.account_masked or '—'}\n"
        f"Позиции: {dto.positions_count if dto.positions_count is not None else '—'}\n"
        f"Последняя проверка: {_when(dto.last_check_at)}",
        _STATUS_REASON_NOTICES.get(dto.reason),
        _REMEDIATION_NOTICES.get(dto.remediation),
        p.warning,
    )
    return _view(S.STATUS, text, revision, [("↻ Обновить", A.STATUS_REFRESH), *_NAV], (1, 2))


def _preset_button(preset: Decimal, rev: int) -> _Btn | None:
    if not preset.is_finite() or not 0 < preset < 1:
        return None
    pct = preset * Decimal(100)
    if pct == pct.to_integral_value():
        lbl, key, page = str(int(pct)), "risk", int(pct)
    else:
        lbl = format(pct.normalize(), "f").rstrip("0").rstrip(".").replace(".", ",")
        key, page = f"risk_{format(preset.normalize(), 'f')}", 0
    return (f"Быстрый риск: {lbl}%", _cb(A.RISK_PRESET, rev, key=key, page=page))


def render_risk(dto: m.RiskDTO, revision: int = 0) -> MenuView:
    text = (
        "Риск\n\n"
        f"Риск на стоп: {_percent(dto.risk_percent)}\n"
        "Плечо: автоматически, максимум для актива\n"
        "Размер позиции рассчитывается по фактическому балансу и цене защитной стоп-заявки."
    )
    presets = dto.presets or (Decimal("0.01"), Decimal("0.02"), Decimal("0.03"), Decimal("0.05"))
    pbtns = [b for p in presets if (b := _preset_button(p, revision)) is not None]
    n = len(pbtns)
    rows = [n] if 0 < n <= 3 else [2] * (n // 2) + [1] * (n % 2)
    btns: list[_Btn] = [("Изменить риск", _cb(A.RISK_EDIT, revision, key="risk")), *pbtns, *_NAV]
    return _view(S.RISK, text, revision, btns, (1, *rows, 2))


def render_activity(
    dto: m.ActivityFeedPage,
    revision: int = 0,
    *,
    page: int = 0,
    miniapp_public_url: str | None = None,
) -> MenuView:
    lines = ["Активность", ""]
    if dto.pending:
        lines.append("Операции уточняются; результат пока не подтверждён.")
        lines.extend(
            f"{i.symbol or 'Инструмент уточняется'} · "
            f"{'Проверяем результат' if i.state == 'UNKNOWN' else 'Выполняется'}"
            for i in dto.pending[:3]
        )
        lines.append("")
    if not dto.items:
        lines.append("Подтверждённых событий пока нет.")
    linked, web_apps = set(), []
    for item in dto.items:
        lines.append(f"{_when(item.occurred_at)}\n{item.text}\n")
        if item.trade_ref and item.trade_ref not in linked:
            mk = trade_keyboard(item.trade_ref, "open_trade", miniapp_public_url)
            if mk is not None and (wa := mk.inline_keyboard[0][0].web_app) is not None:
                web_apps.append((f"Сделка · {item.facts.get('symbol') or len(linked) + 1}", wa))
                linked.add(item.trade_ref)
    btns: list[_Btn] = []
    if page > 0:
        btns.append(("◀", _cb(A.PAGE, revision, page=page - 1)))
    if dto.next_cursor is not None and page < 99:
        btns.append(("▶", _cb(A.PAGE, revision, page=page + 1)))
    btns.extend([("Обновить", _cb(A.PAGE, revision, page=0)), *_NAV])
    kb = _kb(btns, (2,), rev=revision, web_apps=web_apps)
    return MenuView(S.ACTIVITY, "\n".join(lines), kb, revision)


def render_notifications(dto: m.NotificationSettingsDTO, revision: int = 0) -> MenuView:
    text = (
        "Уведомления\n\n"
        f"Состояние: {'включены' if dto.enabled else 'выключены'}\n"
        f"Последняя доставка: {_when(dto.last_delivery_at)}\n"
        f"Ожидают доставки: {dto.pending}\nНеразрешённых ошибок: {dto.failed}"
    )
    lbl = "Выключить уведомления" if dto.enabled else "Включить уведомления"
    return _view(S.NOTIFICATIONS, text, revision, [(lbl, A.NOTIFICATIONS_TOGGLE), *_NAV], (1, 2))


def render_help(revision: int = 0, security: bool = False) -> MenuView:
    text = (
        "Безопасность\n\n"
        "Подключение работает только с тестовой биржей Aster. Главный ключ "
        "кошелька не нужен. private key, показанный под API wallet address, "
        "вводится последним сообщением, не сохраняется в форме и удаляется после проверки. "
        "Telegram не гарантирует удаление из уведомлений, скриншотов и кэша."
        if security
        else "Помощь\n\n"
        "Копирование повторяет состояние счёта-источника. Пауза "
        "останавливает новые входы, но закрытия и защитные действия "
        "продолжаются. Аварийное закрытие доступно только администратору."
    )
    return _view(S.SECURITY if security else S.HELP, text, revision, _NAV, (2,))


def render_account(
    dto: m.DashboardDTO, revision: int = 0, *, direct_onboarding_enabled: bool = True
) -> MenuView:
    text = (
        "Учётная запись\n\n"
        f"Счёт Aster: {dto.account_masked or '—'}\n"
        f"Ключ подключения: {dto.signer_masked or '—'}\n"
        "Изменения учётных данных требуют отдельного подтверждения."
    )
    btns: list[_Btn] = [("Отключить аккаунт", A.DISCONNECT), *_NAV]
    if direct_onboarding_enabled:
        btns.insert(0, ("🔐 Заменить учётные данные", A.REPLACE))
    return _view(
        S.ACCOUNT, text, revision, btns, (1, 1, 2) if direct_onboarding_enabled else (1, 2)
    )


def render_error(message: str, revision: int = 0) -> MenuView:
    return _view(S.HOME, f"Aster Copy\n\n{message}", revision, [("⌂ На главную", A.HOME)])


def render_confirmation(confirmation: m.Confirmation, revision: int = 0) -> MenuView:
    with contextlib.suppress(TypeError, ValueError):
        if m.ConfirmationAction(confirmation.action) is m.ConfirmationAction.EMERGENCY:
            return render_error("Аварийное закрытие доступно только администратору.", revision)
    prompt, lbl = _CONFIRMATION_PROMPTS.get(
        confirmation.action.value, ("Подтвердить операцию?", "Подтвердить")
    )
    cb = _cb(A.CONFIRM, revision, key=confirmation.action.value, token=confirmation.token)
    text = f"Подтверждение\n\n{prompt}\n\nПодтверждение одноразовое и имеет короткий срок действия."
    return _view(S.CONFIRM, text, revision, [(lbl, cb), ("Отмена", A.HOME)], (1, 1))


def render_prompt(text: str, revision: int = 0, *, screen: S = S.PROMPT) -> MenuView:
    return _view(screen, text, revision, [("Отмена", A.HOME)])
