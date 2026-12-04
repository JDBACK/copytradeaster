# Product

<!-- impeccable:product-schema 1 -->

## Platform

Private Telegram bot and 4-tab Telegram Mini App (`Главная`, `Позиции`, `Активность`, `Настройки`) over one shared `UserApplicationService`. Positions, PnL, trade history, and runtime status update automatically over an authenticated live channel without a manual refresh button.

## Users

- Фолловер: подключает выделенный Aster Futures V3 аккаунт, настраивает процент риска на Stop, включает или приостанавливает копирование, управляет жизненным циклом аккаунта и получает уведомления.
- Оператор (master trader): контролирует общий runtime, управляет глобальной паузой, reconciliation, доступом пользователей и аварийным закрытием. Per-account emergency остаётся внутренним механизмом control-core и не выставляется в пользовательский интерфейс.

Действующий fail-closed launch-cap составляет 10 REAL followers (`CT_MAX_FOLLOWERS=10`). Масштаб 30 до 100 followers остаётся будущей целью после отдельных нагрузочных замеров.

## Product purpose

Copytradeaster зеркалирует целевое состояние позиций одного master trader на подключённые follower аккаунты поверх Aster Futures V3. Пользователь подключает аккаунт без знания внутренней архитектуры, сразу видит готовность копирования и текущий риск, безопасно управляет паузой, историей и уведомлениями.

## Positioning

Система копирует состояние позиций, а не команды мастера. WebSocket служит быстрым сигналом, а authoritative REST snapshots, durable execution journal и периодический reconciliation восстанавливают точное состояние после повторов, сбоев и рестартов.

## Operating context

- Основной интерфейс в Telegram: компактные inline-экраны под сообщением; slash-команды (`/start`, `/menu`, `/cancel`, `/help`) служат точкой входа и recovery.
- Telegram Mini App работает поверх того же application layer, что и бот, без дублирования бизнес-логики.
- В Mini App нет штатной кнопки обновления: данные приходят по live-каналу, последний подтверждённый снимок остаётся на экране при разрыве, плашка `Нет связи` появляется только при фактическом молчании канала, а единственный ручной жест обновления представляет собой pull-to-refresh сверху оболочки.
- Текущая работа и приёмка ведутся на Aster Futures Testnet; выход на Mainnet заблокирован fail-closed флагом `CT_ALLOW_MAINNET=false` до отдельного решения владельца.
- Один Python/asyncio процесс и SQLite WAL обслуживают торговое ядро, Telegram-бота, outbox, history worker и Mini App.

## Capabilities and constraints

- Один master account и до 10 REAL followers в текущем launch-cap.
- Онбординг в Mini App выполняется через единую комбинированную EIP-712 подпись `ApproveAgent` (поля Builder включены, chainId 56, `CT_MAX_FEE_RATE=0.0001`, жёсткий кап Futures `0.001`); приватный ключ основного кошелька не покидает кошелёк пользователя, а signer генерируется и шифруется на бэкенде (`AESGCM-v2` AAD). Отдельный `approveBuilder` остаётся только в legacy CLI.
- Прямой ввод V3 credentials через Telegram разрешён только на testnet и не используется в production.
- Пользователь настраивает только процент денежного риска на защитном Stop (`risk_percent`). Плечо выбирается автоматически по signed `leverageBracket` с учётом operator и safety caps.
- Движок авторитетно зеркалирует `CROSSED`/`ISOLATED` мастера на фолловера через `positionRisk`. В `ISOLATED` вход и рост требуют залог не менее `2x` fee-buffered риска до Stop и проверки liquidation guard; Multi-Assets автоматически не переключается.
- Ручное или иное внешнее полное закрытие позиции фолловера при живом master episode ставит durable запрет на повторный вход до следующей сделки мастера (подробности в [docs/EXTERNAL_FOLLOWER_CLOSE_POLICY.md](docs/EXTERNAL_FOLLOWER_CLOSE_POLICY.md)).
- Account-owned история (открытые/закрытые сделки, детали с fills/events, лента активности) отдаёт только opaque refs и безопасные агрегаты. Для закрытых сделок публикуется единый доказанный net PnL либо честный gross при неполном покрытии или не-USDT комиссиях.
- Emergency actions доступны только администратору; Telegram handlers и Mini App transport никогда не вызывают торговые endpoints Aster напрямую.

## Brand commitments and visual baselines

- Имя продукта: `copytradeaster` / `ASTER COPY`.
- Язык пользовательского интерфейса: русский. Тон прямой, спокойный и точный, без маркетингового шума и сырых технических дампов.
- Утверждённая визуальная система Mini App: Aster dark theme (`miniapp/src/index.css` и `miniapp/src/styles/`), эталонные скриншоты в `docs/reports/acceptance-p27/`, `docs/reports/acceptance-s3/` и `docs/reports/assets/stage3-mini-app/`.

## Remaining product milestones

1. Явное решение владельца на включение Mainnet (`CT_ALLOW_MAINNET`) и вывод Builder-комиссий через Builder Center.
2. Продуктовое решение по учёту не-USDT комиссий (например, ASTER) при расчёте net PnL.
3. Опциональные sub-accounts и переход на PostgreSQL только при измеримой потребности масштаба.

## Product principles

1. Сначала показать состояние и следующий безопасный шаг, затем действие.
2. Одна бизнес-операция и один набор правил для Telegram и Mini App.
3. Опасные действия объясняют область влияния и требуют отдельного подтверждения.
4. Потеря Telegram UI или уведомления не меняет результат торговой операции.
5. Инфраструктурная сложность добавляется только после измеримой необходимости.

Связанные документы: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/ENGINE_TEST_STATUS_2026-08.md](docs/ENGINE_TEST_STATUS_2026-08.md), [docs/SIMPLIFICATION_ALMANAC.md](docs/SIMPLIFICATION_ALMANAC.md).
