# Политика внешнего закрытия позиции follower

Статус: реализовано и подтверждено offline и signed Aster Testnet (дата решения: 2026-09-12, upgrade continuity закрыта 2026-09-13).

## Продуктовое правило

Если follower закрыл свою позицию вне движка (вручную, по ликвидации или ADL), пока master удерживает текущий торговый эпизод, движок фиксирует отказ от этого эпизода и не переоткрывает позицию автоматически.

После такого перехода движок обязан:

1. оставить затронутую ногу конкретного follower во flat;
2. запретить автоматический `MARKET_OPEN` в рамках того же master `trade_id`;
3. сохранять запрет через периодические сверки и рестарт процесса;
4. при ручном повторном открытии follower в том же эпизоде закрыть этот объём (`zero-target`) и отменить оставшиеся bot-owned Stop/TP без снятия блокировки;
5. разрешить новый вход только после открытия нового master эпизода (`copy_trades.trade_id`) или отдельного подтверждённого re-arm.

Правило применяется независимо от знака P&L и изолировано по `(account_id, symbol, position_side, episode_trade_id)`. Остальные followers и другие символы продолжают работу без изменений.

## Разделение причин перехода во flat

Движок не смешивает четыре разных источника flat-состояния:

1. **Подтверждённое закрытие движка**: новая `CONFIRMED` команда `MARKET_CLOSE` того же эпизода, чей сохранённый биржевой `executed_qty` (миграция `61`) покрывает предыдущий authoritative `qty`. Запрошенный объём и ответ `-2022 already flat` (`executed_qty = 0`) доказательством не считаются.
2. **Собственный защитный ордер движка**: linked bot-owned Stop или TP, подтверждённый биржей как `FILLED`, записывает durable маркер `own_protective_filled` (миграция `61`) для текущего эпизода. Повторный вход в том же эпизоде остаётся заблокированным, при этом внешний latch не ставится.
3. **Намеренный dust-flat**: пропорциональное сокращение ниже `stepSize` сохраняет отдельный sticky-маркер `sync_basis.zero_target` (миграция `12`), не смешиваясь с внешним закрытием.
4. **Внешнее или недоказанное закрытие (`EXTERNAL_OR_UNKNOWN`)**: любой полный authoritative переход `non-zero` во `flat` без одного из доказательств выше защёлкивает `external_close_blocked = 1`.

## Реализация в коде и схеме БД

- **Миграция `60`** (`src/copytradeaster/storage/migrations.py`): добавляет в `sync_basis` поля `episode_trade_id`, `last_observed_qty`, `last_engine_close_key`, `external_close_blocked` и `external_close_reason`.
- **Миграция `61`**: добавляет `execution_commands.executed_qty` и `sync_basis.own_protective_filled`.
- **Миграция `62` (upgrade continuity)**: для активных эпизодов, обновлённых со старых версий (`60` или `61`), где уже наблюдался flat при наличии linked Stop/TP без сохранённого доказательства `FILLED`, ставит карантин `external_close_reason = 'UPGRADE_FLAT_CAUSE_UNKNOWN'`. Карантин не объявляет fill доказанным, переживает сбой следующего `query_order` и снимается новым master `trade_id`.
- **Наблюдение и защита от шума** (`trading/external_close.py`, `trading/coordinator.py`): observation обновляется только после полного authoritative REST snapshot (`balance`, `positionRisk`, `openOrders`). Ошибка любого REST-запроса не создаёт ложный переход; Mini App private stream в классификации не участвует.
- **Граница эпизода и уведомления**: `CopyTradeRepo.open_trade()` сбрасывает latch только при новом master `trade_id`; `SyncBasisRepo.rearm_external_close()` держит persistence-шов для будущего подтверждаемого re-arm. Причина пропуска `EXTERNAL_FOLLOWER_CLOSE` формирует понятную карточку уведомления.

## Матрица инвариантов (покрыто тестами)

| Сценарий | Требуемое поведение |
|---|---|
| Ручное закрытие follower (прибыль, убыток или ноль) | Latch фиксируется, повторного `MARKET_OPEN` нет |
| Ручной reopen в том же эпизоде | Нога получает zero-target, открытый объём закрывается, latch сохраняется |
| События master по другому символу или периодический reconcile | Заблокированная нога остаётся flat |
| Пересборка `Coordinator`/`Executor` на той же SQLite | Latch восстанавливается из `sync_basis` |
| Закрытие старой и открытие новой сделки master | Новый `trade_id` снимает latch, вход проходит обычные gates |
| Срабатывание собственного Stop или TP движка | Сохраняется durable `own_protective_filled`, переживает ошибку `query_order` |
| Upgrade со старого flat с linked Stop/TP (`#60`/`#61` к `#62`) | Ставится карантин `UPGRADE_FLAT_CAUSE_UNKNOWN` до нового `trade_id` |
| Engine dust-close | Ставится `zero_target`, внешний latch не ставится |
| Частичный или нулевой `MARKET_CLOSE` (`-2022`) | Не маскирует внешний переход во flat |
| Временный сбой REST-чтения follower | Неполный снимок не изменяет observation |

Основные регрессии: `tests/integration/test_end_to_end_fake.py` (`test_manual_close_blocks_reentry_until_new_episode_and_after_restart`) и signed Testnet `tests/testnet/test_one_way_engine_e2e.py` (`test_external_follower_close_stays_flat_until_next_master_episode`).

## Остаточные границы

1. Пользовательский подтверждаемый same-episode re-arm пока не выведен в Telegram, Mini App или CLI; штатный путь остаётся ожидание следующей сделки мастера.
2. Ликвидация и ADL безопасно попадают в `EXTERNAL_OR_UNKNOWN` без переоткрытия, но отдельной пользовательской классификации этих причин нет.
3. Полный `App`/OS-process restart поверх этого latch остаётся открытым P2 proof gap (проверена пересборка `Coordinator`/`Executor` на общей SQLite).
