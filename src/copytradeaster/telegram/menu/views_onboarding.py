"""Guest access-request and direct-onboarding Telegram view renderers."""

from __future__ import annotations

from aiogram.types import InlineKeyboardMarkup

from copytradeaster.application.models import AccessRequestDTO, AccessRequestStatus
from copytradeaster.onboarding.errors import OnboardingErrorCode
from copytradeaster.telegram.access import (
    AccessDecisionAction,
    AccessDecisionCallback,
    CaptchaChallenge,
    GuestAccessAction,
    GuestAccessCallback,
)
from copytradeaster.telegram.menu.callbacks import MenuAction, Screen, _cb
from copytradeaster.telegram.menu.sessions import MenuView
from copytradeaster.telegram.menu.views_user import _builder, _when

_ONBOARDING_ERROR_COPY: dict[OnboardingErrorCode, tuple[str, str]] = {
    OnboardingErrorCode.INVALID_INPUT: (
        "API wallet address и private key не являются одной парой.",
        "Возьмите API wallet address и private key, показанный под этим же адресом, "
        "и введите их заново.",
    ),
    OnboardingErrorCode.AGENT_SIGNER_MISMATCH: (
        "API wallet address и private key не являются одной парой.",
        "Используйте private key, показанный под тем же API wallet address; "
        "не смешивайте значения разных API wallet.",
    ),
    OnboardingErrorCode.AGENT_NOT_FOUND: (
        "API wallet сгенерирован, но ещё не авторизован обычным кошельком.",
        "Завершите авторизацию API wallet подписью обычного тестового кошелька, "
        "затем повторите проверку.",
    ),
    OnboardingErrorCode.AGENT_INVALID: (
        "API wallet не удалось проверить.",
        "Проверьте, что API wallet окончательно авторизован обычным кошельком, "
        "и повторите подключение.",
    ),
    OnboardingErrorCode.AGENT_READ_PERMISSION: (
        "Для API wallet не включено чтение.",
        "Включите чтение для API wallet и повторите подключение.",
    ),
    OnboardingErrorCode.AGENT_PERP_PERMISSION: (
        "Для API wallet не включено разрешение Perps.",
        "Откройте настройки создаваемого API wallet, включите Perps и повторите подключение.",
    ),
    OnboardingErrorCode.AGENT_WITHDRAW_PERMISSION: (
        "Для API wallet включён вывод средств.",
        "Выключите вывод средств для API wallet и повторите подключение.",
    ),
    OnboardingErrorCode.AGENT_EXPIRED: (
        "Срок действия API wallet истёк или скоро закончится.",
        "Создайте новый API wallet или продлите действующий, затем повторите подключение.",
    ),
    OnboardingErrorCode.AGENT_IP_WHITELIST: (
        "Ограничения по IP для API wallet не соответствуют политике подключения.",
        "Проверьте ограничения по IP для API wallet и повторите подключение.",
    ),
    OnboardingErrorCode.SIGNED_READ_FAILED: (
        "Не удалось прочитать состояние тестового счёта.",
        "Проверьте авторизацию API wallet обычным кошельком и повторите попытку.",
    ),
    OnboardingErrorCode.ACCOUNT_NOT_FLAT: (
        "Счёт не пустой.",
        "Закройте все открытые позиции и отмените открытые ордера, затем повторите подключение.",
    ),
    OnboardingErrorCode.OPEN_ORDERS_PRESENT: (
        "На счёте есть открытые ордера.",
        "Отмените все открытые ордера и повторите подключение.",
    ),
    OnboardingErrorCode.POSITION_MODE_MISMATCH: (
        "В Aster testnet не включён Hedge Mode.",
        "Откройте Settings → Position mode → Hedge Mode, затем повторите подключение.",
    ),
    OnboardingErrorCode.OWNER_CONFLICT: (
        "У этого пользователя уже есть подключённый счёт.",
        "Используйте замену подключения для существующего счёта или сначала отключите его.",
    ),
    OnboardingErrorCode.USER_ADDRESS_CONFLICT: (
        "Этот адрес обычного тестового кошелька уже подключён.",
        "Используйте другой отдельный testnet-счёт или откройте замену существующего.",
    ),
    OnboardingErrorCode.MASTER_ADDRESS: (
        "Указан счёт-источник, а не отдельный счёт подписчика.",
        "Используйте другой отдельный обычный тестовый кошелёк для копирования.",
    ),
    OnboardingErrorCode.TESTNET_REQUIRED: (
        "Подключение разрешено только к Aster testnet.",
        "Откройте Aster testnet и повторите ввод данных этого testnet-счёта.",
    ),
    OnboardingErrorCode.INVALID_CONFIG: (
        "Проверка подключения временно недоступна.",
        "Повторите попытку позже. Если ошибка повторится, обратитесь к администратору.",
    ),
    OnboardingErrorCode.COMMIT_FAILED: (
        "Сохранение подключения не завершилось.",
        "Данные не считаются подтверждёнными. Повторите попытку через кнопку ниже.",
    ),
    OnboardingErrorCode.ACTIVATION_FAILED: (
        "Данные сохранены на паузе, но запуск подключения не завершился.",
        "Повторите попытку через кнопку ниже; бот безопасно попробует активацию ещё раз.",
    ),
}


def render_access_captcha(
    challenge: CaptchaChallenge,
    revision: int = 0,
    *,
    notice: str | None = None,
) -> MenuView:
    builder = _builder()
    text = (
        "Доступ к Aster Copy\n\n"
        "Перед регистрацией нужна короткая проверка. После правильного ответа "
        "заявка сама уйдёт администратору — Telegram ID пересылать не нужно.\n\n"
    )
    if notice:
        text += f"{notice}\n\n"
    text += f"Сколько будет {challenge.prompt}"
    for choice in challenge.choices:
        callback = GuestAccessCallback(
            action=GuestAccessAction.ANSWER,
            token=challenge.token,
            choice=choice,
        )
        callback.pack()
        builder.button(text=str(choice), callback_data=callback)
    builder.adjust(2, 2)
    return MenuView(Screen.ACCESS, text, builder.as_markup(), revision)


def render_access_pending(dto: AccessRequestDTO, revision: int = 0) -> MenuView:
    del dto
    builder = _builder()
    callback = GuestAccessCallback(action=GuestAccessAction.STATUS)
    callback.pack()
    builder.button(text="↻ Проверить статус", callback_data=callback)
    return MenuView(
        Screen.ACCESS,
        "Заявка отправлена\n\n"
        "Заявка сохранена и видна администратору в разделе «Заявки» админки. "
        "Повторно отправлять её не нужно. После решения бот откроет "
        "пользовательское меню.",
        builder.as_markup(),
        revision,
    )


def render_access_rejected(revision: int = 0) -> MenuView:
    builder = _builder()
    callback = GuestAccessCallback(action=GuestAccessAction.RETRY)
    callback.pack()
    builder.button(text="Пройти проверку снова", callback_data=callback)
    return MenuView(
        Screen.ACCESS,
        "Доступ пока не подтверждён\n\n"
        "Если это ошибка, через минуту можно пройти проверку ещё раз.",
        builder.as_markup(),
        revision,
    )


def render_access_wait(text: str, revision: int = 0) -> MenuView:
    return MenuView(Screen.ACCESS, text, _builder().as_markup(), revision)


def access_request_card(dto: AccessRequestDTO) -> tuple[str, InlineKeyboardMarkup]:
    builder = _builder()
    approve = AccessDecisionCallback(
        action=AccessDecisionAction.APPROVE,
        request_id=dto.request_id,
    )
    reject = AccessDecisionCallback(
        action=AccessDecisionAction.REJECT,
        request_id=dto.request_id,
    )
    approve.pack()
    reject.pack()
    builder.button(text="✅ Открыть доступ", callback_data=approve)
    builder.button(text="⛔ Отклонить", callback_data=reject)
    builder.adjust(2)
    identity = dto.display_name or "имя не указано"
    username = f"@{dto.username}" if dto.username else "не указан"
    requested = _when(dto.requested_at)
    text = (
        "Новая заявка на доступ\n\n"
        f"Пользователь: {identity}\n"
        f"Имя в Telegram: {username}\n"
        f"Telegram ID: {dto.user_id}\n"
        f"Получена: {requested}\n\n"
        "Проверка пройдена. Открыть пользовательское меню?"
    )
    return text, builder.as_markup()


def access_decision_text(dto: AccessRequestDTO, *, menu_sent: bool | None = None) -> str:
    identity = dto.display_name or (f"@{dto.username}" if dto.username else str(dto.user_id))
    if dto.status is AccessRequestStatus.APPROVED:
        delivery = (
            "Пользовательское меню отправлено."
            if menu_sent
            else "Пользователь может открыть меню командой /start."
        )
        return f"✅ Доступ открыт\n\n{identity}\n{delivery}"
    return f"⛔ Заявка отклонена\n\n{identity}"


def render_onboarding_error(
    code: OnboardingErrorCode | None,
    revision: int = 0,
    *,
    replacement: bool = False,
) -> MenuView:
    """Render a typed, secret-safe and recoverable onboarding failure."""
    problem, remedy = _ONBOARDING_ERROR_COPY.get(
        code,
        (
            "Проверка подключения временно не завершилась.",
            "Повторите попытку через кнопку ниже. Если ошибка повторится, попробуйте позже.",
        ),
    )
    heading = "Замена подключения не выполнена" if replacement else "Подключение не выполнено"
    builder = _builder()
    builder.button(
        text="🔄 Попробовать снова",
        callback_data=_cb(
            MenuAction.ONBOARDING_RETRY,
            revision,
            key="replace" if replacement else "connect",
        ),
    )
    builder.button(text="⌂ На главную", callback_data=_cb(MenuAction.HOME, revision))
    builder.adjust(1, 1)
    text = (
        f"{heading}\n\n{problem}\n\n"
        f"Что сделать:\n{remedy}\n\n"
        "private key не сохраняется в форме. Перед повтором подготовьте значения заново."
    )
    return MenuView(Screen.ONBOARDING_ERROR, text, builder.as_markup(), revision)


def render_onboarding_expired(
    revision: int = 0,
    *,
    replacement: bool = False,
) -> MenuView:
    """Render a clean recovery card after an onboarding session expires."""
    builder = _builder()
    builder.button(
        text="🔄 Попробовать снова",
        callback_data=_cb(
            MenuAction.ONBOARDING_RETRY,
            revision,
            key="replace" if replacement else "connect",
        ),
    )
    builder.button(text="⌂ На главную", callback_data=_cb(MenuAction.HOME, revision))
    builder.adjust(1, 1)
    heading = "Замена подключения прервана" if replacement else "Подключение прервана"
    if not replacement:
        heading = "Подключение прервано"
    text = (
        f"{heading}\n\n"
        "Сессия подключения истекла. Введённые значения не сохранены.\n\n"
        "Начните заново через кнопку ниже."
    )
    return MenuView(Screen.ONBOARDING_ERROR, text, builder.as_markup(), revision)


def render_onboarding_intro(revision: int = 0, *, replacement: bool = False) -> MenuView:
    """Show the short consent screen before collecting any credentials."""
    builder = _builder()
    builder.button(text="Понятно, продолжить", callback_data=_cb(MenuAction.CONSENT, revision))
    builder.button(text="Безопасность", callback_data=_cb(MenuAction.SECURITY, revision))
    builder.button(text="‹ Назад", callback_data=_cb(MenuAction.HOME, revision))
    builder.adjust(1, 2)
    heading = "Замена подключения к Aster" if replacement else "Подключение к Aster"
    text = (
        f"{heading}\n\n"
        "Перед подключением\n"
        "1. Откройте Aster testnet → Settings → Position mode → Hedge Mode.\n"
        "2. При создании Agent/API wallet выберите Perps (canPerpTrade) и чтение; "
        "вывод средств выключите.\n"
        "3. Окончательно авторизуйте API wallet подписью обычного кошелька.\n"
        "4. Проверьте: нет открытых позиций и ордеров.\n\n"
        "Далее бот запросит по одному:\n"
        "1. адрес обычного тестового кошелька;\n"
        "2. API wallet address;\n"
        "3. private key.\n\n"
        "Главный ключ обычного кошелька не нужен.\n\n"
        "Каждое из трёх сообщений с данными бот удаляет сразу после чтения, до проверки. "
        "Закрытый ключ будет зашифрован, но Telegram не гарантирует исчезновение сообщения "
        "из уведомлений, скриншотов и кэша.\n"
        "Этот способ предназначен только для тестовой биржи. После подключения "
        "копирование останется на паузе до проверки риска."
    )
    return MenuView(Screen.ONBOARDING, text, builder.as_markup(), revision)


__all__ = [
    "_ONBOARDING_ERROR_COPY",
    "access_decision_text",
    "access_request_card",
    "render_access_captcha",
    "render_access_pending",
    "render_access_rejected",
    "render_access_wait",
    "render_onboarding_error",
    "render_onboarding_expired",
    "render_onboarding_intro",
]
