# Aster DEX Futures V3 API: проверенный справочник

Фактологический справочник по Aster Futures V3 API для работы с `src/copytradeaster/aster/`, подписями EIP-712, Agent/Builder lifecycle и учётом комиссий. Содержит только подтверждённые документацией и живыми тестами факты без устаревших MVP-планов. Продуктовые границы и архитектура копитрейдинга описаны в [ARCHITECTURE.md](ARCHITECTURE.md).

## 1. Версия API и криптографическая модель V3

- Актуальная версия API: **V3** (`Recommended`); V1 переведён в `Legacy`, новые V1 ключи не выдаются с 25.03.2026.
- Авторизация V3 не использует пару `apiKey + apiSecret`. Каждый подписанный вызов несёт `user` (адрес основного кошелька), `signer` (адрес API/Agent кошелька), `nonce` (уникальное целое в микросекундах) и EIP-712 подпись приватным ключом `signer`.
- Два несмешиваемых EIP-712 контекста:
  - **Trading context** (подпись `signer`): `chainId = 1666` на mainnet, `chainId = 714` на testnet;
  - **Registration context** (`ApproveAgent`, `ApproveBuilder`, подпись основного кошелька пользователя): domain `AsterSignTransaction`, `signatureChainId = 56` (BSC EVM; для копитрейда используется только EVM). Подстановка `1666` в registration-подпись запрещена.
- Права Agent: `canSpotTrade`, `canPerpTrade`, `canWithdraw`, `expired`, `ipWhitelist`. Для копитрейдинга обязательно `canPerpTrade=true` и `canWithdraw=false`.
- Управление Agent: `POST /fapi/v3/approveAgent`, `POST /fapi/v3/updateAgent`, `GET /fapi/v3/agent`, `DELETE /fapi/v3/agent` (также существует `POST /fapi/v3/registerAndApproveAgent`, weight 50).

## 2. Торговые endpoints и проверенные особенности

Базовый mainnet REST URL: `https://fapi.asterdex.com` (домен `fapi3` из части сторонних примеров отдаёт HTTP 403 и не используется).

| Задача | Endpoint | Подтверждённые факты |
|---|---|---|
| Баланс и аккаунт | `GET /fapi/v3/balance`, `GET /fapi/v3/accountWithJoinMargin` | Возвращают wallet/cross balance, `availableBalance`, `unrealizedProfit`, маржу и позиции. |
| Позиции | `GET /fapi/v3/positionRisk` | Возвращает `positionAmt`, `entryPrice`, `markPrice`, `liquidationPrice`, `leverage`, `marginType`, `isolatedMargin`, `unRealizedProfit`. На untouched кошельке отдаёт flat-строку (`positionAmt="0.00"`, `updateTime=0`), поэтому `rows == []` трактуется fail-closed. |
| Ордера | `POST /fapi/v3/order`, `DELETE /fapi/v3/order`, `GET /fapi/v3/order`, `GET /fapi/v3/openOrders` | `MARKET`, `LIMIT`, `STOP`, `STOP_MARKET`, `TAKE_PROFIT`, `TAKE_PROFIT_MARKET`, `TRAILING_STOP_MARKET`. `PUT /fapi/v3/order` изменяет только `LIMIT`; обычный SL/TP переставляется через `DELETE` и новый `POST`. |
| Режим позиций | `POST /fapi/v3/positionSide/dual` | One-way: закрытие требует `reduceOnly=true` без `positionSide`. Hedge: передаётся `positionSide=LONG/SHORT`; отправка `reduceOnly` отвергается кодом `-1106`. |
| Плечо и брекеты | `GET /fapi/v3/leverageBracket`, `POST /fapi/v3/leverage` | Даже при переданном `symbol` биржа возвращает list с одним объектом (адаптер принимает list и dict). Живой testnet подтвердил потолки `200x` (BTCUSDT, ETHUSDT) и `100x` (SOLUSDT), а не 125x из старого текста спеки. |
| Режим маржи | `POST /fapi/v3/marginType`, `GET/POST /fapi/v3/multiAssetsMargin` | Только код `-4046` означает «режим уже установлен» (код `-4045` не подавляется в адаптере). При включённом Multi-Assets переход в `ISOLATED` отвергается кодом `-4168`; ядро не переключает Multi-Assets автоматически. |
| Фильтры и котировки | `GET /fapi/v3/exchangeInfo`, `GET /fapi/v3/premiumIndex` | `tickSize`, `stepSize`, `minQty`, `maxQty`, `minNotional`, лимиты ордеров (200 обычных, 10 algo на символ); `premiumIndex` (weight 10, unsigned) служит REST-fallback для presentation mark price. |
| История аккаунта | `GET /fapi/v3/allOrders`, `GET /fapi/v3/userTrades`, `GET /fapi/v3/income` | Все три требуют/возвращают не более 7 дней на запрос (`limit <= 1000`), относятся ко всему аккаунту, а не к одному `signer`. Отменённые ордера без fills исчезают из `allOrders` через 7 дней. |

Ограничения условных ордеров:

- `closePosition=true` применим только к `STOP_MARKET` и `TAKE_PROFIT_MARKET`, несовместим с `quantity` и `reduceOnly`;
- `priceProtect` остаётся `false`, так как в волатильном рынке может задержать срабатывание защитного Stop;
- Strategy OCO/OTOCO ордера не используются в копитрейдинге (`weight 50`, нет `IOC`/`FOK`, нет документированного WS-события изменения).

## 3. User Data Stream и восстановление состояния

Последовательность: подписанный `POST /fapi/v3/listenKey`, подключение к `wss://fstream.asterdex.com/ws/<listenKey>`, продление `PUT /fapi/v3/listenKey` до 60 минут, переподключение не реже 24 часов, обязательный REST snapshot после разрыва.

Основные события: `ORDER_TRADE_UPDATE` (источник fills `x=TRADE` и статусов ордеров), `ACCOUNT_UPDATE` (информационный снимок баланса/позиций), `ACCOUNT_CONFIG_UPDATE` (плечо и режимы), `MARGIN_CALL`, `listenKeyExpired`.

Проверенные особенности потока:

- поток относится ко всему account, а не к конкретному API wallet, поэтому бот маркирует свои ордера детерминированным `newClientOrderId` и сверяет их с собственным журналом;
- события под нагрузкой не гарантируют строгий порядок: на живом Aster `ACCOUNT_UPDATE` приходит примерно на 7 мс раньше `ORDER_TRADE_UPDATE(x=TRADE)` с тем же серверным `E`;
- `TRADE_PRO` является публичной подпиской `<symbol>@tradepro`, а не персональным audit-событием.

## 4. Лимиты, коды ошибок и идемпотентность

- `REQUEST_WEIGHT`: `2,400` в минуту на IP (главное ограничение при масштабировании); `ORDERS`: `1,200` в минуту и `300` за 10 секунд на аккаунт.
- `429` требует backoff; игнорирование ведёт к IP-бану `418`.
- `502`, `503`, `504`, non-JSON `500` (`code == 0`), timeout и коды `-1000`, `-1006`, `-1007` означают неизвестный исход (`UNKNOWN`), а не гарантированный отказ. `GET /fapi/v3/order` не является достаточным negative proof для MARKET; для доказательства отсутствия исполнения требуются полные (ненасыщенные < 1000 строк) чтения `allOrders` плюс проверка `positionRisk`.
- `-4131 PERCENT_PRICE`: возникает при отклонении цены от mark сверх коридора на неликвидном стакане; не входит в `UNKNOWN_CODES` (fail-closed для входа, один ограниченный retry для закрытия).
- `-4014`: шаг цены не кратен `tickSize` (выравнивать делением на `tickSize`).
- `-4015`: повторный `clientOrderId` при неизменной цене; генерируйте уникальный `clientOrderId` на каждую попытку отправки (включая ручные скрипты).
- `-2015`, `-2016`: отказ подписанных прав Agent (классифицируется как `StaleOperationError`, а не транзиентный `ServiceUnavailableError`).
- `-2022`: reduce-only отклонён, так как позиция уже flat (`executed_qty = 0`).
- `-5026`: единственная авторитетная ошибка Builder-атрибуции.
- `nonce`: сервер хранит последние 100 nonce на agent address; на практике часы и окно доставки должны укладываться в 10 секунд (максимальный drift boot check `2000 ms`).
- `newClientOrderId` уникален только среди открытых ордеров, поэтому долговременную идемпотентность держит SQLite `execution_commands.command_key`.
- WebSocket лимиты: не более 10 входящих клиентских сообщений в секунду и 200 streams на соединение.

## 5. Futures Testnet

- REST: `https://fapi.asterdex-testnet.com`, User Data WS: `wss://fstream.asterdex-testnet.com/ws/<listenKey>`, trading `chainId = 714`.
- Faucet (`https://www.asterdex-testnet.com/en/faucet`, `POST /bapi/futures/v1/public/future/faucet/claim`, EIP-712 `ClaimTestnetToken` chainId 56): выдаёт 1,000 test USDT и 1,000 test ASTER раз в день; транзиентный код `099050` проходит после паузы ~1 мин.
- Все Agent и Builder REST endpoints работают на testnet 1:1 с mainnet, хотя веб-вкладки Builder Center на сайте тестнета нет.
- Особенности среды тестнета: `exchangeInfo` может содержать sentinel `-2` в части rate limits; публичный mark-price WS бывает тихим (покрывается `premiumIndex` fallback); стакан `BTCUSDT` нередко расходится с mark сверх +/-2% (`-4131`), поэтому многоцикловые соки гоняются на `SOLUSDT`.
- Срок жизни тестовых агентов ограничен (обычно 30 дней; после истечения приходит `-1000 Agent expired` или `No agent found`).

## 6. Builder (Aster Code)

- Требования к Builder: регистрация под Web3-кошельком и минимум **100 ASTER** на Futures-аккаунте. Максимальный Futures `maxFeeRate`: **0.001** (0.1%); конфигурация проекта по умолчанию `CT_MAX_FEE_RATE=0.0001`. На ADL и ликвидации builder fee не начисляется.
- **Флоу в Mini App**: пользователь подписывает один комбинированный EIP-712 `POST /fapi/v3/approveAgent` (поля `builder`, `maxFeeRate`, `builderName` включены, chainId 56), а signer генерирует и шифрует backend. Отдельный `POST /fapi/v3/approveBuilder` используется только в legacy CLI (`copytradeaster approve-builder`, требует camelCase параметров и `builderName`).
- **Торговля**: ордера подписываются `signer` (trading chainId `714`/`1666`) с полями `builder` и `feeRate`.
- **Проверка одобрения**: `GET /fapi/v3/builder/approvedUserList` и `/builder/userTrades` требуют агентского кошелька самого Builder (без него возвращают `-1000 No agent found`, а через агента фолловера `Internal error: 1`). Авторитетный путь проверки со стороны фолловера представляет собой подписанный `GET /fapi/v3/builder`.

## 7. Измеренные факты по комиссиям и PnL (live Testnet)

Замеры выполнены на `fapi.asterdex-testnet.com` через `scripts/probe_builder_fee_source.py` и `tests/testnet/test_builder_fee_accounting_live.py`:

- `positionRisk.unRealizedProfit` считается по формуле `Size * (Mark Price - Entry Price) * Direction` и не включает комиссии и funding (то же для `totalUnrealizedProfit` и `crossUnPnl`).
- `userTrades.realizedPnl` приходит без комиссии; `userTrades.commission` положителен, а парная строка `income` с `incomeType = COMMISSION` отрицательна с тем же модулем. Суммировать оба источника нельзя.
- `GET /fapi/v3/income` отдаёт канонические подписанные cashflows (`COMMISSION`, `FUNDING_FEE`, `REALIZED_PNL`) окнами не более 7 дней (`limit <= 1000`); насыщенный миллисекундный срез считается gap.
- **Builder fee внутри `COMMISSION`**: сравнение пары attributed (`feeRate = 0.0001`) против control показало эффективную ставку `0.000500` против `0.000400` (разница ровно `feeRate`) при отсутствии отдельного `incomeType`. Следовательно `net = gross + COMMISSION + FUNDING_FEE` полон и для Builder-аккаунтов (при наличии durable-штампа `accounts.builder_fee_policy`, миграция `63`).
- **Опережение метки времени комиссии**: биржа записывает `COMMISSION` на **500 до 850 мс раньше** `time` самого входного филла. Ограничивать чтение только интервалом `[opened_at, closed_at]` эпизода нельзя: выборка обязана объединять интервал эпизода с интервалом совпавших `exchange_trade_id` начислений (`idx_follower_cash_trade`, миграция `64`).
- **Не-USDT комиссии**: при оплате комиссий в `ASTER` (`commissionAsset = "ASTER"`) API не отдаёт исторический курс конвертации; учёт выставляет `non_usdt_cost` и не публикует додуманный net.

## Официальные источники

- [Aster API Docs index](https://github.com/asterdex/api-docs/blob/master/README.md) и [Changelog](https://github.com/asterdex/api-docs/blob/master/CHANGELOG.md)
- [Aster Futures API V3](https://github.com/asterdex/api-docs/blob/master/V3%28Recommended%29/EN/aster-finance-futures-api-v3.md) и [Testnet V3](https://github.com/asterdex/api-docs/blob/master/V3%28Recommended%29/EN/aster-finance-futures-api-testnet.md)
- [Aster Code docs](https://docs.asterdex.com/program-and-rewards/aster-code), [Futures Integration Flow](https://asterdex.github.io/aster-api-website/asterCode/integration-flow/), [Endpoints](https://asterdex.github.io/aster-api-website/asterCode/endpoints/), [API demo](https://github.com/asterdex/API-demo/tree/main/aster-code-demo)
- [Aster Sub Accounts](https://docs.asterdex.com/trading/sub-accounts) и [Testnet Faucet](https://www.asterdex-testnet.com/en/faucet)
