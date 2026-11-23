# Предмайнетный аудит, рефакторинг, hardening и live E2E-кампания (2026-11)

- **Дата кампании**: `2026-11-23`
- **Базовая точка → финальное дерево**: `67acb50` → `main` (Phase 2 Waves 1–2 + `phase3-fix1..fix5` + Phase 4 docs)
- **Сеть и инварианты**: Aster Futures V3 **Testnet ONLY** (`CT_ALLOW_MAINNET=false` не снимался; mainnet-торговля этой кампанией **не** разрешается)
- **Связанные документы**: единый дом счётчиков и статуса — [`../ENGINE_TEST_STATUS_2026-08.md`](../ENGINE_TEST_STATUS_2026-08.md), архитектура — [`../ARCHITECTURE.md`](../ARCHITECTURE.md), карта доков — [`../AGENTS.md`](../AGENTS.md).

---

## 1. Phase 1: Аудит кодовой базы и вердикт по Bend

Пять независимых срезов Phase 1 (архитектура backend, frontend/Telegram, безопасность, live Testnet baseline, MCP-проверка стека) выявили 18 пунктов безопасности (`SEC-01..SEC-18`), 14 функциональных/API-дефектов (`B1..B8`, `P0-TG-FSM`, `P0-NET-PNL`, `P0-FE-HELLO`, `P0-FE-LOCK`, `P1-LIVE-FALLBACK`, `P1-FE-CONTRACT`, `P1-NOTIF-DB`), 6 узких мест масштабирования (`S1..S6`) и 18 переросших файлов.

### Вердикт по Bend / HVM: **НЕ внедрять (`DO NOT adopt`)**
- **Факт среды**: `bend` и `hvm` отсутствуют на хосте и в репозитории (`0` файлов `*.bend`).
- **Финансовая безопасность**: нативные 24-битные числа Bend (`u24`/`i24`/`f24`) несовместимы с инвариантом `_DecimalStrict` (точная десятичная арифметика цен, объёмов, маржи и комиссий).
- **Профиль нагрузки**: чистые ядра расчёта (`risk/engine.py`, `risk/account_budget.py`, `trading/planner.py`) работают в микросекундах на Python; реальный потолок масштабирования — сетевой I/O и IP-лимит Aster `2,400 weight/min`.
- **Решение**: вся чистая доменная/риск/планировочная логика остаётся в строго типизированном Python 3.12 (`Decimal`, `dataclass(slots=True)`).

---

## 2. Phase 2: Реализованные исправления, безопасность, масштаб и декомпозиция

### 2.1 Безопасность (`SEC-01` .. `SEC-18`)
- **`SEC-01` (Secret-safe логирование)**: `_SecretSafeFormatter` редактирует всю отрендеренную запись (сообщение + `exc_text` + `stack_info`), режет `ws/<listenKey>`, `bot<id>:<token>`, 130-hex подписи, 64-hex ключи, `initData`/`ticket`/`hash`; `_wrap_transport_error`, `user_stream.py` и `miniapp/ws.py` не утекают traceback/URL с секретами.
- **`SEC-02` (Отзыв доступа)**: `access_enabled` остаётся единственной границей интерактивного доступа (`blocked_at` — только мут уведомлений); добавлены `evict_user`/`evict_account` (WS close `4003` + очистка тикетов), фильтр `AND access_enabled=1` в доставке уведомлений, атомарный `telegram-user block` (`access_enabled=0`, `notifications_enabled=0`) и связка `Stage2Process` → `UserApplicationService` (Seam B).
- **`SEC-03` (Устранение хардкода сети)**: `AsterNetworkProfile.aster_chain` (`"Mainnet"`/`"Testnet"`) протянут в `BuilderOnboardingConfig`, `ManagementClient`, `UserApplicationService` и `cli/main.py`; Mini App бейдж среды (`<AccountBrand>`) управляется из `session.environment`; `scripts/manual_master_order.py` жёстко отказывается работать вне testnet.
- **`SEC-04` (Защита dev-auth)**: fail-closed проверка `CT_MINIAPP_DEV_UNSIGNED` в `config.py`, loopback-only + запрет прокси-заголовков + `hmac.compare_digest` в `miniapp/transport.py`, запрет сборки `vite build` с `VITE_DEV_USER_ID` в `miniapp/vite.config.ts`.
- **`SEC-05` (HTTP security headers)**: единый middleware (включая `web.HTTPException` и `FileResponse` 404) ставит CSP с `frame-ancestors` Telegram, HSTS (для HTTPS), `nosniff`, `no-referrer`, `Permissions-Policy`, `CORP: same-origin` и `Cache-Control: no-store, max-age=0` + `Pragma: no-cache` на `/miniapp/api/*`.
- **`SEC-06` (Hardening `/miniapp/api/live` WS, Seam D)**: лимиты подключений (`4/user` с `4009`, `64` глобально, `16` pre-auth), лимит тикетов `8/user`, проверка `Origin` (`403`), `max_msg_size=1024`, пост-авторизационные фреймы → `1008`, таймаут отправки `5s`, **first-frame auth** `{"type":"auth","ticket":"..."}` (`?ticket=` в query отклоняется `400 invalid_auth_transport`).
- **`SEC-07` (Rate limits & bounded RAM)**: `POST /miniapp/api/client-log` требует `authorize(user_id)`; многоуровневый HTTP rate-limit middleware (`refresh_cooldown_s=5.0`); ограничены и очищаются по TTL `MenuSessionStore`, `SingleUseConfirmationStore`, `CaptchaChallengeStore`, `UserApplicationService._confirmations`.
- **`SEC-08` (AESGCM-v2 AAD, Seam A)**: `credentials/crypto.py` проверяет длину `>=28B`, `algo` и AAD-привязку `copytradeaster:credentials:v2:<account_id>` и `copytradeaster:builder_attempt:v2:<uid>:<pending_id>` (с чтением `AESGCM-v1` fallback).
- **`SEC-09` (WYSIWYS EIP-712 + config drift)**: клиентский валидатор `validateApproveAgentTypedData` проверяет домен, `chainId=56`, запрет вывода/спота, адрес и `MaxFeeRate <= 0.001`; серверный `onboarding/builder.py` инвалидирует `PREPARED` при дрейфе параметров.
- **`SEC-10` (Права файлов и гигиена)**: `Database.connect()` выставляет `0700`/`0600` (включая `-wal`/`-shm`); `_mainnet_preflight` падает fail-closed при слабых правах или наличии `wallet*.txt`; убран `curl -sk` и macOS-only `sed -i ''` в `scripts/dev-up.sh`; `preview_miniapp_engine.py` работает только на testnet с `0600`.
- **`SEC-11..SEC-18`**: строгий парсинг `initData` (<=8192B, без дублей ключей, `user.id > 0`, `not is_bot`), `403` для не-follower подтверждений в Mini App, потолок `miniapp_init_data_ttl_s<=3600` на mainnet, потолок `0.001` в `approve_builder`, testnet-only direct onboarding, лимит 50 pending заявок, dotfile `404`, allowlist `Host`, строгий JSON без `?refresh=`, единый 409 oracle, параметризованный `LIMIT ?` и allowlist SQL-идентификаторов, `RLIMIT_CORE=(0, 0)`.

### 2.2 Функциональные и UI/Bot исправления
- **`B1`**: устранены deadlock hiatus-разрыва в `HistorySynchronizer._next_window` (добор самого старого пробела до 7д), смена `user_address` и stale flat boundary re-baseline; `PositionBoundary.from_positions` оставлен fail-closed на `rows == []`.
- **`B2`**: исправлена подпись `sign_registration` (camelCase query params) и `ManagementClient.approve_builder` (проброс `aster_chain`, проверка HTTP/кодов, nonce по `identity.user`, rate limiter).
- **`B3`**: `validate_resume_safety` разделён по `PosSide` (`LONG`/`SHORT`/`BOTH`), снята ложная блокировка возобновления HEDGE `SHORT`.
- **`B4`**: `Database` стал async context manager (`__aenter__`/`__aexit__`), устранены зависания `aiosqlite` в CLI (`import-wallet`, `approve-builder`, др.), `--wipe` чистит `agent_validations`.
- **`B5`**: `_money_span`/`_merge_spans` сохраняют `None` (unbounded) на смешанных open+closed батчах; ленивый `list_symbol` только при наличии funding/builder потоков.
- **`B6`–`B8`**: `-4131 PERCENT_PRICE` оставлен вне `UNKNOWN_CODES` (fail-closed на `MARKET_OPEN`, 1 ограниченный ретрай на `MARKET_CLOSE`), `SET_LEVERAGE`/`CANCEL_ORDER` при таймауте/сетевой ошибке переходят в `UNKNOWN`, независимая проверка двойных зависимостей DAG, `dry_run` до сжигания nonce, переработка `testnet_soak.py`/`hybrid_load_test.py` под `--symbol SOLUSDT`, `--timeout`, `--max-followers` и новый `scripts/provision_scale_testnet.py`.
- **`P0-TG-FSM`**: сброс FSM-состояния при выходе через `Отмена`, `/menu`, `/help`, `⌂ На главную`; удаление ранних секретов в consent/checking; изоляция кнопки `🚨 Глобально закрыть позиции` в отдельной строке.
- **`P0-NET-PNL` (Seam C)**: `rewrite_closed_card_with_net` убирает все префиксы строк результата без дублей; честный gross-fallback при `non_usdt_cost`; явный `environment` без эвристики имени БД; 100% паритет net-PnL в Telegram, Activity, Closed Trades и Trade Detail; реальный `coverage_complete`.
- **`P0-FE-HELLO` / `P0-FE-LOCK` / `P1-LIVE-FALLBACK` / `P1-FE-CONTRACT` / `P1-NOTIF-DB`**: устранены холодный `revisionGap`-шторм, deadlock слабого чтения при `unknown` мутации, смешение 5s-стрима и 12s-fallback в `live_quotes.py`, самоблокировка `pullRefresh`, 17 недостающих кодов ошибок UI, лишние записи `recover_expired()` в SQLite outbox.

### 2.3 Масштабирование (`S1` .. `S6`) и оптимизация SQLite
- **`S1`**: `snapshot_reader.py` сначала читает `positionRisk`, затем `openOrders(symbol=...)` по скоупу (`50w → 11–14w/снимок`); `degraded` по-прежнему снимается только полным authoritative sweep.
- **`S2` (Seam E)**: `MasterProjector` снимает snapshot-копию под `_state_lock`; `DeltaDispatcher` коалесит дельты по generation с ограниченным fan-out (`CONCURRENCY=12`) и `drain_and_fence()` на границах, паузе и остановке.
- **`S3`–`S5`**: кэш `signer_address` (0 per-request ECDSA), FIFO-сериализация `SlidingWindowLimiter`, `httpx.Limits(max_connections=150, max_keepalive_connections=64)`, параллельный boot.
- **`S6`**: on-demand приватные `UserStream` фолловеров в `MiniAppLiveRuntime` только при наличии активных WS-подписчиков (0w для headless-фолловеров).
- **Дополнительно (`e4f8a2c`, `51eb359`, `42292dc`)**: `PRAGMA synchronous=FULL`, `PRAGMA data_version` кросс-процессная инвалидация кэша `sync_basis` (`sync_external_writes()`), O(1)-индексация `ShadowExchange` и поддержка `margin_type`.

### 2.4 Декомпозиция god-files (`67acb50` → `main`)

| Файл | До (`67acb50`) | После (`main`) | Вынесенные модули / результат |
|---|---:|---:|---|
| `src/copytradeaster/application/service.py` | 5 217 | 456 | Фасад + 9 модулей (`audit`, `access`, `status`, `dashboard`, `builder_attestation`, `history_views`, `onboarding_flows`, `controls`, `admin`) |
| `src/copytradeaster/storage/repositories.py` | 2 011 | 61 | Фасад + `sql_helpers`, `accounts`, `trading_repos`, `telegram_repos`, `onboarding_repos` |
| `src/copytradeaster/trading/coordinator.py` | 2 219 | 1 087 | Вынесены `snapshot_reader`, `target_builder`, `external_close`, `post_execution` |
| `src/copytradeaster/trading/executor.py` | 1 623 | 1 160 | Вынесен `trading/recovery.py`, таблица диспетчеризации действий |
| `src/copytradeaster/app.py` | 1 608 | 951 | Вынесены `trading/master_boundary.py` (`DeltaDispatcher`) и `trading/follower_lifecycle.py` |
| `src/copytradeaster/telegram/menu.py` | 1 345 | удалён (пакет `menu/`) | Разбит на 7 модулей (`callbacks`, `sessions`, `engine`, `views_user`, `views_admin`, `views_onboarding`, `__init__`) |
| `src/copytradeaster/application/models.py` | 1 137 | 179 | Фасад + `application/dto/{errors,status,positions,history,onboarding,admin,protocol}.py` |
| `src/copytradeaster/onboarding/builder.py` | 1 076 | 402 | Вынесены `onboarding/common.py` и `onboarding/builder_reauth.py` |
| `src/copytradeaster/application/adapters.py` | 1 029 | 29 | Фасад + `adapters_onboarding.py`, `adapters_runtime.py` |
| `src/copytradeaster/miniapp/server.py` | 874 | 184 | Вынесены `transport`, `handlers_read`, `handlers_write`, `ws` (27 POST-маршрутов сохранены в `server.py`) |
| `src/copytradeaster/cli/main.py` | 799 | 528 | `COMMAND_DISPATCH` (13 подкоманд), `async with Database` |
| `src/copytradeaster/telegram/routers/settings.py` | 790 | 535 | Вынесен `telegram/routers/admin.py` |
| `src/copytradeaster/telegram/flow.py` | 741 | 638 | Вынесен `telegram/confirmations.py`, унифицирован рендер анкора |
| `src/copytradeaster/miniapp/live.py` | 673 | 545 | Вынесены `live_hub.py`, `live_quotes.py` |
| `miniapp/src/components/RiskRuler.tsx` | 676 | 84 | Вынесен `riskRulerController.ts` |
| `miniapp/src/screens/AccountBuilderScreen.tsx` | 633 | 373 | Вынесен `useAccountBuilderActions.ts` |
| `miniapp/src/components/AppShell.tsx` | 509 | 286 | Вынесены `useShellNavigation.ts` и `components/icons.tsx` |

Унифицированы общие хелперы (`safe_fragment`, `error_category` в `logging_utils.py`, `format_money`, `parse_bool_flag` в `domain/models.py`, `useMutation.ts`/`useSelfHeal.ts`/`statusTones.ts` во фронтенде) и удалён мёртвый код (`_reconcile_succeeded`, `_safe_code`, `_perform_account_emergency`, `_dirty`, `revalidate.ts`, `createToggleGate` и др.).

---

## 3. Phase 3: Дефекты, найденные вживую на Aster Testnet (`phase3-fix1..fix5`)

Живые прогоны на 30 реальных аккаунтах Aster Testnet и в реальном Chrome Telegram WebView выявили 5 волн производственных дефектов, которые не ловились одними моками; все 5 исправлены на `main`, покрыты регрессионными тестами и перепроверены вживую:

| Волна | Коммит | Реальные баги, выявленные и подтверждённые вживую |
|---|---|---|
| **`phase3-fix1`** | `9f911ed` | (1) `ManagementClient.approve_builder()` падал на бирже с `-1000: Signature check failed` из-за порядка полей EIP-712 и отсутствующего `builderName`; (2) `provision_scale_testnet.py` — невалидный аргумент `risk_base` в `RiskPolicy`, отсутствие `agent_validations` для builder-фолловеров, фиксированный `0.01` deviation; (3) observer в `testnet_soak.py` и сериализация `metrics.snapshot()`. |
| **`phase3-fix2`** | `f84ad74` | (1) **P0** `Coordinator.recompute_follower` затирал ContextVar `CT_FOLLOWER_SNAPSHOT_SYMBOLS` значением `None` (boot сжигал `4,500` веса против `2,400/min` → `127s` старт и `limiter_request_wait_s p95=46.82s`); (2) **P1** `Reconciler.reconcile` пересчитывал `master_fresh` на каждом фолловере (split-brain `STALE_MASTER`); (3) **P1** cleanup в soak гонялся с живым `App` до `app.stop()`; (4) **P2** ложный `StaleOperationError` на первом `resume()` при пустой таблице `agent_validations`; (5) флейк UTF-16 BOM в `test_blob_is_encrypted_json`. |
| **`phase3-fix3`** | `92171e1` | (1) **P0** На реальном Aster `ACCOUNT_UPDATE` приходит на ~7 мс раньше `ORDER_TRADE_UPDATE(x=TRADE)` с тем же серверным `E` → `mark_dirty` отбрасывал `TRADE` и вызывал шторм `critical:dirty-master-event`; изолирован в `MasterProjector._au_drift` с авто-исцелением в `_apply_fill` при сохранении `dirty_symbols` для F3 brownout; (2) **P0** `on_master_critical()` ждал `_establish_master_boundary()` синхронно внутри `ingest_loop()`, замораживая очередь (`ingest_age_s.max` упал с `121.65s` до `0.026s`). |
| **`phase3-fix4`** | `56d32d5` | (1) **P0** `persist_refs()` безусловно перезаписывал `sync_basis.master_ref_abs` (`0.18 → 0.36` на 29/30 фолловерах), когда рост существующей ноги был подавлен в `post-stream-close-only` или временным гейтом (`STALE_MASTER`, margin-mode, `LEVERAGE_NOT_READY`, ISOLATED 2×, `reserve_account_budget`), что проглатывало рост и искажало последующий `scaled_reduce`. Добавлен внутренний флаг `TargetPosition.preserve_master_ref` (исключён из `canonical_target()`). |
| **`phase3-fix5`** | `1b1f59d` | (1) **P1 (`DEF-3D-01`/`R1`)** `FollowerSnapshotStore.apply_mark_prices()` обновлял flat HEDGE-строки (`qty == 0`), порождая 1/s WS-инвалидации и 3× HTTP `429` на холодном старте; пропуск `qty == 0` + `quoteStale` в `resources.ts`/`useResource.ts` убрали шторм и `429`; (2) **P1 (`DEF-3D-02`)** `HistoryWorker` публиковал `POSITION_CLOSED` до `sync_income` (Telegram слал `"Итог уточняется..."`, а 17 исторических сделок откатывались на ~90 с); введён приоритет `fills (0) → income (1) → capture (2)` и per-episode `income_complete` в `accounting.py`; (3) **P2 (`DEF-3D-03`)** добавлен стиль `.btn-ghost` в `miniapp/src/index.css`; (4) **P2 (`DEF-3D-04`)** дедупликация notices в `views_user.py`; (5) **P2 (`R3`)** `_has_unsettled()` в `master_boundary.py` ждёт активные lock'и `executor.wait_until_idle()` до 10 с, сохраняя fail-closed для осиротевших/неразрешённых строк. |

---

## 4. Phase 3: Результаты живых прогонов на Aster Testnet

### 4.1 Stage 3A — Живые пробы API и провижининг 30 REAL фолловеров
- **`B1 #3` (untouched-wallet `positionRisk`)**: свежие, никогда не торговавшие кошельки Aster Testnet возвращают `len=1` flat-строку по символу (`positionAmt="0.00"`, `positionSide="BOTH"`, `updateTime=0`) и `35` flat-строк без фильтра — fail-closed отказ `PositionBoundary.from_positions` на `rows == []` подтверждён эмпирически.
- **`B2` (`ManagementClient.approve_builder`, на `9f911ed`)**: `approve_agent(with_builder=False)` → `200 success` (`1116ms`), `approve_builder(max_fee_rate="0.0001")` → `200 success` (`645ms`), подписанный `GET /fapi/v3/builder` подтвердил `0x2576...6EF8 @ 0.0001` (`builders_before=0 → 1`).
- **Провижининг 30 REAL финансируемых фолловеров (`scripts/provision_scale_testnet.py`)**: `main` + `copyc2` (USDT-комиссии) + `scale-f01..scale-f29` (29 новых Builder-фолловеров, `HEDGE`, `multi_assets=true`, `~1,409 USDT` / `~2,293 ASTER`), **`error_count=0`**, БД `0600`, ноль plaintext `wallet*.txt`.

### 4.2 Stage 3B — Многофолловерный сок, fault injection, `HistoryWorker` и `tests/testnet/`
- **`B3` (живой HEDGE `SHORT` pause → resume)**: `copyc2` скопировал `SOLUSDT SHORT -1.94`, встал на паузу, прошёл `validate_resume_safety` + `confirm_action(RESUME)` (`copy_state="active"`), закрылся с мастером; аудит `FLAT-ALL`.
- **30-REAL-follower сок `SOLUSDT` (`soak5`, `56d32d5`, `CT_RECONCILE_INTERVAL_S=30`)**:
  - **5 полных 7-фазных циклов** (`open → stop → 50% reduce → grow → move SL → TP → move TP → close`, `3582s` / ~60 мин непрерывной работы).
  - Журнал `execution_commands`: **`1,978 / 1,978 CONFIRMED` (100%)**, `0 FAILED`, `0 UNKNOWN`, `0 SUBMITTED`, `0 PENDING`.
  - Метрики: `request_weight_per_min = 2,106 / 2,400`, `limiter_request_wait_s p50=1.9µs p95=9.1µs max=1.38ms`, `reconcile_duration_s p50=15.19s p95=71.59s`, `ingest_age_s p50=116µs p95=123.6ms`, `ingest_dropped_total=0`.
  - На цикле 6 проявилась гонка `R3` (устранена в `1b1f59d`); standalone post-stop cleanup вывел все `31/31` аккаунтов в `FLAT-ALL`.
- **10-REAL-follower fault-injection сок (`scale-10real-faults`, `56d32d5`, launch cap `max_followers=10`)**:
  - **EXIT `0`** (`487.09s`), 2 полных цикла + все 3 инъекции отказов **PASS**: `forced-reconnect` (`close_listen_key` → `READY` за ~3.3s), `graceful-restart` (~15.8s), реальный **`SIGKILL` (`return_code=-9`)** с обнаружением stale heartbeat на `33,133ms` и чистым восстановлением `READY`.
  - Журнал: **`252 / 252 CONFIRMED`**, `in_flight=0`, `failures=0`; `reconcile_duration_s p50=1.61s max=5.30s`; `audit_after_cleanup` `11/11 FLAT-ALL`.
- **Пост-соковый `HistoryWorker` (`B1` + `B5` + `P0-NET-PNL`)**: `0` warnings, `0` reconciliation deadlocks, `coverage_complete=true`; на `copyc2` (USDT-комиссии) 15 закрытых `SOLUSDT` эпизодов `net_complete` (`money_net="-0.14770799"`) с полным паритетом всех DTO и карточек; на `scale-f01`/`scale-f28` (ASTER-комиссии) честный `gross_only` (`non_usdt_cost`).
- **Подписанные живые тесты `tests/testnet/`**:
  - `test_live_mark_partial_acceptance.py` + `test_live_stream_health_acceptance.py`: **2 passed, 1 skipped** (mainnet-only тест пропущен).
  - `test_live_channel_cadence_acceptance.py` (после `1b1f59d`, `phase3-fix5`): **PASS** (first-frame auth `hello`, монотонные revision, coalescing `<= 2.0/s`, `0` flat-HEDGE 1/s спама).

### 4.3 Stage 3C — Hardened стек, security-пробы и Headless Chromium CDP
- **`check_mark_stream.py --network testnet --symbols SOLUSDT,ETHUSDT,BTCUSDT --seconds 20`**: **EXIT `0` (`STREAMING`)**, 57 кадров (19/символ) + REST fallback `1008ms`.
- **`./scripts/dev-up.sh --rotate` & `verify_menu_button.py`**: `EXIT 0`, `.env` сохранил `0600`, `default` и `chat 203493943` `MATCH`.
- **Живые HTTP/WS security-пробы (локальный `:8080` и публичный HTTPS-туннель)**: **100% PASS** — все заголовки (`CSP`, `HSTS`, `nosniff`, `no-referrer`, `Permissions-Policy`, `CORP`, `no-store`) на `200`/`302`/`404`/dotfiles, `GET /miniapp/api/live?ticket=abc` → `400`, чужой `Origin` → `403`, first-frame auth → `hello`, повторный тикет → WS `4001`, unsigned `X-Dev-User-Id` при `CT_MINIAPP_DEV_UNSIGNED=false` → `401`.
- **Headless Chromium CDP (`scripts/audit_miniapp_browser.mjs`)**: **8/8 режимов PASS** (`smoke`, `series`, `nested`, `churn` 50 переключений при `liveSockets=1`, `swipe` pull-to-refresh `ready → refreshing → idle`, `status --after 65`, `jitter --seconds 90` с 0 warning'ов, `shot`).

### 4.4 Stage 3D — Живой Chrome Telegram WebView + Live Telegram Bot E2E (re-verified на `1b1f59d`)
- **Telegram Bot (`@aster_copytrade_bot`)**: проверены `/start`, `/menu`, `/help`, все inline-экраны, изоляция `🚨 Глобально закрыть позиции` в отдельной строке, `P0-TG-FSM` (3/3 выхода очистили FSM), на `1b1f59d` подтверждено отсутствие дубля в `📊 Статус` (`DEF-3D-04` PASS).
- **Mini App в реальном Telegram WebView (Chrome)**:
  - Все 4 вкладки + 7 вложенных экранов + deep-link `?trade=`, `Среда: Aster testnet`.
  - Реверификация на `1b1f59d` (**4/4 PASS**):
    - `DEF-3D-01`: холодный старт — ровно 5 запросов, **`0` HTTP `429`**, **`0` console errors**; за 17 с в flat-режиме на `Главная` — всего 1 штатный `dashboard {"refresh":false}` от 15-секундного sweep.
    - `DEF-3D-03`: `.btn-ghost` рендерится в тёмной теме (`transparent`, `#F2C98D`, `1px solid #252525`, `44px`).
    - `DEF-3D-02`: живое открытие и закрытие `SOLUSDT` LONG (`2,21 SOL · 17×`, Stop `69,4536`) → `0` регрессий 17 исторических `net_complete` сделок, Telegram получил **`Итог сделки: -0,19411755 USDT`** (`msg 662919`) через 3 с после capture с точным 8-знаковым паритетом в Mini App `Активность` и `Закрытые`.

### 4.5 Stage 3E — Остановка QA-стека и независимый `FLAT-ALL` аудит (`1b1f59d`)
- **Остановка стека**: `./scripts/dev-up.sh stop` (exit `0`, остановлены `BOT_PID=1828109` и `TUNNEL_PID=1802655`, удалены `data/run-bot.pid`, `data/cloudflared.pid`, `data/preview-init.js`); порты `:8080` и `:8085` закрыты; `0` остаточных процессов `copytradeaster`/`cloudflared`/`preview_miniapp_engine`.
- **Восстановление `.env` и сохранность прод-БД**: `.env` атомарно восстановлен (`0600`, `CT_DB_PATH` не задан → `data/copytrade.sqlite3`, `CT_ALLOW_MAINNET` не задан → `false`). Основная БД `data/copytrade.sqlite3` (`0600`) проверена: `0` мутаций в `accounts(5)`, `credentials(5)`, `copy_trades(136)`, `execution_commands(643)`, `follower_episodes(3028)`, `telegram_users(4)`, `notification_outbox(10)`, `schema_migrations(65)` (все `max(ts) <= 2026-11-22T15:49Z`; инкрементировался только `nonce_store` во время read-only Stage 3B stream-пробы).
- **Независимый подписанный REST `FLAT-ALL` аудит (`38.56s`, unscoped `positionRisk` + `openOrders`)**: **`34 / 34` уникальных REAL Aster Testnet аккаунтов полностью `FLAT-ALL`** (`5` основных `main`, `copyc1`, `copyc2`, `copyc3`, `tg-8264892202` + `29` scale-аккаунтов `scale-f01..scale-f29`): **`0` ненулевых позиций, `0` открытых ордеров**.

---

## 5. Остаточные неблокирующие наблюдения (честный статус)

1. **`R2` [P2] (`history/worker.py:145` + `capture.py:279-306`)**: после многонедельного простоя (<90д) обычный `sync_fills` читает окно `[now-7d, now]`, поэтому `capture` добирает старый пробел по +7д с промежуточным backoff до схождения (на копии прод-БД после 54-дневного простоя все 4 аккаунта сошлись и опубликовались чисто).
2. **`DEF-3D-05` [P3] (UX-мелочи Telegram/Mini App)**: (а) `Обновлено в HH:MM UTC` на `Главная` бота не всегда обновляется сразу после `Статус → Обновить`; (б) для пользователя-админа, привязанного к фолловеру, в ~1s окно между открытием и стопом мастера приходят пары admin+follower skip-уведомлений; (в) в `Trade Detail` заголовок использует типографский минус `−`, а строки начислений — ASCII `-`.
3. **Внешняя среда Aster Testnet**: книга `BTCUSDT` на тестнете остаётся неликвидной (`ask_vs_mark > +2%`, триггерит `-4131 PERCENT_PRICE`); для live-проверок и соков используется `SOLUSDT`.
4. **Локальный `wallet.txt`**: оставлен в рабочем корне с правами `0600` (используется `tests/testnet/`); на mainnet `_mainnet_preflight` fail-closed заблокирует запуск при наличии любого `wallet*.txt`.

---

## 6. Финальные гейты верификации (Phase 4)

Все гейты прогнаны на финальном состоянии `main` (единый дом счётчиков — [`../ENGINE_TEST_STATUS_2026-08.md`](../ENGINE_TEST_STATUS_2026-08.md)):
- **Backend offline suite + coverage**: `uv run pytest -q -m "not testnet" --cov=src/copytradeaster` → **100% PASS** (`1789 passed, 2 skipped, 96 deselected`, total coverage **88%** `>= 87%`; временный `.coverage` удалён).
- **Python lint & format**: `uv run ruff check . && uv run ruff format --check .` → **0 ошибок** (`401` файл).
- **Mini App SPA**: `cd miniapp && pnpm lint && pnpm test && pnpm build` → Oxlint **0 warnings / 0 errors**, Vitest **37/37 файлов (437/437 tests PASS)**, `tsc -b && vite build` PASS, **`0` `.map` файлов** в `miniapp/dist/`.
- **Документация и статические инварианты**: `check_doc_links.py`, `check_doc_budgets.py` (все 6 карт в бюджетах), `check_doc_facts.py` (`13 passed, 1 skipped, 0 failed`, вкл. 14 пакетов, 27 POST, 65 миграций, 13 CLI, 4 root tabs) → **ALL PASS**.
- **Shadow scale preflight**: `CT_LOAD=1 uv run pytest -v tests/integration/test_shadow_scale.py` → **2 passed** (`30×100` и `100×20`).
- **Права и гигиена дерева**: `data/` `0700`, `.env`/`.botkey`/`wallet.txt`/`data/copytrade.sqlite3` `0600`, чистое дерево (`git status`).

**Итоговый вердикт**: все блокеры безопасности (`SEC-01..18`), функциональные баги Phase 2 (`B1..B8`, `P0-*`), узкие места масштабирования (`S1..S6`) и все 5 волн живых Testnet-дефектов (`phase3-fix1..fix5`) закрыты и подтверждены на реальном Aster Testnet и в реальном Chrome Telegram WebView при независимом аудите `34/34 FLAT-ALL`. Флаг `CT_ALLOW_MAINNET=false` остаётся закрытым по умолчанию — переход в mainnet требует отдельного явного решения владельца.
