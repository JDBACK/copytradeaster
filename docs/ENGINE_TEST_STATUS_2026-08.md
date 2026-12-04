# Статус тестирования и реестр багов copytradeaster

Единая точка истины по актуальным счётчикам сьютов, статусу live-приёмки и реестру закрытых дефектов. Счётчики из этого файла не дублируются в других документах. Исторические журналы кампаний августа и сентября 2026 сохранены в истории git.

## Текущие гейты верификации

| Гейт | Команда | База `1e0316b` (2026-11-23) | Упрощённое дерево `032391c` (2026-12-04) |
|---|---|---|---|
| Backend offline suite | `uv run pytest -q -m "not testnet"` | 1789 passed, 2 skipped, 96 deselected | 1831 passed, 2 skipped, 96 deselected (0 failed, 126.02s) |
| Backend coverage | `uv run pytest -q -m "not testnet" --cov=src/copytradeaster` | 88% (документарный порог >= 87%) | 92% (18069 stmts, 1520 missed, 31 файлов на 100%) |
| Shadow scale preflight | `CT_LOAD=1 uv run pytest tests/integration/test_shadow_scale.py` | 2 passed (30x100, 100x20) | 2 passed в 67.19s (30x100, 100x20; суммарно 1833 passed) |
| Python lint и format | `uv run ruff check --extend-select RUF100 . && uv run ruff format --check .` | 0 errors (401 files) | 0 errors, 0 `# noqa`/`# type: ignore`, 100% formatted |
| Mini App tests | `cd miniapp && pnpm test` | 37 files / 437 passed | 37 files / 395 passed (0 failed, консолидация через fixtures) |
| Mini App lint и build | `cd miniapp && pnpm lint && pnpm build` | Oxlint 0/0, 0 `.map` files | Oxlint 0/0 (105 files), Vite build PASS, 0 `.map` files |
| Doc gates | `check_doc_links --strict`, `check_doc_budgets`, `check_doc_facts` | all PASS | all PASS (`14` файлов, `8/8` бюджетов, `14/14` проб) |

## Оценка Bend 2.0.40 (2026-12-04)

Повторная эмпирическая оценка Bend `2.0.40` (`BendTT`, коммит `624dd9f4`) заменила устаревший ноябрьский отказ по 24-битным числам Bend 1:

- `Base` в Bend `2.0.40` содержит только `Nat`, `U32` и `F32` (без `Decimal`, `U64`, `I64` и Python FFI).
- 12-законный прототип прошёл `bend PROOF.bend --verdict` за `256.8 ms` и корректно провалил 4 негативных теста, но доказывает свойства отдельной модели `.bend`, а не кода Python.
- Решение: `REMOVE_STALE_BEND_REFS`. Устаревшие ссылки на Bend удалены из `AGENTS.md`; Python 3.12 с `_DecimalStrict` и `pytest` остаются единственным runtime и стеком верификации.

## Live Aster Testnet E2E приёмка упрощённого дерева (`032391c`, 2026-12-04)

Полный разбор упрощения, карты модулей и 20 закрытых предмайнетных дефектов (`BUG-01..04`, `GEM-07`, `F1A/B`, `F2A/B`, `SCR-01..04`, `NOTIF-01/02`, `ONB-01`, `APP-01`, `SEC-11`, `TST-01`, `OPUS-01..03`): [SIMPLIFICATION_ALMANAC.md](SIMPLIFICATION_ALMANAC.md).

- **Mark-stream и signed Testnet pytest (Wave 7B)**: `check_mark_stream.py` вернул `EXIT 0 STREAMING` (`39` фреймов за `15s`: `BTCUSDT=13`, `ETHUSDT=13`, `SOLUSDT=13`, шаг `1.00s`, REST fallback `794 ms`). Все 32 файла `tests/testnet/` (96 тестов) прогнаны серийно: `74 passed, 8 skipped, 14 failed` с **0 регрессиями продакшен-кода** (все 14 падений подтверждены как предсуществующие ограничения Testnet-стакана, баланса, устаревшего `wallet.txt` или FK-очистки из `main`; 2 дефекта рефакторинга тестовых хелперов из Batch A исправлены в `ba57c3d` и перепроверены на живом Testnet).
- **10-follower REAL `SOLUSDT` live soak и `FLAT-ALL` аудит (Wave 7B)**: провижининг 10 свежих REAL аккаунтов (`scale-f01..10`, `0` ошибок); 2 полных 7-фазных цикла `testnet_soak.py` завершились с `EXIT 0` (`512.57s`), **`276 / 276 CONFIRMED`** (`0` in-flight, `0` failures, `ingest_dropped=0`, `weight 2,149 / 2,400`), пройдены 3/3 fault-инъекции (`forced-reconnect`, `graceful-restart`, `SIGKILL -9` со stale-heartbeat доказательством). Независимый signed REST аудит: **`15 / 15` аккаунтов `FLAT-ALL`** (`DIRTY_TOTAL: 0`).
- **Live Mini App, безопасность, Chromium CDP и Telegram (Wave 7C)**: живой `run-bot` дошёл до `READY master_generation=3` (0-command reconcile invariant), `verify_menu_button.py` `EXIT 0`; **10/10** live HTTP/WS security-проб PASS; **8/8** режимов Chromium CDP (`audit_miniapp_browser.mjs`) PASS (`churn` подтвердил `liveSockets=1`, 0 ручных кнопок обновления, `jitter` 0 предупреждений); live Chrome `browse` (4 вкладки, 20 закрытых сделок, `#070707`, `.btn-ghost`, 0 console/page/429 ошибок) и live Telegram `/menu` (`<1s` ответ, 0 ошибок бота, идемпотентный `dev-up.sh stop`).
- **Предыдущая 30-REAL база (`1e0316b`, 2026-11-23)**: [reports/PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md](reports/PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md) (60-мин сок на 30 REAL `1,978 / 1,978 CONFIRMED`, `34 / 34 FLAT-ALL`, live close card `-0,19411755 USDT`).
- **Статус Mainnet**: `CT_ALLOW_MAINNET=false` сохранён; переключение на реальные средства требует отдельного явного решения владельца.

## Реестр закрытых багов (`#1` до `#27` и Phase 2/3)

| # | Дефект | Корневая причина и принятый инвариант |
|---|---|---|
| 1 | Осцилляция таргетов на sweep | Трекер master-магнитуд обновляется на каждом `recompute`, не только на WS-дельтах. |
| 2 | SQLite `database is locked` | Autocommit, немедленное закрытие курсоров, `Database.write_lock`, атомарный `INSERT ... RETURNING` nonce. |
| 3 | Тихий пропуск импортированных аккаунтов | `import-wallet` создаёт дефолтную `copy_settings` политику. |
| 4 | Дорастивание после partial close | `STALE_MASTER` guard (<5 c) блокирует расчёт по устаревшему состоянию. |
| 5 | Копиры не получали TP | Target проносит `tp_price` мастера в `Planner`. |
| 6 | Фантомное переоткрытие позиции | Направление филла берётся только из `S`; `ACCOUNT_UPDATE` информационный, не мутатор. |
| 7 | Пропуск присвоения `qty` | Очистка слотов защиты выполняется inline без раннего return. |
| 8 | Повторный вход после своего TP | `OWN_PROTECTIVE_FILLED` покрывает и Stop, и TP активного эпизода. |
| 9 | Игнорирование лимитных `STOP`/`TAKE_PROFIT` | Проектор и слоты поддерживают оба флейвора (`*_MARKET` и лимитные). |
| 10 | Отклонение лимитных защит `-1102` | `Planner` рассчитывает обязательный `price = trigger +/- 0.05%`. |
| 11 | `-4014 Price not increased by tick size` | Выравнивание цены делением на `tickSize`, а не `quantize`. |
| 12 | Зависшая дублирующая защита после failed cancel | Снапшот возвращает `extra_stops`/`extra_tps`; правило 9 `Planner` отменяет их с приоритетом 1. |
| 13 | Невозможный retry `CANCEL`/`SET_LEVERAGE` после FAILED | Существующая FAILED строка переводится в `PENDING` под исходным `command_key`. |
| 14 | Переоткрытие после dust-сокращения до нуля | `sync_basis.zero_target` (миграция `12`) персистит намеренный флэт до нового эпизода. |
| 15 | Фикс #14 ломал ONE_WAY flip | `TargetPosition.hold_flat_until_episode_end` отличает sticky dust-zero от транзитного flip-zero. |
| 16 | Flip не открывал новый эпизод | Смена знака закрывает старый `copy_trades` и открывает новый с `direction = +/-1` (миграция `13`). |
| 17 | Fixed Stop/TP не покрывал рост позиции | `ProtectiveOrder.orig_qty`, `closePosition=true` для market-защит, quantity-aware замена. |
| 18 | Повторный emergency съедался старым `CONFIRMED` | Персистентный UUID `operation_id`, pause до снапшотов, два flat verification snapshot. |
| 19 | Boot давал `READY` при неразрешённом `UNKNOWN` | `resolve_boot_unknowns` проверяет все in-flight строки; `UNRESOLVED` блокирует `READY`. |
| 20 | `READY` переживал `SIGKILL` | Runtime UUID и heartbeat; устаревший heartbeat даёт `stale`. |
| 21 | `FakeAster`/`ShadowExchange` скрывали ошибки защиты | Добавлены строгие правила ONE_WAY/HEDGE, `closePosition` и partial-fill. |
| 22 | Direct onboarding скрывал причину preflight failure | Typed `OnboardingApplicationError.code` и безопасный enum-mapping на границе UI. |
| 23 | Наслоение карточек onboarding в Telegram | Удаление входных сообщений до проверки, свежие карточки и сброс retired anchor в FSM. |
| 24 | Сырые имена команд в Telegram-уведомлениях | Единый форматировщик `notifications/formatter.py` и `trade_cards.format_user_event`. |
| 25 | FAILED `SET_LEVERAGE` не блокировал `MARKET_OPEN` | DAG `action_id` / `depends_on_action_id` переводит зависимые входы в `BLOCKED`. |
| 26 | Потеря известного плеча flat-символа | `AccountState.symbol_leverages` читает все строки `positionRisk`, включая flat. |
| 27 | Ложный liquidation guard на HEDGE (25.5M) | Проверка стороны ликвидации относительно текущего mark (wrong-side guard). |
| P2 | `SEC-01..18`, `B1..B8`, `P0-*`, `S1..S6` | Закрыты в Phase 2 (`PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md` §2). |
| P3 | `phase3-fix1..fix5` | Закрыты по итогам 30-REAL live соков и Chrome WebView (`PRE_MAINNET_AUDIT_REFACTOR_E2E_2026-11.md` §3). |
| S1 | 20 предмайнетных фиксов упрощения и Opus-ревью (`BUG-01..04`, `GEM-07`, `F1A/B`, `F2A/B`, `ONB-01`, `APP-01`, `SEC-11`, `OPUS-01..03` и др.) | Закрыты в ветке упрощения до `032391c` ([SIMPLIFICATION_ALMANAC.md](SIMPLIFICATION_ALMANAC.md) §4.2). |

## Осознанные границы и открытые неблокирующие пункты

1. **Вход фолловеров всегда `MARKET`**: лимитные ордера мастера копируются по факту исполнения (`fill-copy`).
2. **Один runtime процесс**: heartbeat обнаруживает kill/stale, но не является распределённым mutex для запуска двух `App` на одной SQLite.
3. **Идентичный position mode**: оператор обеспечивает согласованный режим аккаунтов (ONE_WAY или HEDGE); Multi-Assets автоматически не переключается.
4. **Не-USDT комиссии (ASTER)**: без исторического курса сделки честно остаются `gross_only` (`non_usdt_cost`); продуктовая политика оценки открыта.
5. **P2 proof gap**: полный `App`/OS-process restart поверх external-close latch (`#60` до `#62`) проверен пересборкой `Coordinator`/`Executor` на общей SQLite, не полной перезагрузкой процесса.
6. **Неблокирующие наблюдения Phase 3**: `R2` (многонедельный backfill-хвост `capture` по +7д), `DEF-3D-05` (косметические мелочи UI) и неликвидная книга `BTCUSDT` на Aster Testnet (для соков используется `SOLUSDT`).
