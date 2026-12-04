# Предмайнетный аудит, рефакторинг, hardening и live E2E-кампания (2026-11)

- **Дата кампании**: `2026-11-23` (ревизия оценки Bend обновлена `2026-12-04`)
- **Диапазон дерева**: `67acb50` до `1e0316b` (`main`, Phase 2 Waves 1 и 2, `phase3-fix1..fix5`, Phase 4 docs)
- **Сеть**: Aster Futures V3 **Testnet ONLY** (`CT_ALLOW_MAINNET=false` сохранён; mainnet-торговля этой кампанией не разрешается)
- **Связанные документы**: единый дом актуальных счётчиков и статуса [ENGINE_TEST_STATUS_2026-08.md](../ENGINE_TEST_STATUS_2026-08.md), архитектура [ARCHITECTURE.md](../ARCHITECTURE.md), карта документации [AGENTS.md](../AGENTS.md).

## 1. Phase 1: аудит кодовой базы и оценка Bend

Пять независимых срезов аудита выявили 18 пунктов безопасности (`SEC-01` до `SEC-18`), 14 функциональных и API дефектов (`B1` до `B8`, `P0-TG-FSM`, `P0-NET-PNL`, `P0-FE-HELLO`, `P0-FE-LOCK`, `P1-LIVE-FALLBACK`, `P1-FE-CONTRACT`, `P1-NOTIF-DB`), 6 узких мест масштабирования (`S1` до `S6`) и 17 переросших модулей.

### Вердикт по Bend: оставить Python 3.12 (`REMOVE_STALE_BEND_REFS`)

Исходный ноябрьский отчёт ссылался на 24-битные числа Bend 1 (`u24`/`f24`), что устарело. Эмпирическая перепроверка актуального Bend `2.0.40` (`BendTT`, декабрь 2026) подтвердила следующее:

- `Base` в Bend `2.0.40` содержит только `Nat`, `U32` и `F32` (без `Decimal`, `U64`, `I64`, TLS/SQLite/криптографии и Python FFI), поэтому финансовый runtime остаётся на Python 3.12 с `_DecimalStrict`.
- Прототип формальных доказательств на 12 законов контроля прошёл `bend PROOF.bend --verdict` за `256.8 ms` (медиана) и корректно завалил все 4 негативных теста, но проверяет отдельную модель `.bend`, а не исходники `src/copytradeaster/`.
- Чистые ядра Python уже выполняются за `2.75 us` (`entry_quantity`) и `26.34 us` (`build_plan`), а узкое место системы составляют сетевой I/O и лимит Aster `2,400 weight/min`.
- Решение: удалить устаревшие ссылки на Bend из `AGENTS.md` и держать Python 3.12 с `pytest` единственным стеком исполнения и верификации (опциональные формальные доказательства допустимы позже только вместе с обязательным дифференциальным оракулом `pytest`).

## 2. Phase 2: безопасность, дефекты, масштаб и декомпозиция

### 2.1 Безопасность (`SEC-01` до `SEC-18`)

- `SEC-01`: `_SecretSafeFormatter` редактирует сообщение, `exc_text` и `stack_info` (режет `ws/<listenKey>`, `bot<id>:<token>`, 130-hex подписи, 64-hex ключи, `initData`, `ticket`, `hash`).
- `SEC-02`: `access_enabled` является единственной границей интерактивного доступа; добавлены `evict_user`/`evict_account` (WS close `4003`), фильтр `AND access_enabled=1` в outbox и атомарный `telegram-user block`.
- `SEC-03`: `AsterNetworkProfile.aster_chain` протянут через onboarding, management API и CLI; UI бейдж среды читается из `session.environment`; `manual_master_order.py` ограничен testnet.
- `SEC-04`: fail-closed `CT_MINIAPP_DEV_UNSIGNED`, loopback-only без прокси-заголовков, `hmac.compare_digest`, запрет `VITE_DEV_USER_ID` при `vite build`.
- `SEC-05`: единый security middleware (включая `HTTPException` и 404) ставит CSP `frame-ancestors`, HSTS (HTTPS), `nosniff`, `no-referrer`, `Permissions-Policy`, `CORP: same-origin` и `Cache-Control: no-store` на `/miniapp/api/*`.
- `SEC-06`: hardening `/miniapp/api/live` WS: лимиты `4/user` (`4009`), `64` глобально, `16` pre-auth, `8` тикетов на пользователя, проверка `Origin` (`403`), `max_msg_size=1024`, post-auth фрейм закрывает `1008`, first-frame auth `{"type":"auth","ticket":"..."}` (`?ticket=` отклоняется `400`).
- `SEC-07`: авторизация на `POST /miniapp/api/client-log`, многоуровневый HTTP rate-limit (`refresh_cooldown_s=5.0`), TTL-ограничение in-memory хранилищ.
- `SEC-08`: `AESGCM-v2` с AAD-привязкой для `credentials` и `builder_onboarding_attempts` (чтение `AESGCM-v1` fallback).
- `SEC-09`: клиентский WYSIWYS-валидатор `validateApproveAgentTypedData` (chainId 56, запрет вывода/спота, `MaxFeeRate <= 0.001`) и серверная инвалидация `PREPARED` при дрейфе параметров.
- `SEC-10` до `SEC-18`: права `0700`/`0600` на БД и `-wal`/`-shm`, mainnet preflight против слабых прав и `wallet*.txt`, отказ от `curl -sk` и macOS-only `sed` в `dev-up.sh`, строгий парсинг `initData`, потолок `miniapp_init_data_ttl_s <= 3600` на mainnet, кап `0.001` в `approve_builder`, testnet-only direct onboarding, dotfile `404`, allowlist `Host`, параметризованный `LIMIT ?`, allowlist SQL-идентификаторов и `RLIMIT_CORE=(0, 0)`.

### 2.2 Функциональные исправления и масштаб (`B1` до `B8`, `S1` до `S6`)

- `B1` до `B8`: исправлены hiatus-разрыв `HistorySynchronizer._next_window`, camelCase поля `sign_registration`/`approve_builder`, разделение `validate_resume_safety` по `PosSide`, async context manager `Database`, сохранение unbounded span на смешанных open+closed батчах, трактовка `-4131 PERCENT_PRICE` вне `UNKNOWN_CODES`, `UNKNOWN` для таймаутов `SET_LEVERAGE`/`CANCEL_ORDER`, проверка двойных зависимостей DAG и `dry_run` до сжигания nonce.
- `P0-TG-FSM`, `P0-NET-PNL`, `P0-FE-HELLO`, `P0-FE-LOCK`, `P1-LIVE-FALLBACK`, `P1-FE-CONTRACT`, `P1-NOTIF-DB`: сброс FSM на командах выхода, изоляция кнопки глобального закрытия, единый net-PnL без дублей и честный `non_usdt_cost` fallback, устранение холодного `revisionGap`-шторма и самоблокировки `pullRefresh`, разделение 5s стрима и 12s fallback в `live_quotes.py`, 17 кодов ошибок UI, исключение лишних записей `recover_expired()`.
- `S1` до `S6`: scoped `openOrders` после `positionRisk` (50w до 11-14w), snapshot-копия под `_state_lock`, коалесинг дельт в `DeltaDispatcher` (`drain_and_fence`) и семафор fan-out `DELTA_FANOUT_CONCURRENCY = 12` в `coordinator.py`, кэш `signer_address`, FIFO `SlidingWindowLimiter`, пул `httpx.Limits(150/64)`, on-demand приватные `UserStream` фолловеров только при активных WS-подписчиках, `PRAGMA synchronous=FULL` и `PRAGMA data_version` инвалидация кэша `sync_basis`.
- Декомпозированы 17 крупных файлов (`application/service.py`, `storage/repositories.py`, `trading/coordinator.py`, `trading/executor.py`, `app.py`, пакет `telegram/menu/`, `miniapp/server.py`, `RiskRuler.tsx`, `AppShell.tsx` и др.).

## 3. Phase 3: дефекты, найденные вживую на Aster Testnet (`phase3-fix1..fix5`)

| Волна | Коммит | Исправленные производственные дефекты |
|---|---|---|
| `phase3-fix1` | `9f911ed` | Порядок EIP-712 полей и `builderName` в `approve_builder()`; `RiskPolicy`/`agent_validations` в `provision_scale_testnet.py`; observer в `testnet_soak.py`. |
| `phase3-fix2` | `f84ad74` | Затирание ContextVar `CT_FOLLOWER_SNAPSHOT_SYMBOLS` в `Coordinator.recompute_follower` (вес boot снижен с 4,500 до штатного); единая оценка `master_fresh` в `Reconciler.reconcile`; порядок остановки перед cleanup в soak; первый `resume()` при пустой `agent_validations`. |
| `phase3-fix3` | `92171e1` | Гонка `ACCOUNT_UPDATE` за 7 мс до `ORDER_TRADE_UPDATE(x=TRADE)` изолирована в `MasterProjector._au_drift` с авто-исцелением в `_apply_fill`; асинхронный `on_master_critical()` снизил `ingest_age_s.max` со `121.65s` до `0.026s`. |
| `phase3-fix4` | `56d32d5` | Флаг `TargetPosition.preserve_master_ref` (вне `canonical_target()`) остановил затирание `sync_basis.master_ref_abs` при подавленном росте позиции. |
| `phase3-fix5` | `1b1f59d` | Пропуск flat HEDGE строк (`qty == 0`) в `apply_mark_prices()` и `quoteStale` сняли 1/s спам и холодные `429`; порядок `HistoryWorker` (`fills` 0, `income` 1, `capture` 2) и per-episode `income_complete`; `.btn-ghost` CSS; дедупликация notices в `views_user.py`; ожидание активных lock в `_has_unsettled()`. |

## 4. Phase 3: живые доказательства Aster Testnet

- **Пробы API и 30 REAL фолловеров**: свежие кошельки возвращают 1 flat-строку по символу (fail-closed отказ на `rows == []` подтверждён); `approve_builder` вернул `200` и подтвердился в `GET /fapi/v3/builder`; `provision_scale_testnet.py` поднял 30 REAL аккаунтов (`0` ошибок, БД `0600`).
- **30-REAL-follower сок `SOLUSDT` (`soak5`, `56d32d5`)**: 5 полных 7-фазных циклов (~60 мин), журнал `1,978 / 1,978 CONFIRMED`, `0` ошибок, `request_weight_per_min = 2,106 / 2,400`, `ingest_dropped_total = 0`.
- **10-REAL-follower fault-injection сок (`56d32d5`, launch cap 10)**: exit `0`, `252 / 252 CONFIRMED`, пройдены `forced-reconnect`, `graceful-restart` и реальный `SIGKILL` (`return_code=-9`), `11/11 FLAT-ALL`.
- **`HistoryWorker` и live-тесты**: `0` warnings/deadlocks, `net_complete` на USDT (`copyc2`) и честный `gross_only` (`non_usdt_cost`) на ASTER; `check_mark_stream.py` вернул `STREAMING` (exit 0); HTTP/WS security-пробы local и tunnel 100% PASS; Chromium CDP 8/8 режимов PASS; Chrome Telegram WebView + Bot E2E 4/4 реверификация PASS на `1b1f59d` (живое закрытие `SOLUSDT` доставило `Итог сделки: -0,19411755 USDT` с 8-знаковым паритетом в Mini App).
- **Stage 3E независимый signed REST аудит (`1b1f59d`)**: QA-стек остановлен, `.env` восстановлен (`0600`), прод-БД `data/copytrade.sqlite3` не затронута, `34 / 34` уникальных REAL Testnet аккаунтов полностью `FLAT-ALL` (`0` позиций, `0` открытых ордеров).

## 5. Остаточные наблюдения и итоговый вердикт

1. `R2` (P2): после многонедельного простоя (<90 дн) `capture` добирает старый пробел по +7 дней с промежуточным backoff до схождения.
2. `DEF-3D-05` (P3): метка `Обновлено в HH:MM UTC` на главной бота не всегда обновляется мгновенно после `Статус`, админ с привязанным фолловером получает пару skip-уведомлений в ~1s окне до стопа, и в `Trade Detail` заголовок использует типографский минус, а строки начислений ASCII минус.
3. Книга `BTCUSDT` на Aster Testnet остаётся неликвидной (`-4131 PERCENT_PRICE`); для live-соков используется `SOLUSDT`.
4. Локальный `wallet.txt` (`0600`) используется только для testnet; `_mainnet_preflight` fail-closed блокирует mainnet при наличии любого `wallet*.txt`.

Актуальные счётчики автоматических сьютов и текущий статус верификации хранятся исключительно в [docs/ENGINE_TEST_STATUS_2026-08.md](../ENGINE_TEST_STATUS_2026-08.md). Вердикт кампании: предмайнетный hardening и live Testnet E2E завершены при сохранённом fail-closed `CT_ALLOW_MAINNET=false`.
