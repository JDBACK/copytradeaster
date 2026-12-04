"""Administrator Telegram menu renderers with isolated dangerous controls."""

from __future__ import annotations

from typing import Any

from copytradeaster.application import models as m
from copytradeaster.telegram.access import AccessDecisionAction, AccessDecisionCallback
from copytradeaster.telegram.menu.callbacks import MenuAction as A
from copytradeaster.telegram.menu.callbacks import Screen as S
from copytradeaster.telegram.menu.callbacks import _cb, follower_selection_key
from copytradeaster.telegram.menu.sessions import MenuView
from copytradeaster.telegram.menu.views_user import (
    _ADMIN_NAV,
    _NAV,
    _SYSTEM,
    _Btn,
    _percent,
    _view,
    _when,
)

_FOLLOWER_STATE_LABELS = {
    m.CopyState.ACTIVE: "🟢 копирование включено",
    m.CopyState.PAUSED: "⏸ новые входы на паузе",
    m.CopyState.DEGRADED: "🟠 нужна проверка",
    m.CopyState.BLOCKED: "🟠 заблокирован",
    m.CopyState.EMPTY: "⚪ не подключён",
}
_PAGE_META = {
    S.ADMIN_USERS: ("Пользователи", "Пока никому не выдан доступ.", A.ADMIN_USERS, "\n"),
    S.ADMIN_REQUESTS: ("Заявки на доступ", "Новых заявок нет.", A.ADMIN_REQUESTS, "\n"),
    S.ADMIN_FOLLOWERS: (
        "Счета подписчиков",
        "Подключённых счетов пока нет.",
        A.ADMIN_FOLLOWERS,
        "\n\n",
    ),
}


def _paged(
    screen: S, dto: Any, lines: list[str], buttons: list[_Btn], item_rows: list[int], rev: int
) -> MenuView:
    title, empty, action, sep = _PAGE_META[screen]
    body = [f"{title} · страница {dto.page + 1}", "", *(lines or [empty])]
    nav: list[_Btn] = []
    if dto.has_previous:
        nav.append(("‹ Предыдущие", _cb(action, rev, page=dto.page - 1)))
    if dto.has_next:
        nav.append(("Следующие ›", _cb(action, rev, page=dto.page + 1)))
    rows = [*item_rows, *([len(nav)] if nav else []), 2]
    return _view(screen, sep.join(body), rev, [*buttons, *nav, *_ADMIN_NAV], rows)


def render_admin(dto: m.AdminDashboardDTO, revision: int = 0) -> MenuView:
    text = (
        "Администрирование\n\n"
        f"Источник копирования: {dto.master_account_masked or 'основной счёт Aster'}\n"
        f"Система: {_SYSTEM.get(dto.system_state, ('⚪', 'неизвестно'))[1]}\n"
        f"Глобальная пауза: {'да' if dto.global_pause else 'нет'}\n"
        f"Глобальная авария: {'да' if dto.global_emergency else 'нет'}\n"
        f"Счетов подписчиков: {dto.accounts_count}\n"
        f"Заявки на доступ: {dto.pending_access_requests}\n"
        f"Уведомления: ожидают {dto.outbox_pending}, ошибок {dto.outbox_failed}"
    )
    pause_btn = (
        ("▶️ Снять глобальную паузу", A.ADMIN_RESUME)
        if dto.global_pause
        else ("⏸ Поставить глобальную паузу", A.ADMIN_PAUSE)
    )
    buttons: list[_Btn] = [
        (f"🆕 Заявки · {dto.pending_access_requests}", A.ADMIN_REQUESTS),
        ("👥 Пользователи", A.ADMIN_USERS),
        ("📋 Счета подписчиков", A.ADMIN_FOLLOWERS),
        pause_btn,
        ("🚨 Глобально закрыть позиции", A.ADMIN_EMERGENCY),
        ("↻ Перепроверить работу", A.ADMIN_RECONCILE),
        *_NAV,
    ]
    return _view(S.ADMIN, text, revision, buttons, (1, 1, 1, 1, 1, 1, 2))


def render_admin_users(dto: m.AdminUserPage, revision: int = 0) -> MenuView:
    lines: list[str] = []
    buttons: list[_Btn] = []
    for item in dto.items:
        acc = "счёт подключён" if item.account_connected else "ожидает подключения"
        notif = "уведомления включены" if item.notifications_enabled else "без уведомлений"
        access = "вход в меню открыт" if item.access_enabled else "вход в меню закрыт"
        admin = " · администратор" if item.is_admin else ""
        lines.append(f"{item.user_id} · {access}{admin}\n{acc} · {notif}")
        if not item.is_admin:
            lbl = f"{'⛔ Закрыть' if item.access_enabled else '✅ Открыть'} вход {item.user_id}"
            cb = _cb(A.ADMIN_USER_TOGGLE, revision, key=str(item.user_id), page=dto.page)
            buttons.append((lbl, cb))
    buttons.append(("Резерв: добавить по ID", A.ADMIN_USER_ADD))
    return _paged(S.ADMIN_USERS, dto, lines, buttons, [1] * len(buttons), revision)


def render_admin_access_requests(dto: m.AdminAccessRequestPage, revision: int = 0) -> MenuView:
    lines: list[str] = []
    buttons: list[_Btn] = []
    for item in dto.items:
        identity = item.display_name or (f"@{item.username}" if item.username else "без имени")
        username = f"@{item.username}" if item.username else "не указано"
        lines.append(
            f"{identity} · Имя в Telegram: {username}\n"
            f"Telegram ID: {item.user_id} · {_when(item.requested_at)}"
        )
        for lbl, act in (
            (f"✅ Одобрить #{item.request_id}", AccessDecisionAction.APPROVE),
            (f"⛔ Отклонить #{item.request_id}", AccessDecisionAction.REJECT),
        ):
            buttons.append(
                (lbl, AccessDecisionCallback(action=act, request_id=item.request_id).pack())
            )
    return _paged(S.ADMIN_REQUESTS, dto, lines, buttons, [2] * len(dto.items), revision)


def render_admin_followers(dto: m.AdminFollowerPage, revision: int = 0) -> MenuView:
    lines: list[str] = []
    buttons: list[_Btn] = []
    for item in dto.items:
        owner = str(item.owner_user_id) if item.owner_user_id is not None else "без владельца"
        state_label = _FOLLOWER_STATE_LABELS.get(item.copy_state, "⚪ неизвестно")
        lines.append(
            f"{owner} · {item.account_masked or 'адрес скрыт'}\n"
            f"{state_label} · риск {_percent(item.risk_percent)}"
        )
        cb = _cb(
            A.ADMIN_FOLLOWER_RECONCILE,
            revision,
            key=follower_selection_key(item.account_id),
            page=dto.page,
        )
        buttons.append((f"↻ Пересверить {owner}", cb))
    return _paged(S.ADMIN_FOLLOWERS, dto, lines, buttons, [1] * len(dto.items), revision)


def render_admin_user_confirmation(target_user_id: int, revision: int = 0) -> MenuView:
    text = (
        "Разрешить доступ?\n\n"
        f"Telegram ID: {target_user_id}\n\n"
        "Пользователь сможет открыть бота и самостоятельно подключить свой "
        "тестовый Aster-счёт. Админские права ему не выдаются."
    )
    btns: list[_Btn] = [
        ("Разрешить", _cb(A.ADMIN_USER_ALLOW, revision, key=str(target_user_id))),
        ("Отмена", A.ADMIN_USERS),
    ]
    return _view(S.CONFIRM, text, revision, btns, (1, 1))
