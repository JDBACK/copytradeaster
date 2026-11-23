"""Administrator Telegram menu renderers with isolated dangerous controls."""

from __future__ import annotations

from copytradeaster.application.models import (
    AdminAccessRequestPage,
    AdminDashboardDTO,
    AdminFollowerPage,
    AdminUserPage,
    CopyState,
)
from copytradeaster.telegram.access import AccessDecisionAction, AccessDecisionCallback
from copytradeaster.telegram.menu.callbacks import MenuAction, Screen, _cb, follower_selection_key
from copytradeaster.telegram.menu.sessions import MenuView
from copytradeaster.telegram.menu.views_user import _builder, _percent, _system_label, _when

_FOLLOWER_STATE_LABELS: dict[CopyState, str] = {
    CopyState.ACTIVE: "🟢 копирование включено",
    CopyState.PAUSED: "⏸ новые входы на паузе",
    CopyState.DEGRADED: "🟠 нужна проверка",
    CopyState.BLOCKED: "🟠 заблокирован",
    CopyState.EMPTY: "⚪ не подключён",
}


def render_admin(dto: AdminDashboardDTO, revision: int = 0) -> MenuView:
    builder = _builder()
    text = (
        "Администрирование\n\n"
        f"Источник копирования: {dto.master_account_masked or 'основной счёт Aster'}\n"
        f"Система: {_system_label(dto.system_state)}\n"
        f"Глобальная пауза: {'да' if dto.global_pause else 'нет'}\n"
        f"Глобальная авария: {'да' if dto.global_emergency else 'нет'}\n"
        f"Счетов подписчиков: {dto.accounts_count}\n"
        f"Заявки на доступ: {dto.pending_access_requests}\n"
        f"Уведомления: ожидают {dto.outbox_pending}, ошибок {dto.outbox_failed}"
    )
    builder.button(
        text=f"🆕 Заявки · {dto.pending_access_requests}",
        callback_data=_cb(MenuAction.ADMIN_REQUESTS, revision),
    )
    builder.button(text="👥 Пользователи", callback_data=_cb(MenuAction.ADMIN_USERS, revision))
    builder.button(
        text="📋 Счета подписчиков",
        callback_data=_cb(MenuAction.ADMIN_FOLLOWERS, revision),
    )
    if dto.global_pause:
        builder.button(
            text="▶️ Снять глобальную паузу",
            callback_data=_cb(MenuAction.ADMIN_RESUME, revision),
        )
    else:
        builder.button(
            text="⏸ Поставить глобальную паузу",
            callback_data=_cb(MenuAction.ADMIN_PAUSE, revision),
        )
    # Dangerous global emergency close is strictly isolated on its own row.
    builder.button(
        text="🚨 Глобально закрыть позиции",
        callback_data=_cb(MenuAction.ADMIN_EMERGENCY, revision),
    )
    builder.button(
        text="↻ Перепроверить работу", callback_data=_cb(MenuAction.ADMIN_RECONCILE, revision)
    )
    builder.button(text="‹ Назад", callback_data=_cb(MenuAction.BACK, revision))
    builder.button(text="⌂ На главную", callback_data=_cb(MenuAction.HOME, revision))
    builder.adjust(1, 1, 1, 1, 1, 1, 2)
    return MenuView(Screen.ADMIN, text, builder.as_markup(), revision)


def render_admin_users(dto: AdminUserPage, revision: int = 0) -> MenuView:
    builder = _builder()
    lines = [f"Пользователи · страница {dto.page + 1}", ""]
    if not dto.items:
        lines.append("Пока никому не выдан доступ.")
    toggle_count = 0
    for item in dto.items:
        account = "счёт подключён" if item.account_connected else "ожидает подключения"
        notifications = "уведомления включены" if item.notifications_enabled else "без уведомлений"
        access = "вход в меню открыт" if item.access_enabled else "вход в меню закрыт"
        admin = " · администратор" if item.is_admin else ""
        lines.append(f"{item.user_id} · {access}{admin}\n{account} · {notifications}")
        if not item.is_admin:
            builder.button(
                text=(
                    f"⛔ Закрыть вход {item.user_id}"
                    if item.access_enabled
                    else f"✅ Открыть вход {item.user_id}"
                ),
                callback_data=_cb(
                    MenuAction.ADMIN_USER_TOGGLE,
                    revision,
                    key=str(item.user_id),
                    page=dto.page,
                ),
            )
            toggle_count += 1
    builder.button(
        text="Резерв: добавить по ID",
        callback_data=_cb(MenuAction.ADMIN_USER_ADD, revision),
    )
    nav_count = 0
    if dto.has_previous:
        builder.button(
            text="‹ Предыдущие",
            callback_data=_cb(MenuAction.ADMIN_USERS, revision, page=dto.page - 1),
        )
        nav_count += 1
    if dto.has_next:
        builder.button(
            text="Следующие ›",
            callback_data=_cb(MenuAction.ADMIN_USERS, revision, page=dto.page + 1),
        )
        nav_count += 1
    builder.button(text="‹ Админка", callback_data=_cb(MenuAction.ADMIN, revision))
    builder.button(text="⌂ На главную", callback_data=_cb(MenuAction.HOME, revision))
    rows = [1] * toggle_count + [1]
    if nav_count:
        rows.append(nav_count)
    rows.append(2)
    builder.adjust(*rows)
    return MenuView(Screen.ADMIN_USERS, "\n".join(lines), builder.as_markup(), revision)


def render_admin_access_requests(
    dto: AdminAccessRequestPage,
    revision: int = 0,
) -> MenuView:
    builder = _builder()
    lines = [f"Заявки на доступ · страница {dto.page + 1}", ""]
    if not dto.items:
        lines.append("Новых заявок нет.")
    for item in dto.items:
        identity = item.display_name or (f"@{item.username}" if item.username else "без имени")
        username = f"@{item.username}" if item.username else "не указано"
        lines.append(
            f"{identity} · Имя в Telegram: {username}\n"
            f"Telegram ID: {item.user_id} · {_when(item.requested_at)}"
        )
        builder.button(
            text=f"✅ Одобрить #{item.request_id}",
            callback_data=AccessDecisionCallback(
                action=AccessDecisionAction.APPROVE,
                request_id=item.request_id,
            ),
        )
        builder.button(
            text=f"⛔ Отклонить #{item.request_id}",
            callback_data=AccessDecisionCallback(
                action=AccessDecisionAction.REJECT,
                request_id=item.request_id,
            ),
        )
    nav_count = 0
    if dto.has_previous:
        builder.button(
            text="‹ Предыдущие",
            callback_data=_cb(MenuAction.ADMIN_REQUESTS, revision, page=dto.page - 1),
        )
        nav_count += 1
    if dto.has_next:
        builder.button(
            text="Следующие ›",
            callback_data=_cb(MenuAction.ADMIN_REQUESTS, revision, page=dto.page + 1),
        )
        nav_count += 1
    builder.button(text="‹ Админка", callback_data=_cb(MenuAction.ADMIN, revision))
    builder.button(text="⌂ На главную", callback_data=_cb(MenuAction.HOME, revision))
    rows = [2] * len(dto.items)
    if nav_count:
        rows.append(nav_count)
    rows.append(2)
    builder.adjust(*rows)
    return MenuView(
        Screen.ADMIN_REQUESTS,
        "\n".join(lines),
        builder.as_markup(),
        revision,
    )


def render_admin_followers(dto: AdminFollowerPage, revision: int = 0) -> MenuView:
    builder = _builder()
    lines = [f"Счета подписчиков · страница {dto.page + 1}", ""]
    if not dto.items:
        lines.append("Подключённых счетов пока нет.")
    for item in dto.items:
        owner = str(item.owner_user_id) if item.owner_user_id is not None else "без владельца"
        state_label = _FOLLOWER_STATE_LABELS.get(item.copy_state, "⚪ неизвестно")
        lines.append(
            f"{owner} · {item.account_masked or 'адрес скрыт'}\n"
            f"{state_label} · риск {_percent(item.risk_percent)}"
        )
        builder.button(
            text=f"↻ Пересверить {owner}",
            callback_data=_cb(
                MenuAction.ADMIN_FOLLOWER_RECONCILE,
                revision,
                key=follower_selection_key(item.account_id),
                page=dto.page,
            ),
        )
    nav_count = 0
    if dto.has_previous:
        builder.button(
            text="‹ Предыдущие",
            callback_data=_cb(MenuAction.ADMIN_FOLLOWERS, revision, page=dto.page - 1),
        )
        nav_count += 1
    if dto.has_next:
        builder.button(
            text="Следующие ›",
            callback_data=_cb(MenuAction.ADMIN_FOLLOWERS, revision, page=dto.page + 1),
        )
        nav_count += 1
    builder.button(text="‹ Админка", callback_data=_cb(MenuAction.ADMIN, revision))
    builder.button(text="⌂ На главную", callback_data=_cb(MenuAction.HOME, revision))
    rows = [1] * len(dto.items)
    if nav_count:
        rows.append(nav_count)
    rows.append(2)
    builder.adjust(*rows)
    return MenuView(Screen.ADMIN_FOLLOWERS, "\n\n".join(lines), builder.as_markup(), revision)


def render_admin_user_confirmation(target_user_id: int, revision: int = 0) -> MenuView:
    builder = _builder()
    text = (
        "Разрешить доступ?\n\n"
        f"Telegram ID: {target_user_id}\n\n"
        "Пользователь сможет открыть бота и самостоятельно подключить свой "
        "тестовый Aster-счёт. Админские права ему не выдаются."
    )
    builder.button(
        text="Разрешить",
        callback_data=_cb(
            MenuAction.ADMIN_USER_ALLOW,
            revision,
            key=str(target_user_id),
        ),
    )
    builder.button(text="Отмена", callback_data=_cb(MenuAction.ADMIN_USERS, revision))
    builder.adjust(1, 1)
    return MenuView(Screen.CONFIRM, text, builder.as_markup(), revision)


__all__ = [
    "render_admin",
    "render_admin_access_requests",
    "render_admin_followers",
    "render_admin_user_confirmation",
    "render_admin_users",
]
