"""Guest access-request and direct-onboarding Telegram view renderers."""

from __future__ import annotations

from aiogram.types import InlineKeyboardMarkup

from copytradeaster.application.models import AccessRequestDTO, AccessRequestStatus
from copytradeaster.onboarding.errors import OnboardingErrorCode as E
from copytradeaster.telegram import access as tg_access
from copytradeaster.telegram.menu.callbacks import MenuAction as A
from copytradeaster.telegram.menu.callbacks import Screen as S
from copytradeaster.telegram.menu.callbacks import _cb
from copytradeaster.telegram.menu.sessions import MenuView
from copytradeaster.telegram.menu.views_user import _Btn, _kb, _view, _when

_ONBOARDING_ERROR_COPY: dict[E, tuple[str, str]] = {
    E.INVALID_INPUT: (
        "API wallet address и private key не являются одной парой.",
        "Возьмите API wallet address и private key, показанный под этим же адресом, "
        "и введите их заново.",
    ),
    E.AGENT_SIGNER_MISMATCH: (
        "API wallet address и private key не являются одной парой.",
        "Используйте private key, показанный под тем же API wallet address; "
        "не смешивайте значения разных API wallet.",
    ),
    E.AGENT_NOT_FOUND: (
        "API wallet сгенерирован, но ещё не авторизован обычным кошельком.",
        "Завершите авторизацию API wallet подписью обычного тестового кошелька, "
        "затем повторите проверку.",
    ),
    E.AGENT_INVALID: (
        "API wallet не удалось проверить.",
        "Проверьте, что API wallet окончательно авторизован обычным кошельком, "
        "и повторите подключение.",
    ),
    E.AGENT_READ_PERMISSION: (
        "Для API wallet не включено чтение.",
        "Включите чтение для API wallet и повторите подключение.",
    ),
    E.AGENT_PERP_PERMISSION: (
        "Для API wallet не включено разрешение Perps.",
        "Откройте настройки создаваемого API wallet, включите Perps и повторите подключение.",
    ),
    E.AGENT_WITHDRAW_PERMISSION: (
        "Для API wallet включён вывод средств.",
        "Выключите вывод средств для API wallet и повторите подключение.",
    ),
    E.AGENT_EXPIRED: (
        "Срок действия API wallet истёк или скоро закончится.",
        "Создайте новый API wallet или продлите действующий, затем повторите подключение.",
    ),
    E.AGENT_IP_WHITELIST: (
        "Ограничения по IP для API wallet не соответствуют политике подключения.",
        "Проверьте ограничения по IP для API wallet и повторите подключение.",
    ),
    E.SIGNED_READ_FAILED: (
        "Не удалось прочитать состояние тестового счёта.",
        "Проверьте авторизацию API wallet обычным кошельком и повторите попытку.",
    ),
    E.ACCOUNT_NOT_FLAT: (
        "Счёт не пустой.",
        "Закройте все открытые позиции и отмените открытые ордера, затем повторите подключение.",
    ),
    E.OPEN_ORDERS_PRESENT: (
        "На счёте есть открытые ордера.",
        "Отмените все открытые ордера и повторите подключение.",
    ),
    E.POSITION_MODE_MISMATCH: (
        "В Aster testnet не включён Hedge Mode.",
        "Откройте Settings → Position mode → Hedge Mode, затем повторите подключение.",
    ),
    E.OWNER_CONFLICT: (
        "У этого пользователя уже есть подключённый счёт.",
        "Используйте замену подключения для существующего счёта или сначала отключите его.",
    ),
    E.USER_ADDRESS_CONFLICT: (
        "Этот адрес обычного тестового кошелька уже подключён.",
        "Используйте другой отдельный testnet-счёт или откройте замену существующего.",
    ),
    E.MASTER_ADDRESS: (
        "Указан счёт-источник, а не отдельный счёт подписчика.",
        "Используйте другой отдельный обычный тестовый кошелёк для копирования.",
    ),
    E.TESTNET_REQUIRED: (
        "Подключение разрешено только к Aster testnet.",
        "Откройте Aster testnet и повторите ввод данных этого testnet-счёта.",
    ),
    E.INVALID_CONFIG: (
        "Проверка подключения временно недоступна.",
        "Повторите попытку позже. Если ошибка повторится, обратитесь к администратору.",
    ),
    E.COMMIT_FAILED: (
        "Сохранение подключения не завершилось.",
        "Данные не считаются подтверждёнными. Повторите попытку через кнопку ниже.",
    ),
    E.ACTIVATION_FAILED: (
        "Данные сохранены на паузе, но запуск подключения не завершился.",
        "Повторите попытку через кнопку ниже; бот безопасно попробует активацию ещё раз.",
    ),
}
_DEFAULT_ERR = (
    "Проверка подключения временно не завершилась.",
    "Повторите попытку через кнопку ниже. Если ошибка повторится, попробуйте позже.",
)


def _guest_cb(action: tg_access.GuestAccessAction, token: str = "", choice: int = 0) -> str:
    return tg_access.GuestAccessCallback(action=action, token=token, choice=choice).pack()


def _retry_view(text: str, rev: int, replacement: bool) -> MenuView:
    cb = _cb(A.ONBOARDING_RETRY, rev, key="replace" if replacement else "connect")
    return _view(
        S.ONBOARDING_ERROR,
        text,
        rev,
        [("🔄 Попробовать снова", cb), ("⌂ На главную", A.HOME)],
        (1, 1),
    )


def render_access_captcha(
    challenge: tg_access.CaptchaChallenge, revision: int = 0, *, notice: str | None = None
) -> MenuView:
    text = (
        "Доступ к Aster Copy\n\n"
        "Перед регистрацией нужна короткая проверка. После правильного ответа "
        "заявка сама уйдёт администратору — Telegram ID пересылать не нужно.\n\n"
        f"{f'{notice}\n\n' if notice else ''}Сколько будет {challenge.prompt}"
    )
    act = tg_access.GuestAccessAction.ANSWER
    btns: list[_Btn] = [(str(c), _guest_cb(act, challenge.token, c)) for c in challenge.choices]
    return _view(S.ACCESS, text, revision, btns, (2, 2))


def render_access_pending(dto: AccessRequestDTO, revision: int = 0) -> MenuView:
    del dto
    text = (
        "Заявка отправлена\n\n"
        "Заявка сохранена и видна администратору в разделе «Заявки» админки. "
        "Повторно отправлять её не нужно. После решения бот откроет пользовательское меню."
    )
    btn = ("↻ Проверить статус", _guest_cb(tg_access.GuestAccessAction.STATUS))
    return _view(S.ACCESS, text, revision, [btn])


def render_access_rejected(revision: int = 0) -> MenuView:
    text = (
        "Доступ пока не подтверждён\n\nЕсли это ошибка, через минуту можно пройти проверку ещё раз."
    )
    btn = ("Пройти проверку снова", _guest_cb(tg_access.GuestAccessAction.RETRY))
    return _view(S.ACCESS, text, revision, [btn])


def render_access_wait(text: str, revision: int = 0) -> MenuView:
    return _view(S.ACCESS, text, revision, [])


def access_request_card(dto: AccessRequestDTO) -> tuple[str, InlineKeyboardMarkup]:
    act_cls = tg_access.AccessDecisionAction
    cb_cls = tg_access.AccessDecisionCallback
    btns: list[_Btn] = [
        ("✅ Открыть доступ", cb_cls(action=act_cls.APPROVE, request_id=dto.request_id).pack()),
        ("⛔ Отклонить", cb_cls(action=act_cls.REJECT, request_id=dto.request_id).pack()),
    ]
    text = (
        "Новая заявка на доступ\n\n"
        f"Пользователь: {dto.display_name or 'имя не указано'}\n"
        f"Имя в Telegram: {f'@{dto.username}' if dto.username else 'не указан'}\n"
        f"Telegram ID: {dto.user_id}\nПолучена: {_when(dto.requested_at)}\n\n"
        "Проверка пройдена. Открыть пользовательское меню?"
    )
    return text, _kb(btns, (2,))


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
    code: E | None, revision: int = 0, *, replacement: bool = False
) -> MenuView:
    problem, remedy = _ONBOARDING_ERROR_COPY.get(code, _DEFAULT_ERR)
    heading = "Замена подключения не выполнена" if replacement else "Подключение не выполнено"
    text = (
        f"{heading}\n\n{problem}\n\nЧто сделать:\n{remedy}\n\n"
        "private key не сохраняется в форме. Перед повтором подготовьте значения заново."
    )
    return _retry_view(text, revision, replacement)


def render_onboarding_expired(revision: int = 0, *, replacement: bool = False) -> MenuView:
    heading = "Замена подключения прервана" if replacement else "Подключение прервано"
    text = (
        f"{heading}\n\nСессия подключения истекла. Введённые значения не сохранены.\n\n"
        "Начните заново через кнопку ниже."
    )
    return _retry_view(text, revision, replacement)


def render_onboarding_intro(revision: int = 0, *, replacement: bool = False) -> MenuView:
    btns: list[_Btn] = [
        ("Понятно, продолжить", A.CONSENT),
        ("Безопасность", A.SECURITY),
        ("‹ Назад", A.HOME),
    ]
    heading = "Замена подключения к Aster" if replacement else "Подключение к Aster"
    text = (
        f"{heading}\n\nПеред подключением\n"
        "1. Откройте Aster testnet → Settings → Position mode → Hedge Mode.\n"
        "2. При создании Agent/API wallet выберите Perps (canPerpTrade) и чтение; "
        "вывод средств выключите.\n"
        "3. Окончательно авторизуйте API wallet подписью обычного кошелька.\n"
        "4. Проверьте: нет открытых позиций и ордеров.\n\n"
        "Далее бот запросит по одному:\n"
        "1. адрес обычного тестового кошелька;\n2. API wallet address;\n3. private key.\n\n"
        "Главный ключ обычного кошелька не нужен.\n\n"
        "Каждое из трёх сообщений с данными бот удаляет сразу после чтения, до проверки. "
        "Закрытый ключ будет зашифрован, но Telegram не гарантирует исчезновение сообщения "
        "из уведомлений, скриншотов и кэша.\n"
        "Этот способ предназначен только для тестовой биржи. После подключения "
        "копирование останется на паузе до проверки риска."
    )
    return _view(S.ONBOARDING, text, revision, btns, (1, 2))
