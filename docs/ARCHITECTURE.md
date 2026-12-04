# Архитектура copytradeaster

Архитектура покрывает торговое ядро, Telegram-бота, Builder onboarding и Telegram Mini App в одном процессе. Торговое ядро едино для всех интерфейсов; Strategy OCO/OTOCO намеренно исключены из исполнения фолловеров (§10). Текущий статус верификации и счётчики сьютов хранятся только в [ENGINE_TEST_STATUS_2026-08.md](ENGINE_TEST_STATUS_2026-08.md).

Исходные условия системы:

- один master account;
- действующий fail-closed launch-cap: 10 REAL followers (`CT_MAX_FOLLOWERS=10`); целевой масштаб архитектуры 30 до 100 followers требует отдельных нагрузочных замеров;
- Python 3.12, async-first (`asyncio`, `httpx`, `aiosqlite`, `aiohttp`, `aiogram 3.30`);
- надёжность финансовых операций важнее максимальной пропускной способности;
- без микросервисов и лишней инфраструктуры на текущем масштабе.

## 1. Архитектурный стиль

**Modular monolith, state reconciliation и durable execution journal.**

Один Python-процесс и одна БД SQLite WAL с явными границами пакетов. Микросервисы, Kafka, RabbitMQ, Celery, Redis, Kubernetes и CQRS-фреймворки не используются без измеримой потребности. Telegram, CLI и Mini App являются внешними интерфейсами вокруг одного торгового ядра.

## 2. Главный принцип копирования

Система копирует целевое **состояние**, а не команды мастера.

```text
master event -> master state changed -> calculate follower target state
  -> compare actual vs target -> execute minimal diff -> verify / reconcile
```

WebSocket служит быстрым триггером, а authoritative REST snapshots, durable execution journal и периодический reconciliation восстанавливают точное состояние после повторов, partial fill, сбоев сети и рестартов.

## 3. Основной runtime flow

```text
ASTER MASTER -> UserStream (aster/user_stream.py) -> MasterProjector (master/)
  -> DeltaDispatcher -> Coordinator (trading/) -> RiskEngine (risk/)
  -> Planner (diff -> ExecutionPlan DAG) -> Executor (SQLite journal)
  -> AsterClient / ShadowExchange -> Reconciler (periodic REST sweep)
```

Рядом с торговым потоком работает presentation-слой Mini App (§20): `App` публикует каждый собранный follower snapshot в process-local `FollowerSnapshotStore` (revision и UTC `captured_at`), а `MiniAppLiveRuntime` рассылает браузерным сессиям безопасные инвалидации по authenticated WebSocket. Приватные стримы фолловеров служат лишь сигналом переснять REST-снимок, а mark-price котировки обновляют только presentation PnL; ни то, ни другое не участвует в admission, planner или sizing.

## 4. Границы модулей

### `domain/`

Канонические модели (`models.py`, `_DecimalStrict`) и общие хелперы коэрции и кэширования (`coercion.py`: `parse_strict_decimal`, `decimal_or_none`, `as_utc_datetime`, `maybe_await`, `BoundedTTLMap`). `float` запрещён для цен, объёмов, комиссий и маржи. Общие форматирующие утилиты (`format_money`, `parse_bool_flag`) живут в `models.py`.

### `aster/`

Адаптер к Aster Futures V3 без copytrade- и risk-логики:

- `trading_api.py`, `requests.py` и `models.py`: подписанные торговые REST-запросы, разбор ответов и классификация ошибок;
- `management_api.py`: `approveAgent` и legacy CLI `approveBuilder`, классификация неизвестных исходов;
- `user_stream.py`: listenKey lifecycle, keepalive, backoff reconnect;
- `signing.py`: EIP-712 подписи двух контекстов: trading (`chainId=1666` mainnet / `714` testnet) и registration (`chainId=56` BSC EVM, валидатор отклоняет любые другие значения);
- `network_profile.py`: неизменяемый профиль сети (`AsterNetworkProfile` с `aster_chain` `"Mainnet"`/`"Testnet"`, fail-closed проверка несовместимых комбинаций);
- `rate_limits.py`: FIFO-сериализованный `SlidingWindowLimiter` с весами Aster;
- `shadow.py`: in-memory `ShadowExchange` с O(1) индексацией ордеров и поддержкой `margin_type` для opt-in testnet load-тестов;
- `ports.py`: явные `typing.Protocol` границы.

Nonce signer-ключа персистится в SQLite (`NonceStore.next_nonce`) ДО отправки подписи и восстанавливается после рестарта. При retry после `502`/`503`/`504`, non-JSON `500` или timeout (`MAX_ATTEMPTS=3`) сначала проверяется биржевое состояние по `clientOrderId`: `query_order`, затем до 3 чтений `allOrders` плюс дельта `positionRisk` для MARKET (`open_orders` подтверждает только условные `PLACE_STOP`/`PLACE_TP`).

### `master/`

`master/projector.py` (`MasterProjector`) и `master/events.py` нормализуют события `UserStream`, ведут эпизоды `copy_trades` и эмитят дельты в `DeltaDispatcher`. На реальном Aster `ACCOUNT_UPDATE` может прийти на ~7 мс раньше `ORDER_TRADE_UPDATE(x=TRADE)` с тем же `E`: такое опережение изолируется в `_au_drift` с авто-исцелением в `_apply_fill` без потери `dirty_symbols` при brownout.

### `risk/`

Чистый без-I/O расчёт риска (`engine.py`, `account_budget.py`):

```text
risk_budget = available_balance * risk_percent
quantity = floor_to_step(risk_budget / (abs(entry - stop) + fee_and_slippage_per_unit))
```

Плечо влияет на маржу и ликвидацию, но не задаёт денежный риск до Stop.

- **Account budget (`risk/account_budget.py`)**: резервирует суммарный mark-to-stop риск всех увеличений аккаунта (`CT_MAX_TOTAL_RISK_PCT`, по умолчанию `0.10` от USDT equity) и ограничивает margin на уровне `80%` available (`MARGIN_SAFETY=0.8`). Ноги не неттируются, неподтверждённые закрытия не освобождают резерв, отсутствие наблюдаемого стопа блокирует рост.
- **Liquidation guard**: оценивается относительно текущего mark (для LONG опасна `liq <= mark` с нарушением `liq >= stop * (1 - 0.005)`, для SHORT опасна `liq >= mark` с нарушением `liq <= stop * (1 + 0.005)`, равенство опасно; входной гейт держит MMR-запас `0.01`).
- **Margin mode и `ISOLATED` collateral**: режим `CROSSED`/`ISOLATED` читается из authoritative master/follower `positionRisk` (включая flat-строки). Неизвестный или конфликтный HEDGE-режим мастера блокирует новый риск. Перед входом planner строит `SET_MARGIN_TYPE` затем `SET_LEVERAGE` затем `MARKET_OPEN`. Занятый символ запрещает смену режима, но рост в уже совпадающем подтверждённом режиме разрешён; сокращения и защита выполняются при любом расхождении. Для `ISOLATED` вход и рост ограничивают плечо формулой `floor(entry / (2 * |entry - stop| * (1 + fee_buffer)))` (начальный залог не менее `2x` fee-buffered риска до Stop; если даже `1x` не хватает, вход запрещён), а post-fill сверка проверяет фактические `isolatedMargin` и `liquidationPrice` с защитным flatten при нарушении. Account-wide Multi-Assets ядро не переключает: биржевой отказ `-4168` оставляет вход заблокированным.

### `trading/`

Прикладное ядро исполнения:

- `coordinator.py`, `coordinator_gates.py`, `coordinator_notify.py`, `snapshot_reader.py`, `target_builder.py`, `target_guards.py`, `external_close.py`, `post_execution.py`: пересчёт затронутых фолловеров; снимок сначала читает `positionRisk`, затем scoped `openOrders` (снижение веса с 50w до 11-14w), `degraded` снимается только полным sweep;
- `planner.py`: чистый diff actual против target в минимальный DAG (`ExecutionPlan`);
- `executor.py`, `executor_orders.py`, `recovery.py`, `recovery_boot.py`: durable journal execution, диспетчеризация действий и единый resolver `UNKNOWN` для runtime и boot;
- `reconciler.py`, `sweep.py`: полная периодическая сверка;
- `leverage.py` (`LeverageManager`): RAM control-plane с глобальным каталогом `leverageBracket` и account-confirmed плечами (любое подтверждённое плечо `<=` ceilings считается готовым; read-before-write не откатывает stop-driven downshift обратно к максимуму; один `SET_LEVERAGE` на символ по минимуму целевых плеч HEDGE-ног);
- `registry.py` (`FollowerRegistry`): copy-on-write реестр с lock-free чтением;
- `master_boundary.py`, `delta_dispatcher.py`, `follower_lifecycle.py`, `bootstrap.py`: границы мастера (генерации, асинхронный `on_master_critical`, `DeltaDispatcher` коалесит дельты по генерациям и держит `drain_and_fence`, а fan-out ограничен семафором `DELTA_FANOUT_CONCURRENCY = 12` в `coordinator.py`), жизненный цикл фолловеров и boot;
- `builder_attribution.py`, `snapshots.py` (`FollowerSnapshotStore`): атрибуция Builder и локальный read-store презентации.

### `history/`

Durable импорт и проекция собственной истории фолловера (`reader.py`, `sync.py`, `backfill.py`, `capture.py`, `projector.py`, `projection.py`, `replay.py`, `reconcile.py`, `snapshot.py`, `protection.py`, `accounting.py`, `builder_fee_proof.py`, `event_builder.py`, `models.py`, `composition.py`, `worker.py`).

Импорт fills и обновление coverage в одной транзакции повышают `facts_revision` и двигают `dirty_from_ms`. Публикация episodes/events/boundary выполняется CAS-транзакцией; `public_ref` стабилен через continuation, рестарты и backfill. `HistoryWorker` соблюдает приоритет `fills (0)`, затем `income (1)`, затем `capture (2)`, чтобы закрытые карточки не уходили до импорта комиссий.

### `storage/`

SQLite WAL (`busy_timeout=30000`, `PRAGMA synchronous=FULL`, `0700`/`0600` права, кросс-процессная синхронизация кэша `sync_basis` через `PRAGMA data_version`).

- `migrations.py`: 65 миграций (0-based индексы `0..64`) и allowlist `ALLOWED_PRAGMA_TABLES` (реэкспортирован как `_ALLOWED_PRAGMA_TABLES` в `database.py`);
- `database.py`: async context manager `Database` и `Database.write_lock`;
- `repositories.py` (фасад) поверх `accounts.py`, `trading_repos.py`, `sync_basis_repo.py`, `telegram_users_repo.py`, `outbox_repo.py`, `onboarding_repos.py`, `telegram_repos.py`, `history.py`, `history_coverage.py`, `episodes.py`, `episode_allocations.py`, `events.py`, `sql_helpers.py`.

### `credentials/`

Шифрование и кэш signer (`crypto.py`, `service.py`, `store.py`). Credentials и `builder_onboarding_attempts` шифруются `AESGCM-v2` с AAD (`copytradeaster:credentials:v2:<account_id>` и `copytradeaster:builder_attempt:v2:<uid>:<pending_id>`; сохранено чтение `AESGCM-v1` fallback). `signer_address` кэшируется в памяти (0 per-request ECDSA).

Builder-онбординг использует 4 состояния (`PREPARED`, `APPROVAL_SENT`, `APPROVED`, `COMMITTED`) в `builder_onboarding_attempts`: `APPROVAL_SENT` fail-closed при transport/5xx/unknown и восстанавливается через signed `GET /agent` без повторной подписи кошелька (истёкший `approval_deadline_ms` без Agent откатывает в `PREPARED`). Commit Builder-атомарен (`credentials`, `agent_validations`, `identity_source=builder`, snapshot) с защитой от гонок через `account_version`; disconnect локальный (remote revoke не заявляется); reauthorization переиспользует того же signer и оставляет аккаунт в паузе.

### `onboarding/`

Два адаптера получения `TradingIdentity` (`direct.py`, `builder.py`, `builder_reauth.py`, `common.py`, `preflight.py`, `submission.py`, `validation.py`, `errors.py`, `models.py`, `providers.py`). Direct onboarding разрешён только на testnet, двухфазен (signed preflight строго до commit, публикация всегда paused) и пробрасывает наружу только typed `OnboardingErrorCode` без сырых payload биржи. Mini App Builder onboarding использует единый комбинированный `POST /fapi/v3/approveAgent` (`signature_plan=combined_approve_agent`, chainId 56).

### `notifications/`

`NotificationRouter` (`router.py`) идемпотентно пишет строки в SQLite outbox (`delivery.py`), а `TelegramOutboxWorker` (`worker.py`) доставляет их независимо с lease/retry/backoff, фильтрацией `access_enabled=1` и изоляцией 403 (`console.py`, `formatter.py`, `trade_cards.py`, `money.py`, `models.py`, `protocol.py`). Durable user-event consumer с per-scope cursor и rollout floor переводит события истории в уведомления и карточки (`format_user_event` скрывает неизвестные коды движка и переводит `SkipReason` на русский). Закрытые карточки перерендериваются перед отправкой с доказанным net PnL через `SqliteEpisodeMoneyReader`.

### `miniapp/`

aiohttp-транспорт под `/miniapp/` (`server.py` регистрирует 27 POST `/miniapp/api/*` и `GET /miniapp/api/live`; вынесены `transport.py`, `security.py`, `handlers_read.py`, `handlers_write.py`, `ws.py`, `live.py`, `live_hub.py`, `live_quotes.py`). Обеспечивает строгий HMAC `initData`, loopback/no-proxy dev-сессию (`CT_MINIAPP_DEV_UNSIGNED`, fail-closed), CSP `frame-ancestors`, HSTS, `Permissions-Policy`, `CORP`, `no-store` на API (включая `HTTPException`), `Host`-allowlist, dotfile `404` и многоуровневый HTTP rate-limit. Хендлеры обращаются только к `UserApplicationService`.

### `application/` и `telegram/`

`UserApplicationService` (`service.py` и модули `access`, `admin`, `audit`, `builder_attestation`, `confirmations`, `control`, `controls`, `dashboard`, `history_views`, `onboarding_flows`, `permissions`, `status`, `trade_views`, `dto/{history,protocol,status}.py`, `models.py`, `adapters.py`, `adapters_onboarding.py`, `adapters_runtime.py`, `engine.py`) представляет собой единую бизнес-границу для Telegram, Mini App и CLI. Фолловер меняет только `risk_percent`; `GLOBAL_EMERGENCY` доступен только администратору.

Пакет `telegram/` (`runtime.py`, `middleware.py`, `access.py`, `confirmations.py`, `flow.py`, `menu/{callbacks,engine,sessions,views_user,views_admin,views_onboarding}.py`, `routers/{access,common,settings,admin}.py`) зависит только от `ApplicationProtocol`. Проектные решения aiogram 3.30: один редактируемый inline dashboard с typed `CallbackData` (лимит 64 байта, лимит текста 4096 символов), короткие `StatesGroup` без экспериментальных `Scenes Wizard`, строгий порядок роутеров (`access`, `common`, `flow`, `settings`, `admin`, `fallback`), чтобы `/start`, `/menu`, `/cancel`, `/help` гарантированно сбрасывали FSM и очищали секреты в `finally`. Первичный доступ проходит через inline-капчу и `telegram_access_requests` с доставкой карточки env-админам.

### `cli/`

`cli/main.py` (`COMMAND_DISPATCH` на 13 подкоманд), `cli/wallet.py` и `cli/telegram_users.py`. Все команды открывают БД через `async with Database`.

## 5. Минимальные внутренние модели

Базовый набор dataclass/Pydantic-моделей (`domain/models.py`): `PositionKey` (различает `LONG`/`SHORT` в HEDGE), `ProtectiveOrder`, `PositionState`, `AccountState`, `RiskPolicy`, `TargetPosition`, `TargetState`, `ExecutionAction`, `ExecutionPlan`, `TradingIdentity`, `SymbolFilters`, `QtyDecision`. Торговые эпизоды `copy_trades` (`trade_id`, `direction = +/-1`) живут в storage и связывают планы, journal и `order_links`.

## 6. Planner и reconciliation

`Planner` (`trading/planner.py`) строит минимальный план из `(actual, target)`.

- **Идемпотентность**: повторный `reconcile()` при `actual == target` порождает 0 оценённых действий. Неоценённая генерация даёт `-1`. Scope снапшота локален вызову через ContextVar. `degraded` снимается только полным authoritative отчётом в `READY` для всех фолловеров без failures, с 0 действиями, чистым мастером, пустым in-flight, готовым leverage и в пределах cap.
- **Правило 9 (конвергенция защиты)**: на одной follower-leg остаётся ровно один bot-owned Stop и один TP; дубликаты (`extra_stops`/`extra_tps`) отменяются независимыми `CANCEL_ORDER` с приоритетом 1, включая flat-ногу.
- **Правило 1 (DAG зависимостей, баг #25)**: `SET_MARGIN_TYPE` затем `SET_LEVERAGE` затем `MARKET_OPEN` связаны через `action_id` и `depends_on_action_id`. Неуспех или `UNKNOWN` предшественника переводит зависимый вход в `BLOCKED`; закрытия и отмены независимы.
- **Семантика нулевого таргета**: `TargetPosition.hold_flat_until_episode_end=True` означает sticky dust-flat (`sync_basis.zero_target`, миграция `12`) или внешний close latch (`#60` до `#62`); `False` означает транзитный ноль flip'а (старый эпизод закрывается, новый открывается с противоположным `direction`, миграция `13`, снимая sticky-маркеры).
- **Внешнее закрытие follower**: полный authoritative переход `non-zero` во `flat` без нового `CONFIRMED` `MARKET_CLOSE` с достаточным `executed_qty` (`61`) и без `own_protective_filled` (`61`) ставит episode-bound latch (`60`, карантин апгрейда `62`); детали в [EXTERNAL_FOLLOWER_CLOSE_POLICY.md](EXTERNAL_FOLLOWER_CLOSE_POLICY.md).
- **Запуск reconciliation**: startup, master event, завершение команды фолловера, reconnect/boundary, периодический sweep (`reconcile_interval_s=15s`), ручной admin/CLI триггер.

## 7. Execution journal

Таблица `execution_commands`: `command_key` (PK), `account_id`, `trade_id`, `kind`, `payload`, `recovery_context`, `priority`, `status`, `attempts`, `last_error`, `client_order_id`, `operation_id`, `executed_qty`, `created_at`, `updated_at`.

Статусы (полный CHECK): `PENDING`, `SENDING`, `SUBMITTED`, `CONFIRMED`, `UNKNOWN`, `FAILED`. Эфемерный `BLOCKED` в журнал не пишется.

Ошибки `502`/`503`/`504`, non-JSON `500` (`code == 0`), timeout и коды `-1000`/`-1006`/`-1007` переводят команду в `UNKNOWN`. Для MARKET до перехода `PENDING` в `SENDING` сохраняется `recovery_context` (symbol, leg, pre-mutation Decimal позиция, ожидаемый signed delta). Runtime, retry и boot используют единый resolver:

- `FOUND`: исходный COID имеет терминальный результат либо `positionRisk` показывает полный ожидаемый delta;
- `PROVEN_NOT_EXECUTED`: COID отсутствует в трёх полных чтениях `allOrders` и позиция не менялась; только этот исход разрешает новый COID;
- `UNRESOLVED`: недоступны reads, `allOrders` насыщен 1000 строками, повреждён `recovery_context` или противоречива дельта; ставит `degraded` и блокирует новые economic mutations, оставляя сокращения и защиту доступными.

### Builder attribution (`builder + feeRate`)

Атрибуция применяется после формирования `command_key` при сборке `PlaceOrderRequest` (`builder`, `feeRate`, hard cap `0.001`). `BuilderAttributionProvider` возвращает `DIRECT`, `BUILDER_VALID` или `BUILDER_UNAVAILABLE` по durable proof, текущему signer, строгим tri-state правам Agent (`read=True`, `perp=True`, `withdraw=False`) и совпадению конфига. При `UNAVAILABLE` вход падает fail-closed до HTTP, а close/Stop/TP идут fallback без полей. Только код `-5026` инвалидирует атрибуцию в runtime (вход fail-closed, сокращение получает один `DIRECT` retry).

## 8. Конкурентность и масштаб (v1 launch cap: 10 followers)

Один asyncio-процесс: разные фолловеры выполняются параллельно (fan-out ограничен семафором `DELTA_FANOUT_CONCURRENCY = 12` в `trading/coordinator.py`, коалесинг дельт держит `DeltaDispatcher`), внутри одного фолловера мутации, nonce и recovery сериализуются per-account `asyncio.Lock`. Все записи SQLite и атомарный `INSERT ... RETURNING` nonce сериализует `Database.write_lock` в explicit autocommit с немедленным закрытием курсоров. Общий `SlidingWindowLimiter` защищает IP-лимит Aster (`2,400 weight/min`).

## 9. Master и follower streams

Master `UserStream` обязателен: socket receive запускается до post-connect callback, disconnect прерывает медленный post-connect callback. Authoritative master boundary имеет process-local generation; события с `E <= cutoff` отбрасываются с пометкой `dirty`. Переполнение очереди или возраст envelope `> 5s` закрывают admission и запускают coalesced REST recovery (не более 3 проходов подряд). `on_master_critical()` планирует boundary асинхронно, не замораживая `ingest_loop()`.

Торговая корректность фолловеров опирается только на REST confirmation и reconciliation. Для live presentation Mini App процесс поднимает **on-demand** приватные `UserStream` только для REAL-фолловеров с активными WS-подписчиками и отключает их по idle TTL (§20, нулевой вес для headless фолловеров; SHADOW сокеты не открывает). События приватного стрима служат лишь сигналом для coalesced REST snapshot; на reconnect статус `live` публикуется только после успешного REST boundary.

## 10. Stop / TP и Strategy Orders

Нормализованное состояние не зависит от способа расстановки защит мастером (ручной UI или условные ордера). Фолловеры используют стандартные `MARKET`, `STOP_MARKET`, `TAKE_PROFIT_MARKET` (и лимитные `STOP`/`TAKE_PROFIT` при копировании лимитных защит). Strategy OCO/OTOCO ордера намеренно не применяются из-за веса 50, сложного recovery и отсутствия документированного WS-события изменения.

## 11. Базовые risk policies

- Новая позиция фолловера требует известного Stop мастера;
- при превышении `max_entry_deviation` сделка пропускается (внутренний gate ядра, не пользовательская настройка);
- после фактического fill фолловера риск пересчитывается по реальной цене; при превышении риска уменьшается quantity, Stop мастера не двигается;
- расширение Stop мастером сокращает позицию фолловера; сужение Stop не наращивает позицию автоматически;
- единственный пользовательский параметр риска в Bot и Mini App представляет собой `risk_percent`.

## 12. Recovery при запуске

```text
BOOT -> migrate & 0700/0600 perms -> shadow-boot validation -> credentials & registry load
  -> clock-drift check (<= 2000ms) -> resolve_boot_unknowns (fail-closed on unresolved)
  -> mainnet preflight (mainnet only) -> position-mode bootstrap -> exchangeInfo filters
  -> master REST snapshot (rebuild_full) -> seed leverage catalog (best-effort, worker retries)
  -> startup follower reconcile (close/reduce/protect only) -> ingest + master WS + stream-ready wait (30s)
  -> post-connect master REST boundary -> close-only reconcile -> final master snapshot
  -> open process-local entry admission + entry reconcile -> READY
```

Новые входы разрешены только при одновременных `READY`, живом master WS, чистом проекторе и соблюдении `len(real_followers) <= max_followers`. `Stage2Process` (`application/engine.py`) запускает `App`, `HistoryWorker` и user-event sweep, `MiniAppLiveRuntime`, Mini App aiohttp, `TelegramOutboxWorker` и Telegram polling; остановка идёт в обратном порядке (закрыть Telegram admission, остановить user-event sweep, осушить outbox, остановить Mini App HTTP, остановить `MiniAppLiveRuntime`, остановить `HistoryWorker`, `App.stop()`, закрыть Bot session).

Операционный лог (`logging_utils.py`, `audit_log.py`): console + `RotatingFileHandler` (`data/logs/copytradeaster.log`, 10 MiB, 5 backups, `0600`). `_SecretSafeFormatter` редактирует секреты во всех полях записи; `httpx`/`httpcore` подняты до `WARNING`. `log_onboarding_audit` пишет только `user_id`, opaque `account_id`, `mode`, `event`, `result`, `paused` и typed classification без адресов, ключей и сырых ответов.

## 13. Минимальное хранение

Группы таблиц SQLite (`storage/migrations.py`, 65 миграций `0..64`):

- `accounts`, `credentials`, `copy_settings`, `agent_validations`, `builder_onboarding_attempts`;
- `master_events`, `copy_trades` (`direction = +/-1`, миграция `13`), `order_links`, `execution_commands` (`recovery_context` `59`, `executed_qty` `61`), `sync_basis` (`zero_target` `12`, external-close latch `60`, `own_protective_filled` `61`, upgrade quarantine `62`), `app_state`, `nonce_store`;
- `telegram_users` (`access_enabled` отзывает UI-доступ, не останавливая runtime), `telegram_access_requests`, `notification_outbox`;
- `follower_fills`, `follower_cash_flows`, `history_sync_state`, `follower_episode_*`, `history_scope_state`, `history_projection_boundaries`, `user_activity_events`, `user_event_delivery_state`.

Учёт результата закрытых сделок: единое число `net = gross + COMMISSION + FUNDING_FEE` публикуется только при доказанном покрытии; при неполном окне или не-USDT комиссиях (`ASTER`) сохраняется честный gross (`non_usdt_cost`). Политику Builder fee (комиссия Builder входит в `COMMISSION`) открывает durable-штамп `accounts.builder_fee_policy` (миграция `63`), привязанный к среде. Поскольку биржа штампует `COMMISSION` на 500 до 850 мс раньше филла, `load_episode_money` ограничивает чтение объединением интервала эпизода и интервала совпавших начислений (индекс `idx_follower_cash_trade`, миграция `64`). Replay истории публикует только книгу position mode (`BOTH` или `LONG`/`SHORT`), соответствующую текущему authoritative boundary.

## 14. Ошибки и safety state

Ошибка одного фолловера изолирована от остальных. Состояния: `SystemState` (`READY`, `STALE`, `DEGRADED`, `UNKNOWN`), `CopyState` (`ACTIVE`, `PAUSED`, `DEGRADED`, `BLOCKED`, `EMPTY`). `Pause` запрещает новые входы и рост (`allow_new_entries=false`), сохраняя защиту и закрытия; `GLOBAL_EMERGENCY` представляет собой отдельное подтверждаемое admin-действие с двумя flat-проверками. Сериализация control-plane использует per-account lock и global mutation lock; глобальная пауза сначала персистит `false`, затем закрывает и осушает `DeltaDispatcher` через `drain_and_fence()`.

## 15. Тестовая стратегия

Приоритет тестов: pure unit (`risk/`, `planner/`), replay реальных WS payloads (`tests/replay/`), integration поверх `FakeAster` (`tests/integration/`), signed live Aster Testnet (`tests/testnet/`), frontend Vitest (`miniapp/`). Ключевой инвариант: трёхкратный `reconcile()` в steady state эмитит 0 команд (`test_reconciler_idempotent.py`). Подробности в [tests/AGENTS.md](../tests/AGENTS.md).

## 16. Композиция контуров системы

Все контуры работают поверх одного ядра без смены архитектуры:

- **Торговое ядро и CLI**: `domain`, `aster`, `master`, `risk`, `trading`, `storage`, `credentials`, `cli`;
- **Telegram control plane**: `application`, `onboarding` (`direct`), `notifications`, `telegram` (captcha + admin approval, inline UI, outbox);
- **Builder и Mini App**: `onboarding` (`builder`), `history`, `miniapp` (27 POST `/miniapp/api/*`, live WS, 4-табовый SPA `miniapp/`, account-owned история и `BuilderAttributionProvider`).

## 17. Filesystem tree

```text
copytradeaster/
├── pyproject.toml                  # Python 3.12 strict, uv.lock, ruff, pytest
├── AGENTS.md                       # корневые правила и указатели контекста
├── PRODUCT.md                      # продуктовая правда и принципы UI
├── miniapp/                        # Vite 8 + React 19 SPA (карта: miniapp/AGENTS.md)
├── scripts/                        # операционные скрипты и doc-гейты (карта: scripts/AGENTS.md)
├── docs/                           # живая документация (карта: docs/AGENTS.md)
├── src/copytradeaster/             # backend: app.py, config.py, logging_utils.py, audit_log.py,
│                                   # metrics.py + 14 пакетов (application, aster, cli, credentials,
│                                   # domain, history, master, miniapp, notifications, onboarding,
│                                   # risk, storage, telegram, trading)
├── tests/                          # unit/, integration/, replay/, testnet/, support/
└── data/                           # локальные SQLite БД и логи (git-ignored, 0700/0600)
```

## 18. Архитектурные правила проекта

1. Trading core не зависит от Telegram или Mini App.
2. Сырые Aster payloads нормализуются на границе `aster/` и `master/`.
3. `risk/` не выполняет I/O; `planner/` не вызывает Aster API; `executor/` не считает размер позиции.
4. Финансовые write-команды проходят через durable journal и `command_key`.
5. Reconciliation является штатным рабочим циклом, а не только аварийным восстановлением.
6. Ошибка одного фолловера изолирована от остальных.
7. Новая абстракция вводится только при наличии минимум двух реальных реализаций или причин.
8. Один процесс и SQLite WAL сохраняются до измеримой причины усложнять инфраструктуру.

## 19. Куда класть новую возможность (Footprint Ladder)

Выбирайте первую сверху ступень, корректно решающую задачу:

1. Расширить существующий модуль без новых границ и протоколов.
2. Добавить скрипт в `scripts/` для процедурной операции.
3. Добавить сфокусированный модуль в существующий пакет (§4).
4. Добавить новый пакет `src/copytradeaster/<name>/` с явным протоколом и обновлением `docs/ARCHITECTURE.md` и `scripts/check_doc_facts.py` в том же коммите.
5. Добавить новый процесс или внешнюю БД только при измеренной нагрузке (§1, §8).

## 20. Live presentation Mini App

Live-презентация работает в том же asyncio-процессе и состоит из четырёх границ:

1. process-local `FollowerSnapshotStore` хранит последний `AccountState`, UTC `captured_at` и монотонный `revision`;
2. **on-demand** приватные стримы фолловеров открываются при первом активном WS-подписчике аккаунта и отключаются по idle TTL (нулевой вес для headless фолловеров), переснимая REST без мутации trading target;
3. `MiniAppLiveHub` рассылает authenticated клиентам только ключи ресурсов, `revision`, `epoch`, `captured_at` и `health` через bounded latest-wins очереди с немедленной эвикцией `4003` (`evict_user`/`evict_account`);
4. клиент `miniapp/src/live.ts` перечитывает DTO слабым запросом (`refresh=false`) и сохраняет last-good данные при разрыве.

**Протокол WS (`SEC-06`)**: `POST /miniapp/api/live-ticket` выдаёт single-use opaque ticket (до `8` на пользователя), затем клиент открывает `GET /miniapp/api/live` без `?ticket=` (`?ticket=` отвергается HTTP `400`, чужой `Origin` возвращает `403`) и отправляет first-frame `{"type":"auth","ticket":"..."}` (таймаут `5 с`, `max_msg_size=1024`, send timeout `5 с`, лимиты `4/user` с эвикцией `4009`, `64` глобально, `16` pre-auth). Коды закрытия: `4001` (auth fail/replay/timeout), `4003` (revoked/disconnected), `4009` (evicted by newer tab), `1008` (post-auth клиентский фрейм).

**Freshness и liveness**: `hello` задаёт baseline `revision` и `epoch`; смена `epoch` после рестарта backend или пропуск `revision` запускают полную ревалидацию live DTO. Серверный heartbeat идёт каждые 10 с; видимый WebView считает канал потерянным после 30 с тишины, скрытый WebView таймер не включает. Public mark-price стрим (`live_quotes.py`) один на процесс: liveness объявляется по первому реальному кадру с ценой (не по SUBSCRIBE-ack), отслеживается **по символу**, коалесится не чаще `MARK_RENDER_CADENCE_S` (1 с) и добирает молчащие символы через unsigned `GET /fapi/v3/premiumIndex` (weight 10, не меняет `captured_at`). `apply_mark_prices` пропускает flat-строки (`qty == 0`, включая пустые HEDGE-ноги), а клиентский `quoteStale` держит quote-перечитки в слабом режиме без фенса уже летящего чтения.

**UX-правила live-режима**: штатных кнопок обновления нет. Верхний `LiveStatus` rail рендерится только при тишине канала дольше deadline (`Нет связи · N сек назад`); короткие реконнекты невидимы. При активном rail экраны не дублируют ошибку транспорта (`railSpeaks`), но всегда показывают ошибки мутаций и пустое состояние. Единственный ручной жест представляет собой `PullToRefresh` сверху скролла (перехватывает вертикальный свайп Telegram через Bot API 7.7+ `disableVerticalSwipes`/`enableVerticalSwipes`, запускает сильное чтение и сразу возвращает жест). Служебные короткие fail-closed окна (periodic master boundary) скрываются от UI в пределах `ROUTINE_DEGRADED_GRACE_MS`; `useAgeSeconds` обновляет возраст проверок локально; `SystemStatusScreen` сам перепроверяет устаревшие доказательства Agent/Builder один раз при открытии. Предполётный гейт публичного потока: `scripts/check_mark_stream.py`.
